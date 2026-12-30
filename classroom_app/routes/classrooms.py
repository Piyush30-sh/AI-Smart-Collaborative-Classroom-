"""Classroom management, enrollment, chat, resources, assignments, submissions, and document preview routes."""

import mimetypes
import os
import re
import secrets
import time
import uuid
from datetime import date, datetime

from flask import abort, flash, jsonify, redirect, render_template, request, send_from_directory, session, url_for
from werkzeug.utils import secure_filename

from classroom_app.auth_utils import login_required
from classroom_app.config import resolve_upload_folder
from classroom_app.database import get_db, now_str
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
from classroom_app.utils.mongo_helpers import serialize_doc, to_object_id

router = Router("classrooms")


@router.route("/classrooms", methods=["GET", "POST"])
@login_required
def classrooms():
    uid = to_object_id(session["user_id"])
    user_type = session.get("user_type", "student")
    db = get_db()

    if request.method == "POST":
        if user_type == "faculty":
            class_name = request.form.get("class_name", "").strip()
            if not class_name:
                flash("Please enter a classroom name.", "warning")
                return redirect(url_for("classrooms"))

            class_code = generate_unique_class_code(class_name, db)
            db.classrooms.insert_one({
                "faculty_id": uid,
                "class_name": class_name,
                "class_code": class_code,
                "created_at": now_str(),
            })
            flash(f'Classroom "{class_name}" created. Share code: {class_code}', "success")
            return redirect(url_for("classrooms"))

        class_code = request.form.get("class_code", "").strip().upper()
        if not class_code:
            flash("Please enter a classroom code.", "warning")
            return redirect(url_for("classrooms"))

        classroom = db.classrooms.find_one({"class_code": class_code})
        if not classroom:
            flash("No classroom matches that code.", "danger")
            return redirect(url_for("classrooms"))

        already_member = db.classroom_members.find_one(
            {"classroom_id": classroom["_id"], "student_id": uid},
            {"_id": 1},
        )
        if already_member:
            flash(f"You are already enrolled in {classroom['class_name']}.", "info")
            return redirect(url_for("classrooms"))

        db.classroom_members.insert_one({
            "classroom_id": classroom["_id"],
            "student_id": uid,
            "joined_at": now_str(),
            "last_viewed_resources_at": None,
        })
        flash(f"You joined {classroom['class_name']} successfully.", "success")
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
        raw_classes = list(db.classrooms.find({"faculty_id": uid}).sort("created_at", -1))
        created_classrooms = []
        for c in raw_classes:
            c_dict = serialize_doc(c)
            c_dict["student_count"] = db.classroom_members.count_documents({"classroom_id": c["_id"]})
            c_dict["unread_count"] = db.classroom_messages.count_documents({
                "classroom_id": c["_id"],
                "faculty_id": uid,
                "sender_id": {"$ne": uid},
                "read_by_faculty": {"$in": [0, None, False]},
            })
            created_classrooms.append(c_dict)
        joined_classrooms = []

        requested_id = request.args.get("class_id", "").strip()
        selected_oid = to_object_id(requested_id)
        if not selected_oid and raw_classes:
            selected_oid = raw_classes[0]["_id"]

        sel_doc = db.classrooms.find_one({"_id": selected_oid, "faculty_id": uid}) if selected_oid else None
        if sel_doc:
            selected_classroom = serialize_doc(sel_doc)
            members = list(db.classroom_members.find({"classroom_id": sel_doc["_id"]}))
            s_oids = [m["student_id"] for m in members if m.get("student_id")]
            u_map = {
                u["_id"]: u
                for u in db.users.find({"_id": {"$in": s_oids}}, {"name": 1, "email": 1})
            } if s_oids else {}

            for m in members:
                u = u_map.get(m.get("student_id"))
                if not u:
                    continue
                unread_cnt = db.classroom_messages.count_documents({
                    "classroom_id": sel_doc["_id"],
                    "faculty_id": uid,
                    "student_id": u["_id"],
                    "sender_id": u["_id"],
                    "read_by_faculty": {"$in": [0, None, False]},
                })
                enrolled_students.append({
                    "id": str(u["_id"]),
                    "name": u.get("name", ""),
                    "email": u.get("email", ""),
                    "joined_at": m.get("joined_at", ""),
                    "unread_count": unread_cnt,
                })
            enrolled_students.sort(key=lambda s: (s["name"] or "").lower())

            requested_student = request.args.get("student_id", "").strip()
            if requested_student and any(s["id"] == requested_student for s in enrolled_students):
                selected_student_id = requested_student
            elif enrolled_students:
                selected_student_id = enrolled_students[0]["id"]

            raw_assigns = list(
                db.classroom_assignments.find({"classroom_id": sel_doc["_id"], "faculty_id": uid}).sort("created_at", -1)
            )
            a_ids = [a["_id"] for a in raw_assigns]
            subs_map = {
                (s["assignment_id"], s["student_id"]): s
                for s in db.classroom_submissions.find({"assignment_id": {"$in": a_ids}})
            } if a_ids else {}
            for a in raw_assigns:
                u = u_map.get(a.get("student_id")) or db.users.find_one({"_id": a.get("student_id")}, {"name": 1, "email": 1}) or {}
                sub = subs_map.get((a["_id"], a.get("student_id")))
                row = {
                    "id": str(a["_id"]),
                    "task_name": a.get("task_name", ""),
                    "subject": a.get("subject", ""),
                    "deadline": a.get("deadline", ""),
                    "instructions": a.get("instructions", ""),
                    "status": a.get("status", ""),
                    "borrowed": a.get("borrowed", 0),
                    "started": a.get("started", 0),
                    "created_at": a.get("created_at", ""),
                    "student_name": u.get("name", ""),
                    "student_email": u.get("email", ""),
                    "student_id": str(a.get("student_id", "")),
                    "attachment_path": a.get("attachment_path") or "",
                    "attachment_name": a.get("attachment_name") or "",
                    "attachment_mime": a.get("attachment_mime") or "",
                    "submission_id": str(sub["_id"]) if sub else None,
                    "submission_text": (sub.get("submission_text") or "") if sub else "",
                    "submission_file_path": (sub.get("file_path") or "") if sub else "",
                    "submission_file_name": (sub.get("file_name") or "") if sub else "",
                    "submission_file_size": (sub.get("file_size") or 0) if sub else 0,
                    "submission_file_mime": (sub.get("file_mime") or "") if sub else "",
                    "submission_time": sub.get("submitted_at") if sub else None,
                    "submission_status": (sub.get("status") or "") if sub else "",
                    "submission_is_late": int(sub.get("is_late") or 0) if sub else 0,
                    "submission_grade": (sub.get("grade") or "") if sub else "",
                    "submission_feedback": (sub.get("feedback") or "") if sub else "",
                }
                classroom_assignments.append(enrich_assignment_row(row))

            assignment_reports = build_faculty_assignment_reports(db, sel_doc["_id"], uid)

            res_docs = list(db.classroom_resources.find({"classroom_id": sel_doc["_id"]}).sort("created_at", -1))
            up_ids = list({r["uploader_id"] for r in res_docs if r.get("uploader_id")})
            up_map = {u["_id"]: u.get("name", "") for u in db.users.find({"_id": {"$in": up_ids}}, {"name": 1})} if up_ids else {}
            for r in res_docs:
                rd = serialize_doc(r)
                rd["uploader_name"] = up_map.get(r.get("uploader_id"), "")
                classroom_resources.append(rd)

            unread_resources = get_unread_classroom_resources(db, sel_doc["_id"], uid)
            unread_resources_count = len(unread_resources)
            unread_resource_ids = {r["id"] for r in unread_resources}

            sel_stu_oid = to_object_id(selected_student_id)
            if sel_stu_oid:
                db.classroom_messages.update_many(
                    {
                        "classroom_id": sel_doc["_id"],
                        "faculty_id": uid,
                        "student_id": sel_stu_oid,
                        "sender_id": {"$ne": uid},
                    },
                    {"$set": {"read_by_faculty": 1}},
                )
                msgs_raw = list(
                    db.classroom_messages.find({
                        "classroom_id": sel_doc["_id"],
                        "faculty_id": uid,
                        "student_id": sel_stu_oid,
                    }).sort("created_at", 1)
                )
                m_sids = list({m["sender_id"] for m in msgs_raw if m.get("sender_id")})
                m_umap = {u["_id"]: u.get("name", "") for u in db.users.find({"_id": {"$in": m_sids}}, {"name": 1})} if m_sids else {}
                for m in msgs_raw:
                    md = serialize_doc(m)
                    md["sender_name"] = m_umap.get(m.get("sender_id"), "")
                    md["is_announcement"] = int(m.get("is_announcement") or 0)
                    md["attachment_path"] = m.get("attachment_path") or ""
                    md["attachment_name"] = m.get("attachment_name") or ""
                    md["attachment_mime"] = m.get("attachment_mime") or ""
                    classroom_messages.append(md)
    else:
        created_classrooms = []
        my_cids = [m["classroom_id"] for m in db.classroom_members.find({"student_id": uid}, {"classroom_id": 1})]
        raw_joined = list(db.classrooms.find({"_id": {"$in": my_cids}}).sort("created_at", -1)) if my_cids else []
        f_ids = list({c["faculty_id"] for c in raw_joined if c.get("faculty_id")})
        f_map = {u["_id"]: u.get("name", "") for u in db.users.find({"_id": {"$in": f_ids}}, {"name": 1})} if f_ids else {}

        joined_classrooms = []
        for c in raw_joined:
            cd = serialize_doc(c)
            cd["faculty_name"] = f_map.get(c.get("faculty_id"), "")
            cd["unread_count"] = db.classroom_messages.count_documents({
                "classroom_id": c["_id"],
                "student_id": uid,
                "sender_id": c.get("faculty_id"),
                "read_by_student": {"$in": [0, None, False]},
            })
            joined_classrooms.append(cd)

        requested_id = request.args.get("class_id", "").strip()
        selected_oid = to_object_id(requested_id)
        if not selected_oid and raw_joined:
            selected_oid = raw_joined[0]["_id"]

        sel_doc = None
        if selected_oid and selected_oid in {c["_id"] for c in raw_joined}:
            sel_doc = db.classrooms.find_one({"_id": selected_oid})

        if sel_doc:
            selected_classroom = serialize_doc(sel_doc)
            selected_classroom["faculty_name"] = f_map.get(sel_doc.get("faculty_id"), "")
            faculty_contact = {
                "id": str(sel_doc["faculty_id"]),
                "name": selected_classroom["faculty_name"],
            }

            db.classroom_messages.update_many(
                {
                    "classroom_id": sel_doc["_id"],
                    "faculty_id": sel_doc["faculty_id"],
                    "student_id": uid,
                    "sender_id": {"$ne": uid},
                },
                {"$set": {"read_by_student": 1}},
            )

            raw_assigns = list(
                db.classroom_assignments.find({"classroom_id": sel_doc["_id"], "student_id": uid}).sort("created_at", -1)
            )
            a_ids = [a["_id"] for a in raw_assigns]
            subs_map = {
                s["assignment_id"]: s
                for s in db.classroom_submissions.find({"assignment_id": {"$in": a_ids}, "student_id": uid})
            } if a_ids else {}
            for a in raw_assigns:
                sub = subs_map.get(a["_id"])
                row = {
                    "id": str(a["_id"]),
                    "task_name": a.get("task_name", ""),
                    "subject": a.get("subject", ""),
                    "deadline": a.get("deadline", ""),
                    "instructions": a.get("instructions", ""),
                    "status": a.get("status", ""),
                    "borrowed": a.get("borrowed", 0),
                    "started": a.get("started", 0),
                    "created_at": a.get("created_at", ""),
                    "attachment_path": a.get("attachment_path") or "",
                    "attachment_name": a.get("attachment_name") or "",
                    "attachment_mime": a.get("attachment_mime") or "",
                    "submission_id": str(sub["_id"]) if sub else None,
                    "submission_text": (sub.get("submission_text") or "") if sub else "",
                    "submission_file_path": (sub.get("file_path") or "") if sub else "",
                    "submission_file_name": (sub.get("file_name") or "") if sub else "",
                    "submission_file_size": (sub.get("file_size") or 0) if sub else 0,
                    "submission_file_mime": (sub.get("file_mime") or "") if sub else "",
                    "submission_time": sub.get("submitted_at") if sub else None,
                    "submission_status": (sub.get("status") or "") if sub else "",
                    "submission_is_late": int(sub.get("is_late") or 0) if sub else 0,
                    "submission_grade": (sub.get("grade") or "") if sub else "",
                    "submission_feedback": (sub.get("feedback") or "") if sub else "",
                }
                classroom_assignments.append(enrich_assignment_row(row))

            res_docs = list(db.classroom_resources.find({"classroom_id": sel_doc["_id"]}).sort("created_at", -1))
            up_ids = list({r["uploader_id"] for r in res_docs if r.get("uploader_id")})
            up_map = {u["_id"]: u.get("name", "") for u in db.users.find({"_id": {"$in": up_ids}}, {"name": 1})} if up_ids else {}
            for r in res_docs:
                rd = serialize_doc(r)
                rd["uploader_name"] = up_map.get(r.get("uploader_id"), "")
                classroom_resources.append(rd)

            unread_resources = get_unread_classroom_resources(db, sel_doc["_id"], uid)
            unread_resources_count = len(unread_resources)
            unread_resource_ids = {r["id"] for r in unread_resources}

            msgs_raw = list(
                db.classroom_messages.find({
                    "classroom_id": sel_doc["_id"],
                    "faculty_id": sel_doc["faculty_id"],
                    "student_id": uid,
                }).sort("created_at", 1)
            )
            m_sids = list({m["sender_id"] for m in msgs_raw if m.get("sender_id")})
            m_umap = {u["_id"]: u.get("name", "") for u in db.users.find({"_id": {"$in": m_sids}}, {"name": 1})} if m_sids else {}
            for m in msgs_raw:
                md = serialize_doc(m)
                md["sender_name"] = m_umap.get(m.get("sender_id"), "")
                md["is_announcement"] = int(m.get("is_announcement") or 0)
                md["attachment_path"] = m.get("attachment_path") or ""
                md["attachment_name"] = m.get("attachment_name") or ""
                md["attachment_mime"] = m.get("attachment_mime") or ""
                classroom_messages.append(md)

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

    uid = to_object_id(session["user_id"])
    classroom_id_raw = request.form.get("classroom_id", "").strip()
    student_email = request.form.get("student_email", "").strip().lower()
    c_oid = to_object_id(classroom_id_raw)

    if not c_oid or not student_email:
        flash("Please choose a classroom and enter a student email.", "warning")
        return redirect(url_for("classrooms"))

    db = get_db()
    classroom = db.classrooms.find_one({"_id": c_oid, "faculty_id": uid}, {"class_name": 1})
    if not classroom:
        flash("Classroom not found.", "danger")
        return redirect(url_for("classrooms"))

    student = db.users.find_one(
        {"email": {"$regex": f"^{re.escape(student_email)}$", "$options": "i"}},
        {"name": 1, "user_type": 1},
    )
    if not student:
        flash("No user found with that email.", "danger")
        return redirect(url_for("classrooms", class_id=str(c_oid)))

    if student.get("user_type") != "student":
        flash("Only student accounts can be enrolled.", "warning")
        return redirect(url_for("classrooms", class_id=str(c_oid)))

    existing = db.classroom_members.find_one({"classroom_id": c_oid, "student_id": student["_id"]}, {"_id": 1})
    if existing:
        flash(f"{student['name']} is already enrolled.", "info")
        return redirect(url_for("classrooms", class_id=str(c_oid)))

    db.classroom_members.insert_one({
        "classroom_id": c_oid,
        "student_id": student["_id"],
        "joined_at": now_str(),
        "last_viewed_resources_at": None,
    })
    flash(f"{student['name']} enrolled successfully.", "success")
    return redirect(url_for("classrooms", class_id=str(c_oid), student_id=str(student["_id"])))


