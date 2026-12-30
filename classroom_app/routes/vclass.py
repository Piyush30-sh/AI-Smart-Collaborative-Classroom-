"""V-Class (Virtual Classroom) routes, live Native WebRTC room, proctoring warnings, and Excel reports."""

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
from classroom_app.utils.mongo_helpers import serialize_doc, to_object_id

router = Router("vclass")


@router.route("/vclass")
@login_required
def vclass_hub():
    """Overview of live and past V-Class sessions for faculty or student."""
    uid = to_object_id(session["user_id"])
    user_type = session.get("user_type", "student")
    db = get_db()

    if user_type == "faculty":
        raw_classes = list(db.classrooms.find({"faculty_id": uid}).sort("created_at", -1))
        classrooms = []
        for c in raw_classes:
            doc = serialize_doc(c)
            doc["student_count"] = db.classroom_members.count_documents({"classroom_id": c["_id"]})
            classrooms.append(doc)
        sessions = fetch_faculty_vclass_sessions(db, uid, limit=25)
        return render_template(
            "vclass_hub.html",
            is_faculty=True,
            classrooms=classrooms,
            vclass_sessions=sessions,
        )

    live_sessions = fetch_student_live_vclasses(db, uid)
    member_cids = [
        m["classroom_id"]
        for m in db.classroom_members.find({"student_id": uid}, {"classroom_id": 1})
        if m.get("classroom_id")
    ]
    past_sessions = []
    if member_cids:
        raw_past = list(
            db.vclass_sessions.find({"classroom_id": {"$in": member_cids}, "is_live": 0})
            .sort("_id", -1)
            .limit(20)
        )
        c_ids = list({s["classroom_id"] for s in raw_past})
        f_ids = list({s["faculty_id"] for s in raw_past})
        s_ids = [s["_id"] for s in raw_past]
        c_map = {c["_id"]: c.get("class_name", "") for c in db.classrooms.find({"_id": {"$in": c_ids}}, {"class_name": 1})}
        f_map = {u["_id"]: u.get("name", "") for u in db.users.find({"_id": {"$in": f_ids}}, {"name": 1})}
        att_map = {
            a["session_id"]: a
            for a in db.vclass_attendance.find({"session_id": {"$in": s_ids}, "student_id": uid})
        }
        for s in raw_past:
            doc = serialize_doc(s)
            att = att_map.get(s["_id"], {})
            doc["class_name"] = c_map.get(s.get("classroom_id"), "")
            doc["faculty_name"] = f_map.get(s.get("faculty_id"), "")
            doc["my_status"] = att.get("status")
            doc["my_warnings"] = att.get("warning_count", 0)
            doc["my_removed"] = att.get("removed_for_violation", 0)
            past_sessions.append(doc)

    return render_template(
        "vclass_hub.html",
        is_faculty=False,
        live_vclass_sessions=live_sessions,
        past_vclass_sessions=past_sessions,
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

    uid = to_object_id(session["user_id"])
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

    db = get_db()
    classroom = None
    c_oid = to_object_id(classroom_id_raw)
    if c_oid:
        classroom = db.classrooms.find_one(
            {"_id": c_oid, "faculty_id": uid},
            {"class_name": 1, "class_code": 1},
        )
    elif class_code_raw:
        classroom = db.classrooms.find_one(
            {"class_code": {"$regex": f"^{re.escape(class_code_raw)}$", "$options": "i"}, "faculty_id": uid},
            {"class_name": 1, "class_code": 1},
        )

    if not classroom:
        if request.is_json:
            return jsonify({"status": "error", "message": "Selected classroom was not found."}), 404
        flash("Please select a valid classroom.", "danger")
        return redirect(url_for("faculty_dashboard"))

    session_id = create_vclass_session(db, uid, classroom["_id"], title, proctored=proctored)
    session_row = db.vclass_sessions.find_one({"_id": to_object_id(session_id)})

    room_url = url_for("vclass_room", session_id=session_id)
    if request.is_json:
        return jsonify({
            "status": "ok",
            "session_id": session_id,
            "room_name": session_row.get("room_name", "") if session_row else "",
            "redirect_url": room_url,
            "message": f'V-Class "{title}" started and students notified!',
        })

    flash(f'Live V-Class "{title}" started! Enrolled students have been notified.', "success")
    return redirect(room_url)


@router.route("/vclass/<session_id>")
@login_required
def vclass_room(session_id):
    """Join or host a live Google Meet-style V-Class room via Native WebRTC + SocketIO."""
    uid = to_object_id(session["user_id"])
    user_type = session.get("user_type", "student")
    s_oid = to_object_id(session_id)
    db = get_db()

    session_doc = db.vclass_sessions.find_one({"_id": s_oid}) if s_oid else None
    if not session_doc:
        flash("V-Class session not found.", "danger")
        return redirect(url_for("faculty_dashboard" if user_type == "faculty" else "dashboard"))

    cls = db.classrooms.find_one({"_id": session_doc.get("classroom_id")}, {"class_name": 1})
    fac = db.users.find_one({"_id": session_doc.get("faculty_id")}, {"name": 1})
    vclass_dict = serialize_doc(session_doc)
    vclass_dict["class_name"] = cls.get("class_name", "") if cls else ""
    vclass_dict["faculty_name"] = fac.get("name", "") if fac else ""

    if user_type == "faculty":
        if session_doc.get("faculty_id") != uid:
            flash("You do not have permission to host this V-Class.", "danger")
            return redirect(url_for("faculty_dashboard"))

        roster, summary = get_vclass_attendance_roster(db, session_doc)
        return render_template(
            "faculty/vclass_room.html",
            vclass=vclass_dict,
            roster=roster,
            summary=summary,
            user_name=session.get("user_name", vclass_dict["faculty_name"]),
            user_email="",
        )

    enrolled = db.classroom_members.find_one(
        {"classroom_id": session_doc.get("classroom_id"), "student_id": uid},
        {"_id": 1},
    )
    if not enrolled:
        flash("You are not enrolled in the classroom for this V-Class.", "danger")
        return redirect(url_for("dashboard"))

    att = db.vclass_attendance.find_one({"session_id": s_oid, "student_id": uid})
    if att and int(att.get("removed_for_violation") or 0) == 1:
        flash("You were removed from the V-Class after 5 face-detection warnings.", "danger")
        return redirect(url_for("dashboard"))

    if int(session_doc.get("is_live") or 0) == 0:
        flash("This V-Class session has already ended.", "info")
        return redirect(url_for("dashboard"))

    attendance = record_student_join(db, s_oid, uid)
    user_row = db.users.find_one({"_id": uid}, {"name": 1, "email": 1})

    return render_template(
        "student/vclass_room.html",
        vclass=vclass_dict,
        attendance=attendance,
        max_warnings=MAX_VCLASS_WARNINGS,
        user_name=(user_row["name"] if user_row else session.get("user_name", "Student")),
        user_email=(user_row["email"] if user_row else ""),
    )


@router.route("/vclass/<session_id>/end", methods=["POST"])
@login_required
def vclass_end(session_id):
    """Faculty ends the live V-Class session and prepares report download."""
    if session.get("user_type") != "faculty":
        if request.is_json:
            return jsonify({"status": "error", "message": "Unauthorized"}), 403
        flash("Only faculty can end a V-Class.", "danger")
        return redirect(url_for("dashboard"))

    uid = session["user_id"]
    db = get_db()
    updated = end_vclass_session(db, session_id, uid)

    if not updated:
        if request.is_json:
            return jsonify({"status": "error", "message": "V-Class session not found."}), 404
        flash("V-Class session not found.", "danger")
        return redirect(url_for("faculty_dashboard"))

    emit_vclass_ended(socketio, updated["room_name"], str(session_id))

    report_url = url_for("vclass_report", session_id=session_id)
    if request.is_json:
        return jsonify({
            "status": "ok",
            "session_id": str(session_id),
            "is_live": False,
            "report_url": report_url,
            "redirect_url": url_for("faculty_dashboard"),
            "message": "V-Class ended. Downloading attendance report...",
        })

    if request.form.get("download_report") == "1":
        return redirect(report_url)
    flash(f'V-Class "{updated["title"]}" ended.', "info")
    return redirect(url_for("faculty_dashboard"))


@router.route("/vclass/<session_id>/delete", methods=["POST"])
@login_required
def vclass_delete(session_id):
    """Faculty permanently deletes a V-Class session and its attendance/warning logs."""
    if session.get("user_type") != "faculty":
        if request.is_json:
            return jsonify({"status": "error", "message": "Unauthorized"}), 403
        flash("Only faculty can delete V-Class sessions.", "danger")
        return redirect(url_for("dashboard"))

    uid = session["user_id"]
    db = get_db()
    deleted = delete_vclass_session(db, session_id, uid)

    if not deleted:
        if request.is_json:
            return jsonify({"status": "error", "message": "V-Class session not found."}), 404
        flash("V-Class session not found or not owned by you.", "danger")
        return redirect(url_for("vclass_hub"))

    if int(deleted.get("is_live") or 0) == 1:
        emit_vclass_ended(socketio, deleted.get("room_name", ""), str(session_id))

    next_target = (request.form.get("next") or "").strip()
    redirect_url = url_for("faculty_dashboard") if next_target == "faculty_dashboard" else url_for("vclass_hub")

    if request.is_json:
        return jsonify({"status": "ok", "deleted": True, "session_id": str(session_id), "redirect_url": redirect_url})

    flash(f'V-Class "{deleted["title"]}" removed.', "info")
    return redirect(redirect_url)


@router.route("/vclass/<session_id>/report")
@login_required
def vclass_report(session_id):
    """Generate and download the .xlsx Attendance & Proctoring report."""
    if session.get("user_type") != "faculty":
        flash("Only faculty can download V-Class reports.", "danger")
        return redirect(url_for("dashboard"))

    uid = to_object_id(session["user_id"])
    s_oid = to_object_id(session_id)
    db = get_db()
    session_row = db.vclass_sessions.find_one({"_id": s_oid, "faculty_id": uid}) if s_oid else None
    if not session_row:
        flash("V-Class session not found.", "danger")
        return redirect(url_for("faculty_dashboard"))

    xlsx_bytes = build_vclass_excel_report(db, session_row)

    safe_code = re.sub(r"[^A-Za-z0-9_-]", "", session_row.get("class_code") or "VCLASS")
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    filename = f"vclass_{safe_code}_attendance_{stamp}.xlsx"

    response = make_response(xlsx_bytes)
    response.headers["Content-Type"] = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
    response.headers["Content-Disposition"] = f'attachment; filename="{filename}"'
    return response


@router.route("/api/vclass/<session_id>/leave", methods=["POST"])
@login_required
def api_vclass_leave(session_id):
    """Record student leave timestamp via Leave button or navigator.sendBeacon."""
    uid = session["user_id"]
    if session.get("user_type") == "faculty":
        return jsonify({"status": "ok"})

    db = get_db()
    record_student_leave(db, session_id, uid)
    return jsonify({"status": "ok", "redirect_url": url_for("dashboard")})


@router.route("/api/vclass/<session_id>/heartbeat", methods=["POST"])
@login_required
def api_vclass_heartbeat(session_id):
    """Student attendance heartbeat and live session state sync."""
    uid = to_object_id(session["user_id"])
    s_oid = to_object_id(session_id)
    db = get_db()
    session_row = db.vclass_sessions.find_one({"_id": s_oid}, {"is_live": 1, "proctored": 1}) if s_oid else None
    if not session_row:
        return jsonify({"status": "error", "is_live": False}), 404

    att = db.vclass_attendance.find_one(
        {"session_id": s_oid, "student_id": uid},
        {"warning_count": 1, "removed_for_violation": 1},
    )

    if session.get("user_type") != "faculty" and int(session_row.get("is_live") or 0) == 1:
        db.vclass_attendance.update_one(
            {"session_id": s_oid, "student_id": uid},
            {"$set": {"last_heartbeat_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S")}},
        )

    removed = bool(att and int(att.get("removed_for_violation") or 0) == 1)
    return jsonify({
        "status": "ok",
        "is_live": bool(int(session_row.get("is_live") or 0) == 1),
        "removed": removed,
        "warning_count": int(att.get("warning_count") or 0) if att else 0,
        "redirect_url": url_for("dashboard", vclass_removed=1) if removed else url_for("dashboard"),
    })


