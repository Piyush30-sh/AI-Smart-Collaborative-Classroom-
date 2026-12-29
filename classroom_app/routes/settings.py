"""Faculty & Student Settings, Cleanup APIs, Classroom Data Management, and Exports."""

import json
import sqlite3
from datetime import date

from flask import flash, jsonify, make_response, redirect, render_template, request, session, url_for
from werkzeug.security import check_password_hash, generate_password_hash

from classroom_app.auth_utils import login_required
from classroom_app.config import resolve_upload_folder
from classroom_app.database import get_db
from classroom_app.extensions import socketio
from classroom_app.router import Router
from classroom_app.services.settings_service import (
    clear_classroom_categories,
    delete_assignments_bulk,
    delete_classroom_cascade,
    delete_quizzes_bulk,
    delete_resources_bulk,
    delete_tests_bulk,
    delete_vclass_sessions_bulk,
    export_classroom_csv,
    export_classroom_xlsx,
    export_student_data_csv,
    export_student_data_json,
    get_classroom_data_overview,
    get_faculty_cleanup_items,
    get_student_personal_summary,
)

router = Router("settings")


def _extract_cleanup_ids() -> list:
    """Extract target ID or list of IDs from JSON or form payloads."""
    if request.is_json:
        data = request.get_json(silent=True) or {}
        if isinstance(data.get("ids"), list):
            return data["ids"]
        if data.get("id") is not None:
            return [data["id"]]
        return []
    ids = request.form.getlist("ids")
    if ids:
        return ids
    single = request.form.get("id")
    return [single] if single else []


def _faculty_only_json():
    """Return a 403 JSON response if the current user is not faculty."""
    if session.get("user_type") != "faculty":
        return jsonify({"status": "error", "message": "Only faculty members can perform this action."}), 403
    return None