@router.route("/classrooms/assign-task", methods=["POST"])
@login_required
def classroom_assign_task():
    if session.get("user_type") != "faculty":
        flash("Only faculty can assign classroom tasks.", "danger")
        return redirect(url_for("classrooms"))

    uid = to_object_id(session["user_id"])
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

    c_oid = to_object_id(classroom_id_raw)
    if not c_oid or not all([task_name, deadline]):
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

    db = get_db()
    classroom = db.classrooms.find_one({"_id": c_oid, "faculty_id": uid}, {"class_name": 1})
    if not classroom:
        flash("Classroom not found.", "danger")
        return redirect(url_for("classrooms"))

    member_ids = [
        row["student_id"]
        for row in db.classroom_members.find({"classroom_id": c_oid}, {"student_id": 1})
        if row.get("student_id")
    ]
    if not member_ids:
        flash("No enrolled students found in this classroom.", "warning")
        return redirect(url_for("classrooms", class_id=str(c_oid)))

    if target_student_raw == "all":
        targets = member_ids
    else:
        t_oid = to_object_id(target_student_raw)
        if t_oid and t_oid in member_ids:
            targets = [t_oid]
        else:
            flash("Invalid student selected for assignment.", "danger")
            return redirect(url_for("classrooms", class_id=str(c_oid)))

    ts = now_str()
    docs = [
        {
            "classroom_id": c_oid,
            "faculty_id": uid,
            "student_id": sid,
            "task_name": task_name,
            "subject": subject,
            "deadline": deadline,
            "instructions": instructions,
            "status": "Assigned",
            "borrowed": 0,
            "started": 0,
            "borrowed_task_id": None,
            "attachment_path": attachment_path,
            "attachment_name": attachment_name,
            "attachment_mime": attachment_mime,
            "created_at": ts,
        }
        for sid in targets
    ]
    db.classroom_assignments.insert_many(docs)

    if len(targets) == 1:
        flash("Task assigned to selected student.", "success")
        return redirect(url_for("classrooms", class_id=str(c_oid), student_id=str(targets[0])))

    flash(f"Task assigned to {len(targets)} students.", "success")
    return redirect(url_for("classrooms", class_id=str(c_oid)))


