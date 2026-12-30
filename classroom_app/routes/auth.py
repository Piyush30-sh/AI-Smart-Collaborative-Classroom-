"""Authentication, password reset, profile, settings, and timer layout routes."""

import os
import re
import secrets
import smtplib
from datetime import datetime, timedelta
from email.message import EmailMessage

from flask import flash, jsonify, redirect, render_template, request, session, url_for
from pymongo.errors import DuplicateKeyError, PyMongoError
from werkzeug.security import check_password_hash, generate_password_hash
from werkzeug.utils import secure_filename

from classroom_app.auth_utils import login_required
from classroom_app.config import resolve_upload_folder
from classroom_app.database import get_db, now_str, safe_get
from classroom_app.router import Router
from classroom_app.utils.mongo_helpers import serialize_doc, to_object_id

router = Router("auth")


@router.route("/api/timer-layout", methods=["POST"])
@login_required
def save_timer_layout():
    """Persist timer widget layout state for the current user."""
    data = request.get_json(silent=True) or {}
    expanded = 1 if data.get("expanded") else 0
    uid = to_object_id(session.get("user_id"))
    if not uid:
        return jsonify({"status": "error", "message": "Invalid user session"}), 401
    db = get_db()
    try:
        db.users.update_one({"_id": uid}, {"$set": {"timer_expanded": expanded}})
        return jsonify({"status": "ok", "expanded": bool(expanded)})
    except PyMongoError as e:
        return jsonify({"status": "error", "message": str(e)}), 500


@router.route("/login", methods=["GET", "POST"])
def login():
    if "user_id" in session:
        if session.get("user_type") == "faculty":
            return redirect(url_for("faculty_dashboard"))
        return redirect(url_for("dashboard"))

    if request.method == "POST":
        email = request.form.get("email", "").strip()
        password = request.form.get("password", "")

        db = get_db()
        user = db.users.find_one(
            {"email": {"$regex": f"^{re.escape(email)}$", "$options": "i"}}
        )

        if user and check_password_hash(user["password"], password):
            stored_type = safe_get(user, "user_type", "student").strip().lower()
            session["user_id"] = str(user["_id"])
            session["user_name"] = user["name"]
            session["user_type"] = stored_type
            session["user_avatar"] = user.get("avatar") or ""
            flash(f"Welcome back, {user['name']}! 🎉", "success")
            if stored_type == "faculty":
                return redirect(url_for("faculty_dashboard"))
            return redirect(url_for("dashboard"))
        else:
            flash("Invalid email or password.", "danger")

    return render_template("login.html")


@router.route("/signup", methods=["GET", "POST"])
def signup():
    if "user_id" in session:
        return redirect(url_for("dashboard"))

    if request.method == "POST":
        name = request.form.get("name", "").strip()
        email = request.form.get("email", "").strip()
        password = request.form.get("password", "")
        user_type = request.form.get("user_type", "student").strip().lower()
        if user_type not in ("student", "faculty"):
            user_type = "student"

        if len(password) < 6:
            flash("Password must be at least 6 characters.", "danger")
            return render_template("signup.html")

        db = get_db()
        existing = db.users.find_one(
            {"email": {"$regex": f"^{re.escape(email)}$", "$options": "i"}},
            {"_id": 1},
        )
        if existing:
            flash("Email already registered.", "danger")
            return render_template("signup.html")

        hashed = generate_password_hash(password)
        try:
            db.users.insert_one({
                "name": name,
                "email": email,
                "password": hashed,
                "user_type": user_type,
                "daily_hours_allowed": 6.0,
                "timer_focus": 25,
                "timer_short": 5,
                "timer_long": 15,
                "timer_sessions_before_long": 4,
                "timer_expanded": 0,
                "class_name": "",
                "age": None,
                "avatar": "",
                "receive_emails": 1,
                "current_streak": 0,
                "longest_streak": 0,
                "last_activity_date": "",
                "streak_broken_alert": 0,
                "previous_streak": 0,
                "notif_vclass": 1,
                "notif_assignments_tests": 1,
                "notif_streak": 1,
                "created_at": now_str(),
            })
            flash("Account created! Please log in.", "success")
            return redirect(url_for("login"))
        except DuplicateKeyError:
            flash("Email already registered.", "danger")

    return render_template("signup.html")


@router.route("/logout")
def logout():
    session.clear()
    flash("Logged out successfully.", "info")
    return redirect(url_for("login"))