@router.route("/settings", methods=["GET", "POST"])
@login_required
def settings():
    uid = session["user_id"]
    user_type = session.get("user_type", "student")
    conn = get_db()

    if request.method == "POST":
        action = (request.form.get("action") or "timers").strip()

        if action == "update_profile":
            name = (request.form.get("name") or "").strip()
            email = (request.form.get("email") or "").strip().lower()
            if not name or not email:
                conn.close()
                flash("Name and email are required.", "danger")
                return redirect(url_for("settings"))

            existing = conn.execute(
                "SELECT id FROM users WHERE LOWER(email) = ? AND id != ?",
                (email, uid),
            ).fetchone()
            if existing:
                conn.close()
                flash("That email address is already used by another account.", "danger")
                return redirect(url_for("settings"))

            conn.execute("UPDATE users SET name = ?, email = ? WHERE id = ?", (name, email, uid))
            conn.commit()
            conn.close()
            session["user_name"] = name
            session["user_email"] = email
            flash("Profile details updated.", "success")
            return redirect(url_for("settings"))

        if action == "change_password":
            current_pw = request.form.get("current_password") or ""
            new_pw = request.form.get("new_password") or ""
            confirm_pw = request.form.get("confirm_password") or ""
            if len(new_pw) < 6:
                conn.close()
                flash("New password must be at least 6 characters long.", "danger")
                return redirect(url_for("settings"))
            if new_pw != confirm_pw:
                conn.close()
                flash("New password and confirmation do not match.", "danger")
                return redirect(url_for("settings"))
            user_row = conn.execute("SELECT password FROM users WHERE id = ?", (uid,)).fetchone()
            if not user_row or not check_password_hash(user_row["password"], current_pw):
                conn.close()
                flash("Current password is incorrect.", "danger")
                return redirect(url_for("settings"))
            conn.execute("UPDATE users SET password = ? WHERE id = ?", (generate_password_hash(new_pw), uid))
            conn.commit()
            conn.close()
            flash("Password updated successfully.", "success")
            return redirect(url_for("settings"))

        if action == "notifications":
            nv = 1 if request.form.get("notif_vclass") in ("1", "on", "true") else 0
            na = 1 if request.form.get("notif_assignments_tests") in ("1", "on", "true") else 0
            ns = 1 if request.form.get("notif_streak") in ("1", "on", "true") else 0
            conn.execute(
                "UPDATE users SET notif_vclass = ?, notif_assignments_tests = ?, notif_streak = ? WHERE id = ?",
                (nv, na, ns, uid),
            )
            conn.commit()
            conn.close()
            flash("Notification preferences saved.", "success")
            return redirect(url_for("settings"))

        # Default action: save study routine & timers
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

    user_row = conn.execute(
        """SELECT id, name, email,
                  COALESCE(daily_hours_allowed, 6.0) AS daily,
                  COALESCE(timer_focus, 25) AS tf,
                  COALESCE(timer_short, 5) AS ts,
                  COALESCE(timer_long, 15) AS tl,
                  COALESCE(timer_sessions_before_long, 4) AS tss,
                  COALESCE(notif_vclass, 1) AS notif_vclass,
                  COALESCE(notif_assignments_tests, 1) AS notif_assignments_tests,
                  COALESCE(notif_streak, 1) AS notif_streak
           FROM users WHERE id = ?""",
        (uid,),
    ).fetchone()

    daily_limit = round(float(user_row["daily"]), 1) if user_row else 6.0
    tf = int(user_row["tf"]) if user_row else 25
    ts = int(user_row["ts"]) if user_row else 5
    tl = int(user_row["tl"]) if user_row else 15
    tss = int(user_row["tss"]) if user_row else 4
    user_profile = {
        "name": user_row["name"] if user_row else session.get("user_name", ""),
        "email": user_row["email"] if user_row else session.get("user_email", ""),
    }
    notif_prefs = {
        "notif_vclass": int(user_row["notif_vclass"]) if user_row else 1,
        "notif_assignments_tests": int(user_row["notif_assignments_tests"]) if user_row else 1,
        "notif_streak": int(user_row["notif_streak"]) if user_row else 1,
    }

    created_classrooms = []
    classrooms_with_students = []
    cleanup_items = {"vclass_sessions": [], "tests": [], "quizzes": [], "assignments": [], "resources": []}
    enrolled_classrooms = []

    try:
        if user_type == "faculty":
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

            cleanup_items = get_faculty_cleanup_items(conn, uid)
        else:
            enrolled_classrooms = [
                dict(r)
                for r in conn.execute(
                    """SELECT c.id, c.class_name, c.class_code, cm.joined_at, u.name AS faculty_name
                       FROM classroom_members cm
                       JOIN classrooms c ON c.id = cm.classroom_id
                       JOIN users u ON u.id = c.faculty_id
                       WHERE cm.student_id = ?
                       ORDER BY cm.joined_at DESC, c.class_name COLLATE NOCASE""",
                    (uid,),
                ).fetchall()
            ]
    finally:
        conn.close()

    return render_template(
        "settings.html",
        daily_limit=daily_limit,
        timer_focus=tf,
        timer_short=ts,
        timer_long=tl,
        timer_sessions_before_long=tss,
        user_profile=user_profile,
        notif_prefs=notif_prefs,
        created_classrooms=created_classrooms,
        classrooms_with_students=classrooms_with_students,
        cleanup_items=cleanup_items,
        enrolled_classrooms=enrolled_classrooms,
        user_type=user_type,
    )


# ── Faculty Settings Cleanup APIs ─────────────────────────────────────────────

def _handle_faculty_cleanup(category: str):
    """Shared handler for faculty single/bulk cleanup endpoints."""
    denied = _faculty_only_json()
    if denied:
        return denied

    uid = session["user_id"]
    raw_ids = _extract_cleanup_ids()
    if not raw_ids:
        return jsonify({"status": "error", "message": "No items selected for deletion."}), 400

    conn = get_db()
    upload_folder = resolve_upload_folder()
    try:
        if category == "vclass":
            deleted = delete_vclass_sessions_bulk(conn, raw_ids, uid, socketio=socketio)
        elif category == "tests":
            deleted = delete_tests_bulk(conn, raw_ids, uid)
        elif category == "quizzes":
            deleted = delete_quizzes_bulk(conn, raw_ids, uid)
        elif category == "assignments":
            deleted = delete_assignments_bulk(conn, raw_ids, uid, upload_folder)
        elif category == "resources":
            deleted = delete_resources_bulk(conn, raw_ids, uid, upload_folder)
        else:
            return jsonify({"status": "error", "message": "Invalid cleanup category."}), 400
    finally:
        conn.close()

    if not deleted:
        return jsonify({"status": "error", "message": "No matching items found or not authorized."}), 404

    deleted_ids = [d["id"] for d in deleted]
    return jsonify({
        "status": "ok",
        "category": category,
        "deleted_count": len(deleted_ids),
        "deleted_ids": deleted_ids,
        "message": f"Deleted {len(deleted_ids)} {category} item(s) cleanly.",
    })


@router.route("/api/faculty/cleanup/vclass", methods=["POST", "DELETE"])
@login_required
def api_faculty_cleanup_vclass():
    return _handle_faculty_cleanup("vclass")