@router.route("/api/vclass/warning", methods=["POST"])
@login_required
def api_vclass_warning():
    """Log a face-detection proctoring warning and enforce 5-warning auto-removal."""
    uid = to_object_id(session["user_id"])
    if session.get("user_type") == "faculty":
        return jsonify({"status": "error", "message": "Faculty are not proctored."}), 403

    data = request.get_json(silent=True) or request.form
    session_id_raw = str(data.get("session_id") or "").strip()
    s_oid = to_object_id(session_id_raw)
    if not s_oid:
        return jsonify({"status": "error", "message": "Valid session_id is required."}), 400

    reason = str(data.get("reason") or "Face not detected for 3+ continuous seconds").strip()

    db = get_db()
    vs = db.vclass_sessions.find_one({"_id": s_oid}, {"classroom_id": 1})
    enrolled = (
        db.classroom_members.find_one({"classroom_id": vs["classroom_id"], "student_id": uid}, {"_id": 1})
        if vs else None
    )
    if not enrolled:
        return jsonify({"status": "error", "message": "Not enrolled in this V-Class."}), 403

    result = log_vclass_warning(db, s_oid, uid, reason=reason)
    if result.get("error"):
        return jsonify({"status": "error", "message": result["error"]}), result.get("status_code", 400)

    if result.get("removed"):
        result["redirect_url"] = url_for("dashboard", vclass_removed=1)
        emit_vclass_force_remove(
            socketio,
            str(s_oid),
            str(uid),
            reason=result.get("message") or "Removed after 5 face-detection warnings.",
        )
    return jsonify(result)


