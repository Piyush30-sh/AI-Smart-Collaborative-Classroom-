"""Classroom code generation, assignment status reporting, resource views, and revision note helpers."""

import re
import secrets
import string
from datetime import date, datetime
from typing import Optional

from classroom_app.utils.mongo_helpers import serialize_doc, serialize_list, to_object_id


def generate_class_code(class_name: str) -> str:
    """Create a simple classroom code from a class name."""
    letters = re.sub(r"[^A-Za-z]", "", (class_name or "").upper())
    digits = re.sub(r"[^0-9]", "", (class_name or ""))

    if letters and digits:
        return (letters[:3] + digits[:3]).upper()[:6]
    if letters:
        return (letters[:6]).upper()

    return "CLASS" + "".join(secrets.choice(string.digits) for _ in range(3))


def generate_unique_class_code(class_name: str, db, max_attempts: int = 8) -> str:
    """Generate a short, human-friendly class code and ensure it is unique in MongoDB."""
    base = generate_class_code(class_name) or "CLASS"
    norm_name = re.sub(r"[^A-Z0-9]", "", (class_name or "").upper())
    charset = string.ascii_uppercase + string.digits

    for attempt in range(max_attempts):
        if attempt == 0:
            candidate = base[:8]
        else:
            suffix = "".join(secrets.choice(charset) for _ in range(3))
            candidate = (base[:5] + suffix).upper()[:8]

        exists = db.classrooms.find_one({"class_code": candidate}, {"_id": 1})
        cand_norm = re.sub(r"[^A-Z0-9]", "", candidate.upper())
        if not exists and cand_norm != norm_name:
            return candidate

    while True:
        candidate = "C" + secrets.token_hex(3).upper()
        cand_norm = re.sub(r"[^A-Z0-9]", "", candidate.upper())
        exists = db.classrooms.find_one({"class_code": candidate}, {"_id": 1})
        if not exists and cand_norm != norm_name:
            return candidate


def check_revision_note_access(db, note_id, uid):
    """
    Check if a user can access a revision note.
    Access granted if:
    1. User is the uploader of the note
    2. Note is linked to a classroom and user is enrolled student or classroom faculty
    """
    note_oid = to_object_id(note_id)
    uid_oid = to_object_id(uid)
    if not note_oid or not uid_oid:
        return False, None

    note_doc = db.revision_notes.find_one({"_id": note_oid})
    if not note_doc:
        return False, None

    uploader = db.users.find_one({"_id": note_doc.get("uploader_id")}, {"name": 1, "user_type": 1})
    classroom = (
        db.classrooms.find_one({"_id": note_doc.get("classroom_id")}, {"class_name": 1, "faculty_id": 1})
        if note_doc.get("classroom_id")
        else None
    )

    note = serialize_doc(note_doc)
    note["uploader_name"] = uploader.get("name", "") if uploader else ""
    note["uploader_user_type"] = uploader.get("user_type", "") if uploader else ""
    note["class_name"] = classroom.get("class_name", "") if classroom else None
    note["class_faculty_id"] = str(classroom["faculty_id"]) if classroom and classroom.get("faculty_id") else None

    if note_doc.get("uploader_id") == uid_oid:
        return True, note
    if note_doc.get("classroom_id"):
        c_oid = note_doc["classroom_id"]
        if classroom and classroom.get("faculty_id") == uid_oid:
            return True, note
        is_member = db.classroom_members.find_one(
            {"classroom_id": c_oid, "student_id": uid_oid}, {"_id": 1}
        )
        if is_member:
            return True, note
    return False, None


def _parse_dt_flexible(raw_val) -> Optional[datetime]:
    """Parse TIMESTAMP or YYYY-MM-DD strings into a datetime."""
    if not raw_val:
        return None
    if isinstance(raw_val, datetime):
        return raw_val
    if isinstance(raw_val, date):
        return datetime(raw_val.year, raw_val.month, raw_val.day)
    raw = str(raw_val).strip()
    if not raw:
        return None
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%d"):
        try:
            return datetime.strptime(raw[:19], fmt)
        except ValueError:
            continue
    try:
        return datetime.fromisoformat(raw[:19].replace(" ", "T"))
    except Exception:
        return None


def format_display_datetime(raw_val) -> str:
    """Format timestamp like '28 Dec 2026, 10:30 PM'."""
    dt = _parse_dt_flexible(raw_val)
    if not dt:
        return str(raw_val or "").strip()
    return f"{dt.day} {dt.strftime('%b %Y, %I:%M %p')}"


def is_deadline_passed(deadline_val, now_dt: Optional[datetime] = None) -> bool:
    """Return True if the assignment deadline has already passed."""
    if not deadline_val:
        return False
    now_dt = now_dt or datetime.now()
    raw = str(deadline_val).strip()
    dl_dt = _parse_dt_flexible(raw)
    if not dl_dt:
        return False
    if len(raw) <= 10:
        return now_dt.date() > dl_dt.date()
    return now_dt > dl_dt


