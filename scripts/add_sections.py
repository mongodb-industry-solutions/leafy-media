#
# Add news sections to documents
#
# Copyright (c) 2025 MongoDB Inc.
# Author: Benjamin Lorenz <benjamin.lorenz@mongodb.com>

from pymongo import MongoClient
from pymongo.errors import DuplicateKeyError
from openai import OpenAI
import ast, os, keyparams

client = MongoClient(keyparams.MONGO_URI)
dbName = keyparams.MONGO_DB_NAME
collectionName = "news"
collection = client[dbName][collectionName]
print(f"Using database: {dbName}")

# OpenAI models via the MongoDB AI Gateway (OPENAI_API_KEY / OPENAI_BASE_URL), like the app
ai = OpenAI()
SECTIONS_MODEL = os.environ.get('SECTIONS_MODEL', 'gpt-4o-mini')

ALLOWED_SECTIONS = { "Automotive", "Business", "Careers & Work", "Culture", "Education",
                     "Entertainment", "Environment", "Finance", "Health", "Lifestyle",
                     "Politics", "Real Estate", "Science & Tech", "Sports", "Travel" }
EXCLUSIVE_SECTIONS = { "Finance", "Business", "Science & Tech" }  # at most one of these


def parse_sections(reply):
    """Parse the model's Python-list reply safely and keep only allowed sections (max 3)."""
    reply = reply.strip().removeprefix("```python").removeprefix("```").removesuffix("```").strip()
    values = ast.literal_eval(reply)  # never eval() model output
    if not isinstance(values, (list, tuple)):
        raise ValueError(f"not a list: {reply[:80]}")
    sections = []
    for value in values:
        value = value.strip() if isinstance(value, str) else None
        if value not in ALLOWED_SECTIONS or value in sections:
            continue
        if value in EXCLUSIVE_SECTIONS and EXCLUSIVE_SECTIONS & set(sections):
            continue  # the prompt allows only one of these; keep the first
        sections.append(value)
    if not sections:
        raise ValueError(f"no allowed section in: {reply[:80]}")
    return sections[:3]

def detect_sections(text):
    prompt = f"""

    I want you to detect the sections of a news article. Each article
    belongs to at least one, and at most 3 sections. You decide!

    You can choose from these sections to build the list:

    Automotive
    Business
    Careers & Work
    Culture
    Education
    Entertainment
    Environment
    Finance
    Health
    Lifestyle
    Politics
    Real Estate
    Science & Tech
    Sports
    Travel

    Please use ONLY items from the list above. NO OTHER items!

    The list may not contain more than ONE of the following sections:
    - Finance
    - Business
    - Science & Tech

    Please return as a Python list without ``` or ```python that
    can be processed programmatically. The article starts now:

    {text}
    """
    try:
        response = ai.chat.completions.create(
            model = SECTIONS_MODEL,
            messages = [
                { "role" : "system", "content" : "You are a helpful assistant." },
                { "role" : "user", "content" : prompt }
            ],
            max_tokens = 2000,
            n = 1,
            temperature = 0.7
        )
        return response.choices[0].message.content.strip()

    except Exception as e:
        print(f"An error occurred: {e}")
        exit(1)

try:
    #for doc in collection.find():
    for doc in collection.find({ "sections" : { "$exists" : False }}):
        try:
            sections = parse_sections(detect_sections(doc['text']))
            print(f"{sections} {doc['title']}")
            collection.update_one({ "_id" : doc["_id"] },
                                  { "$set" : { "sections" : sections }})
        except Exception as e:
            print(e)

except Exception as e:
    print(e)
    exit(1)
