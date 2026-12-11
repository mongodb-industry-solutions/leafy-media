#
# Add vector embeddings to news documents
#
# Copyright (c) 2024, 2025 MongoDB Inc.
# Author: Benjamin Lorenz <benjamin.lorenz@mongodb.com>

from pymongo import MongoClient
import os, sys, voyageai, keyparams

client = MongoClient(keyparams.MONGO_URI)
dbName = keyparams.MONGO_DB_NAME
collectionName = "news"
collection = client[dbName][collectionName]
print(f"Using database: {dbName}")

# Must match EMBEDDING_MODEL in app/main/views.py and the "vector_index" definition
EMBEDDING_MODEL = os.environ.get('VOYAGE_EMBEDDING_MODEL', 'voyage-4')
voyage = voyageai.Client()  # reads VOYAGE_API_KEY

def generate_embedding(text: str) -> list[float]:
    response = voyage.embed([text], model=EMBEDDING_MODEL, input_type="document", truncation=True)
    return response.embeddings[0]

process_all = len(sys.argv) > 1 and sys.argv[1].lower() == "all"

i = 0
failed = 0
try:
    if process_all:
        docs = collection.find()
    else:
        docs = collection.find({ "embedding" : { "$exists" : False }})

    for doc in docs:
        i += 1
        if i % 50 == 0:
            print("\n" + str(i))
        try:
            embedding = generate_embedding(doc.get('text') or doc['title'])  # same rule as reembed_voyage.py
        except Exception as e:
            # keep the article: it has no "embedding" yet, so the next run retries it
            failed += 1
            print("e", end="", flush=True)
            if failed == 1:
                print(f"\nFirst embedding error: {e}", flush=True)
            continue
        collection.update_one({ "_id" : doc["_id"] },
                              { "$set" : { "embedding" : embedding,
                                           "embedding_model" : EMBEDDING_MODEL }})
        print(".", end="", flush=True)
except Exception as e:
    print(e)
    exit(1)

print("")
if failed:
    print(f"{failed} document(s) could not be embedded and will be retried on the next run")
