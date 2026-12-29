"""Application configuration and environment path resolution."""

import os
import sys
import tempfile

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def is_hosted_runtime() -> bool:
    """Return True when running on a hosted platform with ephemeral storage."""
    return any(
        os.environ.get(name)
        for name in ("RENDER", "RENDER_SERVICE_ID", "VERCEL", "VERCEL_ENV")
    )


def get_database_path() -> str:
    """Return a writable database path for the current environment."""
    override_path = os.environ.get("DATABASE_PATH")
    if override_path:
        return override_path
    if is_hosted_runtime():
        return os.path.join(tempfile.gettempdir(), "ai_student_planner.db")
    return os.path.join(BASE_DIR, "database.db")


def get_upload_folder() -> str:
    """Return the upload root folder for the current environment."""
    override_path = os.environ.get("UPLOAD_FOLDER")
    if override_path:
        return override_path
    if is_hosted_runtime():
        return os.path.join(tempfile.gettempdir(), "uploads", "avatars")
    return os.path.join(BASE_DIR, "static", "uploads", "avatars")


def resolve_database_path() -> str:
    """Resolve the active database path, respecting test overrides on `app`."""
    app_mod = sys.modules.get("app")
    if app_mod is not None:
        db_override = getattr(app_mod, "DATABASE", None)
        if db_override:
            return db_override
    return get_database_path()


def resolve_upload_folder() -> str:
    """Resolve the active upload folder, respecting test overrides on `app`."""
    app_mod = sys.modules.get("app")
    if app_mod is not None:
        upload_override = getattr(app_mod, "UPLOAD_FOLDER", None)
        if upload_override:
            os.makedirs(upload_override, exist_ok=True)
            return upload_override
    folder = get_upload_folder()
    os.makedirs(folder, exist_ok=True)
    return folder
