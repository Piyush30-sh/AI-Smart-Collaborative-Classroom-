"""Classroom management, enrollment, chat, resources, assignments, submissions, and document preview routes."""

import mimetypes
import os
import secrets
import time
import uuid
from datetime import date, datetime

from flask import abort, flash, jsonify, redirect, render_template, request, send_from_directory, session, url_for
from werkzeug.utils import secure_filename

from classroom_app.auth_utils import login_required
from classroom_app.config import resolve_upload_folder
from classroom_app.database import get_db
from classroom_app.router import Router
from classroom_app.services.classroom_service import (
    build_faculty_assignment_reports,
    enrich_assignment_row,
    generate_unique_class_code,
    get_unread_classroom_resources,
    is_submission_late,
    mark_classroom_resources_viewed,
)
from classroom_app.services.document_service import extract_document_sections, safe_attachment_file

router = Router("classrooms")


@router.route("/classrooms", methods=["GET", "POST"])
@login_required
def classrooms():
    uid = session["user_id"]
    user_type = session.get("user_type", "student")
    conn = get_db()

    if request.method == "POST":
        if user_type == "faculty":
            class_name = request.form.get("class_name", "").strip()
            if not class_name:
                conn.close()
                flash("Please enter a classroom name.", "warning")
                return redirect(url_for("classrooms"))

            class_code = generate_unique_class_code(class_name, conn)

            conn.execute(
                "INSERT INTO classrooms (faculty_id, class_name, class_code) VALUES (?, ?, ?)",
                (uid, class_name, class_code),
            )
            conn.commit()
            flash(f'Classroom "{class_name}" created. Share code: {class_code}', "success")
            conn.close()
            return redirect(url_for("classrooms"))

        class_code = request.form.get("class_code", "").strip().upper()
        if not class_code:
            flash("Please enter a classroom code.", "warning")
            conn.close()
            return redirect(url_for("classrooms"))

        classroom = conn.execute(
            "SELECT * FROM classrooms WHERE class_code = ?",
            (class_code,),
        ).fetchone()

        if not classroom:
            flash("No classroom matches that code.", "danger")
            conn.close()
            return redirect(url_for("classrooms"))

        already_member = conn.execute(
            "SELECT 1 FROM classroom_members WHERE classroom_id=? AND student_id=?",
            (classroom["id"], uid),
        ).fetchone()
        if already_member:
            flash(f"You are already enrolled in {classroom['class_name']}.", "info")
            conn.close()
            return redirect(url_for("classrooms"))

        conn.execute(
            "INSERT INTO classroom_members (classroom_id, student_id) VALUES (?, ?)",
            (classroom["id"], uid),
        )
        conn.commit()
        flash(f"You joined {classroom['class_name']} successfully.", "success")
        conn.close()
        return redirect(url_for("classrooms"))

    selected_classroom = None
    enrolled_students = []
    selected_student_id = None
    classroom_assignments = []
    assignment_reports = []
    classroom_messages = []
    classroom_resources = []
    unread_resources = []
    unread_resources_count = 0
    unread_resource_ids = set()
    faculty_contact = None

    if user_type == "faculty":
        created_classrooms = conn.execute(
            """SELECT c.id, c.class_name, c.class_code,
                      COUNT(DISTINCT cm.student_id) AS student_count,
                      COALESCE(SUM(CASE
                          WHEN m.sender_id != c.faculty_id AND COALESCE(m.read_by_faculty, 0)=0 THEN 1
                          ELSE 0
                      END), 0) AS unread_count
               FROM classrooms c
               LEFT JOIN classroom_members cm ON cm.classroom_id = c.id
               LEFT JOIN classroom_messages m ON m.classroom_id = c.id AND m.faculty_id = c.faculty_id
               WHERE c.faculty_id=?
               GROUP BY c.id
               ORDER BY c.created_at DESC""",
            (uid,),
        ).fetchall()
        joined_classrooms = []

        requested_id = request.args.get("class_id", "").strip()
        selected_id = None
        if requested_id.isdigit():
            selected_id = int(requested_id)
        elif created_classrooms:
            selected_id = created_classrooms[0]["id"]

        if selected_id:
            selected_classroom = conn.execute(
                "SELECT id, class_name, class_code FROM classrooms WHERE id=? AND faculty_id=?",
                (selected_id, uid),
            ).fetchone()

        if selected_classroom:
            enrolled_students = conn.execute(
                """SELECT u.id, u.name, u.email, cm.joined_at,
                          (SELECT COUNT(*)
                           FROM classroom_messages m
                           WHERE m.classroom_id = cm.classroom_id
                             AND m.faculty_id = ?
                             AND m.student_id = u.id
                             AND m.sender_id = u.id
                             AND COALESCE(m.read_by_faculty, 0)=0) AS unread_count
                    FROM classroom_members cm
                    JOIN users u ON u.id = cm.student_id
                    WHERE cm.classroom_id=?
                    ORDER BY u.name COLLATE NOCASE""",
                (uid, selected_classroom["id"]),
            ).fetchall()

            requested_student = request.args.get("student_id", "").strip()
            if requested_student.isdigit() and any(s["id"] == int(requested_student) for s in enrolled_students):
                selected_student_id = int(requested_student)
            elif enrolled_students:
                selected_student_id = enrolled_students[0]["id"]

            raw_assignments = conn.execute(
                """SELECT ca.id, ca.task_name, ca.subject, ca.deadline, ca.instructions, ca.status,
                          ca.borrowed, ca.started, ca.created_at, u.name AS student_name, u.email AS student_email,
                          ca.student_id,
                          COALESCE(ca.attachment_path,'') AS attachment_path,
                          COALESCE(ca.attachment_name,'') AS attachment_name,
                          COALESCE(ca.attachment_mime,'') AS attachment_mime,
                          sub.id AS submission_id,
                          COALESCE(sub.submission_text, '') AS submission_text,
                          COALESCE(sub.file_path, '') AS submission_file_path,
                          COALESCE(sub.file_name, '') AS submission_file_name,
                          COALESCE(sub.file_size, 0) AS submission_file_size,
                          COALESCE(sub.file_mime, '') AS submission_file_mime,
                          sub.submitted_at AS submission_time,
                          COALESCE(sub.status, '') AS submission_status,
                          COALESCE(sub.is_late, 0) AS submission_is_late,
                          COALESCE(sub.grade, '') AS submission_grade,
                          COALESCE(sub.feedback, '') AS submission_feedback
                   FROM classroom_assignments ca
                   JOIN users u ON u.id = ca.student_id
                   LEFT JOIN classroom_submissions sub ON sub.assignment_id = ca.id AND sub.student_id = ca.student_id
                   WHERE ca.classroom_id=? AND ca.faculty_id=?
                   ORDER BY ca.created_at DESC""",
                (selected_classroom["id"], uid),
            ).fetchall()
            classroom_assignments = [enrich_assignment_row(r) for r in raw_assignments]
            assignment_reports = build_faculty_assignment_reports(conn, selected_classroom["id"], uid)

            classroom_resources = conn.execute(
                """SELECT r.id, r.classroom_id, r.uploader_id, r.title, r.description,
                          r.resource_type, r.file_path, r.file_name, r.file_size, r.file_mime,
                          r.external_url, r.created_at, u.name AS uploader_name
                   FROM classroom_resources r
                   JOIN users u ON u.id = r.uploader_id
                   WHERE r.classroom_id=?
                   ORDER BY r.created_at DESC""",
                (selected_classroom["id"],),
            ).fetchall()

            unread_resources = get_unread_classroom_resources(conn, selected_classroom["id"], uid)
            unread_resources_count = len(unread_resources)
            unread_resource_ids = {r["id"] for r in unread_resources}

            if selected_student_id:
                conn.execute(
                    """UPDATE classroom_messages
                       SET read_by_faculty=1
                       WHERE classroom_id=? AND faculty_id=? AND student_id=? AND sender_id!=?""",
                    (selected_classroom["id"], uid, selected_student_id, uid),
                )
                conn.commit()
                classroom_messages = conn.execute(
                    """SELECT m.id, m.sender_id, m.message, m.created_at, u.name AS sender_name,
                                 COALESCE(m.is_announcement, 0) AS is_announcement,
                                 COALESCE(m.attachment_path,'') AS attachment_path,
                                 COALESCE(m.attachment_name,'') AS attachment_name,
                                 COALESCE(m.attachment_mime,'') AS attachment_mime
                       FROM classroom_messages m
                       JOIN users u ON u.id = m.sender_id
                       WHERE m.classroom_id=? AND m.faculty_id=? AND m.student_id=?
                       ORDER BY m.created_at ASC""",
                    (selected_classroom["id"], uid, selected_student_id),
                ).fetchall()
    else:
        created_classrooms = []
        joined_classrooms = conn.execute(
            """SELECT c.id, c.class_name, c.class_code, c.faculty_id, u.name AS faculty_name,
                      (SELECT COUNT(*)
                       FROM classroom_messages m
                       WHERE m.classroom_id = c.id
                         AND m.student_id = ?
                         AND m.sender_id = c.faculty_id
                         AND COALESCE(m.read_by_student, 0)=0) AS unread_count
               FROM classrooms c
               JOIN classroom_members cm ON cm.classroom_id = c.id
               JOIN users u ON u.id = c.faculty_id
               WHERE cm.student_id=?
               ORDER BY c.created_at DESC""",
            (uid, uid),
        ).fetchall()

        requested_id = request.args.get("class_id", "").strip()
        selected_id = None
        if requested_id.isdigit():
            selected_id = int(requested_id)
        elif joined_classrooms:
            selected_id = joined_classrooms[0]["id"]

        if selected_id:
            selected_classroom = conn.execute(
                """SELECT c.id, c.class_name, c.class_code, c.faculty_id, u.name AS faculty_name
                   FROM classrooms c
                   JOIN users u ON u.id = c.faculty_id
                   JOIN classroom_members cm ON cm.classroom_id = c.id AND cm.student_id=?
                   WHERE c.id=?""",
                (uid, selected_id),
            ).fetchone()

        if selected_classroom:
            faculty_contact = {
                "id": selected_classroom["faculty_id"],
                "name": selected_classroom["faculty_name"],
            }

            conn.execute(
                """UPDATE classroom_messages
                   SET read_by_student=1
                   WHERE classroom_id=? AND faculty_id=? AND student_id=? AND sender_id!=?""",
                (selected_classroom["id"], selected_classroom["faculty_id"], uid, uid),
            )
            conn.commit()

            raw_assignments = conn.execute(
                """SELECT ca.id, ca.task_name, ca.subject, ca.deadline, ca.instructions, ca.status,
                          ca.borrowed, ca.started, ca.created_at,
                          COALESCE(ca.attachment_path,'') AS attachment_path,
                          COALESCE(ca.attachment_name,'') AS attachment_name,
                          COALESCE(ca.attachment_mime,'') AS attachment_mime,
                          sub.id AS submission_id,
                          COALESCE(sub.submission_text, '') AS submission_text,
                          COALESCE(sub.file_path, '') AS submission_file_path,
                          COALESCE(sub.file_name, '') AS submission_file_name,
                          COALESCE(sub.file_size, 0) AS submission_file_size,
                          COALESCE(sub.file_mime, '') AS submission_file_mime,
                          sub.submitted_at AS submission_time,
                          COALESCE(sub.status, '') AS submission_status,
                          COALESCE(sub.is_late, 0) AS submission_is_late,
                          COALESCE(sub.grade, '') AS submission_grade,
                          COALESCE(sub.feedback, '') AS submission_feedback
                   FROM classroom_assignments ca
                   LEFT JOIN classroom_submissions sub ON sub.assignment_id = ca.id AND sub.student_id = ?
                   WHERE ca.classroom_id=? AND ca.student_id=?
                   ORDER BY ca.created_at DESC""",
                (uid, selected_classroom["id"], uid),
            ).fetchall()
            classroom_assignments = [enrich_assignment_row(r) for r in raw_assignments]

            classroom_resources = conn.execute(
                """SELECT r.id, r.classroom_id, r.uploader_id, r.title, r.description,
                          r.resource_type, r.file_path, r.file_name, r.file_size, r.file_mime,
                          r.external_url, r.created_at, u.name AS uploader_name
                   FROM classroom_resources r
                   JOIN users u ON u.id = r.uploader_id
                   WHERE r.classroom_id=?
                   ORDER BY r.created_at DESC""",
                (selected_classroom["id"],),
            ).fetchall()

            unread_resources = get_unread_classroom_resources(conn, selected_classroom["id"], uid)
            unread_resources_count = len(unread_resources)
            unread_resource_ids = {r["id"] for r in unread_resources}

            unread_resources = get_unread_classroom_resources(conn, selected_classroom["id"], uid)
            unread_resources_count = len(unread_resources)
            unread_resource_ids = {r["id"] for r in unread_resources}

            classroom_messages = conn.execute(
                """SELECT m.id, m.sender_id, m.message, m.created_at, u.name AS sender_name,
                             COALESCE(m.is_announcement, 0) AS is_announcement,
                             COALESCE(m.attachment_path,'') AS attachment_path,
                             COALESCE(m.attachment_name,'') AS attachment_name,
                             COALESCE(m.attachment_mime,'') AS attachment_mime
                   FROM classroom_messages m
                   JOIN users u ON u.id = m.sender_id
                   WHERE m.classroom_id=? AND m.faculty_id=? AND m.student_id=?
                   ORDER BY m.created_at ASC""",
                (selected_classroom["id"], selected_classroom["faculty_id"], uid),
            ).fetchall()

    conn.close()
    return render_template(
        "classrooms.html",
        user_type=user_type,
        created_classrooms=created_classrooms,
        joined_classrooms=joined_classrooms,
        selected_classroom=selected_classroom,
        enrolled_students=enrolled_students,
        selected_student_id=selected_student_id,
        classroom_assignments=classroom_assignments,
        assignment_reports=assignment_reports,
        classroom_messages=classroom_messages,
        classroom_resources=classroom_resources,
        unread_resources=unread_resources,
        unread_resources_count=unread_resources_count,
        unread_resource_ids=unread_resource_ids,
        faculty_contact=faculty_contact,
    )