@router.route("/api/faculty/cleanup/tests", methods=["POST", "DELETE"])
@login_required
def api_faculty_cleanup_tests():
    return _handle_faculty_cleanup("tests")


@router.route("/api/faculty/cleanup/quizzes", methods=["POST", "DELETE"])
@login_required
def api_faculty_cleanup_quizzes():
    return _handle_faculty_cleanup("quizzes")


@router.route("/api/faculty/cleanup/assignments", methods=["POST", "DELETE"])
@login_required
def api_faculty_cleanup_assignments():
    return _handle_faculty_cleanup("assignments")


@router.route("/api/faculty/cleanup/resources", methods=["POST", "DELETE"])
@login_required
def api_faculty_cleanup_resources():
    return _handle_faculty_cleanup("resources")


# ── Student Leave Classroom ───────────────────────────────────────────────────

@router.route("/student/classrooms/<int:class_id>/leave", methods=["POST"])
@login_required
def student_leave_classroom(class_id):
    if session.get("user_type", "student") != "student":
        if request.is_json:
            return jsonify({"status": "error", "message": "Only students can unenroll from classrooms."}), 403
        flash("Only students can leave classrooms.", "danger")
        return redirect(url_for("settings"))

    uid = session["user_id"]
    conn = get_db()
    membership = conn.execute(
        """SELECT cm.id, c.class_name, c.class_code
           FROM classroom_members cm
           JOIN classrooms c ON c.id = cm.classroom_id
           WHERE cm.classroom_id = ? AND cm.student_id = ?""",
        (class_id, uid),
    ).fetchone()

    if not membership:
        conn.close()
        if request.is_json:
            return jsonify({"status": "error", "message": "You are not enrolled in this classroom."}), 404
        flash("Classroom membership not found.", "warning")
        return redirect(url_for("settings"))

    with conn:
        conn.execute("DELETE FROM resource_views WHERE classroom_id = ? AND student_id = ?", (class_id, uid))
        conn.execute(
            """DELETE FROM notifications
               WHERE user_id = ? AND notif_type = 'vclass'
                 AND reference_id IN (SELECT id FROM vclass_sessions WHERE classroom_id = ?)""",
            (uid, class_id),
        )
        conn.execute("DELETE FROM classroom_members WHERE classroom_id = ? AND student_id = ?", (class_id, uid))

    conn.close()
    msg = f'Left classroom "{membership["class_name"]}" ({membership["class_code"]}).'
    if request.is_json:
        return jsonify({"status": "ok", "class_id": class_id, "message": msg})
    flash(msg, "info")
    return redirect(url_for("settings"))


# ── Manage Data (Faculty Classroom Control & Student Personal Data) ───────────

@router.route("/manage-data")
@login_required
def manage_data():
    uid = session["user_id"]
    user_type = session.get("user_type", "student")
    conn = get_db()

    counts = {
        "subjects": conn.execute("SELECT COUNT(*) AS c FROM subjects WHERE user_id=?", (uid,)).fetchone()["c"],
        "tasks": conn.execute("SELECT COUNT(*) AS c FROM tasks WHERE user_id=?", (uid,)).fetchone()["c"],
        "completed_tasks": conn.execute("SELECT COUNT(*) AS c FROM tasks WHERE user_id=? AND status='Completed'", (uid,)).fetchone()["c"],
        "study_sessions": conn.execute("SELECT COUNT(*) AS c FROM study_sessions WHERE user_id=?", (uid,)).fetchone()["c"],
        "schedules": conn.execute("SELECT COUNT(*) AS c FROM schedules WHERE user_id=?", (uid,)).fetchone()["c"],
    }

    if user_type == "faculty":
        created_classrooms = [
            dict(r)
            for r in conn.execute(
                "SELECT id, class_name, class_code, created_at FROM classrooms WHERE faculty_id=? ORDER BY created_at DESC",
                (uid,),
            ).fetchall()
        ]
        selected_id = request.args.get("classroom_id", type=int)
        if not selected_id and created_classrooms:
            selected_id = created_classrooms[0]["id"]
        overview = get_classroom_data_overview(conn, selected_id, uid) if selected_id else None
        if not overview and created_classrooms:
            selected_id = created_classrooms[0]["id"]
            overview = get_classroom_data_overview(conn, selected_id, uid)
        conn.close()
        return render_template(
            "manage_data.html",
            user_type="faculty",
            counts=counts,
            created_classrooms=created_classrooms,
            selected_classroom_id=selected_id,
            overview=overview,
            summary=None,
        )

    summary = get_student_personal_summary(conn, uid)
    conn.close()
    return render_template(
        "manage_data.html",
        user_type="student",
        counts=counts,
        created_classrooms=[],
        selected_classroom_id=None,
        overview=None,
        summary=summary,
    )


