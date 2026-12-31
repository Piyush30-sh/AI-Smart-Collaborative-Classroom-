"""V-Class (Virtual Classroom) routes, live Native WebRTC room, proctoring warnings, and Excel reports."""

import json
import os
import re
from datetime import datetime
from flask import flash, jsonify, make_response, redirect, render_template, request, session, url_for

from classroom_app.extensions import socketio
from classroom_app.auth_utils import login_required
from classroom_app.database import get_db
from classroom_app.router import Router
from classroom_app.services.vclass_service import (
    MAX_VCLASS_WARNINGS,
    build_vclass_excel_report,
    create_vclass_session,
    delete_vclass_session,
    end_vclass_session,
    fetch_faculty_vclass_sessions,
    fetch_student_live_vclasses,
    get_vclass_attendance_roster,
    log_vclass_warning,
    record_student_join,
    record_student_leave,
)
from classroom_app.sockets.vclass_sockets import emit_vclass_ended, emit_vclass_force_remove

router = Router("vclass")


def _get_vclass_ice_servers() -> list:
    """Read optional VCLASS_ICE_SERVERS JSON array (e.g., STUN/TURN config) from env."""
    raw = os.environ.get("VCLASS_ICE_SERVERS", "").strip()
    if not raw:
        return []
    try:
        parsed = json.loads(raw)
        return parsed if isinstance(parsed, list) else []
    except Exception:
        return []


@router.route("/vclass")
@login_required
def vclass_hub():
    """Overview of live and past V-Class sessions for faculty or student."""
    uid = session["user_id"]
    user_type = session.get("user_type", "student")
    conn = get_db()

    if user_type == "faculty":
        classrooms = conn.execute(
            """SELECT c.id, c.class_name, c.class_code,
                      COUNT(DISTINCT cm.student_id) AS student_count
               FROM classrooms c
               LEFT JOIN classroom_members cm ON cm.classroom_id = c.id
               WHERE c.faculty_id = ?
               GROUP BY c.id
               ORDER BY c.created_at DESC""",
            (uid,),
        ).fetchall()
        sessions = fetch_faculty_vclass_sessions(conn, uid, limit=25)
        conn.close()
        return render_template(
            "vclass_hub.html",
            is_faculty=True,
            classrooms=classrooms,
            vclass_sessions=sessions,
        )

    live_sessions = fetch_student_live_vclasses(conn, uid)
    past_sessions = conn.execute(
        """SELECT vs.*, c.class_name, u.name AS faculty_name,
                  va.status AS my_status, va.warning_count AS my_warnings,
                  va.removed_for_violation AS my_removed
           FROM vclass_sessions vs
           JOIN classrooms c ON c.id = vs.classroom_id
           JOIN classroom_members cm ON cm.classroom_id = c.id AND cm.student_id = ?
           JOIN users u ON u.id = vs.faculty_id
           LEFT JOIN vclass_attendance va ON va.session_id = vs.id AND va.student_id = ?
           WHERE vs.is_live = 0
           ORDER BY vs.id DESC
           LIMIT 20""",
        (uid, uid),
    ).fetchall()
    conn.close()
    return render_template(
        "vclass_hub.html",
        is_faculty=False,
        live_vclass_sessions=live_sessions,
        past_vclass_sessions=[dict(r) for r in past_sessions],
    )


@router.route("/vclass/start", methods=["POST"])
@login_required
def vclass_start():
    """Faculty starts a new live V-Class session and notifies enrolled students."""
    if session.get("user_type") != "faculty":
        if request.is_json:
            return jsonify({"status": "error", "message": "Only faculty can start a V-Class."}), 403
        flash("Only faculty members can start a live V-Class.", "danger")
        return redirect(url_for("dashboard"))

    uid = session["user_id"]
    data = request.get_json(silent=True) if request.is_json else request.form
    classroom_id_raw = str(data.get("classroom_id") or "").strip()
    class_code_raw = str(data.get("class_code") or "").strip().upper()
    title = str(data.get("title") or "").strip()
    raw_proctored = data.get("proctored")
    proctored = str(raw_proctored).lower() in ("1", "true", "on", "yes") if raw_proctored is not None else False

    if not title:
        if request.is_json:
            return jsonify({"status": "error", "message": "Please enter a session title/topic."}), 400
        flash("Please enter a session title / topic.", "warning")
        return redirect(url_for("faculty_dashboard"))

    conn = get_db()
    classroom = None
    if classroom_id_raw.isdigit():
        classroom = conn.execute(
            "SELECT id, class_name, class_code FROM classrooms WHERE id = ? AND faculty_id = ?",
            (int(classroom_id_raw), uid),
        ).fetchone()
    elif class_code_raw:
        classroom = conn.execute(
            "SELECT id, class_name, class_code FROM classrooms WHERE upper(class_code) = ? AND faculty_id = ?",
            (class_code_raw, uid),
        ).fetchone()

    if not classroom:
        conn.close()
        if request.is_json:
            return jsonify({"status": "error", "message": "Selected classroom was not found."}), 404
        flash("Please select a valid classroom.", "danger")
        return redirect(url_for("faculty_dashboard"))

    session_id = create_vclass_session(conn, uid, classroom["id"], title, proctored=proctored)
    session_row = conn.execute("SELECT * FROM vclass_sessions WHERE id = ?", (session_id,)).fetchone()
    conn.close()

    room_url = url_for("vclass_room", session_id=session_id)
    if request.is_json:
        return jsonify({
            "status": "ok",
            "session_id": session_id,
            "room_name": session_row["room_name"] if session_row else "",
            "redirect_url": room_url,
            "message": f'V-Class "{title}" started and students notified!',
        })

    flash(f'Live V-Class "{title}" started! Enrolled students have been notified.', "success")
    return redirect(room_url)


