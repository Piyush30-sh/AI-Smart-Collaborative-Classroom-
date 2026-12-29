"""Authentication, password reset, profile, settings, and timer layout routes."""

import os
import secrets
import smtplib
import sqlite3
from datetime import datetime, timedelta
from email.message import EmailMessage

from flask import flash, jsonify, redirect, render_template, request, session, url_for
from werkzeug.security import check_password_hash, generate_password_hash
from werkzeug.utils import secure_filename

from classroom_app.auth_utils import login_required
from classroom_app.config import resolve_upload_folder
from classroom_app.database import get_db, safe_get
from classroom_app.router import Router

router = Router("auth")


@router.route("/api/timer-layout", methods=["POST"])
@login_required
def save_timer_layout():
    """Persist timer widget layout state for the current user."""
    data = request.get_json(silent=True) or {}
    expanded = 1 if data.get("expanded") else 0
    conn = get_db()
    try:
        conn.execute("UPDATE users SET timer_expanded=? WHERE id=?", (expanded, session["user_id"]))
        conn.commit()
        return jsonify({"status": "ok", "expanded": bool(expanded)})
    except sqlite3.Error as e:
        conn.rollback()
        return jsonify({"status": "error", "message": str(e)}), 500
    finally:
        conn.close()


@router.route("/login", methods=["GET", "POST"])
def login():
    if "user_id" in session:
        if session.get("user_type") == "faculty":
            return redirect(url_for("faculty_dashboard"))
        return redirect(url_for("dashboard"))

    if request.method == "POST":
        email = request.form.get("email", "").strip()
        password = request.form.get("password", "")

        conn = get_db()
        user = conn.execute(
            "SELECT * FROM users WHERE lower(email) = lower(?)", (email,)
        ).fetchone()
        conn.close()

        if user and check_password_hash(user["password"], password):
            stored_type = safe_get(user, "user_type", "student").strip().lower()
            session["user_id"] = user["id"]
            session["user_name"] = user["name"]
            session["user_type"] = stored_type
            session["user_avatar"] = (user["avatar"] if "avatar" in user.keys() else "") or ""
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

        hashed = generate_password_hash(password)
        try:
            conn = get_db()
            conn.execute(
                "INSERT INTO users (name, email, password, user_type) VALUES (?, ?, ?, ?)",
                (name, email, hashed, user_type),
            )
            try:
                conn.execute(
                    "UPDATE users SET daily_hours_allowed = COALESCE(daily_hours_allowed, ?) WHERE email=?",
                    (6.0, email),
                )
            except Exception:
                pass
            conn.commit()
            conn.close()
            flash("Account created! Please log in.", "success")
            return redirect(url_for("login"))
        except sqlite3.IntegrityError:
            flash("Email already registered.", "danger")

    return render_template("signup.html")


@router.route("/logout")
def logout():
    session.clear()
    flash("Logged out successfully.", "info")
    return redirect(url_for("login"))


@router.route("/settings", methods=["GET", "POST"])
@login_required
def settings():
    uid = session["user_id"]
    conn = get_db()
    if request.method == "POST":
        try:
            val = float(request.form.get("daily_limit", "6").strip())
            if val < 0:
                raise ValueError("Must be non-negative")
        except Exception:
            flash("Please enter a valid number for daily hours.", "danger")
            conn.close()
            return redirect(url_for("settings"))

        try:
            fmins = int(request.form.get("focus_minutes", "").strip() or 25)
            smins = int(request.form.get("short_minutes", "").strip() or 5)
            lmins = int(request.form.get("long_minutes", "").strip() or 15)
            sbefore = int(request.form.get("sessions_before_long", "").strip() or 4)
            if fmins < 1 or smins < 1 or lmins < 1 or sbefore < 1:
                raise ValueError("Values must be >= 1")
        except Exception:
            flash("Please enter valid integer values for timer minutes/sessions.", "danger")
            conn.close()
            return redirect(url_for("settings"))

        try:
            conn.execute(
                "UPDATE users SET daily_hours_allowed = ?, timer_focus = ?, timer_short = ?, timer_long = ?, timer_sessions_before_long = ? WHERE id = ?",
                (val, fmins, smins, lmins, sbefore, uid),
            )
            conn.commit()
            flash("Settings saved.", "success")
        except sqlite3.Error as e:
            flash(f"Failed to save settings: {e}", "danger")
        finally:
            conn.close()
        return redirect(url_for("settings"))

    try:
        row = conn.execute(
            "SELECT COALESCE(daily_hours_allowed,6.0) AS daily, COALESCE(timer_focus,25) AS tf, COALESCE(timer_short,5) AS ts, COALESCE(timer_long,15) AS tl, COALESCE(timer_sessions_before_long,4) AS tss FROM users WHERE id=?",
            (uid,),
        ).fetchone()
        if row:
            daily_limit = round(float(row["daily"]), 1)
            tf = int(row["tf"])
            ts = int(row["ts"])
            tl = int(row["tl"])
            tss = int(row["tss"])
        else:
            daily_limit, tf, ts, tl, tss = 6.0, 25, 5, 15, 4
    except Exception:
        daily_limit, tf, ts, tl, tss = 6.0, 25, 5, 15, 4

    created_classrooms = []
    classrooms_with_students = []
    try:
        if session.get("user_type") == "faculty":
            created_classrooms = conn.execute(
                "SELECT id, class_name, class_code, created_at FROM classrooms WHERE faculty_id=? ORDER BY created_at DESC",
                (uid,),
            ).fetchall()

            for c in created_classrooms:
                st_list = conn.execute(
                    """SELECT u.id, u.name, u.email, cm.joined_at
                       FROM classroom_members cm
                       JOIN users u ON u.id = cm.student_id
                       WHERE cm.classroom_id=?
                       ORDER BY u.name COLLATE NOCASE""",
                    (c["id"],),
                ).fetchall()
                classrooms_with_students.append({
                    "id": c["id"],
                    "class_name": c["class_name"],
                    "class_code": c["class_code"],
                    "students": st_list,
                })
    except Exception:
        created_classrooms = []
        classrooms_with_students = []
    finally:
        conn.close()

    return render_template(
        "settings.html",
        daily_limit=daily_limit,
        timer_focus=tf,
        timer_short=ts,
        timer_long=tl,
        timer_sessions_before_long=tss,
        created_classrooms=created_classrooms,
        classrooms_with_students=classrooms_with_students,
        user_type=session.get("user_type", "student"),
    )


