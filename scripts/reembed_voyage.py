#
# One-off migration: re-embed all news articles with Voyage AI and align the search indexes.
#
# Replaces the OpenAI text-embedding-ada-002 vectors (1536 dims) in the "embedding" field with
# Voyage AI vectors (1024 dims), points "vector_index" at the new dimensions and creates any
# missing "vector_index" / "fulltext_index". Safe to re-run: documents already embedded with
# EMBEDDING_MODEL (tracked in the "embedding_model" field) are skipped.
#
# Usage (inside the Flask container, which has MONGODB_IST_MEDIA and VOYAGE_API_KEY set):
#   python scripts/reembed_voyage.py                 # news and business_news
#   python scripts/reembed_voyage.py news            # a single collection
#

from pymongo import MongoClient, UpdateOne
from pymongo.operations import SearchIndexModel
import os, sys, time, voyageai

EMBEDDING_MODEL = os.environ.get('VOYAGE_EMBEDDING_MODEL', 'voyage-4')
DIMENSIONS = 1024
MAX_DOCS_PER_BATCH = 64
MAX_CHARS_PER_BATCH = 300_000   # ~75k tokens, well below the per-request token limit

VECTOR_INDEX = {
    "fields": [ { "type": "vector", "path": "embedding",
                  "numDimensions": DIMENSIONS, "similarity": "cosine" } ]
}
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


def flush(collection, batch):
    texts = [ d['text'] for d in batch ]
    vectors = voyage.embed(texts, model=EMBEDDING_MODEL, input_type="document",
                           truncation=True).embeddings
    collection.bulk_write([
        UpdateOne({ "_id": d["_id"] },
                  { "$set": { "embedding": v, "embedding_model": EMBEDDING_MODEL } })
        for d, v in zip(batch, vectors) ])
    return len(batch)


def reembed(collection):
    query = { "embedding_model": { "$ne": EMBEDDING_MODEL },
              "text": { "$type": "string", "$ne": "" } }
    todo = collection.count_documents(query)
    print(f"  {todo} documents to embed with {EMBEDDING_MODEL}")
    done, batch, chars, started = 0, [], 0, time.time()
    for doc in collection.find(query, { "text": 1 }).batch_size(200):
        batch.append(doc)
        chars += len(doc['text'])
        if len(batch) >= MAX_DOCS_PER_BATCH or chars >= MAX_CHARS_PER_BATCH:
            done += flush(collection, batch)
            batch, chars = [], 0
            if done % 640 < MAX_DOCS_PER_BATCH:
                print(f"  {done}/{todo} ({time.time() - started:.0f}s)", flush=True)
    if batch:
        done += flush(collection, batch)
    print(f"  {done}/{todo} embedded in {time.time() - started:.0f}s")


def wait_ready(collection, timeout=900):
    deadline = time.time() + timeout
    while time.time() < deadline:
        status = { i['name']: (i.get('status'), i.get('queryable'))
                   for i in collection.list_search_indexes()
                   if i['name'] in ('vector_index', 'fulltext_index') }
        if all(s == 'READY' and q for s, q in status.values()):
            print(f"  indexes ready: {status}")
            return True
        time.sleep(15)
    print(f"  indexes not ready after {timeout}s: {status}")
    return False


collections = sys.argv[1:] or [ 'news', 'business_news' ]
print(f"Database {db_name}, model {EMBEDDING_MODEL}, collections {collections}")
for name in collections:
    print(f"[{name}]")
    ensure_indexes(db[name])
    reembed(db[name])
for name in collections:
    print(f"[{name}] waiting for search indexes")
    wait_ready(db[name])
