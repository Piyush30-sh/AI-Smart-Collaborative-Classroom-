"""Student roster and direct student-faculty chat API routes."""

import os
import secrets
from collections import Counter
from datetime import datetime

from flask import current_app, jsonify, render_template, request, session
from werkzeug.utils import secure_filename

from classroom_app.auth_utils import login_required
from classroom_app.config import resolve_upload_folder
from classroom_app.database import get_db
from classroom_app.router import Router

router = Router("students")


@router.route("/students")
@login_required
def students():
    uid = session["user_id"]
    user_type = session.get("user_type", "student")
    conn = get_db()

    if user_type == "faculty":
        classrooms = conn.execute(
            "SELECT id, class_name, class_code FROM classrooms WHERE faculty_id=? ORDER BY class_name",
            (uid,),
        ).fetchall()
        raw_students = conn.execute(
            """SELECT u.id, u.name, u.email, u.class_name AS class_name_profile,
                      c.id AS classroom_id, c.class_name, c.faculty_id, cm.joined_at
               FROM classrooms c
               JOIN classroom_members cm ON cm.classroom_id = c.id
               JOIN users u ON u.id = cm.student_id
               WHERE c.faculty_id = ?
               ORDER BY u.name COLLATE NOCASE, c.class_name""",
            (uid,),
        ).fetchall()
    else:
        classrooms = conn.execute(
            """SELECT c.id, c.class_name, c.class_code
               FROM classrooms c
               JOIN classroom_members cm ON cm.classroom_id = c.id
               WHERE cm.student_id=?""",
            (uid,),
        ).fetchall()
        raw_students = conn.execute(
            """SELECT u.id, u.name, u.email, u.class_name AS class_name_profile,
                      c.id AS classroom_id, c.class_name, c.faculty_id, f.name AS faculty_name, cm.joined_at
               FROM classrooms c
               JOIN classroom_members cm ON cm.classroom_id = c.id
               JOIN users u ON u.id = cm.student_id
               JOIN users f ON f.id = c.faculty_id
               WHERE c.id IN (SELECT classroom_id FROM classroom_members WHERE student_id=?)
               ORDER BY u.name COLLATE NOCASE, c.class_name""",
            (uid,),
        ).fetchall()

    conn.close()

    students_dict = {}
    classroom_counts = Counter()
    faculty_dict = {}

    for r in raw_students:
        s_id = r["id"]
        c_id = r["classroom_id"]
        c_name = r["class_name"]
        classroom_counts[c_id] += 1

        if user_type != "faculty" and "faculty_id" in r.keys() and r["faculty_id"]:
            f_id = r["faculty_id"]
            if f_id not in faculty_dict:
                faculty_dict[f_id] = {
                    "id": f_id,
                    "name": r["faculty_name"],
                    "classrooms": [],
                }
            if not any(c["id"] == c_id for c in faculty_dict[f_id]["classrooms"]):
                faculty_dict[f_id]["classrooms"].append({
                    "id": c_id,
                    "name": c_name,
                })

        if s_id not in students_dict:
            students_dict[s_id] = {
                "id": r["id"],
                "name": r["name"],
                "email": r["email"],
                "class_name_profile": r["class_name_profile"],
                "joined_at": r["joined_at"],
                "classrooms": [],
                "classroom_ids": [],
            }
        students_dict[s_id]["classrooms"].append({
            "id": c_id,
            "name": c_name,
            "joined_at": r["joined_at"],
        })
        students_dict[s_id]["classroom_ids"].append(str(c_id))

    unique_students = list(students_dict.values())
    faculty_list = list(faculty_dict.values())

    return render_template(
        "students.html",
        students=unique_students,
        faculty_list=faculty_list,
        classrooms=classrooms,
        classroom_counts=classroom_counts,
        user_type=user_type,
    )