@router.route("/classrooms/chat/send", methods=["POST"])
@login_required
def classroom_send_message():
    uid = to_object_id(session["user_id"])
    user_type = session.get("user_type", "student")
    classroom_id_raw = request.form.get("classroom_id", "").strip()
    message = request.form.get("message", "").strip()
    recipient_raw = request.form.get("recipient_student_id", "").strip()
    attachment = request.files.get("attachment")

    c_oid = to_object_id(classroom_id_raw)
    if not c_oid or (not message and not (attachment and attachment.filename)):
        flash("Please choose a classroom and enter a message or attachment.", "warning")
        return redirect(url_for("classrooms"))

    db = get_db()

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

    ts = now_str()
    if user_type == "faculty":
        classroom = db.classrooms.find_one({"_id": c_oid, "faculty_id": uid}, {"faculty_id": 1})
        if not classroom:
            flash("Classroom not found.", "danger")
            return redirect(url_for("classrooms"))

        if recipient_raw == "all":
            targets = [
                r["student_id"]
                for r in db.classroom_members.find({"classroom_id": c_oid}, {"student_id": 1})
                if r.get("student_id")
            ]
            if not targets:
                flash("No enrolled students to send message.", "warning")
                return redirect(url_for("classrooms", class_id=str(c_oid)))
        else:
            target_oid = to_object_id(recipient_raw)
            if not target_oid:
                flash("Select a student or choose 'All' to broadcast.", "warning")
                return redirect(url_for("classrooms", class_id=str(c_oid)))
            member = db.classroom_members.find_one({"classroom_id": c_oid, "student_id": target_oid}, {"_id": 1})
            if not member:
                flash("Student is not part of this classroom.", "danger")
                return redirect(url_for("classrooms", class_id=str(c_oid)))
            targets = [target_oid]

        is_ann = 1 if recipient_raw == "all" else 0
        db.classroom_messages.insert_many([
            {
                "classroom_id": c_oid,
                "faculty_id": uid,
                "student_id": sid,
                "sender_id": uid,
                "message": message,
                "is_announcement": is_ann,
                "read_by_faculty": 1,
                "read_by_student": 0,
                "attachment_path": attachment_path,
                "attachment_name": attachment_name,
                "attachment_mime": attachment_mime,
                "created_at": ts,
            }
            for sid in targets
        ])
    else:
        classroom = db.classrooms.find_one({"_id": c_oid}, {"faculty_id": 1})
        is_member = db.classroom_members.find_one({"classroom_id": c_oid, "student_id": uid}, {"_id": 1})
        if not classroom or not is_member:
            flash("Classroom not found.", "danger")
            return redirect(url_for("classrooms"))

        db.classroom_messages.insert_one({
            "classroom_id": c_oid,
            "faculty_id": classroom["faculty_id"],
            "student_id": uid,
            "sender_id": uid,
            "message": message,
            "is_announcement": 0,
            "read_by_faculty": 0,
            "read_by_student": 1,
            "attachment_path": attachment_path,
            "attachment_name": attachment_name,
            "attachment_mime": attachment_mime,
            "created_at": ts,
        })

    if user_type == "faculty":
        if recipient_raw == "all":
            flash("Announcement published to all enrolled students.", "success")
            return redirect(url_for("classrooms", class_id=str(c_oid), tab="tab-comms"))
        if to_object_id(recipient_raw):
            return redirect(url_for("classrooms", class_id=str(c_oid), student_id=recipient_raw))
        return redirect(url_for("classrooms", class_id=str(c_oid)))

    return redirect(url_for("classrooms", class_id=str(c_oid)))


