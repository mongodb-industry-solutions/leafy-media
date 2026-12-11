#
# Create a cover image for every incoming news article.
#
# Copyright (c) 2024, 2025 MongoDB Inc.
# Author: Benjamin Lorenz <benjamin.lorenz@mongodb.com>
#
# Image sources, tried in this order (an article is never dropped because of its image):
#   1. AI Gateway image model  - only when IMAGE_GATEWAY_MODEL is set (the gateway has no
#                                image route yet; set it once AI Infra adds image models)
#   2. Amazon Bedrock          - BEDROCK_IMAGE_MODEL (default Amazon Nova Canvas), using the
#                                standard AWS credentials (AWS_ACCESS_KEY_ID/AWS_SECRET_ACCESS_KEY
#                                or a pod role) in BEDROCK_REGION / AWS_REGION
#   3. Similar article         - reuse the image of the closest published article
#                                (Voyage AI embedding + Atlas Vector Search on "vector_index")
#   4. Placeholder             - a generic Leafy Media image
# The source is recorded in the article's "image_source" field ("existing" when an image file
# from an earlier run is reused and its original source is no longer known).
#
# Usage:
#   python create_images.py                # process news_incoming
#   python create_images.py --test [uuid]  # dry run for one published article (default: newest);
#                                          # writes to /tmp/create_images_test, no database writes
#

from pymongo import MongoClient
from PIL import Image
from io import BytesIO
from time import sleep
import base64, json, os, random, shutil, sys
import keyparams

client = MongoClient(keyparams.MONGO_URI)
dbName = keyparams.MONGO_DB_NAME
incoming = client[dbName]["news_incoming"]
news = client[dbName]["news"]
print(f"Using database: {dbName}")

content_dir = os.environ.get('CONTENT_DIR', '/app/content')
images_dir = os.environ.get('IMAGES_TMP_DIR', f'{content_dir}/images')
os.makedirs(images_dir, exist_ok=True)

IMAGE_GATEWAY_MODEL = os.environ.get('IMAGE_GATEWAY_MODEL', '')
BEDROCK_IMAGE_MODEL = os.environ.get('BEDROCK_IMAGE_MODEL', 'amazon.nova-canvas-v1:0')
BEDROCK_REGION = os.environ.get('BEDROCK_REGION') or os.environ.get('AWS_REGION') or 'us-east-1'
EMBEDDING_MODEL = os.environ.get('VOYAGE_EMBEDDING_MODEL', 'voyage-4')
WIDTH, HEIGHT = 1280, 720
PLACEHOLDER = '_placeholder.webp'
NEGATIVE_PROMPT = ("people, persons, faces, crowds, text, letters, words, captions, logos, "
                   "brand names, watermarks, flags")
LEAF_PNG = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                        '..', 'app', 'templates', 'img', 'leaf.png')

errors_shown = set()
reused_sources = set()


def note_error(source, e):
    if source not in errors_shown:  # print the first error per source only
        errors_shown.add(source)
        print(f"\n[{source}] {type(e).__name__}: {str(e)[:300]}", flush=True)


def prompt_for(doc):
    prompt = ("Editorial illustration for a news article. Never show people, organizations, "
              "or copyrighted elements, and no text. Subject: " + doc['title'] + ". "
              + doc.get('text', '')[:350])
    return prompt[:1000]  # Nova Canvas accepts at most 1024 characters


def save_webp(image_bytes, path):
    img = Image.open(BytesIO(image_bytes))
    img.convert('RGB').save(path, 'WEBP', quality=85)


def from_gateway(doc, path):
    if not IMAGE_GATEWAY_MODEL:
        return None
    from openai import OpenAI  # uses OPENAI_API_KEY / OPENAI_BASE_URL (AI Gateway)
    result = OpenAI(timeout=120, max_retries=1).images.generate(
        model=IMAGE_GATEWAY_MODEL, prompt=prompt_for(doc), size="1536x1024", n=1)
    data = result.data[0]
    if getattr(data, 'b64_json', None):
        image_bytes = base64.b64decode(data.b64_json)
    else:
        import requests
        image_bytes = requests.get(data.url, timeout=60).content
    save_webp(image_bytes, path)
    return f"gateway:{IMAGE_GATEWAY_MODEL}"


_bedrock = None
def from_bedrock(doc, path):
    global _bedrock
    if _bedrock is None:
        import boto3
        _bedrock = boto3.client('bedrock-runtime', region_name=BEDROCK_REGION)
    body = {
        "taskType": "TEXT_IMAGE",
        "textToImageParams": { "text": prompt_for(doc), "negativeText": NEGATIVE_PROMPT },
        "imageGenerationConfig": { "numberOfImages": 1, "width": WIDTH, "height": HEIGHT,
                                   "quality": "standard", "cfgScale": 7.0,
                                   "seed": random.randint(0, 858993459) }
    }
    response = _bedrock.invoke_model(modelId=BEDROCK_IMAGE_MODEL, body=json.dumps(body),
                                     accept="application/json", contentType="application/json")
    result = json.loads(response['body'].read())
    if result.get('error') or not result.get('images'):
        raise RuntimeError(result.get('error') or 'no image returned')
    save_webp(base64.b64decode(result['images'][0]), path)
    return f"bedrock:{BEDROCK_IMAGE_MODEL}"