@router.route("/api/chat/history")
@login_required
def api_chat_history():
    uid = session["user_id"]
    user_type = session.get("user_type", "student")
    classroom_id_raw = request.args.get("classroom_id", "").strip()
    student_id_raw = request.args.get("student_id", "").strip()

    if not classroom_id_raw.isdigit():
        return jsonify({"status": "error", "message": "Invalid classroom ID."}), 400

    classroom_id = int(classroom_id_raw)
    conn = get_db()

    try:
        msg_cols = [r[1] for r in conn.execute("PRAGMA table_info(classroom_messages)").fetchall()]
        if "is_announcement" not in msg_cols:
            conn.execute("ALTER TABLE classroom_messages ADD COLUMN is_announcement INTEGER DEFAULT 0")
            conn.commit()

        if user_type == "faculty":
            classroom = conn.execute(
                "SELECT id, faculty_id FROM classrooms WHERE id=? AND faculty_id=?",
                (classroom_id, uid),
            ).fetchone()
            if not classroom:
                return jsonify({"status": "error", "message": "Classroom not found or unauthorized."}), 403

            if not student_id_raw.isdigit():
                return jsonify({"status": "error", "message": "Student ID required."}), 400

            faculty_id = uid
            student_id = int(student_id_raw)

            conn.execute(
                """UPDATE classroom_messages
                   SET read_by_faculty = 1
                   WHERE classroom_id = ? AND faculty_id = ? AND student_id = ? AND sender_id != ?
                     AND COALESCE(is_announcement, 0) = 0""",
                (classroom_id, faculty_id, student_id, uid),
            )
            conn.commit()
        else:
            classroom = conn.execute(
                """SELECT c.id, c.faculty_id
                   FROM classrooms c
                   JOIN classroom_members cm ON cm.classroom_id = c.id
                   WHERE c.id=? AND cm.student_id=?""",
                (classroom_id, uid),
            ).fetchone()
            if not classroom:
                return jsonify({"status": "error", "message": "Classroom not found or unauthorized."}), 403

            faculty_id = classroom["faculty_id"]
            student_id = uid

            conn.execute(
                """UPDATE classroom_messages
                   SET read_by_student = 1
                   WHERE classroom_id = ? AND faculty_id = ? AND student_id = ? AND sender_id != ?
                     AND COALESCE(is_announcement, 0) = 0""",
                (classroom_id, faculty_id, student_id, uid),
            )
            conn.commit()

        messages = conn.execute(
            """SELECT m.id, m.sender_id, m.message, m.created_at,
                      COALESCE(m.attachment_path, '') AS attachment_path,
                      COALESCE(m.attachment_name, '') AS attachment_name,
                      COALESCE(m.attachment_mime, '') AS attachment_mime,
                      u.name AS sender_name
               FROM classroom_messages m
               JOIN users u ON u.id = m.sender_id
               WHERE m.classroom_id = ? AND m.faculty_id = ? AND m.student_id = ?
                 AND COALESCE(m.is_announcement, 0) = 0
               ORDER BY m.created_at ASC""",
            (classroom_id, faculty_id, student_id),
        ).fetchall()

        result = [
            {
                "id": m["id"],
                "sender_id": m["sender_id"],
                "sender_name": m["sender_name"],
                "message": m["message"],
                "created_at": m["created_at"],
                "attachment_path": m["attachment_path"],
                "attachment_name": m["attachment_name"],
                "attachment_mime": m["attachment_mime"],
                "is_mine": (m["sender_id"] == uid),
            }
            for m in messages
        ]
        return jsonify({"status": "ok", "messages": result})

    except Exception as exc:
        current_app.logger.exception("Error in /api/chat/history")
        return jsonify({"status": "error", "message": f"Server error: {exc}"}), 500
    finally:
        conn.close()


@router.route("/api/chat/send", methods=["POST"])
@login_required
def api_chat_send():
    uid = session["user_id"]
    user_type = session.get("user_type", "student")
    classroom_id_raw = request.form.get("classroom_id", "").strip()
    student_id_raw = request.form.get("student_id", "").strip()
    message = request.form.get("message", "").strip()
    attachment = request.files.get("attachment")

    if not classroom_id_raw.isdigit() or (not message and not (attachment and attachment.filename)):
        return jsonify({"status": "error", "message": "Classroom ID and message or attachment are required."}), 400

    classroom_id = int(classroom_id_raw)
    conn = get_db()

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
        classroom = conn.execute(
            "SELECT id, faculty_id FROM classrooms WHERE id=? AND faculty_id=?",
            (classroom_id, uid),
        ).fetchone()
        if not classroom:
            conn.close()
            return jsonify({"status": "error", "message": "Classroom not found or unauthorized."}), 403

        if not student_id_raw.isdigit():
            conn.close()
            return jsonify({"status": "error", "message": "Student ID required."}), 400

        faculty_id = uid
        student_id = int(student_id_raw)

        cursor = conn.execute(
            """INSERT INTO classroom_messages
               (classroom_id, faculty_id, student_id, sender_id, message, read_by_faculty, read_by_student,
                attachment_path, attachment_name, attachment_mime)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (classroom_id, faculty_id, student_id, uid, message, 1, 0, attachment_path, attachment_name, attachment_mime),
        )
    else:
        classroom = conn.execute(
            """SELECT c.id, c.faculty_id
               FROM classrooms c
               JOIN classroom_members cm ON cm.classroom_id = c.id
               WHERE c.id=? AND cm.student_id=?""",
            (classroom_id, uid),
        ).fetchone()
        if not classroom:
            conn.close()
            return jsonify({"status": "error", "message": "Classroom not found or unauthorized."}), 403

        faculty_id = classroom["faculty_id"]
        student_id = uid
        cursor = conn.execute(
            """INSERT INTO classroom_messages
               (classroom_id, faculty_id, student_id, sender_id, message, read_by_faculty, read_by_student,
                attachment_path, attachment_name, attachment_mime)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (classroom_id, faculty_id, student_id, uid, message, 0, 1, attachment_path, attachment_name, attachment_mime),
        )

    conn.commit()
    msg_id = cursor.lastrowid
    conn.close()

    return jsonify({
        "status": "ok",
        "message": {
            "id": msg_id,
            "sender_id": uid,
            "sender_name": session.get("user_name", "You"),
            "message": message,
            "created_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            "attachment_path": attachment_path,
            "attachment_name": attachment_name,
            "is_mine": True,
        },
    })
