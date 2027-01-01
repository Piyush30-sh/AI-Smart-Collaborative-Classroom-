"""
AI Smart Collaborative Learning Platform
========================================
Application entry point and WSGI target (`app:app`).

Run locally:  python app.py
Production:   gunicorn --bind 0.0.0.0:$PORT app:app
"""

import os
import socket
import webbrowser
from flask import Flask, render_template, send_from_directory

from classroom_app import create_app, socketio
from classroom_app.config import (
    BASE_DIR,
    get_database_path,
    get_upload_folder,
    is_hosted_runtime as _is_hosted_runtime,
)
from classroom_app.database import (
    ensure_password_resets_table,
    get_db,
    init_db,
    safe_get,
)
from classroom_app.services.quiz_service import (
    build_quiz_questions as _build_quiz_questions,
    extract_quiz_source_text as _extract_quiz_source_text,
)

DATABASE = get_database_path()
UPLOAD_FOLDER = get_upload_folder()
os.makedirs(UPLOAD_FOLDER, exist_ok=True)

app = create_app()

@app.route('/favicon.ico')
def favicon():
    return send_from_directory(
        os.path.join(app.root_path, 'static', 'images'),
        'favicon.png',
        mimetype='image/png'
    )

# Initialize database tables when the module is imported so serverless hosts
# have the schema available without relying on __main__ startup code.
init_db()


def _print_startup_banner(local_url: str, network_url: str | None) -> None:
    lines = ["AI Smart Collaborative Learning Platform", "", f"Local:   {local_url}"]
    if network_url:
        lines.append(f"Network: {network_url}")
    lines.extend(["", "Press Ctrl+C to stop"])

    inner_width = max(len(line) for line in lines) + 2
    print("+" + "-" * inner_width + "+")
    for line in lines:
        print("| " + line.ljust(inner_width - 1) + "|")
    print("+" + "-" * inner_width + "+")


if __name__ == "__main__":
    host = "0.0.0.0"
    port = int(os.environ.get("PORT", 5000))
    debug_mode = not _is_hosted_runtime() and os.environ.get("FLASK_DEBUG", "1") != "0"
    local_url = f"http://127.0.0.1:{port}"

    network_url = None
    try:
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        sock.connect(("8.8.8.8", 80))
        ip = sock.getsockname()[0]
        sock.close()
        if ip and not ip.startswith("127."):
            network_url = f"http://{ip}:{port}"
    except Exception:
        network_url = None

    _print_startup_banner(local_url, network_url)

    if not _is_hosted_runtime() and os.environ.get("WERKZEUG_RUN_MAIN") == "true":
        try:
            webbrowser.open_new_tab(local_url)
        except Exception:
            pass

    socketio.run(app, debug=debug_mode, host=host, port=port, allow_unsafe_werkzeug=True)
