#
# One-off migration: re-embed all news articles with Voyage AI and align the search indexes.
#
# Replaces the OpenAI text-embedding-ada-002 vectors (1536 dims) in the "embedding" field with
# Voyage AI vectors and points "vector_index" at the new dimensions (derived from the model).
# Also creates any missing "vector_index" / "fulltext_index".
#
# Runs in two phases so that a failure never leaves search half-migrated:
#   1. embed:  new vectors are written to "embedding_next" only; "embedding" and the indexes
#              are untouched, so a failed Voyage call just stops the run (re-run to resume).
#   2. switch: only when every document has its new vector, the indexes are aligned and the
#              new vectors are moved into "embedding" by a single server-side update. An
#              interrupted switch is completed by re-running the script. Search is degraded
#              while Atlas rebuilds vector_index for the new dimensions.
# Articles without text are embedded by title; articles with neither lose their old vector.
# Staging writes and the switch are guarded by the article's content (a fingerprint is stored
# with each staged vector), so an article edited during the migration never gets a vector of
# its old text; it stays pending and is reported, and a re-run embeds it.
# Safe to re-run: documents already on EMBEDDING_MODEL (field "embedding_model") are skipped.
# Exits non-zero when a phase is incomplete or the indexes do not become queryable.
#
# Usage (inside the Flask container, which has MONGODB_IST_MEDIA and VOYAGE_API_KEY set):
#   python scripts/reembed_voyage.py                 # news and business_news
#   python scripts/reembed_voyage.py news            # a single collection
#

from pymongo import MongoClient, UpdateOne
from pymongo.operations import SearchIndexModel
import os, sys, time, voyageai

EMBEDDING_MODEL = os.environ.get('VOYAGE_EMBEDDING_MODEL', 'voyage-4')
MAX_DOCS_PER_BATCH = 64
MAX_CHARS_PER_BATCH = 300_000   # ~75k tokens, well below the per-request token limit
INDEX_NAMES = ('vector_index', 'fulltext_index')

FULLTEXT_INDEX = {
    "mappings": { "dynamic": True,
                  "fields": { "keywords": { "type": "string" },
                              "text": { "type": "string" },
                              "title": { "type": "string" } } }
}

client = MongoClient(os.environ['MONGODB_IST_MEDIA'])
db_name = os.environ.get('MONGODB_DB_NAME') or client.get_default_database().name
db = client[db_name]
voyage = voyageai.Client(max_retries=5)  # reads VOYAGE_API_KEY

# the index must match whatever the selected model returns
DIMENSIONS = len(voyage.embed(["dimension probe"], model=EMBEDDING_MODEL,
                              input_type="document").embeddings[0])
VECTOR_INDEX = {
    "fields": [ { "type": "vector", "path": "embedding",
                  "numDimensions": DIMENSIONS, "similarity": "cosine" } ]
}


def ensure_indexes(collection):
    existing = { i['name']: i for i in collection.list_search_indexes() }
    vi = existing.get('vector_index')
    if vi is None:
        collection.create_search_index(SearchIndexModel(definition=VECTOR_INDEX,
                                                        name='vector_index', type='vectorSearch'))
        print(f"  created vector_index ({DIMENSIONS} dims)")
    else:
        dims = [f.get('numDimensions') for f in vi.get('latestDefinition', {}).get('fields', [])
                if f.get('type') == 'vector']
        if dims != [DIMENSIONS]:
            collection.update_search_index('vector_index', VECTOR_INDEX)
            print(f"  updated vector_index {dims} -> {DIMENSIONS} dims")
        else:
            print(f"  vector_index already {DIMENSIONS} dims")
    if 'fulltext_index' not in existing:
        collection.create_search_index(SearchIndexModel(definition=FULLTEXT_INDEX,
                                                        name='fulltext_index', type='search'))
        print("  created fulltext_index")


def source_text(doc):
    # articles without text are embedded by title (same rule as SOURCE_EXPR below)
    text = doc.get('text')
    return text if isinstance(text, str) and text else doc.get('title')


# Server-side equivalent of source_text(), and a fingerprint of it. The fingerprint is stored
# with the staged vector so the switch can tell whether the article changed since it was embedded.
SOURCE_EXPR = { "$cond": [ { "$and": [ { "$eq": [ { "$type": "$text" }, "string" ] },
                                       { "$ne": [ "$text", "" ] } ] },
                           "$text", "$title" ] }
SOURCE_FINGERPRINT = { "$toHashedIndexKey": SOURCE_EXPR }


def flush(collection, batch):
    texts = [ source_text(d) for d in batch ]
    vectors = voyage.embed(texts, model=EMBEDDING_MODEL, input_type="document",
                           truncation=True).embeddings
    # Only stage a vector if the article still has the text/title it was embedded from and has
    # not been re-embedded meanwhile (e.g. by vectorize.py); otherwise it stays pending.
    result = collection.bulk_write([
        UpdateOne({ "_id": d["_id"], "text": d.get("text"), "title": d.get("title"),
                    "embedding_model": { "$ne": EMBEDDING_MODEL } },
                  [ { "$set": { "embedding_next": { "$literal": v },
                                "embedding_next_model": EMBEDDING_MODEL,
                                "embedding_next_source": SOURCE_FINGERPRINT } } ])
        for d, v in zip(batch, vectors) ])
    return result.matched_count