@router.route("/classrooms/assignments/<assignment_id>/borrow", methods=["POST"])
@login_required
def borrow_classroom_assignment(assignment_id):
    if session.get("user_type") != "student":
        flash("Only students can borrow assignments.", "danger")
        return redirect(url_for("classrooms"))

    uid = to_object_id(session["user_id"])
    a_oid = to_object_id(assignment_id)
    db = get_db()
    assignment = db.classroom_assignments.find_one({"_id": a_oid, "student_id": uid}) if a_oid else None
    is_member = (
        db.classroom_members.find_one({"classroom_id": assignment["classroom_id"], "student_id": uid}, {"_id": 1})
        if assignment else None
    )

    if not assignment or not is_member:
        flash("Assignment not found.", "danger")
        return redirect(url_for("classrooms"))

    if int(assignment.get("borrowed") or 0) == 1 and assignment.get("borrowed_task_id"):
        flash("Assignment already borrowed into your tasks.", "info")
        return redirect(url_for("classrooms", class_id=str(assignment["classroom_id"])))

    inserted = db.tasks.insert_one({
        "user_id": uid,
        "task_name": assignment["task_name"],
        "subject": assignment["subject"],
        "deadline": assignment["deadline"],
        "status": "Pending",
        "attachment_path": assignment.get("attachment_path") or "",
        "attachment_name": assignment.get("attachment_name") or "",
        "attachment_mime": assignment.get("attachment_mime") or "",
        "completed_at": "",
        "created_at": now_str(),
    })
    db.classroom_assignments.update_one(
        {"_id": a_oid},
        {"$set": {"borrowed": 1, "borrowed_task_id": inserted.inserted_id}},
    )

    flash("Assignment borrowed to your task list.", "success")
    return redirect(url_for("classrooms", class_id=str(assignment["classroom_id"])))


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


