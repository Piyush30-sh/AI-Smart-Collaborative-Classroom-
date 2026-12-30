"""Student roster and direct student-faculty chat API routes."""

import os
import secrets
from collections import Counter
from datetime import datetime

from flask import current_app, jsonify, render_template, request, session
from werkzeug.utils import secure_filename

from classroom_app.auth_utils import login_required
from classroom_app.config import resolve_upload_folder
from classroom_app.database import get_db, now_str
from classroom_app.router import Router
from classroom_app.utils.mongo_helpers import serialize_list, to_object_id

router = Router("students")


@router.route("/students")
@login_required
def students():
    uid = to_object_id(session["user_id"])
    user_type = session.get("user_type", "student")
    db = get_db()

    if user_type == "faculty":
        classrooms_raw = list(db.classrooms.find({"faculty_id": uid}).sort("class_name", 1))
    else:
        my_cids = [m["classroom_id"] for m in db.classroom_members.find({"student_id": uid}, {"classroom_id": 1})]
        classrooms_raw = list(db.classrooms.find({"_id": {"$in": my_cids}})) if my_cids else []

    classrooms = serialize_list(classrooms_raw)
    c_ids = [c["_id"] for c in classrooms_raw]
    c_map = {c["_id"]: c for c in classrooms_raw}

    members = list(db.classroom_members.find({"classroom_id": {"$in": c_ids}})) if c_ids else []
    s_ids = list({m["student_id"] for m in members if m.get("student_id")})
    f_ids = list({c["faculty_id"] for c in classrooms_raw if c.get("faculty_id")})
    users_map = {
        u["_id"]: u
        for u in db.users.find({"_id": {"$in": list(set(s_ids) | set(f_ids))}}, {"name": 1, "email": 1, "class_name": 1})
    } if (s_ids or f_ids) else {}

    students_dict = {}
    classroom_counts = Counter()
    faculty_dict = {}

    members_sorted = sorted(
        members,
        key=lambda m: (
            (users_map.get(m.get("student_id"), {}).get("name") or "").lower(),
            (c_map.get(m.get("classroom_id"), {}).get("class_name") or "").lower(),
        ),
    )

    for m in members_sorted:
        s_oid = m.get("student_id")
        c_oid = m.get("classroom_id")
        u = users_map.get(s_oid)
        c = c_map.get(c_oid)
        if not u or not c:
            continue

        s_id = str(s_oid)
        c_id = str(c_oid)
        c_name = c.get("class_name", "")
        classroom_counts[c_id] += 1

        if user_type != "faculty" and c.get("faculty_id"):
            f_oid = c["faculty_id"]
            f_id = str(f_oid)
            f_user = users_map.get(f_oid, {})
            if f_id not in faculty_dict:
                faculty_dict[f_id] = {
                    "id": f_id,
                    "name": f_user.get("name", ""),
                    "classrooms": [],
                }
            if not any(item["id"] == c_id for item in faculty_dict[f_id]["classrooms"]):
                faculty_dict[f_id]["classrooms"].append({"id": c_id, "name": c_name})

        if s_id not in students_dict:
            students_dict[s_id] = {
                "id": s_id,
                "name": u.get("name", ""),
                "email": u.get("email", ""),
                "class_name_profile": u.get("class_name", ""),
                "joined_at": m.get("joined_at", ""),
                "classrooms": [],
                "classroom_ids": [],
            }
        students_dict[s_id]["classrooms"].append({
            "id": c_id,
            "name": c_name,
            "joined_at": m.get("joined_at", ""),
        })
        students_dict[s_id]["classroom_ids"].append(c_id)

    return render_template(
        "students.html",
        students=list(students_dict.values()),
        faculty_list=list(faculty_dict.values()),
        classrooms=classrooms,
        classroom_counts=classroom_counts,
        user_type=user_type,
    )