@router.route("/classrooms/enroll", methods=["POST"])
@login_required
def enroll_student_by_faculty():
    if session.get("user_type") != "faculty":
        flash("Only faculty can enroll students.", "danger")
        return redirect(url_for("classrooms"))

    uid = session["user_id"]
    classroom_id_raw = request.form.get("classroom_id", "").strip()
    student_email = request.form.get("student_email", "").strip().lower()

    if not classroom_id_raw.isdigit() or not student_email:
        flash("Please choose a classroom and enter a student email.", "warning")
        return redirect(url_for("classrooms"))

    classroom_id = int(classroom_id_raw)
    conn = get_db()

    classroom = conn.execute(
        "SELECT id, class_name FROM classrooms WHERE id=? AND faculty_id=?",
        (classroom_id, uid),
    ).fetchone()
    if not classroom:
        conn.close()
        flash("Classroom not found.", "danger")
        return redirect(url_for("classrooms"))

    student = conn.execute(
        "SELECT id, name, user_type FROM users WHERE lower(email)=?",
        (student_email,),
    ).fetchone()
    if not student:
        conn.close()
        flash("No user found with that email.", "danger")
        return redirect(url_for("classrooms", class_id=classroom_id))

    if student["user_type"] != "student":
        conn.close()
        flash("Only student accounts can be enrolled.", "warning")
        return redirect(url_for("classrooms", class_id=classroom_id))

    existing = conn.execute(
        "SELECT 1 FROM classroom_members WHERE classroom_id=? AND student_id=?",
        (classroom_id, student["id"]),
    ).fetchone()
    if existing:
        conn.close()
        flash(f"{student['name']} is already enrolled.", "info")
        return redirect(url_for("classrooms", class_id=classroom_id))

    conn.execute(
        "INSERT INTO classroom_members (classroom_id, student_id) VALUES (?, ?)",
        (classroom_id, student["id"]),
    )
    conn.commit()
    conn.close()
    flash(f"{student['name']} enrolled successfully.", "success")
    return redirect(url_for("classrooms", class_id=classroom_id, student_id=student["id"]))