@router.route("/manage-data/action", methods=["POST"])
@login_required
def manage_data_action():
    uid = session["user_id"]
    action = request.form.get("action", "").strip()
    confirm = request.form.get("confirm", "").strip().upper()

    action_queries = {
        "clear_completed_tasks": [
            ("DELETE FROM tasks WHERE user_id=? AND status='Completed'", (uid,)),
        ],
        "clear_tasks": [
            ("DELETE FROM tasks WHERE user_id=?", (uid,)),
        ],
        "clear_sessions": [
            ("DELETE FROM study_sessions WHERE user_id=?", (uid,)),
        ],
        "clear_schedules": [
            ("DELETE FROM schedules WHERE user_id=?", (uid,)),
        ],
        "clear_subjects": [
            ("DELETE FROM schedules WHERE user_id=?", (uid,)),
            ("DELETE FROM subjects WHERE user_id=?", (uid,)),
        ],
        "clear_notifications": [
            ("DELETE FROM notifications WHERE user_id=?", (uid,)),
            ("DELETE FROM notification_reads WHERE user_id=?", (uid,)),
        ],
        "clear_practice_quizzes": [
            ("DELETE FROM quiz_attempts WHERE user_id=?", (uid,)),
        ],
        "reset_all": [
            ("DELETE FROM schedules WHERE user_id=?", (uid,)),
            ("DELETE FROM study_sessions WHERE user_id=?", (uid,)),
            ("DELETE FROM tasks WHERE user_id=?", (uid,)),
            ("DELETE FROM subjects WHERE user_id=?", (uid,)),
            ("DELETE FROM quiz_attempts WHERE user_id=?", (uid,)),
        ],
    }

    if action not in action_queries:
        flash("Invalid data action.", "danger")
        return redirect(url_for("manage_data"))

    if action == "reset_all" and confirm != "DELETE":
        flash("Type DELETE to confirm full reset.", "warning")
        return redirect(url_for("manage_data"))

    conn = get_db()
    before = conn.total_changes
    for sql, params in action_queries[action]:
        conn.execute(sql, params)
    conn.commit()
    affected = conn.total_changes - before
    conn.close()

    if action == "clear_notifications":
        session["read_notifications"] = []

    action_names = {
        "clear_completed_tasks": "completed tasks",
        "clear_tasks": "all tasks",
        "clear_sessions": "study sessions",
        "clear_schedules": "study schedules",
        "clear_subjects": "subjects and schedules",
        "clear_notifications": "notifications history",
        "clear_practice_quizzes": "personal generated practice quizzes",
        "reset_all": "all personal study data",
    }
    flash(f"Deleted {affected} record(s) from {action_names[action]}.", "success")
    return redirect(url_for("manage_data"))


@router.route("/faculty/manage-data/<int:class_id>/export")
@login_required
def faculty_manage_data_export(class_id):
    if session.get("user_type") != "faculty":
        return jsonify({"status": "error", "message": "Only faculty can export classroom data."}), 403

    uid = session["user_id"]
    fmt = (request.args.get("format") or "xlsx").strip().lower()
    conn = get_db()
    cls_row = conn.execute(
        "SELECT class_code FROM classrooms WHERE id = ? AND faculty_id = ?",
        (class_id, uid),
    ).fetchone()
    if not cls_row:
        conn.close()
        flash("Classroom not found or unauthorized.", "danger")
        return redirect(url_for("manage_data"))

    code = cls_row["class_code"]
    stamp = date.today().strftime("%Y%m%d")

    if fmt == "csv":
        csv_text = export_classroom_csv(conn, class_id, uid)
        conn.close()
        resp = make_response(csv_text or "")
        resp.headers["Content-Disposition"] = f"attachment; filename=classroom_{code}_{stamp}.csv"
        resp.mimetype = "text/csv; charset=utf-8"
        return resp

    xlsx_bytes = export_classroom_xlsx(conn, class_id, uid)
    conn.close()
    resp = make_response(xlsx_bytes or b"")
    resp.headers["Content-Disposition"] = f"attachment; filename=classroom_{code}_{stamp}.xlsx"
    resp.mimetype = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
    return resp