@router.route("/api/vclass/<session_id>/attendance")
@login_required
def api_vclass_attendance(session_id):
    """Live attendance & warnings polling endpoint for faculty sidebar."""
    uid = to_object_id(session["user_id"])
    if session.get("user_type") != "faculty":
        return jsonify({"status": "error", "message": "Unauthorized"}), 403

    s_oid = to_object_id(session_id)
    db = get_db()
    session_row = db.vclass_sessions.find_one({"_id": s_oid, "faculty_id": uid}) if s_oid else None
    if not session_row:
        return jsonify({"status": "error", "message": "Session not found"}), 404

    roster, summary = get_vclass_attendance_roster(db, session_row)
    warnings_raw = list(db.vclass_warnings.find({"session_id": s_oid}).sort("_id", -1).limit(25))
    w_sids = list({w["student_id"] for w in warnings_raw if w.get("student_id")})
    u_map = {u["_id"]: u.get("name", "") for u in db.users.find({"_id": {"$in": w_sids}}, {"name": 1})} if w_sids else {}

    recent_warnings = [
        {
            "id": str(w["_id"]),
            "student_id": str(w.get("student_id", "")),
            "warning_number": w.get("warning_number", 0),
            "reason": w.get("reason", ""),
            "created_at": w.get("created_at", ""),
            "student_name": u_map.get(w.get("student_id"), ""),
        }
        for w in warnings_raw
    ]

    return jsonify({
        "status": "ok",
        "session_id": str(s_oid),
        "is_live": bool(int(session_row.get("is_live") or 0) == 1),
        "summary": summary,
        "roster": roster,
        "recent_warnings": recent_warnings,
    })


@router.route("/api/vclass/notifications")
@login_required
def api_vclass_notifications():
    """Return live V-Class sessions and unread V-Class notifications for the user."""
    uid = to_object_id(session["user_id"])
    db = get_db()

    live_sessions = fetch_student_live_vclasses(db, uid)
    notifs_raw = list(db.notifications.find({"user_id": uid, "is_read": 0}).sort("_id", -1).limit(15))
    ref_ids = [n["reference_id"] for n in notifs_raw if n.get("notif_type") == "vclass" and n.get("reference_id")]
    vs_map = {
        v["_id"]: v
        for v in db.vclass_sessions.find({"_id": {"$in": ref_ids}}, {"is_live": 1, "room_name": 1, "proctored": 1})
    } if ref_ids else {}

    notifications = []
    for n in notifs_raw:
        doc = serialize_doc(n)
        vs = vs_map.get(n.get("reference_id"), {}) if n.get("notif_type") == "vclass" else {}
        doc["is_live"] = vs.get("is_live")
        doc["room_name"] = vs.get("room_name")
        doc["proctored"] = vs.get("proctored")
        notifications.append(doc)

    return jsonify({
        "status": "ok",
        "live_sessions": live_sessions,
        "notifications": notifications,
    })