HAS_SOURCE_TEXT = [ { "text": { "$type": "string", "$ne": "" } },
                    { "title": { "$type": "string", "$ne": "" } } ]


def pending_query():
    return { "embedding_model": { "$ne": EMBEDDING_MODEL },
             "embedding_next_model": { "$ne": EMBEDDING_MODEL },
             "$or": HAS_SOURCE_TEXT }


def embed_phase(collection):
    todo = collection.count_documents(pending_query())
    print(f"  {todo} documents to embed with {EMBEDDING_MODEL} ({DIMENSIONS} dims)")
    done, batch, chars, started = 0, [], 0, time.time()
    for doc in collection.find(pending_query(), { "text": 1, "title": 1 }).batch_size(200):
        batch.append(doc)
        chars += len(source_text(doc))
        if len(batch) >= MAX_DOCS_PER_BATCH or chars >= MAX_CHARS_PER_BATCH:
            done += flush(collection, batch)
            batch, chars = [], 0
            if done % 640 < MAX_DOCS_PER_BATCH:
                print(f"  {done}/{todo} ({time.time() - started:.0f}s)", flush=True)
    if batch:
        done += flush(collection, batch)
    print(f"  {done}/{todo} embedded in {time.time() - started:.0f}s")
    return collection.count_documents(pending_query()) == 0


def switch_phase(collection):
    # No external calls here. If the run stops part-way, the staged vectors remain in
    # "embedding_next" and re-running the script completes the switch (the embed phase finds
    # nothing to do). Search is degraded until the rebuilt vector_index is READY.
    try:
        ensure_indexes(collection)
        staged_fields = [ "embedding_next", "embedding_next_model", "embedding_next_source" ]
        # publish a staged vector only if the article still has the content it was embedded from
        # and has not received a current embedding meanwhile (e.g. from vectorize.py)
        result = collection.update_many(
            { "embedding_next_model": EMBEDDING_MODEL,
              "embedding_model": { "$ne": EMBEDDING_MODEL },
              "$expr": { "$eq": [ "$embedding_next_source", SOURCE_FINGERPRINT ] } },
            [ { "$set": { "embedding": "$embedding_next", "embedding_model": "$embedding_next_model" } },
              { "$unset": staged_fields } ])
        print(f"  switched {result.modified_count} documents to the new vectors")
        # staged vectors of articles changed or re-embedded since are discarded, not published
        outdated = collection.update_many({ "embedding_next_model": EMBEDDING_MODEL },
                                          { "$unset": { f: "" for f in staged_fields } })
        if outdated.modified_count:
            print(f"  discarded {outdated.modified_count} staged vectors of articles changed or "
                  f"re-embedded since")
        # documents with neither text nor title cannot be embedded: drop their old vectors
        # so no stale-dimension embedding remains in the collection
        stale = collection.update_many(
            { "embedding_model": { "$ne": EMBEDDING_MODEL }, "embedding": { "$exists": True },
              "$nor": HAS_SOURCE_TEXT },
            { "$unset": { "embedding": "" } })
        if stale.modified_count:
            print(f"  removed {stale.modified_count} old embeddings from documents without text or title")
    except Exception:
        print("  switch interrupted: re-run the script to complete it (staged vectors are kept)")
        raise
    # articles inserted or changed while the migration ran keep what they have (staging writes
    # and the switch are guarded by their content); report the ones still pending
    changed = collection.count_documents(pending_query())
    if changed:
        print(f"  {changed} documents changed during the migration and still need the new "
              f"embedding: re-run the script to embed them")
    return changed == 0


def wait_ready(collection, timeout=900):
    deadline, status = time.time() + timeout, {}
    while time.time() < deadline:
        status = { i['name']: (i.get('status'), i.get('queryable'))
                   for i in collection.list_search_indexes() if i['name'] in INDEX_NAMES }
        if (all(name in status for name in INDEX_NAMES)
                and all(s == 'READY' and q for s, q in status.values())):
            print(f"  indexes ready: {status}")
            return True
        time.sleep(15)
    print(f"  indexes not ready after {timeout}s: {status}")
    return False


collections = sys.argv[1:] or [ 'news', 'business_news' ]
print(f"Database {db_name}, model {EMBEDDING_MODEL}, collections {collections}")

ok = True
for name in collections:
    print(f"[{name}] embed")
    if not embed_phase(db[name]):
        print(f"[{name}] some documents were not embedded; re-run to resume (nothing switched)")
        ok = False
if not ok:
    sys.exit(1)

for name in collections:
    print(f"[{name}] switch")
    ok = switch_phase(db[name]) and ok
for name in collections:
    print(f"[{name}] waiting for search indexes")
    ok = wait_ready(db[name]) and ok
sys.exit(0 if ok else 1)