@router.route("/faculty/manage-data/<int:class_id>/clear", methods=["POST"])
@login_required
def faculty_manage_data_clear(class_id):
    if session.get("user_type") != "faculty":
        if request.is_json:
            return jsonify({"status": "error", "message": "Only faculty can clear classroom data."}), 403
        flash("Only faculty can clear classroom data.", "danger")
        return redirect(url_for("manage_data"))

    uid = session["user_id"]
    if request.is_json:
        data = request.get_json(silent=True) or {}
        cats = data.get("categories") or ([data["category"]] if data.get("category") else [])
    else:
        cats = request.form.getlist("categories")
        if not cats and request.form.get("category"):
            cats = [request.form.get("category")]

    allowed = {"vclass", "quizzes", "test_submissions", "assignments", "resources"}
    valid_cats = [c for c in cats if c in allowed]
    if not valid_cats:
        if request.is_json:
            return jsonify({"status": "error", "message": "Select at least one valid data category."}), 400
        flash("Select at least one data category to clear.", "warning")
        return redirect(url_for("manage_data", classroom_id=class_id))

    conn = get_db()
    summary = clear_classroom_categories(
        conn, class_id, uid, valid_cats, resolve_upload_folder(), socketio=socketio
    )
    conn.close()

    if summary is None:
        if request.is_json:
            return jsonify({"status": "error", "message": "Classroom not found or unauthorized."}), 404
        flash("Classroom not found or unauthorized.", "danger")
        return redirect(url_for("manage_data"))

    total_removed = sum(summary.values())
    msg = f"Cleared {total_removed} item(s) across {', '.join(valid_cats)}."
    if request.is_json:
        return jsonify({"status": "ok", "summary": summary, "message": msg})
    flash(msg, "success")
    return redirect(url_for("manage_data", classroom_id=class_id))


@router.route("/faculty/manage-data/<int:class_id>/delete-classroom", methods=["POST", "DELETE"])
@login_required
def faculty_manage_data_delete_classroom(class_id):
    if session.get("user_type") != "faculty":
        if request.is_json:
            return jsonify({"status": "error", "message": "Only faculty can delete classrooms."}), 403
        flash("Only faculty can delete classrooms.", "danger")
        return redirect(url_for("manage_data"))

    uid = session["user_id"]
    if request.is_json:
        confirm_code = (request.get_json(silent=True) or {}).get("confirm_code", "")
    else:
        confirm_code = request.form.get("confirm_code", "")
    confirm_code = str(confirm_code).strip().upper()

    conn = get_db()
    cls_row = conn.execute(
        "SELECT id, class_name, class_code FROM classrooms WHERE id = ? AND faculty_id = ?",
        (class_id, uid),
    ).fetchone()
    if not cls_row:
        conn.close()
        if request.is_json:
            return jsonify({"status": "error", "message": "Classroom not found or unauthorized."}), 404
        flash("Classroom not found or unauthorized.", "danger")
        return redirect(url_for("manage_data"))

    if not confirm_code or confirm_code != (cls_row["class_code"] or "").strip().upper():
        conn.close()
        msg = f'Class Code confirmation did not match "{cls_row["class_code"]}". Deletion cancelled.'
        if request.is_json:
            return jsonify({"status": "error", "message": msg}), 400
        flash(msg, "warning")
        return redirect(url_for("manage_data", classroom_id=class_id))

    deleted = delete_classroom_cascade(conn, class_id, uid, resolve_upload_folder())
    conn.close()

    msg = f'Classroom "{deleted["class_name"]}" ({deleted["class_code"]}) and all its files/records were permanently deleted.'
    if request.is_json:
        return jsonify({"status": "ok", "deleted": deleted, "message": msg})
    flash(msg, "info")
    return redirect(url_for("manage_data"))


@router.route("/student/manage-data/export")
@login_required
def student_manage_data_export():
    uid = session["user_id"]
    fmt = (request.args.get("format") or "json").strip().lower()
    stamp = date.today().strftime("%Y%m%d")

    conn = get_db()
    if fmt == "csv":
        csv_text = export_student_data_csv(conn, uid)
        conn.close()
        resp = make_response(csv_text)
        resp.headers["Content-Disposition"] = f"attachment; filename=student_data_{uid}_{stamp}.csv"
        resp.mimetype = "text/csv; charset=utf-8"
        return resp

    payload = export_student_data_json(conn, uid)
    conn.close()
    resp = make_response(json.dumps(payload, indent=2, default=str))
    resp.headers["Content-Disposition"] = f"attachment; filename=student_data_{uid}_{stamp}.json"
    resp.mimetype = "application/json; charset=utf-8"
    return resp
