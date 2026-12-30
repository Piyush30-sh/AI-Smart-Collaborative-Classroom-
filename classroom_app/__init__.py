"""Flask application factory, MongoDB/SocketIO setup, template filters, and context processors."""

import os
from datetime import date, datetime

from dotenv import load_dotenv
from flask import Flask, session

from classroom_app.config import BASE_DIR
from classroom_app.database import get_db
from classroom_app.extensions import init_mongo, socketio
from classroom_app.routes import register_routes
from classroom_app.utils.mongo_helpers import to_object_id


def days_until_filter(date_val):
    """Return number of days remaining until the given date (negative if overdue)."""
    if not date_val:
        return 0
    try:
        if isinstance(date_val, datetime):
            dt = date_val.date()
        elif isinstance(date_val, date):
            dt = date_val
        elif isinstance(date_val, str):
            clean_str = str(date_val).strip()[:10]
            dt = datetime.strptime(clean_str, "%Y-%m-%d").date()
        else:
            return 0
        return (dt - date.today()).days
    except Exception:
        return 0


def filesize_format_filter(size_bytes):
    """Format file size in bytes to human-readable string (KB, MB, GB)."""
    if not size_bytes or size_bytes <= 0:
        return ""
    try:
        size = float(size_bytes)
        if size < 1024:
            return f"{int(size)} B"
        if size < 1024 * 1024:
            return f"{size / 1024:.1f} KB"
        if size < 1024 * 1024 * 1024:
            return f"{size / (1024 * 1024):.1f} MB"
        return f"{size / (1024 * 1024 * 1024):.1f} GB"
    except Exception:
        return ""


def inject_user_timer_settings():
    """Provide per-user timer and daily-limit settings to all templates."""
    if "user_id" not in session:
        return {}
    uid = to_object_id(session.get("user_id"))
    if not uid:
        return {}
    try:
        db = get_db()
        row = db.users.find_one(
            {"_id": uid},
            {
                "daily_hours_allowed": 1,
                "timer_focus": 1,
                "timer_short": 1,
                "timer_long": 1,
                "timer_sessions_before_long": 1,
                "timer_expanded": 1,
            },
        )
        if not row:
            return {}
        return {
            "daily_limit": round(float(row.get("daily_hours_allowed") or 6.0), 1),
            "timer_focus": int(row.get("timer_focus") or 25),
            "timer_short": int(row.get("timer_short") or 5),
            "timer_long": int(row.get("timer_long") or 15),
            "timer_sessions_before_long": int(row.get("timer_sessions_before_long") or 4),
            "timer_expanded": int(row.get("timer_expanded") or 0),
        }
    except Exception:
        return {}


def create_app() -> Flask:
    """Construct and configure the Flask application instance."""
    load_dotenv()

    flask_app = Flask(
        "app",
        template_folder=os.path.join(BASE_DIR, "templates"),
        static_folder=os.path.join(BASE_DIR, "static"),
    )
    flask_app.secret_key = os.environ.get("SECRET_KEY", "study-planner-secret-key-2024")

    if os.getenv("MONGO_URI"):
        init_mongo(flask_app)

    flask_app.template_filter("days_until")(days_until_filter)
    flask_app.template_filter("filesize_format")(filesize_format_filter)
    flask_app.context_processor(inject_user_timer_settings)

    register_routes(flask_app)

    from classroom_app.sockets.vclass_sockets import register_vclass_sockets

    socketio.init_app(flask_app)
    register_vclass_sockets(socketio)
    return flask_app