_voyage = None
def from_similar_article(doc, path):
    global _voyage
    if _voyage is None:
        import voyageai
        _voyage = voyageai.Client()  # VOYAGE_API_KEY
    vector = _voyage.embed([doc['title'] + "\n" + doc.get('text', '')], model=EMBEDDING_MODEL,
                           input_type="document", truncation=True).embeddings[0]
    candidates = news.aggregate([
        { "$vectorSearch": { "index": "vector_index", "path": "embedding",
                             "queryVector": vector, "numCandidates": 100, "limit": 20 } },
        { "$project": { "_id": 0, "uuid": 1 } }
    ])
    fallback = None
    for c in candidates:
        source = os.path.join(images_dir, c['uuid'] + '.webp')
        if c['uuid'] == doc['uuid'] or not os.path.exists(source):
            continue
        if c['uuid'] in reused_sources:  # prefer images not reused yet in this run
            fallback = fallback or c['uuid']
            continue
        shutil.copyfile(source, path)
        reused_sources.add(c['uuid'])
        return f"similar:{c['uuid']}"
    if fallback:
        shutil.copyfile(os.path.join(images_dir, fallback + '.webp'), path)
        return f"similar:{fallback}"
    return None


placeholder_dir = images_dir  # --test builds the placeholder in its own folder

def placeholder(doc, path):
    source = os.path.join(placeholder_dir, PLACEHOLDER)
    if not os.path.exists(source):
        canvas = Image.new('RGB', (WIDTH, HEIGHT), (0, 104, 74))  # MongoDB green
        if os.path.exists(LEAF_PNG):
            from PIL import ImageDraw, ImageChops
            leaf = Image.open(LEAF_PNG).convert('RGBA')
            leaf.thumbnail((HEIGHT // 2, HEIGHT // 2))
            circle = Image.new('L', leaf.size, 0)  # round badge, like the site header logo
            ImageDraw.Draw(circle).ellipse((0, 0, leaf.width - 1, leaf.height - 1), fill=255)
            mask = ImageChops.multiply(circle, leaf.getchannel('A'))
            canvas.paste(leaf, ((WIDTH - leaf.width) // 2, (HEIGHT - leaf.height) // 2), mask)
        canvas.save(source, 'WEBP', quality=85)
    shutil.copyfile(source, path)
    return "placeholder"


SOURCES = [ ("gateway", from_gateway), ("bedrock", from_bedrock),
            ("similar", from_similar_article), ("placeholder", placeholder) ]


def create_image(doc, path):
    for name, source in SOURCES:
        try:
            result = source(doc, path)
            if result:
                return result
        except Exception as e:
            note_error(name, e)
    return None


def run_test(uuid=None):
    global placeholder_dir
    doc = news.find_one({ "uuid": uuid }) if uuid else news.find_one(sort=[("published", -1)])
    out_dir = "/tmp/create_images_test"
    os.makedirs(out_dir, exist_ok=True)
    placeholder_dir = out_dir
    path = os.path.join(out_dir, doc['uuid'] + '.webp')
    print(f"Test article: {doc['uuid']} - {doc['title'][:80]}")
    for name, source in SOURCES:
        try:
            result = source(doc, path)
            print(f"  {name}: {result or 'skipped'}")
        except Exception as e:
            print(f"  {name}: failed - {type(e).__name__}: {str(e)[:200]}")
    if os.path.exists(path):
        with Image.open(path) as img:
            print(f"  last written image: {path} {img.size}")


if len(sys.argv) > 1 and sys.argv[1] == "--test":
    run_test(sys.argv[2] if len(sys.argv) > 2 else None)
    sys.exit(0)

counts = {}
try:
    for doc in incoming.find():
        if news.find_one({ 'uuid' : doc['uuid'] }):
            print("k", end="", flush=True)
            continue
        path = os.path.join(images_dir, doc['uuid'] + '.webp')
        if os.path.exists(path):
            # image made by an earlier run that did not publish the article; news_collect.py
            # re-inserts incoming articles each run, so the original source may be lost
            if not doc.get('image_source'):
                incoming.update_one({ "_id": doc["_id"] }, { "$set": { "image_source": "existing" } })
            print("i", end="", flush=True)
            continue
        result = create_image(doc, path) or "none"
        kind = result.split(':')[0]
        counts[kind] = counts.get(kind, 0) + 1
        incoming.update_one({ "_id": doc["_id"] }, { "$set": { "image_source": result } })
        print({ "gateway": "g", "bedrock": "b", "similar": "s", "placeholder": "p" }.get(kind, "x"),
              end="", flush=True)
        if kind in ("gateway", "bedrock"):
            sleep(5)  # let's be gentle - don't rush
except Exception as e:
    print(e)
    exit(1)

print("")
if counts:
    print("Images by source: " + ", ".join(f"{k}={v}" for k, v in sorted(counts.items())))