@router.route("/classrooms/<class_id>/delete", methods=["POST"])
@login_required
def delete_classroom(class_id):
    if session.get("user_type") != "faculty":
        flash("Only faculty can delete classrooms.", "danger")
        return redirect(url_for("classrooms"))
    uid = to_object_id(session["user_id"])
    c_oid = to_object_id(class_id)
    db = get_db()
    classroom = db.classrooms.find_one({"_id": c_oid, "faculty_id": uid}, {"class_name": 1}) if c_oid else None
    if not classroom:
        flash("Classroom not found or not owned by you.", "danger")
        return redirect(url_for("classrooms"))

    confirm_name = (request.form.get("confirm_name") or "").strip()
    expected_name = (classroom.get("class_name") or "").strip()
    if not confirm_name or confirm_name != expected_name:
        flash("Classroom name confirmation did not match. Deletion cancelled.", "warning")
        return redirect(url_for("classrooms", class_id=str(c_oid)))

    from classroom_app.services.settings_service import delete_classroom_cascade

    delete_classroom_cascade(db, c_oid, uid, resolve_upload_folder())
    flash("Classroom and its data deleted.", "info")
    return redirect(url_for("classrooms"))


@router.route("/classrooms/<class_id>/students/<student_id>/remove", methods=["POST"])
@login_required
def remove_student_from_classroom(class_id, student_id):
    if session.get("user_type") != "faculty":
        flash("Only faculty members have permission to remove students from classrooms.", "danger")
        return redirect(url_for("classrooms", class_id=class_id))

    uid = to_object_id(session["user_id"])
    c_oid = to_object_id(class_id)
    s_oid = to_object_id(student_id)
    db = get_db()

    classroom = db.classrooms.find_one({"_id": c_oid, "faculty_id": uid}, {"class_name": 1}) if c_oid else None
    if not classroom:
        flash("Classroom not found or you do not have permission to manage this classroom.", "danger")
        return redirect(url_for("classrooms"))

    member = db.classroom_members.find_one({"classroom_id": c_oid, "student_id": s_oid}) if s_oid else None
    student = db.users.find_one({"_id": s_oid}, {"name": 1, "email": 1}) if member else None
    if not student:
        flash("The selected student is not enrolled in this classroom.", "warning")
        return redirect(request.referrer or url_for("classrooms", class_id=str(c_oid)))

    db.classroom_members.delete_many({"classroom_id": c_oid, "student_id": s_oid})
    db.classroom_assignments.delete_many({"classroom_id": c_oid, "student_id": s_oid})
    db.classroom_messages.delete_many({"classroom_id": c_oid, "student_id": s_oid})

    flash(f'Student "{student["name"]}" ({student["email"]}) has been successfully removed from "{classroom["class_name"]}".', "success")
    return redirect(request.referrer or url_for("classrooms", class_id=str(c_oid)))


@router.route("/classrooms/<class_id>/resources/upload", methods=["POST"])
@login_required
def upload_classroom_resource(class_id):
    if session.get("user_type") != "faculty":
        flash("Only faculty members can upload study materials.", "danger")
        return redirect(url_for("classrooms", class_id=class_id))

    uid = to_object_id(session["user_id"])
    c_oid = to_object_id(class_id)
    db = get_db()
    classroom = db.classrooms.find_one({"_id": c_oid, "faculty_id": uid}, {"class_name": 1}) if c_oid else None

    if not classroom:
        flash("Classroom not found or you do not have permission to upload materials.", "danger")
        return redirect(url_for("classrooms"))

    title = request.form.get("title", "").strip()
    description = request.form.get("description", "").strip()
    resource_type_input = request.form.get("resource_type", "file").strip().lower()
    external_url = request.form.get("external_url", "").strip()

    if not title:
        flash("Please provide a title for the study material.", "warning")
        return redirect(url_for("classrooms", class_id=str(c_oid), tab="tab-resources"))

    file_path = ""
    file_name = ""
    file_size = 0
    file_mime = ""
    resource_type = "file"

    if resource_type_input == "link":
        if not external_url:
            flash("Please provide a valid web link or URL.", "warning")
            return redirect(url_for("classrooms", class_id=str(c_oid), tab="tab-resources"))
        if not (external_url.startswith("http://") or external_url.startswith("https://")):
            external_url = "https://" + external_url
        resource_type = "link"
    else:
        file = request.files.get("resource_file")
        if not file or not file.filename:
            flash("Please select a file to upload.", "warning")
            return redirect(url_for("classrooms", class_id=str(c_oid), tab="tab-resources"))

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

    db.classroom_resources.insert_one({
        "classroom_id": c_oid,
        "uploader_id": uid,
        "title": title,
        "description": description,
        "resource_type": resource_type,
        "file_path": file_path,
        "file_name": file_name,
        "file_size": file_size,
        "file_mime": file_mime,
        "external_url": external_url,
        "created_at": now_str(),
    })

    flash(f'Study material "{title}" uploaded successfully! 📚', "success")
    return redirect(url_for("classrooms", class_id=str(c_oid), tab="tab-resources"))