@router.route("/vclass/<int:session_id>")
@login_required
def vclass_room(session_id):
    """Join or host a live Google Meet-style V-Class room via Native WebRTC + SocketIO."""
    uid = session["user_id"]
    user_type = session.get("user_type", "student")
    conn = get_db()

    session_row = conn.execute(
        """SELECT vs.*, c.class_name, u.name AS faculty_name
           FROM vclass_sessions vs
           JOIN classrooms c ON c.id = vs.classroom_id
           JOIN users u ON u.id = vs.faculty_id
           WHERE vs.id = ?""",
        (session_id,),
    ).fetchone()

    if not session_row:
        conn.close()
        flash("V-Class session not found.", "danger")
        return redirect(url_for("faculty_dashboard" if user_type == "faculty" else "dashboard"))

    if user_type == "faculty":
        if session_row["faculty_id"] != uid:
            conn.close()
            flash("You do not have permission to host this V-Class.", "danger")
            return redirect(url_for("faculty_dashboard"))

        roster, summary = get_vclass_attendance_roster(conn, session_row)
        conn.close()
        return render_template(
            "faculty/vclass_room.html",
            vclass=dict(session_row),
            roster=roster,
            summary=summary,
            user_name=session.get("user_name", session_row["faculty_name"]),
            user_email="",
            ice_servers=_get_vclass_ice_servers(),
        )

    # Student join checks
    enrolled = conn.execute(
        "SELECT 1 FROM classroom_members WHERE classroom_id = ? AND student_id = ?",
        (session_row["classroom_id"], uid),
    ).fetchone()
    if not enrolled:
        conn.close()
        flash("You are not enrolled in the classroom for this V-Class.", "danger")
        return redirect(url_for("dashboard"))

    att = conn.execute(
        "SELECT * FROM vclass_attendance WHERE session_id = ? AND student_id = ?",
        (session_id, uid),
    ).fetchone()
    if att and int(att["removed_for_violation"] or 0) == 1:
        conn.close()
        flash("You were removed from the V-Class after 5 face-detection warnings.", "danger")
        return redirect(url_for("dashboard"))

    if int(session_row["is_live"] or 0) == 0:
        conn.close()
        flash("This V-Class session has already ended.", "info")
        return redirect(url_for("dashboard"))

    attendance = record_student_join(conn, session_id, uid)
    user_row = conn.execute("SELECT name, email FROM users WHERE id = ?", (uid,)).fetchone()
    conn.close()

    return render_template(
        "student/vclass_room.html",
        vclass=dict(session_row),
        attendance=attendance,
        max_warnings=MAX_VCLASS_WARNINGS,
        user_name=(user_row["name"] if user_row else session.get("user_name", "Student")),
        user_email=(user_row["email"] if user_row else ""),
        ice_servers=_get_vclass_ice_servers(),
    )