@router.route("/classrooms/assign-task", methods=["POST"])
@login_required
def classroom_assign_task():
    if session.get("user_type") != "faculty":
        flash("Only faculty can assign classroom tasks.", "danger")
        return redirect(url_for("classrooms"))

    uid = session["user_id"]
    classroom_id_raw = request.form.get("classroom_id", "").strip()
    target_student_raw = request.form.get("target_student_id", "all").strip()
    task_name = request.form.get("task_name", "").strip()
    subject = request.form.get("subject", "").strip() or "General"
    deadline = request.form.get("deadline", "").strip()
    instructions = request.form.get("instructions", "").strip()
    attachment = request.files.get("attachment")
    attachment_path = ""
    attachment_name = ""
    attachment_mime = ""
    if attachment and attachment.filename:
        save_dir = os.path.join(resolve_upload_folder(), "classroom_attachments")
        os.makedirs(save_dir, exist_ok=True)
        fname = secure_filename(attachment.filename)
        unique = f"{int(time.time())}_{secrets.token_hex(6)}_{fname}"
        dest = os.path.join(save_dir, unique)
        attachment.save(dest)
        attachment_path = os.path.join("classroom_attachments", unique)
        attachment_name = attachment.filename
        attachment_mime = attachment.mimetype or ""

    if not classroom_id_raw.isdigit() or not all([task_name, deadline]):
        flash("Please complete task name, deadline, and classroom.", "warning")
        return redirect(url_for("classrooms"))

    try:
        deadline_dt = datetime.strptime(deadline, "%Y-%m-%d").date()
    except ValueError:
        flash("Please choose a valid deadline date.", "danger")
        return redirect(url_for("classrooms"))

    if deadline_dt < date.today():
        flash("Deadline cannot be in the past.", "warning")
        return redirect(url_for("classrooms"))

    classroom_id = int(classroom_id_raw)
    conn = get_db()
    classroom = conn.execute(
        "SELECT id, class_name FROM classrooms WHERE id=? AND faculty_id=?",
        (classroom_id, uid),
    ).fetchone()
    if not classroom:
        conn.close()
        flash("Classroom not found.", "danger")
        return redirect(url_for("classrooms"))

    member_rows = conn.execute(
        "SELECT student_id FROM classroom_members WHERE classroom_id=?",
        (classroom_id,),
    ).fetchall()
    member_ids = [row["student_id"] for row in member_rows]

    if not member_ids:
        conn.close()
        flash("No enrolled students found in this classroom.", "warning")
        return redirect(url_for("classrooms", class_id=classroom_id))

    if target_student_raw == "all":
        targets = member_ids
    elif target_student_raw.isdigit() and int(target_student_raw) in member_ids:
        targets = [int(target_student_raw)]
    else:
        conn.close()
        flash("Invalid student selected for assignment.", "danger")
        return redirect(url_for("classrooms", class_id=classroom_id))

    conn.executemany(
        """INSERT INTO classroom_assignments
           (classroom_id, faculty_id, student_id, task_name, subject, deadline, instructions, status,
            attachment_path, attachment_name, attachment_mime)
           VALUES (?, ?, ?, ?, ?, ?, ?, 'Assigned', ?, ?, ?)""",
        [
            (
                classroom_id,
                uid,
                sid,
                task_name,
                subject,
                deadline,
                instructions,
                attachment_path,
                attachment_name,
                attachment_mime,
            )
            for sid in targets
        ],
    )
    conn.commit()
    conn.close()

    if len(targets) == 1:
        flash("Task assigned to selected student.", "success")
        return redirect(url_for("classrooms", class_id=classroom_id, student_id=targets[0]))

    flash(f"Task assigned to {len(targets)} students.", "success")
    return redirect(url_for("classrooms", class_id=classroom_id))