def is_submission_late(submitted_at_val, deadline_val, is_late_flag: int = 0) -> bool:
    """Return True when a submission timestamp falls after the due date/time."""
    if int(is_late_flag or 0) == 1:
        return True
    if not submitted_at_val or not deadline_val:
        return False
    sub_dt = _parse_dt_flexible(submitted_at_val)
    raw_dl = str(deadline_val).strip()
    dl_dt = _parse_dt_flexible(raw_dl)
    if not sub_dt or not dl_dt:
        return False
    if len(raw_dl) <= 10:
        return sub_dt.date() > dl_dt.date()
    return sub_dt > dl_dt


def enrich_assignment_row(row, now_dt: Optional[datetime] = None) -> dict:
    """Convert a DB assignment+submission row into a dict with resolved live submission badges."""
    item = dict(row)
    now_dt = now_dt or datetime.now()
    sub_id = item.get("submission_id")
    sub_time = item.get("submission_time")
    sub_status = (item.get("submission_status") or "").strip()
    assign_status = (item.get("status") or "").strip()

    has_submission = bool(sub_id) or assign_status in ("Submitted", "Submitted Late", "Reviewed", "Completed")
    late = False
    if has_submission:
        late = (
            sub_status == "Submitted Late"
            or assign_status == "Submitted Late"
            or is_submission_late(sub_time, item.get("deadline"), item.get("submission_is_late", 0))
        )

    overdue = (not has_submission) and is_deadline_passed(item.get("deadline"), now_dt=now_dt)

    if has_submission:
        resolved = "Submitted Late" if late else "Submitted"
    elif overdue:
        resolved = "Missed / Overdue"
    elif assign_status == "In Progress":
        resolved = "In Progress"
    else:
        resolved = "Pending"

    item["is_submitted"] = has_submission
    item["is_late"] = late
    item["is_overdue"] = overdue
    item["due_date_passed"] = is_deadline_passed(item.get("deadline"), now_dt=now_dt)
    item["resolved_submission_status"] = resolved
    item["formatted_submission_time"] = format_display_datetime(sub_time) if sub_time else ""
    return item


def build_faculty_assignment_reports(db, classroom_id, faculty_id) -> list[dict]:
    """
    Build assignment-wise submission reports from MongoDB:
    classroom_members + users + classroom_assignments + classroom_submissions.
    """
    c_oid = to_object_id(classroom_id)
    f_oid = to_object_id(faculty_id)
    if not c_oid or not f_oid:
        return []

    now_dt = datetime.now()
    assignments = list(
        db.classroom_assignments.find({"classroom_id": c_oid, "faculty_id": f_oid}).sort("created_at", -1)
    )
    submissions = list(db.classroom_submissions.find({"classroom_id": c_oid}))
    sub_by_assign_student = {
        (sub.get("assignment_id"), sub.get("student_id")): sub for sub in submissions
    }

    members = list(db.classroom_members.find({"classroom_id": c_oid}))
    student_oids = list(
        {m["student_id"] for m in members if m.get("student_id")}
        | {a["student_id"] for a in assignments if a.get("student_id")}
    )
    users_by_id = {
        u["_id"]: u
        for u in db.users.find({"_id": {"$in": student_oids}}, {"name": 1, "email": 1})
    }

    enrolled_by_id = {}
    for m in members:
        sid = m.get("student_id")
        u = users_by_id.get(sid)
        if u:
            sid_str = str(sid)
            enrolled_by_id[sid_str] = {
                "student_id": sid_str,
                "student_name": u.get("name", ""),
                "student_email": u.get("email", ""),
            }

    groups: dict[tuple[str, str, str], dict] = {}
    for a in assignments:
        stu_oid = a.get("student_id")
        u = users_by_id.get(stu_oid)
        if not u:
            continue
        sub = sub_by_assign_student.get((a["_id"], stu_oid))
        key = (a.get("task_name", ""), a.get("subject", ""), a.get("deadline", ""))
        if key not in groups:
            due_passed = is_deadline_passed(a.get("deadline"), now_dt=now_dt)
            groups[key] = {
                "task_name": a.get("task_name", ""),
                "subject": a.get("subject", ""),
                "deadline": a.get("deadline", ""),
                "instructions": a.get("instructions") or "",
                "created_at": a.get("created_at") or "",
                "due_date_passed": due_passed,
                "students_map": {},
            }

        sub_id = str(sub["_id"]) if sub else None
        sub_time = sub.get("submitted_at") if sub else None
        sub_status = (sub.get("status") or "").strip() if sub else ""
        assign_status = (a.get("status") or "").strip()
        has_sub = bool(sub_id) or assign_status in ("Submitted", "Submitted Late", "Reviewed", "Completed")
        late = False
        if has_sub:
            late = (
                sub_status == "Submitted Late"
                or assign_status == "Submitted Late"
                or is_submission_late(sub_time, a.get("deadline"), sub.get("is_late", 0) if sub else 0)
            )
            display_status = "Submitted Late" if late else "Submitted"
        else:
            display_status = "Not Submitted"

        sid_str = str(stu_oid)
        groups[key]["students_map"][sid_str] = {
            "student_id": sid_str,
            "student_name": u.get("name", ""),
            "student_email": u.get("email", ""),
            "assignment_id": str(a["_id"]),
            "submission_id": sub_id,
            "status": display_status,
            "is_late": late,
            "submitted_at_raw": sub_time or "",
            "submitted_at_display": format_display_datetime(sub_time) if sub_time else "—",
            "submission_text": (sub.get("submission_text") or "") if sub else "",
            "submission_file_path": (sub.get("file_path") or "") if sub else "",
            "submission_file_name": (sub.get("file_name") or "") if sub else "",
            "grade": (sub.get("grade") or "") if sub else "",
            "feedback": (sub.get("feedback") or "") if sub else "",
        }

    reports = []
    for idx, g in enumerate(groups.values(), 1):
        if len(g["students_map"]) > 1 or len(enrolled_by_id) > 0:
            for sid, stu in enrolled_by_id.items():
                if sid not in g["students_map"] and len(g["students_map"]) > 1:
                    g["students_map"][sid] = {
                        "student_id": sid,
                        "student_name": stu["student_name"],
                        "student_email": stu["student_email"],
                        "assignment_id": None,
                        "submission_id": None,
                        "status": "Not Submitted",
                        "is_late": False,
                        "submitted_at_raw": "",
                        "submitted_at_display": "—",
                        "submission_text": "",
                        "submission_file_path": "",
                        "submission_file_name": "",
                        "grade": "",
                        "feedback": "",
                    }

        student_list = sorted(g["students_map"].values(), key=lambda x: (x["student_name"] or "").lower())
        total_on_time = sum(1 for s in student_list if s["status"] == "Submitted")
        total_late = sum(1 for s in student_list if s["status"] == "Submitted Late")
        total_pending = sum(1 for s in student_list if s["status"] == "Not Submitted")

        reports.append({
            "report_index": idx,
            "task_name": g["task_name"],
            "subject": g["subject"],
            "deadline": g["deadline"],
            "instructions": g["instructions"],
            "due_date_passed": g["due_date_passed"],
            "total_enrolled": len(enrolled_by_id) if enrolled_by_id else len(student_list),
            "total_assigned": len(student_list),
            "total_submitted": total_on_time,
            "total_late": total_late,
            "total_submitted_all": total_on_time + total_late,
            "total_pending": total_pending,
            "students": student_list,
        })
    return reports