@router.route("/vclass/<int:session_id>/end", methods=["POST"])
@login_required
def vclass_end(session_id):
    """Faculty ends the live V-Class session and prepares report download."""
    if session.get("user_type") != "faculty":
        if request.is_json:
            return jsonify({"status": "error", "message": "Unauthorized"}), 403
        flash("Only faculty can end a V-Class.", "danger")
        return redirect(url_for("dashboard"))

    uid = session["user_id"]
    conn = get_db()
    updated = end_vclass_session(conn, session_id, uid)
    conn.close()

    if not updated:
        if request.is_json:
            return jsonify({"status": "error", "message": "V-Class session not found."}), 404
        flash("V-Class session not found.", "danger")
        return redirect(url_for("faculty_dashboard"))

    emit_vclass_ended(socketio, updated["room_name"], session_id)

    report_url = url_for("vclass_report", session_id=session_id)
    if request.is_json:
        return jsonify({
            "status": "ok",
            "session_id": session_id,
            "is_live": False,
            "report_url": report_url,
            "redirect_url": url_for("faculty_dashboard"),
            "message": "V-Class ended. Downloading attendance report...",
        })

    if request.form.get("download_report") == "1":
        return redirect(report_url)
    flash(f'V-Class "{updated["title"]}" ended.', "info")
    return redirect(url_for("faculty_dashboard"))


@router.route("/vclass/<int:session_id>/delete", methods=["POST"])
@login_required
def vclass_delete(session_id):
    """Faculty permanently deletes a V-Class session and its attendance/warning logs."""
    if session.get("user_type") != "faculty":
        if request.is_json:
            return jsonify({"status": "error", "message": "Unauthorized"}), 403
        flash("Only faculty can delete V-Class sessions.", "danger")
        return redirect(url_for("dashboard"))

    uid = session["user_id"]
    conn = get_db()
    deleted = delete_vclass_session(conn, session_id, uid)
    conn.close()

    if not deleted:
        if request.is_json:
            return jsonify({"status": "error", "message": "V-Class session not found."}), 404
        flash("V-Class session not found or not owned by you.", "danger")
        return redirect(url_for("vclass_hub"))

    if int(deleted.get("is_live") or 0) == 1:
        emit_vclass_ended(socketio, deleted.get("room_name", ""), session_id)

    next_target = (request.form.get("next") or "").strip()
    redirect_url = url_for("faculty_dashboard") if next_target == "faculty_dashboard" else url_for("vclass_hub")

    if request.is_json:
        return jsonify({"status": "ok", "deleted": True, "session_id": session_id, "redirect_url": redirect_url})

    flash(f'V-Class "{deleted["title"]}" removed.', "info")
    return redirect(redirect_url)


@router.route("/vclass/<int:session_id>/report")
@login_required
def vclass_report(session_id):
    """Generate and download the .xlsx Attendance & Proctoring report."""
    if session.get("user_type") != "faculty":
        flash("Only faculty can download V-Class reports.", "danger")
        return redirect(url_for("dashboard"))

    uid = session["user_id"]
    conn = get_db()
    session_row = conn.execute(
        "SELECT * FROM vclass_sessions WHERE id = ? AND faculty_id = ?",
        (session_id, uid),
    ).fetchone()
    if not session_row:
        conn.close()
        flash("V-Class session not found.", "danger")
        return redirect(url_for("faculty_dashboard"))

    xlsx_bytes = build_vclass_excel_report(conn, session_row)
    conn.close()

    safe_code = re.sub(r"[^A-Za-z0-9_-]", "", session_row["class_code"] or "VCLASS")
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    filename = f"vclass_{safe_code}_attendance_{stamp}.xlsx"

    response = make_response(xlsx_bytes)
    response.headers["Content-Type"] = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
    response.headers["Content-Disposition"] = f'attachment; filename="{filename}"'
    return response


@router.route("/api/vclass/<int:session_id>/leave", methods=["POST"])
@login_required
def api_vclass_leave(session_id):
    """Record student leave timestamp via Leave button or navigator.sendBeacon."""
    uid = session["user_id"]
    if session.get("user_type") == "faculty":
        return jsonify({"status": "ok"})

    conn = get_db()
    record_student_leave(conn, session_id, uid)
    conn.close()
    return jsonify({"status": "ok", "redirect_url": url_for("dashboard")})


@router.route("/api/vclass/<int:session_id>/heartbeat", methods=["POST"])
@login_required
def api_vclass_heartbeat(session_id):
    """Student attendance heartbeat and live session state sync."""
    uid = session["user_id"]
    conn = get_db()
    session_row = conn.execute(
        "SELECT id, is_live, proctored FROM vclass_sessions WHERE id = ?",
        (session_id,),
    ).fetchone()
    if not session_row:
        conn.close()
        return jsonify({"status": "error", "is_live": False}), 404

    att = conn.execute(
        "SELECT warning_count, removed_for_violation FROM vclass_attendance WHERE session_id = ? AND student_id = ?",
        (session_id, uid),
    ).fetchone()

    if session.get("user_type") != "faculty" and int(session_row["is_live"] or 0) == 1:
        conn.execute(
            "UPDATE vclass_attendance SET last_heartbeat_at = ? WHERE session_id = ? AND student_id = ?",
            (datetime.now().strftime("%Y-%m-%d %H:%M:%S"), session_id, uid),
        )
        conn.commit()
    conn.close()

    removed = bool(att and int(att["removed_for_violation"] or 0) == 1)
    return jsonify({
        "status": "ok",
        "is_live": bool(int(session_row["is_live"] or 0) == 1),
        "removed": removed,
        "warning_count": int(att["warning_count"] or 0) if att else 0,
        "redirect_url": url_for("dashboard", vclass_removed=1) if removed else url_for("dashboard"),
    })