@router.route("/forgot", methods=["GET", "POST"])
def forgot():
    if request.method == "POST":
        email = request.form.get("email", "").strip()
        if not email:
            flash("Enter your email.", "danger")
            return redirect(url_for("forgot"))
        conn = get_db()
        user = conn.execute("SELECT id, email, name FROM users WHERE email=?", (email,)).fetchone()
        if not user:
            conn.close()
            flash("If that email exists, a reset link has been sent.", "info")
            return redirect(url_for("login"))

        token = secrets.token_urlsafe(32)
        expires = (datetime.utcnow() + timedelta(hours=1)).strftime("%Y-%m-%d %H:%M:%S")
        conn.execute("INSERT INTO password_resets (user_id, token, expires_at) VALUES (?,?,?)", (user["id"], token, expires))
        conn.commit()
        conn.close()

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
    conn = get_db()
    row = conn.execute("SELECT * FROM password_resets WHERE token=?", (token,)).fetchone()
    if not row:
        conn.close()
        flash("Invalid or expired reset token.", "danger")
        return redirect(url_for("login"))

    expires = datetime.strptime(row["expires_at"], "%Y-%m-%d %H:%M:%S")
    if datetime.utcnow() > expires:
        conn.execute("DELETE FROM password_resets WHERE id=?", (row["id"],))
        conn.commit()
        conn.close()
        flash("Reset token expired.", "danger")
        return redirect(url_for("forgot"))

    if request.method == "POST":
        new = request.form.get("new_password", "")
        confirm = request.form.get("confirm_password", "")
        if not new or len(new) < 6:
            conn.close()
            flash("Password must be at least 6 characters.", "danger")
            return redirect(url_for("reset_password", token=token))
        if new != confirm:
            conn.close()
            flash("Passwords do not match.", "danger")
            return redirect(url_for("reset_password", token=token))

        conn.execute("UPDATE users SET password=? WHERE id=?", (generate_password_hash(new), row["user_id"]))
        conn.execute("DELETE FROM password_resets WHERE id=?", (row["id"],))
        conn.commit()
        conn.close()
        flash("Password updated. Please log in.", "success")
        return redirect(url_for("login"))

    conn.close()
    return render_template("reset_password.html")


@router.route("/profile", methods=["GET", "POST"])
@login_required
def profile():
    uid = session["user_id"]
    conn = get_db()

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
                conn.close()
                flash("Name cannot be empty.", "danger")
                return redirect(url_for("profile"))

            if avatar_filename:
                conn.execute(
                    "UPDATE users SET name=?, class_name=?, age=?, avatar=?, receive_emails=?, daily_hours_allowed=? WHERE id=?",
                    (name, class_name, age_val, avatar_filename, receive_emails, daily_hours_val, uid),
                )
                session["user_avatar"] = avatar_filename
            else:
                conn.execute(
                    "UPDATE users SET name=?, class_name=?, age=?, receive_emails=?, daily_hours_allowed=? WHERE id=?",
                    (name, class_name, age_val, receive_emails, daily_hours_val, uid),
                )
            conn.commit()
            conn.close()
            session["user_name"] = name
            flash("Profile updated.", "success")
            return redirect(url_for("profile"))

        if action == "change_password":
            current = request.form.get("current_password", "")
            new = request.form.get("new_password", "")
            confirm = request.form.get("confirm_password", "")
            if not new or len(new) < 6:
                conn.close()
                flash("New password must be at least 6 characters.", "danger")
                return redirect(url_for("profile"))
            if new != confirm:
                conn.close()
                flash("New password and confirmation do not match.", "danger")
                return redirect(url_for("profile"))

            user = conn.execute("SELECT password FROM users WHERE id=?", (uid,)).fetchone()
            if not user or not check_password_hash(user["password"], current):
                conn.close()
                flash("Current password is incorrect.", "danger")
                return redirect(url_for("profile"))

            conn.execute("UPDATE users SET password=? WHERE id=?", (generate_password_hash(new), uid))
            conn.commit()
            conn.close()
            flash("Password changed.", "success")
            return redirect(url_for("profile"))

    row = conn.execute(
        "SELECT id, name, email, class_name, age, avatar, receive_emails, daily_hours_allowed FROM users WHERE id=?",
        (uid,),
    ).fetchone()
    conn.close()
    user = dict(row) if row else {}
    return render_template("profile.html", user=user)