def _check_classroom_resource_access(db, resource_id, uid, user_type):
    r_oid = to_object_id(resource_id)
    u_oid = to_object_id(uid)
    resource = db.classroom_resources.find_one({"_id": r_oid}) if r_oid else None
    if not resource:
        return None, False
    classroom_oid = resource.get("classroom_id")
    if user_type == "faculty":
        has_access = bool(db.classrooms.find_one({"_id": classroom_oid, "faculty_id": u_oid}, {"_id": 1}))
    else:
        has_access = bool(db.classroom_members.find_one({"classroom_id": classroom_oid, "student_id": u_oid}, {"_id": 1}))
    return serialize_doc(resource), has_access


@router.route("/classrooms/resources/<resource_id>/download")
@login_required
def download_classroom_resource(resource_id):
    uid = session["user_id"]
    user_type = session.get("user_type", "student")
    db = get_db()
    resource, has_access = _check_classroom_resource_access(db, resource_id, uid, user_type)
    if resource and has_access:
        mark_classroom_resources_viewed(db, resource["classroom_id"], uid, resource_id=resource_id)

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


@router.route("/classrooms/resources/<resource_id>/preview")
@login_required
def preview_classroom_resource(resource_id):
    uid = session["user_id"]
    user_type = session.get("user_type", "student")
    db = get_db()
    resource, has_access = _check_classroom_resource_access(db, resource_id, uid, user_type)
    if resource and has_access:
        mark_classroom_resources_viewed(db, resource["classroom_id"], uid, resource_id=resource_id)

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


@router.route("/classrooms/resources/<resource_id>/viewer")
@login_required
def view_classroom_resource(resource_id):
    uid = session["user_id"]
    user_type = session.get("user_type", "student")
    db = get_db()
    resource, has_access = _check_classroom_resource_access(db, resource_id, uid, user_type)
    if resource and has_access:
        mark_classroom_resources_viewed(db, resource["classroom_id"], uid, resource_id=resource_id)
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


@router.route("/classrooms/resources/<resource_id>/raw")
@login_required
def preview_classroom_resource_raw(resource_id):
    uid = session["user_id"]
    user_type = session.get("user_type", "student")
    db = get_db()
    resource, has_access = _check_classroom_resource_access(db, resource_id, uid, user_type)
    if resource and has_access:
        mark_classroom_resources_viewed(db, resource["classroom_id"], uid, resource_id=resource_id)
    if not resource:
        abort(404)
    if not has_access:
        abort(403)

    directory, filename, _ = safe_attachment_file(resource["file_path"])
    return send_from_directory(directory, filename, as_attachment=False)


@router.route("/classrooms/resources/<resource_id>/delete", methods=["POST"])
@login_required
def delete_classroom_resource(resource_id):
    if session.get("user_type") != "faculty":
        flash("Only faculty members can delete study materials.", "danger")
        return redirect(url_for("classrooms"))

    uid = to_object_id(session["user_id"])
    r_oid = to_object_id(resource_id)
    db = get_db()
    resource = db.classroom_resources.find_one({"_id": r_oid}) if r_oid else None
    cls_doc = (
        db.classrooms.find_one({"_id": resource.get("classroom_id"), "faculty_id": uid}, {"_id": 1})
        if resource else None
    )

    if not resource or not cls_doc:
        flash("Resource not found or you do not have permission to delete it.", "danger")
        return redirect(url_for("classrooms"))

    classroom_id = str(resource["classroom_id"])
    filepath = resource.get("file_path") or ""
    if filepath:
        fpath = os.path.join(resolve_upload_folder(), filepath)
        try:
            if os.path.exists(fpath):
                os.remove(fpath)
        except Exception:
            pass

    db.resource_views.delete_many({"resource_id": r_oid})
    db.classroom_resources.delete_one({"_id": r_oid})

    flash("Study material removed.", "info")
    return redirect(url_for("classrooms", class_id=classroom_id, tab="tab-resources"))


@router.route("/api/classroom/<string:class_code>/resources/mark-viewed", methods=["POST"])
@login_required
def api_mark_classroom_resources_viewed(class_code):
    """Mark one or all resources in a classroom as viewed."""
    uid = to_object_id(session["user_id"])
    user_type = session.get("user_type", "student")
    code = (class_code or "").strip().upper()
    db = get_db()
    classroom = db.classrooms.find_one({"class_code": {"$regex": f"^{re.escape(code)}$", "$options": "i"}}, {"faculty_id": 1})
    if not classroom:
        return jsonify({"ok": False, "error": "Classroom not found"}), 404

    if user_type == "faculty":
        if classroom.get("faculty_id") != uid:
            return jsonify({"ok": False, "error": "Unauthorized"}), 403
    else:
        member = db.classroom_members.find_one({"classroom_id": classroom["_id"], "student_id": uid}, {"_id": 1})
        if not member:
            return jsonify({"ok": False, "error": "Not enrolled in this classroom"}), 403

    data = request.get_json(silent=True) or {}
    raw_rid = data.get("resource_id")
    resource_id = to_object_id(raw_rid) if raw_rid else None

    marked = mark_classroom_resources_viewed(db, classroom["_id"], uid, resource_id=resource_id)
    remaining = get_unread_classroom_resources(db, classroom["_id"], uid)
    return jsonify({
        "ok": True,
        "marked": marked,
        "unread_count": len(remaining),
    })


