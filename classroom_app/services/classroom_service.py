"""Classroom code generation, assignment status reporting, resource views, and revision note helpers."""

import re
import secrets
import string
from datetime import date, datetime
from typing import Optional


def generate_class_code(class_name: str) -> str:
    """Create a simple classroom code from a class name."""
    letters = re.sub(r"[^A-Za-z]", "", (class_name or "").upper())
    digits = re.sub(r"[^0-9]", "", (class_name or ""))

    if letters and digits:
        return (letters[:3] + digits[:3]).upper()[:6]
    if letters:
        return (letters[:6]).upper()

    return "CLASS" + "".join(secrets.choice(string.digits) for _ in range(3))


def generate_unique_class_code(class_name: str, conn, max_attempts: int = 8) -> str:
    """Generate a short, human-friendly class code and ensure it is unique in DB."""
    base = generate_class_code(class_name) or "CLASS"
    norm_name = re.sub(r"[^A-Z0-9]", "", (class_name or "").upper())
    charset = string.ascii_uppercase + string.digits

    for attempt in range(max_attempts):
        if attempt == 0:
            candidate = base[:8]
        else:
            suffix = "".join(secrets.choice(charset) for _ in range(3))
            candidate = (base[:5] + suffix).upper()[:8]

        exists = conn.execute("SELECT 1 FROM classrooms WHERE class_code=?", (candidate,)).fetchone()
        cand_norm = re.sub(r"[^A-Z0-9]", "", candidate.upper())
        if not exists and cand_norm != norm_name:
            return candidate

    while True:
        candidate = "C" + secrets.token_hex(3).upper()
        cand_norm = re.sub(r"[^A-Z0-9]", "", candidate.upper())
        exists = conn.execute("SELECT 1 FROM classrooms WHERE class_code=?", (candidate,)).fetchone()
        if not exists and cand_norm != norm_name:
            return candidate


def check_revision_note_access(conn, note_id: int, uid: int):
    """
    Check if a user can access a revision note.
    Access granted if:
    1. User is the uploader of the note
    2. Note is linked to a classroom and user is enrolled student or classroom faculty
    """
    note = conn.execute(
        """SELECT rn.*, u.name AS uploader_name, u.user_type AS uploader_user_type,
                  c.class_name, c.faculty_id AS class_faculty_id
           FROM revision_notes rn
           JOIN users u ON u.id = rn.uploader_id
           LEFT JOIN classrooms c ON c.id = rn.classroom_id
           WHERE rn.id = ?""",
        (note_id,),
    ).fetchone()
    if not note:
        return False, None
    if note["uploader_id"] == uid:
        return True, note
    if note["classroom_id"]:
        c_id = note["classroom_id"]
        if note["class_faculty_id"] == uid:
            return True, note
        is_member = conn.execute(
            "SELECT 1 FROM classroom_members WHERE classroom_id = ? AND student_id = ?",
            (c_id, uid),
        ).fetchone()
        if is_member:
            return True, note
    return False, None


def _parse_dt_flexible(raw_val) -> Optional[datetime]:
    """Parse SQLite TIMESTAMP or YYYY-MM-DD strings into a datetime."""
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