@router.route("/forgot", methods=["GET", "POST"])
def forgot():
    if request.method == "POST":
        email = request.form.get("email", "").strip()
        if not email:
            flash("Enter your email.", "danger")
            return redirect(url_for("forgot"))
        db = get_db()
        user = db.users.find_one(
            {"email": {"$regex": f"^{re.escape(email)}$", "$options": "i"}},
            {"email": 1, "name": 1},
        )
        if not user:
            flash("If that email exists, a reset link has been sent.", "info")
            return redirect(url_for("login"))

        token = secrets.token_urlsafe(32)
        expires = (datetime.utcnow() + timedelta(hours=1)).strftime("%Y-%m-%d %H:%M:%S")
        db.password_resets.insert_one({
            "user_id": user["_id"],
            "token": token,
            "expires_at": expires,
            "created_at": now_str(),
        })

        reset_link = url_for("reset_password", token=token, _external=True)

        smtp_host = os.environ.get("SMTP_HOST")
        smtp_port = int(os.environ.get("SMTP_PORT", "0") or 0)
        smtp_user = os.environ.get("SMTP_USER")
        smtp_pass = os.environ.get("SMTP_PASS")
        from_addr = os.environ.get("FROM_EMAIL", smtp_user)
        try:
            if smtp_host and smtp_port and smtp_user and smtp_pass and from_addr:
                msg = EmailMessage()
                msg["Subject"] = "AI Study Planner — Password reset"
                msg["From"] = from_addr
                msg["To"] = user["email"]
                msg.set_content(f"Hi {user['name']},\n\nUse this link to reset your password (expires in 1 hour):\n{reset_link}\n\nIf you didn't request this, ignore.\n")
                with smtplib.SMTP(smtp_host, smtp_port, timeout=10) as s:
                    s.starttls()
                    s.login(smtp_user, smtp_pass)
                    s.send_message(msg)
                flash("Reset link sent to your email.", "success")
            else:
                flash(f"Reset link (dev): {reset_link}", "info")
        except Exception:
            flash(f"Reset link (dev): {reset_link}", "info")

        return redirect(url_for("login"))

    return render_template("forgot.html")


@router.route("/reset/<token>", methods=["GET", "POST"])
def reset_password(token):
    db = get_db()
    row = db.password_resets.find_one({"token": token})
    if not row:
        flash("Invalid or expired reset token.", "danger")
        return redirect(url_for("login"))

    expires = datetime.strptime(row["expires_at"], "%Y-%m-%d %H:%M:%S")
    if datetime.utcnow() > expires:
        db.password_resets.delete_one({"_id": row["_id"]})
        flash("Reset token expired.", "danger")
        return redirect(url_for("forgot"))

    if request.method == "POST":
        new = request.form.get("new_password", "")
        confirm = request.form.get("confirm_password", "")
        if not new or len(new) < 6:
            flash("Password must be at least 6 characters.", "danger")
            return redirect(url_for("reset_password", token=token))
        if new != confirm:
            flash("Passwords do not match.", "danger")
            return redirect(url_for("reset_password", token=token))

        db.users.update_one({"_id": row["user_id"]}, {"$set": {"password": generate_password_hash(new)}})
        db.password_resets.delete_one({"_id": row["_id"]})
        flash("Password updated. Please log in.", "success")
        return redirect(url_for("login"))

    return render_template("reset_password.html")


@router.route("/profile", methods=["GET", "POST"])
@login_required
def profile():
    uid = to_object_id(session.get("user_id"))
    if not uid:
        return redirect(url_for("login"))
    db = get_db()

    if request.method == "POST":
        action = request.form.get("action", "")
        if action == "update_profile":
            name = request.form.get("name", "").strip()
            class_name = request.form.get("class_name", "").strip()
            age = request.form.get("age", "").strip()
            daily_hours = request.form.get("daily_hours")
            receive_emails = 1 if request.form.get("receive_emails") == "on" else 0
            try:
                age_val = int(age) if age else None
            except ValueError:
                age_val = None

            try:
                daily_hours_val = float(daily_hours) if daily_hours else None
            except Exception:
                daily_hours_val = None

            avatar_file = request.files.get("avatar")
            avatar_filename = None
            if avatar_file and avatar_file.filename:
                upload_folder = resolve_upload_folder()
                fname = secure_filename(avatar_file.filename)
                avatar_filename = f"{uid}_{secrets.token_hex(8)}_{fname}"
                avatar_path = os.path.join(upload_folder, avatar_filename)
                avatar_file.save(avatar_path)

            if not name:
                flash("Name cannot be empty.", "danger")
                return redirect(url_for("profile"))

            update_doc = {
                "name": name,
                "class_name": class_name,
                "age": age_val,
                "receive_emails": receive_emails,
                "daily_hours_allowed": daily_hours_val,
            }
            if avatar_filename:
                update_doc["avatar"] = avatar_filename
                session["user_avatar"] = avatar_filename

            db.users.update_one({"_id": uid}, {"$set": update_doc})
            session["user_name"] = name
            flash("Profile updated.", "success")
            return redirect(url_for("profile"))

        if action == "change_password":
            current = request.form.get("current_password", "")
            new = request.form.get("new_password", "")
            confirm = request.form.get("confirm_password", "")
            if not new or len(new) < 6:
                flash("New password must be at least 6 characters.", "danger")
                return redirect(url_for("profile"))
            if new != confirm:
                flash("New password and confirmation do not match.", "danger")
                return redirect(url_for("profile"))

            user = db.users.find_one({"_id": uid}, {"password": 1})
            if not user or not check_password_hash(user["password"], current):
                flash("Current password is incorrect.", "danger")
                return redirect(url_for("profile"))

            db.users.update_one({"_id": uid}, {"$set": {"password": generate_password_hash(new)}})
            flash("Password changed.", "success")
            return redirect(url_for("profile"))

    row = db.users.find_one(
        {"_id": uid},
        {"name": 1, "email": 1, "class_name": 1, "age": 1, "avatar": 1, "receive_emails": 1, "daily_hours_allowed": 1},
    )
    user = serialize_doc(row) if row else {}
    return render_template("profile.html", user=user)
