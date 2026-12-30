"""Shared Flask extensions initialized across the application."""

from __future__ import annotations

import json
import os
import urllib.request
from urllib.parse import parse_qsl, urlencode, urlparse, urlunparse

from flask import Flask
from flask_pymongo import PyMongo
from flask_socketio import SocketIO

mongo = PyMongo()
socketio = SocketIO(cors_allowed_origins="*", async_mode="threading")


def resolve_srv_via_doh(uri: str) -> str:
    """Convert a mongodb+srv:// URI to mongodb:// using DNS-over-HTTPS when UDP 53 times out."""
    parsed = urlparse(uri)
    if parsed.scheme != "mongodb+srv" or not parsed.hostname:
        return uri

    def _doh_query(name: str, qtype: str) -> list[dict]:
        url = f"https://dns.google/resolve?name={name}&type={qtype}"
        req = urllib.request.Request(url, headers={"Accept": "application/dns-json"})
        with urllib.request.urlopen(req, timeout=5) as resp:
            payload = json.loads(resp.read().decode("utf-8"))
        return payload.get("Answer") or []

    srv_answers = _doh_query(f"_mongodb._tcp.{parsed.hostname}", "SRV")
    hosts: list[str] = []
    for ans in srv_answers:
        parts = str(ans.get("data") or "").split()
        if len(parts) >= 4:
            port = parts[2]
            target = parts[3].rstrip(".")
            hosts.append(f"{target}:{port}")

    if not hosts:
        return uri

    query_params = dict(parse_qsl(parsed.query, keep_blank_values=True))
    txt_answers = _doh_query(parsed.hostname, "TXT")
    for ans in txt_answers:
        raw_txt = str(ans.get("data") or "").strip().strip('"').replace('" "', "")
        for k, v in parse_qsl(raw_txt):
            query_params.setdefault(k, v)

    query_params.setdefault("tls", "true")
    query_params.setdefault("authSource", "admin")

    userinfo = ""
    if parsed.username is not None:
        userinfo = parsed.username
        if parsed.password is not None:
            userinfo += f":{parsed.password}"
        userinfo += "@"

    netloc = f"{userinfo}{','.join(hosts)}"
    return urlunparse(("mongodb", netloc, parsed.path, "", urlencode(query_params), ""))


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

    timeouts = {
        "serverSelectionTimeoutMS": 10000,
        "connectTimeoutMS": 10000,
        "socketTimeoutMS": 15000,
    }
    try:
        app.config["MONGO_URI"] = mongo_uri
        mongo.init_app(app, **timeouts)
    except Exception:
        if mongo_uri.startswith("mongodb+srv://"):
            fallback_uri = resolve_srv_via_doh(mongo_uri)
            app.config["MONGO_URI"] = fallback_uri
            mongo.init_app(app, **timeouts)
        else:
            raise


def get_mongo_db():
    """Return the active PyMongo database instance."""
    if mongo.db is not None:
        return mongo.db
    db_name = os.getenv("MONGO_DB_NAME", "ai_smart_classroom").strip() or "ai_smart_classroom"
    if mongo.cx is not None:
        return mongo.cx[db_name]
    raise RuntimeError("MongoDB is not initialized. Call init_mongo(app) first.")