@router.route("/api/vclass/warning", methods=["POST"])
@login_required
def api_vclass_warning():
    """Log a face-detection proctoring warning and enforce 5-warning auto-removal."""
    uid = session["user_id"]
    if session.get("user_type") == "faculty":
        return jsonify({"status": "error", "message": "Faculty are not proctored."}), 403

    data = request.get_json(silent=True) or request.form
    session_id_raw = str(data.get("session_id") or "").strip()
    if not session_id_raw.isdigit():
        return jsonify({"status": "error", "message": "Valid session_id is required."}), 400

    session_id = int(session_id_raw)
    reason = str(data.get("reason") or "Face not detected for 3+ continuous seconds").strip()

    conn = get_db()
    enrolled = conn.execute(
        """SELECT 1 FROM vclass_sessions vs
           JOIN classroom_members cm ON cm.classroom_id = vs.classroom_id
           WHERE vs.id = ? AND cm.student_id = ?""",
        (session_id, uid),
    ).fetchone()
    if not enrolled:
        conn.close()
        return jsonify({"status": "error", "message": "Not enrolled in this V-Class."}), 403

    result = log_vclass_warning(conn, session_id, uid, reason=reason)
    conn.close()

    if result.get("error"):
        return jsonify({"status": "error", "message": result["error"]}), result.get("status_code", 400)

    if result.get("removed"):
        result["redirect_url"] = url_for("dashboard", vclass_removed=1)
        emit_vclass_force_remove(
            socketio,
            session_id,
            uid,
            reason=result.get("message") or "Removed after 5 face-detection warnings.",
        )
    return jsonify(result)


@router.route("/api/vclass/<int:session_id>/attendance")
@login_required
def api_vclass_attendance(session_id):
    """Live attendance & warnings polling endpoint for faculty sidebar."""
    uid = session["user_id"]
    if session.get("user_type") != "faculty":
        return jsonify({"status": "error", "message": "Unauthorized"}), 403

    conn = get_db()
    session_row = conn.execute(
        "SELECT * FROM vclass_sessions WHERE id = ? AND faculty_id = ?",
        (session_id, uid),
    ).fetchone()
    if not session_row:
        conn.close()
        return jsonify({"status": "error", "message": "Session not found"}), 404

    roster, summary = get_vclass_attendance_roster(conn, session_row)
    recent_warnings = conn.execute(
        """SELECT vw.id, vw.student_id, vw.warning_number, vw.reason, vw.created_at, u.name AS student_name
           FROM vclass_warnings vw
           JOIN users u ON u.id = vw.student_id
           WHERE vw.session_id = ?
           ORDER BY vw.id DESC LIMIT 25""",
        (session_id,),
    ).fetchall()
    conn.close()

    return jsonify({
        "status": "ok",
        "session_id": session_id,
        "is_live": bool(int(session_row["is_live"] or 0) == 1),
        "summary": summary,
        "roster": roster,
        "recent_warnings": [dict(w) for w in recent_warnings],
    })


@router.route("/api/vclass/notifications")
@login_required
def api_vclass_notifications():
    """Return live V-Class sessions and unread V-Class notifications for the user."""
    uid = session["user_id"]
    conn = get_db()

    live_sessions = fetch_student_live_vclasses(conn, uid)
    notif_rows = conn.execute(
        """SELECT n.*, vs.is_live, vs.room_name, vs.proctored
           FROM notifications n
           LEFT JOIN vclass_sessions vs ON vs.id = n.reference_id AND n.notif_type = 'vclass'
           WHERE n.user_id = ? AND n.is_read = 0
           ORDER BY n.id DESC
           LIMIT 15""",
        (uid,),
    ).fetchall()
    conn.close()

    return jsonify({
        "status": "ok",
        "live_sessions": live_sessions,
        "notifications": [dict(r) for r in notif_rows],
    })