@router.route("/classrooms/chat/send", methods=["POST"])
@login_required
def classroom_send_message():
    uid = session["user_id"]
    user_type = session.get("user_type", "student")
    classroom_id_raw = request.form.get("classroom_id", "").strip()
    message = request.form.get("message", "").strip()
    recipient_raw = request.form.get("recipient_student_id", "").strip()
    attachment = request.files.get("attachment")

    if not classroom_id_raw.isdigit() or (not message and not (attachment and attachment.filename)):
        flash("Please choose a classroom and enter a message or attachment.", "warning")
        return redirect(url_for("classrooms"))

    classroom_id = int(classroom_id_raw)
    conn = get_db()

    attachment_path = ""
    attachment_name = ""
    attachment_mime = ""
    if attachment and attachment.filename:
        save_dir = os.path.join(resolve_upload_folder(), "classroom_messages")
        os.makedirs(save_dir, exist_ok=True)
        fname = secure_filename(attachment.filename)
        unique = f"{int(time.time())}_{secrets.token_hex(6)}_{fname}"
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
            flash("Classroom not found.", "danger")
            return redirect(url_for("classrooms"))

        if recipient_raw == "all":
            member_rows = conn.execute(
                "SELECT student_id FROM classroom_members WHERE classroom_id=?",
                (classroom_id,),
            ).fetchall()
            targets = [r["student_id"] for r in member_rows]
            if not targets:
                conn.close()
                flash("No enrolled students to send message.", "warning")
                return redirect(url_for("classrooms", class_id=classroom_id))
        elif recipient_raw.isdigit():
            target_sid = int(recipient_raw)
            member = conn.execute(
                "SELECT 1 FROM classroom_members WHERE classroom_id=? AND student_id=?",
                (classroom_id, target_sid),
            ).fetchone()
            if not member:
                conn.close()
                flash("Student is not part of this classroom.", "danger")
                return redirect(url_for("classrooms", class_id=classroom_id))
            targets = [target_sid]
        else:
            conn.close()
            flash("Select a student or choose 'All' to broadcast.", "warning")
            return redirect(url_for("classrooms", class_id=classroom_id))

        faculty_id = uid
        is_ann = 1 if recipient_raw == "all" else 0

        for sid in targets:
            conn.execute(
                """INSERT INTO classroom_messages
                   (classroom_id, faculty_id, student_id, sender_id, message, read_by_faculty, read_by_student,
                    attachment_path, attachment_name, attachment_mime, is_announcement)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    classroom_id,
                    faculty_id,
                    sid,
                    uid,
                    message,
                    1,
                    0,
                    attachment_path,
                    attachment_name,
                    attachment_mime,
                    is_ann,
                ),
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
            flash("Classroom not found.", "danger")
            return redirect(url_for("classrooms"))

        faculty_id = classroom["faculty_id"]
        conn.execute(
            """INSERT INTO classroom_messages
               (classroom_id, faculty_id, student_id, sender_id, message, read_by_faculty, read_by_student,
                attachment_path, attachment_name, attachment_mime, is_announcement)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0)""",
            (
                classroom_id,
                faculty_id,
                uid,
                uid,
                message,
                0,
                1,
                attachment_path,
                attachment_name,
                attachment_mime,
            ),
        )

    conn.commit()
    conn.close()

    if user_type == "faculty":
        if recipient_raw == "all":
            flash("Announcement published to all enrolled students.", "success")
            return redirect(url_for("classrooms", class_id=classroom_id, tab="tab-comms"))
        if recipient_raw.isdigit():
            return redirect(url_for("classrooms", class_id=classroom_id, student_id=int(recipient_raw)))
        return redirect(url_for("classrooms", class_id=classroom_id))

    return redirect(url_for("classrooms", class_id=classroom_id))


@router.route("/classrooms/assignments/<int:assignment_id>/borrow", methods=["POST"])
@login_required
def borrow_classroom_assignment(assignment_id):
    if session.get("user_type") != "student":
        flash("Only students can borrow assignments.", "danger")
        return redirect(url_for("classrooms"))

    uid = session["user_id"]
    conn = get_db()
    assignment = conn.execute(
        """SELECT ca.id, ca.classroom_id, ca.student_id, ca.task_name, ca.subject, ca.deadline,
                  ca.borrowed, ca.borrowed_task_id,
                  COALESCE(ca.attachment_path,'') AS attachment_path,
                  COALESCE(ca.attachment_name,'') AS attachment_name,
                  COALESCE(ca.attachment_mime,'') AS attachment_mime
           FROM classroom_assignments ca
           JOIN classroom_members cm ON cm.classroom_id = ca.classroom_id AND cm.student_id = ?
           WHERE ca.id=? AND ca.student_id=?""",
        (uid, assignment_id, uid),
    ).fetchone()

    if not assignment:
        conn.close()
        flash("Assignment not found.", "danger")
        return redirect(url_for("classrooms"))

    if int(assignment["borrowed"] or 0) == 1 and assignment["borrowed_task_id"]:
        conn.close()
        flash("Assignment already borrowed into your tasks.", "info")
        return redirect(url_for("classrooms", class_id=assignment["classroom_id"]))

    cursor = conn.execute(
        "INSERT INTO tasks (user_id, task_name, subject, deadline, status, attachment_path, attachment_name, attachment_mime) VALUES (?,?,?,?,?,?,?,?)",
        (
            uid,
            assignment["task_name"],
            assignment["subject"],
            assignment["deadline"],
            "Pending",
            (assignment["attachment_path"] or "") if "attachment_path" in assignment.keys() else "",
            (assignment["attachment_name"] or "") if "attachment_name" in assignment.keys() else "",
            (assignment["attachment_mime"] or "") if "attachment_mime" in assignment.keys() else "",
        ),
    )
    task_id = cursor.lastrowid
    conn.execute(
        "UPDATE classroom_assignments SET borrowed=1, borrowed_task_id=? WHERE id=?",
        (task_id, assignment_id),
    )
    conn.commit()
    conn.close()

    flash("Assignment borrowed to your task list.", "success")
    return redirect(url_for("classrooms", class_id=assignment["classroom_id"]))


@router.route("/documents/preview")
@login_required
def document_preview():
    filepath = request.args.get("filepath", "")
    title = request.args.get("title", "Document Preview")
    _, filename, full_path = safe_attachment_file(filepath)
    mime_type = request.args.get("mime", "")
    if not mime_type:
        mime_type = mimetypes.guess_type(filename)[0] or "application/octet-stream"
    sections, viewer_type = extract_document_sections(full_path, mime_type, filename)
    file_url = url_for("document_preview_raw", filepath=filepath)
    download_url = url_for("classroom_attachment_download", filepath=filepath)
    return render_template(
        "document_viewer.html",
        title=title,
        filename=filename,
        file_url=file_url,
        download_url=download_url,
        mime_type=mime_type,
        viewer_type=viewer_type,
        sections=sections,
    )


@router.route("/documents/raw/<path:filepath>")
@login_required
def document_preview_raw(filepath):
    directory, filename, _ = safe_attachment_file(filepath)
    return send_from_directory(directory, filename, as_attachment=False)


@router.route("/classrooms/attachment/<path:filepath>")
@login_required
def classroom_attachment_download(filepath):
    directory, filename, _ = safe_attachment_file(filepath)
    return send_from_directory(directory, filename, as_attachment=True)


@router.route("/classrooms/<int:class_id>/delete", methods=["POST"])
@login_required
def delete_classroom(class_id):
    if session.get("user_type") != "faculty":
        flash("Only faculty can delete classrooms.", "danger")
        return redirect(url_for("classrooms"))
    uid = session["user_id"]
    conn = get_db()
    classroom = conn.execute("SELECT id, class_name FROM classrooms WHERE id=? AND faculty_id=?", (class_id, uid)).fetchone()
    if not classroom:
        conn.close()
        flash("Classroom not found or not owned by you.", "danger")
        return redirect(url_for("classrooms"))

    confirm_name = (request.form.get("confirm_name") or "").strip()
    expected_name = (classroom["class_name"] or "").strip()
    if not confirm_name or confirm_name != expected_name:
        conn.close()
        flash("Classroom name confirmation did not match. Deletion cancelled.", "warning")
        return redirect(url_for("classrooms", class_id=class_id))

    upload_folder = resolve_upload_folder()
    for table, col in (
        ("classroom_assignments", "attachment_path"),
        ("classroom_messages", "attachment_path"),
        ("classroom_resources", "file_path"),
        ("classroom_submissions", "file_path"),
    ):
        for row in conn.execute(f"SELECT {col} FROM {table} WHERE classroom_id=?", (class_id,)).fetchall():
            fp = row[col] if row and row[col] else ""
            if fp:
                fpath = os.path.join(upload_folder, fp)
                try:
                    if os.path.exists(fpath):
                        os.remove(fpath)
                except Exception:
                    pass

    conn.execute(
        """DELETE FROM notifications
           WHERE notif_type='vclass'
             AND reference_id IN (SELECT id FROM vclass_sessions WHERE classroom_id=?)""",
        (class_id,),
    )
    conn.execute(
        "DELETE FROM vclass_warnings WHERE session_id IN (SELECT id FROM vclass_sessions WHERE classroom_id=?)",
        (class_id,),
    )
    conn.execute(
        "DELETE FROM vclass_attendance WHERE session_id IN (SELECT id FROM vclass_sessions WHERE classroom_id=?)",
        (class_id,),
    )
    conn.execute("DELETE FROM vclass_sessions WHERE classroom_id=?", (class_id,))
    conn.execute("DELETE FROM resource_views WHERE classroom_id=?", (class_id,))
    conn.execute("DELETE FROM classroom_submissions WHERE classroom_id=?", (class_id,))
    conn.execute("DELETE FROM classroom_resources WHERE classroom_id=?", (class_id,))
    conn.execute("DELETE FROM classroom_messages WHERE classroom_id=?", (class_id,))
    conn.execute("DELETE FROM classroom_assignments WHERE classroom_id=?", (class_id,))
    conn.execute("DELETE FROM classroom_members WHERE classroom_id=?", (class_id,))
    conn.execute("DELETE FROM quiz_submissions WHERE classroom_id=?", (class_id,))
    conn.execute("DELETE FROM quizzes WHERE classroom_id=? AND faculty_id=?", (class_id, uid))
    conn.execute("DELETE FROM revision_notes WHERE classroom_id=?", (class_id,))
    conn.execute("DELETE FROM classrooms WHERE id=? AND faculty_id=?", (class_id, uid))
    conn.commit()
    conn.close()
    flash("Classroom and its data deleted.", "info")
    return redirect(url_for("classrooms"))


@router.route("/classrooms/<int:class_id>/students/<int:student_id>/remove", methods=["POST"])
@login_required
def remove_student_from_classroom(class_id, student_id):
    if session.get("user_type") != "faculty":
        flash("Only faculty members have permission to remove students from classrooms.", "danger")
        return redirect(url_for("classrooms", class_id=class_id))

    uid = session["user_id"]
    conn = get_db()

    classroom = conn.execute(
        "SELECT id, class_name FROM classrooms WHERE id=? AND faculty_id=?",
        (class_id, uid),
    ).fetchone()

    if not classroom:
        conn.close()
        flash("Classroom not found or you do not have permission to manage this classroom.", "danger")
        return redirect(url_for("classrooms"))

    student = conn.execute(
        """SELECT u.id, u.name, u.email
           FROM users u
           JOIN classroom_members cm ON cm.student_id = u.id
           WHERE cm.classroom_id=? AND u.id=?""",
        (class_id, student_id),
    ).fetchone()

    if not student:
        conn.close()
        flash("The selected student is not enrolled in this classroom.", "warning")
        return redirect(request.referrer or url_for("classrooms", class_id=class_id))

    conn.execute("DELETE FROM classroom_members WHERE classroom_id=? AND student_id=?", (class_id, student_id))
    conn.execute("DELETE FROM classroom_assignments WHERE classroom_id=? AND student_id=?", (class_id, student_id))
    conn.execute("DELETE FROM classroom_messages WHERE classroom_id=? AND student_id=?", (class_id, student_id))
    conn.commit()
    conn.close()

    flash(f'Student "{student["name"]}" ({student["email"]}) has been successfully removed from "{classroom["class_name"]}".', "success")
    return redirect(request.referrer or url_for("classrooms", class_id=class_id))


@router.route("/classrooms/<int:class_id>/resources/upload", methods=["POST"])
@login_required
def upload_classroom_resource(class_id):
    if session.get("user_type") != "faculty":
        flash("Only faculty members can upload study materials.", "danger")
        return redirect(url_for("classrooms", class_id=class_id))

    uid = session["user_id"]
    conn = get_db()
    classroom = conn.execute(
        "SELECT id, class_name FROM classrooms WHERE id=? AND faculty_id=?",
        (class_id, uid),
    ).fetchone()

    if not classroom:
        conn.close()
        flash("Classroom not found or you do not have permission to upload materials.", "danger")
        return redirect(url_for("classrooms"))

    title = request.form.get("title", "").strip()
    description = request.form.get("description", "").strip()
    resource_type_input = request.form.get("resource_type", "file").strip().lower()
    external_url = request.form.get("external_url", "").strip()

    if not title:
        conn.close()
        flash("Please provide a title for the study material.", "warning")
        return redirect(url_for("classrooms", class_id=class_id, tab="tab-resources"))

    file_path = ""
    file_name = ""
    file_size = 0
    file_mime = ""
    resource_type = "file"

    if resource_type_input == "link":
        if not external_url:
            conn.close()
            flash("Please provide a valid web link or URL.", "warning")
            return redirect(url_for("classrooms", class_id=class_id, tab="tab-resources"))
        if not (external_url.startswith("http://") or external_url.startswith("https://")):
            external_url = "https://" + external_url
        resource_type = "link"
    else:
        file = request.files.get("resource_file")
        if not file or not file.filename:
            conn.close()
            flash("Please select a file to upload.", "warning")
            return redirect(url_for("classrooms", class_id=class_id, tab="tab-resources"))

        raw_filename = secure_filename(file.filename) or "study_material"
        file_name = file.filename
        file_mime = file.content_type or "application/octet-stream"

        ext = os.path.splitext(file_name)[1].lower()
        if ext in [".pdf"]:
            resource_type = "pdf"
        elif ext in [".doc", ".docx", ".odt", ".rtf"]:
            resource_type = "doc"
        elif ext in [".txt", ".md"]:
            resource_type = "text"
        elif ext in [".ppt", ".pptx"]:
            resource_type = "presentation"
        elif ext in [".xls", ".xlsx", ".csv"]:
            resource_type = "spreadsheet"
        elif ext in [".png", ".jpg", ".jpeg", ".gif", ".webp"]:
            resource_type = "image"
        elif ext in [".zip", ".rar", ".7z", ".tar", ".gz"]:
            resource_type = "archive"
        else:
            resource_type = "file"

        save_dir = os.path.join(resolve_upload_folder(), "classroom_resources")
        os.makedirs(save_dir, exist_ok=True)

        unique_name = f"{int(time.time())}_{uuid.uuid4().hex[:8]}_{raw_filename}"
        dest_path = os.path.join(save_dir, unique_name)
        file.save(dest_path)

        file_path = os.path.join("classroom_resources", unique_name).replace("\\", "/")
        try:
            file_size = os.path.getsize(dest_path)
        except Exception:
            file_size = 0

    conn.execute(
        """INSERT INTO classroom_resources
           (classroom_id, uploader_id, title, description, resource_type, file_path, file_name, file_size, file_mime, external_url)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        (class_id, uid, title, description, resource_type, file_path, file_name, file_size, file_mime, external_url),
    )
    conn.commit()
    conn.close()

    flash(f'Study material "{title}" uploaded successfully! 📚', "success")
    return redirect(url_for("classrooms", class_id=class_id, tab="tab-resources"))


