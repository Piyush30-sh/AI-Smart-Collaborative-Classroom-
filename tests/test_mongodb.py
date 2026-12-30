"""Quick connectivity check for MongoDB Atlas using .env configuration."""

import os

from dotenv import load_dotenv
from pymongo import MongoClient


def test_connection():
    load_dotenv()
    uri = os.getenv("MONGO_URI")
    if not uri:
        print("MONGO_URI is not set in environment or .env")
        return

    try:
        client = MongoClient(uri, serverSelectionTimeoutMS=10000)
        result = client.admin.command("ping")
        print("MongoDB Atlas Connected Successfully!")
        print(result)
    except Exception as e:
        print("MongoDB Atlas Connection Failed!")
        print(type(e).__name__, e)


if __name__ == "__main__":
    test_connection()