def build_faculty_assignment_reports(conn, classroom_id: int, faculty_id: int) -> list[dict]:
    """
    Build assignment-wise submission reports joined directly from SQLite:
    classroom_members + users + classroom_assignments + classroom_submissions.
    """
    now_dt = datetime.now()
    rows = conn.execute(
        """SELECT ca.id AS assignment_id, ca.task_name, ca.subject, ca.deadline,
                  ca.instructions, ca.status AS assignment_status, ca.created_at,
                  ca.student_id, u.name AS student_name, u.email AS student_email,
                  sub.id AS submission_id, sub.submitted_at AS submission_time,
                  COALESCE(sub.status, '') AS submission_status,
                  COALESCE(sub.is_late, 0) AS submission_is_late,
                  COALESCE(sub.submission_text, '') AS submission_text,
                  COALESCE(sub.file_path, '') AS submission_file_path,
                  COALESCE(sub.file_name, '') AS submission_file_name,
                  COALESCE(sub.grade, '') AS grade,
                  COALESCE(sub.feedback, '') AS feedback
           FROM classroom_assignments ca
           JOIN users u ON u.id = ca.student_id
           LEFT JOIN classroom_submissions sub
             ON sub.assignment_id = ca.id AND sub.student_id = ca.student_id
           WHERE ca.classroom_id = ? AND ca.faculty_id = ?
           ORDER BY ca.created_at DESC, u.name ASC""",
        (classroom_id, faculty_id),
    ).fetchall()

    enrolled_rows = conn.execute(
        """SELECT u.id AS student_id, u.name AS student_name, u.email AS student_email
           FROM classroom_members cm
           JOIN users u ON u.id = cm.student_id
           WHERE cm.classroom_id = ?
           ORDER BY u.name ASC""",
        (classroom_id,),
    ).fetchall()
    enrolled_by_id = {r["student_id"]: dict(r) for r in enrolled_rows}

    groups: dict[tuple[str, str, str], dict] = {}
    for r in rows:
        key = (r["task_name"], r["subject"], r["deadline"])
        if key not in groups:
            due_passed = is_deadline_passed(r["deadline"], now_dt=now_dt)
            groups[key] = {
                "task_name": r["task_name"],
                "subject": r["subject"],
                "deadline": r["deadline"],
                "instructions": r["instructions"] or "",
                "created_at": r["created_at"] or "",
                "due_date_passed": due_passed,
                "students_map": {},
            }

        sub_id = r["submission_id"]
        sub_time = r["submission_time"]
        sub_status = (r["submission_status"] or "").strip()
        assign_status = (r["assignment_status"] or "").strip()
        has_sub = bool(sub_id) or assign_status in ("Submitted", "Submitted Late", "Reviewed", "Completed")
        late = False
        if has_sub:
            late = (
                sub_status == "Submitted Late"
                or assign_status == "Submitted Late"
                or is_submission_late(sub_time, r["deadline"], r["submission_is_late"])
            )
            display_status = "Submitted Late" if late else "Submitted"
        else:
            display_status = "Not Submitted"

        groups[key]["students_map"][r["student_id"]] = {
            "student_id": r["student_id"],
            "student_name": r["student_name"],
            "student_email": r["student_email"],
            "assignment_id": r["assignment_id"],
            "submission_id": sub_id,
            "status": display_status,
            "is_late": late,
            "submitted_at_raw": sub_time or "",
            "submitted_at_display": format_display_datetime(sub_time) if sub_time else "—",
            "submission_text": r["submission_text"] or "",
            "submission_file_path": r["submission_file_path"] or "",
            "submission_file_name": r["submission_file_name"] or "",
            "grade": r["grade"] or "",
            "feedback": r["feedback"] or "",
        }

    reports = []
    for idx, g in enumerate(groups.values(), 1):
        # Include any currently enrolled students not yet in classroom_assignments for full roster visibility
        # when assignment was distributed to multiple/enrolled students (or if >1 student in group).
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


def get_unread_classroom_resources(conn, classroom_id: int, student_id: int) -> list[dict]:
    """Return resources in a classroom that the student has not yet viewed in `resource_views`."""
    rows = conn.execute(
        """SELECT r.id, r.title, r.resource_type, r.created_at
           FROM classroom_resources r
           WHERE r.classroom_id = ?
             AND NOT EXISTS (
                 SELECT 1 FROM resource_views rv
                 WHERE rv.resource_id = r.id AND rv.student_id = ?
             )
           ORDER BY r.created_at DESC""",
        (classroom_id, student_id),
    ).fetchall()
    return [dict(r) for r in rows]


def mark_classroom_resources_viewed(
    conn,
    classroom_id: int,
    student_id: int,
    resource_id: Optional[int] = None,
) -> int:
    """
    Mark either a specific resource or all current resources in a classroom as viewed
    in `resource_views`, update `classroom_members.last_viewed_resources_at`, and clear
    matching `res-*` entries in `notification_reads`.
    """
    if resource_id is not None:
        res_rows = conn.execute(
            "SELECT id FROM classroom_resources WHERE id = ? AND classroom_id = ?",
            (resource_id, classroom_id),
        ).fetchall()
    else:
        res_rows = conn.execute(
            "SELECT id FROM classroom_resources WHERE classroom_id = ?",
            (classroom_id,),
        ).fetchall()

    marked = 0
    for r in res_rows:
        rid = r["id"]
        conn.execute(
            """INSERT OR IGNORE INTO resource_views (classroom_id, resource_id, student_id)
               VALUES (?, ?, ?)""",
            (classroom_id, rid, student_id),
        )
        conn.execute(
            "INSERT OR IGNORE INTO notification_reads (user_id, notif_id) VALUES (?, ?)",
            (student_id, f"res-{rid}"),
        )
        marked += 1

    if resource_id is None:
        conn.execute(
            """UPDATE classroom_members
               SET last_viewed_resources_at = CURRENT_TIMESTAMP
               WHERE classroom_id = ? AND student_id = ?""",
            (classroom_id, student_id),
        )

    conn.commit()
    return marked