def _check_classroom_resource_access(conn, resource_id, uid, user_type):
    resource = conn.execute("SELECT * FROM classroom_resources WHERE id=?", (resource_id,)).fetchone()
    if not resource:
        return None, False
    classroom_id = resource["classroom_id"]
    if user_type == "faculty":
        has_access = bool(conn.execute("SELECT 1 FROM classrooms WHERE id=? AND faculty_id=?", (classroom_id, uid)).fetchone())
    else:
        has_access = bool(conn.execute("SELECT 1 FROM classroom_members WHERE classroom_id=? AND student_id=?", (classroom_id, uid)).fetchone())
    return resource, has_access


@router.route("/classrooms/resources/<int:resource_id>/download")
@login_required
def download_classroom_resource(resource_id):
    uid = session["user_id"]
    user_type = session.get("user_type", "student")
    conn = get_db()
    resource, has_access = _check_classroom_resource_access(conn, resource_id, uid, user_type)
    if resource and has_access:
        mark_classroom_resources_viewed(conn, resource["classroom_id"], uid, resource_id=resource_id)
    conn.close()

    if not resource:
        flash("Study material not found.", "danger")
        return redirect(url_for("classrooms"))
    if not has_access:
        flash("You do not have permission to access resources from this classroom.", "danger")
        return redirect(url_for("classrooms"))

    if resource["resource_type"] == "link" and resource["external_url"]:
        return redirect(resource["external_url"])

    upload_folder = resolve_upload_folder()
    filepath = resource["file_path"]
    if not filepath or ".." in filepath or filepath.startswith("/") or filepath.startswith("\\"):
        abort(400)

    directory = os.path.join(upload_folder, os.path.dirname(filepath))
    filename = os.path.basename(filepath)
    try:
        if os.path.commonpath([os.path.abspath(directory), os.path.abspath(upload_folder)]) != os.path.abspath(upload_folder):
            abort(400)
    except Exception:
        abort(400)

    full_path = os.path.join(directory, filename)
    if not os.path.exists(full_path):
        flash("The requested resource file was not found on the server.", "danger")
        return redirect(url_for("classrooms", class_id=resource["classroom_id"]))

    return send_from_directory(directory, filename, as_attachment=True, download_name=resource["file_name"] or filename)


