"""MongoDB connection helpers, index initialization, and document utilities."""

from __future__ import annotations

import os
from datetime import date, datetime
from typing import Any

from dotenv import load_dotenv
from pymongo import MongoClient

from classroom_app.extensions import build_mongo_uri, mongo, resolve_srv_via_doh
from classroom_app.utils.mongo_helpers import ensure_mongo_indexes

_fallback_client: MongoClient | None = None


def _get_fallback_db():
    """Return a PyMongo database using a cached MongoClient when outside Flask context."""
    global _fallback_client
    load_dotenv()
    uri = build_mongo_uri()
    if not uri:
        raise RuntimeError("MONGO_URI environment variable is not set.")
    if _fallback_client is None:
        try:
            _fallback_client = MongoClient(
                uri,
                serverSelectionTimeoutMS=10000,
                connectTimeoutMS=10000,
                socketTimeoutMS=15000,
            )
        except Exception:
            if uri.startswith("mongodb+srv://"):
                _fallback_client = MongoClient(
                    resolve_srv_via_doh(uri),
                    serverSelectionTimeoutMS=10000,
                    connectTimeoutMS=10000,
                    socketTimeoutMS=15000,
                )
            else:
                raise
    db_name = os.getenv("MONGO_DB_NAME", "ai_smart_classroom").strip() or "ai_smart_classroom"
    return _fallback_client[db_name]


def get_db():
    """Return the active PyMongo database instance."""
    try:
        if mongo.db is not None:
            return mongo.db
        if mongo.cx is not None:
            db_name = os.getenv("MONGO_DB_NAME", "ai_smart_classroom").strip() or "ai_smart_classroom"
            return mongo.cx[db_name]
    except RuntimeError:
        pass
    return _get_fallback_db()


def safe_get(row: Any, key: str, default: Any = None) -> Any:
    """Safely read a key from a dict-like MongoDB document."""
    if row is None:
        return default
    try:
        return row.get(key, default)
    except Exception:
        try:
            return row[key]
        except Exception:
            return default


def now_str() -> str:
    """Return current local timestamp formatted as YYYY-MM-DD HH:MM:SS."""
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def today_str() -> str:
    """Return current local date formatted as YYYY-MM-DD."""
    return date.today().strftime("%Y-%m-%d")


def ensure_password_resets_table() -> None:
    """Kept for backward compatibility; ensures password_resets indexes exist."""
    db = get_db()
    db.password_resets.create_index([("token", 1)], unique=True)
    db.password_resets.create_index([("user_id", 1)])
    db.password_resets.create_index([("expires_at", 1)])


def init_db() -> None:
    """Ensure all MongoDB collection indexes exist."""
    db = get_db()
    ensure_mongo_indexes(db)