@router.route("/api/chat/history")
@login_required
def api_chat_history():
    uid = to_object_id(session["user_id"])
    user_type = session.get("user_type", "student")
    classroom_id_raw = request.args.get("classroom_id", "").strip()
    student_id_raw = request.args.get("student_id", "").strip()

    c_oid = to_object_id(classroom_id_raw)
    if not c_oid:
        return jsonify({"status": "error", "message": "Invalid classroom ID."}), 400

    db = get_db()
    try:
        if user_type == "faculty":
            classroom = db.classrooms.find_one({"_id": c_oid, "faculty_id": uid}, {"faculty_id": 1})
            if not classroom:
                return jsonify({"status": "error", "message": "Classroom not found or unauthorized."}), 403

            s_oid = to_object_id(student_id_raw)
            if not s_oid:
                return jsonify({"status": "error", "message": "Student ID required."}), 400

            faculty_oid = uid
            student_oid = s_oid

            db.classroom_messages.update_many(
                {
                    "classroom_id": c_oid,
                    "faculty_id": faculty_oid,
                    "student_id": student_oid,
                    "sender_id": {"$ne": uid},
                    "is_announcement": {"$in": [0, None, False]},
                },
                {"$set": {"read_by_faculty": 1}},
            )
        else:
            classroom = db.classrooms.find_one({"_id": c_oid}, {"faculty_id": 1})
            is_member = db.classroom_members.find_one({"classroom_id": c_oid, "student_id": uid}, {"_id": 1})
            if not classroom or not is_member:
                return jsonify({"status": "error", "message": "Classroom not found or unauthorized."}), 403

            faculty_oid = classroom["faculty_id"]
            student_oid = uid

            db.classroom_messages.update_many(
                {
                    "classroom_id": c_oid,
                    "faculty_id": faculty_oid,
                    "student_id": student_oid,
                    "sender_id": {"$ne": uid},
                    "is_announcement": {"$in": [0, None, False]},
                },
                {"$set": {"read_by_student": 1}},
            )

        messages = list(
            db.classroom_messages.find({
                "classroom_id": c_oid,
                "faculty_id": faculty_oid,
                "student_id": student_oid,
                "is_announcement": {"$in": [0, None, False]},
            }).sort("created_at", 1)
        )
        sender_ids = list({m["sender_id"] for m in messages if m.get("sender_id")})
        sender_map = {
            u["_id"]: u.get("name", "")
            for u in db.users.find({"_id": {"$in": sender_ids}}, {"name": 1})
        } if sender_ids else {}

        result = [
            {
                "id": str(m["_id"]),
                "sender_id": str(m.get("sender_id", "")),
                "sender_name": sender_map.get(m.get("sender_id"), ""),
                "message": m.get("message", ""),
                "created_at": m.get("created_at", ""),
                "attachment_path": m.get("attachment_path") or "",
                "attachment_name": m.get("attachment_name") or "",
                "attachment_mime": m.get("attachment_mime") or "",
                "is_mine": (m.get("sender_id") == uid),
            }
            for m in messages
        ]
        return jsonify({"status": "ok", "messages": result})

    except Exception as exc:
        current_app.logger.exception("Error in /api/chat/history")
        return jsonify({"status": "error", "message": f"Server error: {exc}"}), 500


@router.route("/api/chat/send", methods=["POST"])
@login_required
def api_chat_send():
    uid = to_object_id(session["user_id"])
    user_type = session.get("user_type", "student")
    classroom_id_raw = request.form.get("classroom_id", "").strip()
    student_id_raw = request.form.get("student_id", "").strip()
    message = request.form.get("message", "").strip()
    attachment = request.files.get("attachment")

    c_oid = to_object_id(classroom_id_raw)
    if not c_oid or (not message and not (attachment and attachment.filename)):
        return jsonify({"status": "error", "message": "Classroom ID and message or attachment are required."}), 400

    db = get_db()

    attachment_path = ""
    attachment_name = ""
    attachment_mime = ""
    if attachment and attachment.filename:
        save_dir = os.path.join(resolve_upload_folder(), "classroom_messages")
        os.makedirs(save_dir, exist_ok=True)
        fname = secure_filename(attachment.filename)
        unique = f"{int(datetime.utcnow().timestamp())}_{secrets.token_hex(6)}_{fname}"
        dest = os.path.join(save_dir, unique)
        attachment.save(dest)
        attachment_path = os.path.join("classroom_messages", unique)
        attachment_name = attachment.filename
        attachment_mime = attachment.mimetype or ""

    if user_type == "faculty":
        classroom = db.classrooms.find_one({"_id": c_oid, "faculty_id": uid}, {"faculty_id": 1})
        if not classroom:
            return jsonify({"status": "error", "message": "Classroom not found or unauthorized."}), 403

        s_oid = to_object_id(student_id_raw)
        if not s_oid:
            return jsonify({"status": "error", "message": "Student ID required."}), 400

        faculty_oid = uid
        student_oid = s_oid
        read_by_faculty, read_by_student = 1, 0
    else:
        classroom = db.classrooms.find_one({"_id": c_oid}, {"faculty_id": 1})
        is_member = db.classroom_members.find_one({"classroom_id": c_oid, "student_id": uid}, {"_id": 1})
        if not classroom or not is_member:
            return jsonify({"status": "error", "message": "Classroom not found or unauthorized."}), 403

        faculty_oid = classroom["faculty_id"]
        student_oid = uid
        read_by_faculty, read_by_student = 0, 1

    created_at = now_str()
    inserted = db.classroom_messages.insert_one({
        "classroom_id": c_oid,
        "faculty_id": faculty_oid,
        "student_id": student_oid,
        "sender_id": uid,
        "message": message,
        "is_announcement": 0,
        "read_by_faculty": read_by_faculty,
        "read_by_student": read_by_student,
        "attachment_path": attachment_path,
        "attachment_name": attachment_name,
        "attachment_mime": attachment_mime,
        "created_at": created_at,
    })

    return jsonify({
        "status": "ok",
        "message": {
            "id": str(inserted.inserted_id),
            "sender_id": str(uid),
            "sender_name": session.get("user_name", "You"),
            "message": message,
            "created_at": created_at,
            "attachment_path": attachment_path,
            "attachment_name": attachment_name,
            "is_mine": True,
        },
    })