@router.route("/classrooms/resources/<int:resource_id>/preview")
@login_required
def preview_classroom_resource(resource_id):
    uid = session["user_id"]
    user_type = session.get("user_type", "student")
    conn = get_db()
    resource, has_access = _check_classroom_resource_access(conn, resource_id, uid, user_type)
    if resource and has_access:
        mark_classroom_resources_viewed(conn, resource["classroom_id"], uid, resource_id=resource_id)
    conn.close()

    if not resource:
        flash("Study material not found.", "danger")
        return redirect(url_for("classrooms"))
    if not has_access:
        flash("You do not have permission to view this resource.", "danger")
        return redirect(url_for("classrooms"))

    if resource["resource_type"] == "link" and resource["external_url"]:
        return redirect(resource["external_url"])

    upload_folder = resolve_upload_folder()
    filepath = resource["file_path"]
    if not filepath or ".." in filepath or filepath.startswith("/") or filepath.startswith("\\"):
        abort(400)

    directory = os.path.join(upload_folder, os.path.dirname(filepath))
    filename = os.path.basename(filepath)
    try:
        if os.path.commonpath([os.path.abspath(directory), os.path.abspath(upload_folder)]) != os.path.abspath(upload_folder):
            abort(400)
    except Exception:
        abort(400)

    full_path = os.path.join(directory, filename)
    if not os.path.exists(full_path):
        flash("The requested file was not found on the server.", "danger")
        return redirect(url_for("classrooms", class_id=resource["classroom_id"]))

    return send_from_directory(directory, filename, as_attachment=False, mimetype=resource["file_mime"] or None)


@router.route("/classrooms/resources/<int:resource_id>/viewer")
@login_required
def view_classroom_resource(resource_id):
    uid = session["user_id"]
    user_type = session.get("user_type", "student")
    conn = get_db()
    resource, has_access = _check_classroom_resource_access(conn, resource_id, uid, user_type)
    if resource and has_access:
        mark_classroom_resources_viewed(conn, resource["classroom_id"], uid, resource_id=resource_id)
    conn.close()
    if not resource:
        abort(404)
    if not has_access:
        abort(403)
    if resource["resource_type"] == "link":
        return redirect(resource["external_url"])

    filepath = resource["file_path"]
    if not filepath:
        abort(404)
    _, filename, full_path = safe_attachment_file(filepath)
    mime_type = resource["file_mime"] or mimetypes.guess_type(filename)[0] or "application/octet-stream"
    sections, viewer_type = extract_document_sections(full_path, mime_type, resource["file_name"] or filename)
    return render_template(
        "document_viewer.html",
        title=resource["title"] or resource["file_name"] or filename,
        filename=resource["file_name"] or filename,
        file_url=url_for("preview_classroom_resource_raw", resource_id=resource_id),
        download_url=url_for("download_classroom_resource", resource_id=resource_id),
        mime_type=mime_type,
        viewer_type=viewer_type,
        sections=sections,
    )


@router.route("/classrooms/resources/<int:resource_id>/raw")
@login_required
def preview_classroom_resource_raw(resource_id):
    uid = session["user_id"]
    user_type = session.get("user_type", "student")
    conn = get_db()
    resource, has_access = _check_classroom_resource_access(conn, resource_id, uid, user_type)
    if resource and has_access:
        mark_classroom_resources_viewed(conn, resource["classroom_id"], uid, resource_id=resource_id)
    conn.close()
    if not resource:
        abort(404)
    if not has_access:
        abort(403)

    directory, filename, _ = safe_attachment_file(resource["file_path"])
    return send_from_directory(directory, filename, as_attachment=False)


@router.route("/classrooms/resources/<int:resource_id>/delete", methods=["POST"])
@login_required
def delete_classroom_resource(resource_id):
    if session.get("user_type") != "faculty":
        flash("Only faculty members can delete study materials.", "danger")
        return redirect(url_for("classrooms"))

    uid = session["user_id"]
    conn = get_db()
    resource = conn.execute(
        """SELECT r.*, c.faculty_id
           FROM classroom_resources r
           JOIN classrooms c ON c.id = r.classroom_id
           WHERE r.id=?""",
        (resource_id,),
    ).fetchone()

    if not resource or resource["faculty_id"] != uid:
        conn.close()
        flash("Resource not found or you do not have permission to delete it.", "danger")
        return redirect(url_for("classrooms"))

    classroom_id = resource["classroom_id"]
    filepath = resource["file_path"]
    if filepath:
        fpath = os.path.join(resolve_upload_folder(), filepath)
        try:
            if os.path.exists(fpath):
                os.remove(fpath)
        except Exception:
            pass

    conn.execute("DELETE FROM resource_views WHERE resource_id=?", (resource_id,))
    conn.execute("DELETE FROM classroom_resources WHERE id=?", (resource_id,))
    conn.commit()
    conn.close()

    flash("Study material removed.", "info")
    return redirect(url_for("classrooms", class_id=classroom_id, tab="tab-resources"))