def get_unread_classroom_resources(db, classroom_id, student_id) -> list[dict]:
    """Return resources in a classroom that the student has not yet viewed in `resource_views`."""
    c_oid = to_object_id(classroom_id)
    s_oid = to_object_id(student_id)
    if not c_oid or not s_oid:
        return []

    viewed_ids = {
        rv["resource_id"]
        for rv in db.resource_views.find({"classroom_id": c_oid, "student_id": s_oid}, {"resource_id": 1})
        if rv.get("resource_id")
    }
    query: dict = {"classroom_id": c_oid}
    if viewed_ids:
        query["_id"] = {"$nin": list(viewed_ids)}

    docs = list(
        db.classroom_resources.find(
            query, {"title": 1, "resource_type": 1, "created_at": 1}
        ).sort("created_at", -1)
    )
    return serialize_list(docs)


def mark_classroom_resources_viewed(
    db,
    classroom_id,
    student_id,
    resource_id=None,
) -> int:
    """
    Mark either a specific resource or all current resources in a classroom as viewed
    in `resource_views`, update `classroom_members.last_viewed_resources_at`, and clear
    matching `res-*` entries in `notification_reads`.
    """
    c_oid = to_object_id(classroom_id)
    s_oid = to_object_id(student_id)
    if not c_oid or not s_oid:
        return 0

    query: dict = {"classroom_id": c_oid}
    if resource_id is not None:
        r_oid = to_object_id(resource_id)
        if not r_oid:
            return 0
        query["_id"] = r_oid

    res_rows = list(db.classroom_resources.find(query, {"_id": 1}))
    now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    marked = 0
    for r in res_rows:
        rid = r["_id"]
        db.resource_views.update_one(
            {"resource_id": rid, "student_id": s_oid},
            {"$setOnInsert": {"classroom_id": c_oid, "resource_id": rid, "student_id": s_oid, "viewed_at": now_str}},
            upsert=True,
        )
        db.notification_reads.update_one(
            {"user_id": s_oid, "notif_id": f"res-{rid}"},
            {"$setOnInsert": {"user_id": s_oid, "notif_id": f"res-{rid}", "read_at": now_str}},
            upsert=True,
        )
        marked += 1

    if resource_id is None:
        db.classroom_members.update_one(
            {"classroom_id": c_oid, "student_id": s_oid},
            {"$set": {"last_viewed_resources_at": now_str}},
        )

    return marked