@router.route("/classrooms/assignments/<assignment_id>/play", methods=["POST"])
@login_required
def play_classroom_assignment(assignment_id):
    if session.get("user_type") != "student":
        flash("Only students can start classroom assignments.", "danger")
        return redirect(url_for("classrooms"))

    uid = to_object_id(session["user_id"])
    a_oid = to_object_id(assignment_id)
    db = get_db()
    assignment = db.classroom_assignments.find_one({"_id": a_oid, "student_id": uid}) if a_oid else None
    is_member = (
        db.classroom_members.find_one({"classroom_id": assignment["classroom_id"], "student_id": uid}, {"_id": 1})
        if assignment else None
    )

    if not assignment or not is_member:
        flash("Assignment not found.", "danger")
        return redirect(url_for("classrooms"))

    db.classroom_assignments.update_one({"_id": a_oid}, {"$set": {"started": 1, "status": "In Progress"}})
    if assignment.get("borrowed_task_id"):
        db.tasks.update_one({"_id": assignment["borrowed_task_id"], "user_id": uid}, {"$set": {"status": "Pending"}})

    flash("Assignment opened. Keep going!", "success")
    return redirect(url_for("classrooms", class_id=str(assignment["classroom_id"])))


@router.route("/classrooms/assignments/<assignment_id>/complete", methods=["POST"])
@login_required
def complete_classroom_assignment(assignment_id):
    if session.get("user_type") != "student":
        flash("Only students can complete classroom assignments.", "danger")
        return redirect(url_for("classrooms"))

    uid = to_object_id(session["user_id"])
    a_oid = to_object_id(assignment_id)
    db = get_db()
    assignment = db.classroom_assignments.find_one({"_id": a_oid, "student_id": uid}) if a_oid else None
    is_member = (
        db.classroom_members.find_one({"classroom_id": assignment["classroom_id"], "student_id": uid}, {"_id": 1})
        if assignment else None
    )

    if not assignment or not is_member:
        flash("Assignment not found.", "danger")
        return redirect(url_for("classrooms"))

    db.classroom_assignments.update_one({"_id": a_oid}, {"$set": {"status": "Completed", "started": 1}})
    if assignment.get("borrowed_task_id"):
        db.tasks.update_one(
            {"_id": assignment["borrowed_task_id"], "user_id": uid},
            {"$set": {"status": "Completed", "completed_at": now_str()}},
        )

    flash("Classroom assignment marked as completed.", "success")
    return redirect(url_for("classrooms", class_id=str(assignment["classroom_id"])))


@router.route("/classrooms/assignments/<assignment_id>/edit", methods=["POST"])
@login_required
def edit_classroom_assignment(assignment_id):
    if session.get("user_type") != "faculty":
        flash("Only faculty can edit assignments.", "danger")
        return redirect(url_for("classrooms"))

    uid = to_object_id(session["user_id"])
    a_oid = to_object_id(assignment_id)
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

    db = get_db()
    assignment = db.classroom_assignments.find_one({"_id": a_oid, "faculty_id": uid}) if a_oid else None
    if not assignment:
        flash("Assignment not found.", "danger")
        return redirect(url_for("classrooms"))

    db.classroom_assignments.update_one(
        {"_id": a_oid, "faculty_id": uid},
        {"$set": {"task_name": task_name, "subject": subject, "deadline": deadline, "instructions": instructions}},
    )
    flash("Classroom assignment updated.", "success")
    return redirect(url_for("classrooms", class_id=str(assignment["classroom_id"]), student_id=str(assignment["student_id"])))


@router.route("/classrooms/assignments/<assignment_id>/submit", methods=["POST"])
@login_required
def submit_classroom_assignment(assignment_id):
    if session.get("user_type") != "student":
        flash("Only students can submit assignments.", "danger")
        return redirect(url_for("classrooms"))

    uid = to_object_id(session["user_id"])
    a_oid = to_object_id(assignment_id)
    db = get_db()
    assignment = db.classroom_assignments.find_one({"_id": a_oid, "student_id": uid}) if a_oid else None
    is_member = (
        db.classroom_members.find_one({"classroom_id": assignment["classroom_id"], "student_id": uid}, {"_id": 1})
        if assignment else None
    )

    if not assignment or not is_member:
        flash("Assignment not found or unauthorized.", "danger")
        return redirect(url_for("classrooms"))

    submission_text = request.form.get("submission_text", "").strip()
    submission_file = request.files.get("submission_file")

    existing_sub = db.classroom_submissions.find_one({"assignment_id": a_oid, "student_id": uid})

    file_path = existing_sub.get("file_path", "") if existing_sub else ""
    file_name = existing_sub.get("file_name", "") if existing_sub else ""
    file_size = existing_sub.get("file_size", 0) if existing_sub else 0
    file_mime = existing_sub.get("file_mime", "") if existing_sub else ""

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
        flash("Please provide either a text response or upload a file for your submission.", "warning")
        return redirect(url_for("classrooms", class_id=str(assignment["classroom_id"]), tab="tab-student-tasks"))

    now_ts = now_str()
    late_flag = 1 if is_submission_late(now_ts, assignment.get("deadline")) else 0
    sub_status = "Submitted Late" if late_flag else "Submitted"

    if existing_sub:
        db.classroom_submissions.update_one(
            {"_id": existing_sub["_id"]},
            {
                "$set": {
                    "submission_text": submission_text,
                    "file_path": file_path,
                    "file_name": file_name,
                    "file_size": file_size,
                    "file_mime": file_mime,
                    "submitted_at": now_ts,
                    "status": sub_status,
                    "is_late": late_flag,
                }
            },
        )
    else:
        db.classroom_submissions.insert_one({
            "assignment_id": a_oid,
            "classroom_id": assignment["classroom_id"],
            "student_id": uid,
            "submission_text": submission_text,
            "file_path": file_path,
            "file_name": file_name,
            "file_size": file_size,
            "file_mime": file_mime,
            "submitted_at": now_ts,
            "status": sub_status,
            "grade": "",
            "feedback": "",
            "graded_at": None,
            "is_late": late_flag,
        })

    db.classroom_assignments.update_one({"_id": a_oid}, {"$set": {"status": sub_status, "started": 1}})
    if assignment.get("borrowed_task_id"):
        db.tasks.update_one(
            {"_id": assignment["borrowed_task_id"], "user_id": uid},
            {"$set": {"status": "Completed", "completed_at": now_ts}},
        )

    flash(f'Work for "{assignment["task_name"]}" submitted successfully! 🚀', "success")
    return redirect(url_for("classrooms", class_id=str(assignment["classroom_id"]), tab="tab-student-tasks"))