@router.route("/api/classroom/<string:class_code>/resources/mark-viewed", methods=["POST"])
@login_required
def api_mark_classroom_resources_viewed(class_code):
    """Mark one or all resources in a classroom as viewed in SQLite (`resource_views`)."""
    uid = session["user_id"]
    user_type = session.get("user_type", "student")
    code = (class_code or "").strip().upper()
    conn = get_db()
    try:
        classroom = conn.execute("SELECT id, faculty_id FROM classrooms WHERE upper(class_code)=?", (code,)).fetchone()
        if not classroom:
            return jsonify({"ok": False, "error": "Classroom not found"}), 404

        if user_type == "faculty":
            if classroom["faculty_id"] != uid:
                return jsonify({"ok": False, "error": "Unauthorized"}), 403
        else:
            member = conn.execute(
                "SELECT 1 FROM classroom_members WHERE classroom_id=? AND student_id=?",
                (classroom["id"], uid),
            ).fetchone()
            if not member:
                return jsonify({"ok": False, "error": "Not enrolled in this classroom"}), 403

        data = request.get_json(silent=True) or {}
        raw_rid = data.get("resource_id")
        resource_id = int(raw_rid) if str(raw_rid or "").isdigit() else None

        marked = mark_classroom_resources_viewed(conn, classroom["id"], uid, resource_id=resource_id)
        remaining = get_unread_classroom_resources(conn, classroom["id"], uid)
        return jsonify({
            "ok": True,
            "marked": marked,
            "unread_count": len(remaining),
        })
    finally:
        conn.close()


@router.route("/classrooms/assignments/<int:assignment_id>/play", methods=["POST"])
@login_required
def play_classroom_assignment(assignment_id):
    if session.get("user_type") != "student":
        flash("Only students can start classroom assignments.", "danger")
        return redirect(url_for("classrooms"))

    uid = session["user_id"]
    conn = get_db()
    assignment = conn.execute(
        """SELECT ca.id, ca.classroom_id, ca.student_id, ca.borrowed_task_id
           FROM classroom_assignments ca
           JOIN classroom_members cm ON cm.classroom_id = ca.classroom_id AND cm.student_id = ?
           WHERE ca.id=? AND ca.student_id=?""",
        (uid, assignment_id, uid),
    ).fetchone()

    if not assignment:
        conn.close()
        flash("Assignment not found.", "danger")
        return redirect(url_for("classrooms"))

    conn.execute("UPDATE classroom_assignments SET started=1, status='In Progress' WHERE id=?", (assignment_id,))
    if assignment["borrowed_task_id"]:
        conn.execute("UPDATE tasks SET status='Pending' WHERE id=? AND user_id=?", (assignment["borrowed_task_id"], uid))

    conn.commit()
    conn.close()
    flash("Assignment opened. Keep going!", "success")
    return redirect(url_for("classrooms", class_id=assignment["classroom_id"]))


@router.route("/classrooms/assignments/<int:assignment_id>/complete", methods=["POST"])
@login_required
def complete_classroom_assignment(assignment_id):
    if session.get("user_type") != "student":
        flash("Only students can complete classroom assignments.", "danger")
        return redirect(url_for("classrooms"))

    uid = session["user_id"]
    conn = get_db()
    assignment = conn.execute(
        """SELECT ca.id, ca.classroom_id, ca.student_id, ca.borrowed_task_id
           FROM classroom_assignments ca
           JOIN classroom_members cm ON cm.classroom_id = ca.classroom_id AND cm.student_id = ?
           WHERE ca.id=? AND ca.student_id=?""",
        (uid, assignment_id, uid),
    ).fetchone()

    if not assignment:
        conn.close()
        flash("Assignment not found.", "danger")
        return redirect(url_for("classrooms"))

    conn.execute("UPDATE classroom_assignments SET status='Completed', started=1 WHERE id=?", (assignment_id,))
    if assignment["borrowed_task_id"]:
        conn.execute("UPDATE tasks SET status='Completed' WHERE id=? AND user_id=?", (assignment["borrowed_task_id"], uid))

    conn.commit()
    conn.close()
    flash("Classroom assignment marked as completed.", "success")
    return redirect(url_for("classrooms", class_id=assignment["classroom_id"]))


@router.route("/classrooms/assignments/<int:assignment_id>/edit", methods=["POST"])
@login_required
def edit_classroom_assignment(assignment_id):
    if session.get("user_type") != "faculty":
        flash("Only faculty can edit assignments.", "danger")
        return redirect(url_for("classrooms"))

    uid = session["user_id"]
    task_name = request.form.get("task_name", "").strip()
    subject = request.form.get("subject", "").strip() or "General"
    deadline = request.form.get("deadline", "").strip()
    instructions = request.form.get("instructions", "").strip()

    if not all([task_name, deadline]):
        flash("Task name and deadline are required.", "warning")
        return redirect(url_for("classrooms"))

    try:
        deadline_dt = datetime.strptime(deadline, "%Y-%m-%d").date()
    except ValueError:
        flash("Please choose a valid deadline date.", "danger")
        return redirect(url_for("classrooms"))

    if deadline_dt < date.today():
        flash("Deadline cannot be in the past.", "warning")
        return redirect(url_for("classrooms"))

    conn = get_db()
    assignment = conn.execute(
        "SELECT id, classroom_id, student_id FROM classroom_assignments WHERE id=? AND faculty_id=?",
        (assignment_id, uid),
    ).fetchone()

    if not assignment:
        conn.close()
        flash("Assignment not found.", "danger")
        return redirect(url_for("classrooms"))

    conn.execute(
        """UPDATE classroom_assignments
           SET task_name=?, subject=?, deadline=?, instructions=?
           WHERE id=? AND faculty_id=?""",
        (task_name, subject, deadline, instructions, assignment_id, uid),
    )
    conn.commit()
    conn.close()
    flash("Classroom assignment updated.", "success")
    return redirect(url_for("classrooms", class_id=assignment["classroom_id"], student_id=assignment["student_id"]))


