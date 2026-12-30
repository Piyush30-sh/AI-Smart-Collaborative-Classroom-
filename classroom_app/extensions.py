"""Shared Flask extensions initialized across the application."""

from __future__ import annotations

import os
from urllib.parse import urlparse, urlunparse

from flask import Flask
from flask_pymongo import PyMongo
from flask_socketio import SocketIO

mongo = PyMongo()
socketio = SocketIO(cors_allowed_origins="*", async_mode="threading")


def build_mongo_uri() -> str:
    """Read MONGO_URI from env and ensure MONGO_DB_NAME is present in the URI path."""
    uri = os.getenv("MONGO_URI", "").strip()
    db_name = os.getenv("MONGO_DB_NAME", "ai_smart_classroom").strip() or "ai_smart_classroom"
    if not uri:
        return ""

    parsed = urlparse(uri)
    if parsed.path in ("", "/"):
        parsed = parsed._replace(path=f"/{db_name}")
        return urlunparse(parsed)
    return uri


def init_mongo(app: Flask) -> None:
    """Configure Flask-PyMongo on the Flask app using environment variables."""
    mongo_uri = build_mongo_uri()
    if not mongo_uri:
        raise RuntimeError("MONGO_URI environment variable is not set.")
    app.config["MONGO_URI"] = mongo_uri
    mongo.init_app(
        app,
        serverSelectionTimeoutMS=5000,
        connectTimeoutMS=5000,
        socketTimeoutMS=10000,
    )


def get_mongo_db():
    """Return the active PyMongo database instance."""
    if mongo.db is not None:
        return mongo.db
    db_name = os.getenv("MONGO_DB_NAME", "ai_smart_classroom").strip() or "ai_smart_classroom"
    if mongo.cx is not None:
        return mongo.cx[db_name]
    raise RuntimeError("MongoDB is not initialized. Call init_mongo(app) first.")