def _serve_submission_file(submission_id, as_attachment):
    uid = to_object_id(session["user_id"])
    user_type = session.get("user_type", "student")
    s_oid = to_object_id(submission_id)
    db = get_db()
    submission = db.classroom_submissions.find_one({"_id": s_oid}) if s_oid else None
    cls_doc = db.classrooms.find_one({"_id": submission.get("classroom_id")}, {"faculty_id": 1}) if submission else None

    if not submission or not cls_doc:
        flash("Submission not found.", "danger")
        return redirect(url_for("classrooms"))

    has_access = (user_type == "faculty" and cls_doc.get("faculty_id") == uid) or (
        user_type == "student" and submission.get("student_id") == uid
    )
    if not has_access:
        flash("You do not have permission to access this submission.", "danger")
        return redirect(url_for("classrooms"))

    upload_folder = resolve_upload_folder()
    filepath = submission.get("file_path") or ""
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
        return redirect(url_for("classrooms", class_id=str(submission["classroom_id"])))

    if as_attachment:
        return send_from_directory(directory, filename, as_attachment=True, download_name=submission.get("file_name") or filename)
    return send_from_directory(directory, filename, as_attachment=False, mimetype=submission.get("file_mime") or None)


@router.route("/classrooms/submissions/<submission_id>/download")
@login_required
def download_classroom_submission(submission_id):
    return _serve_submission_file(submission_id, as_attachment=True)


@router.route("/classrooms/submissions/<submission_id>/preview")
@login_required
def preview_classroom_submission(submission_id):
    return _serve_submission_file(submission_id, as_attachment=False)


@router.route("/classrooms/submissions/<submission_id>/grade", methods=["POST"])
@login_required
def grade_classroom_submission(submission_id):
    if session.get("user_type") != "faculty":
        flash("Only faculty can grade submissions.", "danger")
        return redirect(url_for("classrooms"))

    uid = to_object_id(session["user_id"])
    s_oid = to_object_id(submission_id)
    grade = request.form.get("grade", "").strip()
    feedback = request.form.get("feedback", "").strip()
    status_input = request.form.get("status", "Reviewed").strip()

    db = get_db()
    submission = db.classroom_submissions.find_one({"_id": s_oid}) if s_oid else None
    cls_doc = db.classrooms.find_one({"_id": submission.get("classroom_id")}, {"faculty_id": 1}) if submission else None

    if not submission or not cls_doc or cls_doc.get("faculty_id") != uid:
        flash("Submission not found or unauthorized.", "danger")
        return redirect(url_for("classrooms"))

    db.classroom_submissions.update_one(
        {"_id": s_oid},
        {"$set": {"grade": grade, "feedback": feedback, "status": status_input, "graded_at": now_str()}},
    )
    db.classroom_assignments.update_one(
        {"_id": submission["assignment_id"]},
        {"$set": {"status": status_input}},
    )

    flash("Submission evaluation and feedback saved! ✨", "success")
    return redirect(url_for("classrooms", class_id=str(submission["classroom_id"]), tab="tab-tasks"))


@router.route("/classrooms/assignments/<assignment_id>/delete", methods=["POST"])
@login_required
def delete_classroom_assignment(assignment_id):
    if session.get("user_type") != "faculty":
        flash("Only faculty can delete assignments.", "danger")
        return redirect(url_for("classrooms"))

    uid = to_object_id(session["user_id"])
    a_oid = to_object_id(assignment_id)
    db = get_db()
    assignment = db.classroom_assignments.find_one({"_id": a_oid, "faculty_id": uid}) if a_oid else None

    if not assignment:
        flash("Assignment not found.", "danger")
        return redirect(url_for("classrooms"))

    upload_folder = resolve_upload_folder()
    if assignment.get("attachment_path"):
        fpath = os.path.join(upload_folder, assignment["attachment_path"])
        try:
            if os.path.exists(fpath):
                os.remove(fpath)
        except Exception:
            pass

    for s in db.classroom_submissions.find({"assignment_id": a_oid}, {"file_path": 1}):
        if s.get("file_path"):
            fpath = os.path.join(upload_folder, s["file_path"])
            try:
                if os.path.exists(fpath):
                    os.remove(fpath)
            except Exception:
                pass

    db.classroom_submissions.delete_many({"assignment_id": a_oid})
    db.classroom_assignments.delete_one({"_id": a_oid, "faculty_id": uid})
    flash("Classroom assignment deleted.", "info")
    return redirect(url_for("classrooms", class_id=str(assignment["classroom_id"]), student_id=str(assignment["student_id"])))