@router.route("/classrooms/assignments/<int:assignment_id>/submit", methods=["POST"])
@login_required
def submit_classroom_assignment(assignment_id):
    if session.get("user_type") != "student":
        flash("Only students can submit assignments.", "danger")
        return redirect(url_for("classrooms"))

    uid = session["user_id"]
    conn = get_db()
    assignment = conn.execute(
        """SELECT ca.id, ca.classroom_id, ca.student_id, ca.task_name, ca.deadline, ca.borrowed_task_id
           FROM classroom_assignments ca
           JOIN classroom_members cm ON cm.classroom_id = ca.classroom_id AND cm.student_id = ?
           WHERE ca.id=? AND ca.student_id=?""",
        (uid, assignment_id, uid),
    ).fetchone()

    if not assignment:
        conn.close()
        flash("Assignment not found or unauthorized.", "danger")
        return redirect(url_for("classrooms"))

    submission_text = request.form.get("submission_text", "").strip()
    submission_file = request.files.get("submission_file")

    existing_sub = conn.execute(
        "SELECT id, file_path, file_name, file_size, file_mime FROM classroom_submissions WHERE assignment_id=? AND student_id=?",
        (assignment_id, uid),
    ).fetchone()

    file_path = existing_sub["file_path"] if existing_sub and existing_sub["file_path"] else ""
    file_name = existing_sub["file_name"] if existing_sub and existing_sub["file_name"] else ""
    file_size = existing_sub["file_size"] if existing_sub and existing_sub["file_size"] else 0
    file_mime = existing_sub["file_mime"] if existing_sub and existing_sub["file_mime"] else ""

    if submission_file and submission_file.filename:
        save_dir = os.path.join(resolve_upload_folder(), "classroom_submissions")
        os.makedirs(save_dir, exist_ok=True)
        raw_name = secure_filename(submission_file.filename) or "submission_file"
        unique_name = f"{int(time.time())}_{secrets.token_hex(6)}_{raw_name}"
        dest = os.path.join(save_dir, unique_name)
        submission_file.save(dest)
        file_path = os.path.join("classroom_submissions", unique_name).replace("\\", "/")
        file_name = submission_file.filename
        file_mime = submission_file.mimetype or "application/octet-stream"
        try:
            file_size = os.path.getsize(dest)
        except Exception:
            file_size = 0

    if not submission_text and not file_path:
        conn.close()
        flash("Please provide either a text response or upload a file for your submission.", "warning")
        return redirect(url_for("classrooms", class_id=assignment["classroom_id"], tab="tab-student-tasks"))

    now_ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    late_flag = 1 if is_submission_late(now_ts, assignment["deadline"]) else 0
    sub_status = "Submitted Late" if late_flag else "Submitted"

    if existing_sub:
        conn.execute(
            """UPDATE classroom_submissions
               SET submission_text=?, file_path=?, file_name=?, file_size=?, file_mime=?,
                   submitted_at=?, status=?, is_late=?
               WHERE id=?""",
            (submission_text, file_path, file_name, file_size, file_mime, now_ts, sub_status, late_flag, existing_sub["id"]),
        )
    else:
        conn.execute(
            """INSERT INTO classroom_submissions
               (assignment_id, classroom_id, student_id, submission_text, file_path, file_name, file_size, file_mime, submitted_at, status, is_late)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (assignment_id, assignment["classroom_id"], uid, submission_text, file_path, file_name, file_size, file_mime, now_ts, sub_status, late_flag),
        )

    conn.execute("UPDATE classroom_assignments SET status=?, started=1 WHERE id=?", (sub_status, assignment_id))
    if assignment["borrowed_task_id"]:
        conn.execute("UPDATE tasks SET status='Completed' WHERE id=? AND user_id=?", (assignment["borrowed_task_id"], uid))

    conn.commit()
    conn.close()

    flash(f'Work for "{assignment["task_name"]}" submitted successfully! 🚀', "success")
    return redirect(url_for("classrooms", class_id=assignment["classroom_id"], tab="tab-student-tasks"))


def _serve_submission_file(submission_id, as_attachment):
    uid = session["user_id"]
    user_type = session.get("user_type", "student")
    conn = get_db()
    submission = conn.execute(
        """SELECT s.*, c.faculty_id
           FROM classroom_submissions s
           JOIN classrooms c ON c.id = s.classroom_id
           WHERE s.id=?""",
        (submission_id,),
    ).fetchone()
    conn.close()

    if not submission:
        flash("Submission not found.", "danger")
        return redirect(url_for("classrooms"))

    has_access = (user_type == "faculty" and submission["faculty_id"] == uid) or (
        user_type == "student" and submission["student_id"] == uid
    )
    if not has_access:
        flash("You do not have permission to access this submission.", "danger")
        return redirect(url_for("classrooms"))

    upload_folder = resolve_upload_folder()
    filepath = submission["file_path"]
    if not filepath or ".." in filepath or filepath.startswith("/") or filepath.startswith("\\"):
        abort(400)

    directory = os.path.join(upload_folder, os.path.dirname(filepath))
    filename = os.path.basename(filepath)
    try:
        if os.path.commonpath([os.path.abspath(directory), os.path.abspath(upload_folder)]) != os.path.abspath(upload_folder):
            abort(400)
    except Exception:
        abort(400)

    full_path = os.path.join(directory, filename)
    if not os.path.exists(full_path):
        flash("The requested submission file was not found on the server.", "danger")
        return redirect(url_for("classrooms", class_id=submission["classroom_id"]))

    if as_attachment:
        return send_from_directory(directory, filename, as_attachment=True, download_name=submission["file_name"] or filename)
    return send_from_directory(directory, filename, as_attachment=False, mimetype=submission["file_mime"] or None)


@router.route("/classrooms/submissions/<int:submission_id>/download")
@login_required
def download_classroom_submission(submission_id):
    return _serve_submission_file(submission_id, as_attachment=True)


@router.route("/classrooms/submissions/<int:submission_id>/preview")
@login_required
def preview_classroom_submission(submission_id):
    return _serve_submission_file(submission_id, as_attachment=False)


@router.route("/classrooms/submissions/<int:submission_id>/grade", methods=["POST"])
@login_required
def grade_classroom_submission(submission_id):
    if session.get("user_type") != "faculty":
        flash("Only faculty can grade submissions.", "danger")
        return redirect(url_for("classrooms"))

    uid = session["user_id"]
    grade = request.form.get("grade", "").strip()
    feedback = request.form.get("feedback", "").strip()
    status_input = request.form.get("status", "Reviewed").strip()

    conn = get_db()
    submission = conn.execute(
        """SELECT s.*, c.faculty_id
           FROM classroom_submissions s
           JOIN classrooms c ON c.id = s.classroom_id
           WHERE s.id=?""",
        (submission_id,),
    ).fetchone()

    if not submission or submission["faculty_id"] != uid:
        conn.close()
        flash("Submission not found or unauthorized.", "danger")
        return redirect(url_for("classrooms"))

    conn.execute(
        """UPDATE classroom_submissions
           SET grade=?, feedback=?, status=?, graded_at=CURRENT_TIMESTAMP
           WHERE id=?""",
        (grade, feedback, status_input, submission_id),
    )
    conn.execute("UPDATE classroom_assignments SET status=? WHERE id=?", (status_input, submission["assignment_id"]))
    conn.commit()
    conn.close()

    flash("Submission evaluation and feedback saved! ✨", "success")
    return redirect(url_for("classrooms", class_id=submission["classroom_id"], tab="tab-tasks"))


@router.route("/classrooms/assignments/<int:assignment_id>/delete", methods=["POST"])
@login_required
def delete_classroom_assignment(assignment_id):
    if session.get("user_type") != "faculty":
        flash("Only faculty can delete assignments.", "danger")
        return redirect(url_for("classrooms"))

    uid = session["user_id"]
    conn = get_db()
    assignment = conn.execute(
        "SELECT id, classroom_id, student_id, attachment_path FROM classroom_assignments WHERE id=? AND faculty_id=?",
        (assignment_id, uid),
    ).fetchone()

    if not assignment:
        conn.close()
        flash("Assignment not found.", "danger")
        return redirect(url_for("classrooms"))

    upload_folder = resolve_upload_folder()
    if assignment["attachment_path"]:
        fpath = os.path.join(upload_folder, assignment["attachment_path"])
        try:
            if os.path.exists(fpath):
                os.remove(fpath)
        except Exception:
            pass

    sub_rows = conn.execute("SELECT file_path FROM classroom_submissions WHERE assignment_id=?", (assignment_id,)).fetchall()
    for s in sub_rows:
        if s["file_path"]:
            fpath = os.path.join(upload_folder, s["file_path"])
            try:
                if os.path.exists(fpath):
                    os.remove(fpath)
            except Exception:
                pass

    conn.execute("DELETE FROM classroom_submissions WHERE assignment_id=?", (assignment_id,))
    conn.execute("DELETE FROM classroom_assignments WHERE id=? AND faculty_id=?", (assignment_id, uid))
    conn.commit()
    conn.close()
    flash("Classroom assignment deleted.", "info")
    return redirect(url_for("classrooms", class_id=assignment["classroom_id"], student_id=assignment["student_id"]))
