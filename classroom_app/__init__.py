"""Flask application factory, SocketIO setup, template filters, and context processors."""

import os
from datetime import date, datetime
from flask import Flask, session

from classroom_app.config import BASE_DIR
from classroom_app.database import get_db
from classroom_app.extensions import socketio
from classroom_app.routes import register_routes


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
    try:
        conn = get_db()
        row = conn.execute(
            """
            SELECT COALESCE(daily_hours_allowed,6.0) AS daily,
                   COALESCE(timer_focus,25) AS timer_focus,
                   COALESCE(timer_short,5) AS timer_short,
                   COALESCE(timer_long,15) AS timer_long,
                   COALESCE(timer_sessions_before_long,4) AS timer_sessions_before_long,
                   COALESCE(timer_expanded,0) AS timer_expanded
            FROM users WHERE id=?
            """,
            (session["user_id"],),
        ).fetchone()
        conn.close()
        if not row:
            return {}
        return {
            "daily_limit": round(float(row["daily"]), 1),
            "timer_focus": int(row["timer_focus"]),
            "timer_short": int(row["timer_short"]),
            "timer_long": int(row["timer_long"]),
            "timer_sessions_before_long": int(row["timer_sessions_before_long"]),
            "timer_expanded": int(row["timer_expanded"]) if row["timer_expanded"] is not None else 0,
        }
    except Exception:
        return {}


def create_app() -> Flask:
    """Construct and configure the Flask application instance."""
    flask_app = Flask(
        "app",
        template_folder=os.path.join(BASE_DIR, "templates"),
        static_folder=os.path.join(BASE_DIR, "static"),
    )
    flask_app.secret_key = os.environ.get("SECRET_KEY", "study-planner-secret-key-2024")

    flask_app.template_filter("days_until")(days_until_filter)
    flask_app.template_filter("filesize_format")(filesize_format_filter)
    flask_app.context_processor(inject_user_timer_settings)

    register_routes(flask_app)

    from classroom_app.sockets.vclass_sockets import register_vclass_sockets

    socketio.init_app(flask_app)
    register_vclass_sockets(socketio)
    return flask_app
