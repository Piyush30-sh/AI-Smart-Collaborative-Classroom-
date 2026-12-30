"""V-Class (Virtual Classroom) session lifecycle, attendance, proctoring warnings, and Excel export services."""

import io
import re
import secrets
from datetime import datetime
from typing import Any, Dict, List, Optional, Tuple

from openpyxl import Workbook
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.utils import get_column_letter

from classroom_app.utils.mongo_helpers import serialize_doc, to_object_id

MAX_VCLASS_WARNINGS = 5


def _now_str() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def _parse_dt(value: Any) -> Optional[datetime]:
    if not value:
        return None
    if isinstance(value, datetime):
        return value
    raw = str(value).strip()
    if not raw:
        return None
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%d"):
        try:
            return datetime.strptime(raw[:19], fmt)
        except ValueError:
            continue
    return None


def generate_vclass_room_name(class_code: str) -> str:
    """Generate a unique Jitsi Meet room name from the class code and timestamp."""
    clean_code = re.sub(r"[^A-Za-z0-9]", "", (class_code or "CLASS").upper()) or "CLASS"
    ts = datetime.now().strftime("%Y%m%d%H%M%S")
    suffix = secrets.token_hex(3).upper()
    return f"AISmartClass_{clean_code}_{ts}_{suffix}"


def create_vclass_session(
    db,
    faculty_id,
    classroom_id,
    title: str,
    proctored: bool = False,
) -> str:
    """Create a live V-Class session, seed attendance rows, and notify enrolled students."""
    c_oid = to_object_id(classroom_id)
    f_oid = to_object_id(faculty_id)
    if not c_oid or not f_oid:
        raise ValueError("Classroom not found or unauthorized.")

    classroom = db.classrooms.find_one(
        {"_id": c_oid, "faculty_id": f_oid},
        {"class_name": 1, "class_code": 1},
    )
    if not classroom:
        raise ValueError("Classroom not found or unauthorized.")

    class_code = classroom["class_code"]
    room_name = generate_vclass_room_name(class_code)
    started_at = _now_str()
    proctored_int = 1 if proctored else 0

    inserted = db.vclass_sessions.insert_one({
        "classroom_id": c_oid,
        "faculty_id": f_oid,
        "class_code": class_code,
        "title": title,
        "room_name": room_name,
        "proctored": proctored_int,
        "is_live": 1,
        "started_at": started_at,
        "ended_at": None,
    })
    session_oid = inserted.inserted_id
    session_id = str(session_oid)

    members = list(db.classroom_members.find({"classroom_id": c_oid}, {"student_id": 1}))
    notif_title = f"Live V-Class • {classroom['class_name']}"
    notif_msg = f"Live V-Class started: {title} — Join now"
    join_url = f"/vclass/{session_id}"

    for m in members:
        sid = m.get("student_id")
        if not sid:
            continue
        db.vclass_attendance.update_one(
            {"session_id": session_oid, "student_id": sid},
            {
                "$setOnInsert": {
                    "session_id": session_oid,
                    "student_id": sid,
                    "status": "Absent",
                    "joined_at": None,
                    "left_at": None,
                    "last_heartbeat_at": None,
                    "warning_count": 0,
                    "removed_for_violation": 0,
                    "notes": "",
                }
            },
            upsert=True,
        )
        db.notifications.insert_one({
            "user_id": sid,
            "notif_type": "vclass",
            "title": notif_title,
            "message": notif_msg,
            "link_url": join_url,
            "reference_id": session_oid,
            "is_read": 0,
            "created_at": started_at,
        })

    return session_id


def record_student_join(db, session_id, student_id) -> Dict[str, Any]:
    """Mark an enrolled student as Present and record initial joined_at timestamp."""
    s_oid = to_object_id(session_id)
    u_oid = to_object_id(student_id)
    if not s_oid or not u_oid:
        return {}

    now = _now_str()
    existing = db.vclass_attendance.find_one({"session_id": s_oid, "student_id": u_oid})

    if existing and int(existing.get("removed_for_violation") or 0) == 1:
        return serialize_doc(existing) or {}

    if not existing:
        db.vclass_attendance.insert_one({
            "session_id": s_oid,
            "student_id": u_oid,
            "status": "Present",
            "joined_at": now,
            "left_at": None,
            "last_heartbeat_at": now,
            "warning_count": 0,
            "removed_for_violation": 0,
            "notes": "",
        })
    else:
        db.vclass_attendance.update_one(
            {"_id": existing["_id"]},
            {
                "$set": {
                    "status": "Present",
                    "joined_at": existing.get("joined_at") or now,
                    "left_at": None,
                    "last_heartbeat_at": now,
                }
            },
        )

    db.notifications.update_many(
        {"user_id": u_oid, "notif_type": "vclass", "reference_id": s_oid},
        {"$set": {"is_read": 1}},
    )

    row = db.vclass_attendance.find_one({"session_id": s_oid, "student_id": u_oid})
    return serialize_doc(row) if row else {}


def record_student_leave(db, session_id, student_id) -> None:
    """Record student leave timestamp if they had joined and were not already marked left."""
    s_oid = to_object_id(session_id)
    u_oid = to_object_id(student_id)
    if not s_oid or not u_oid:
        return
    now = _now_str()
    db.vclass_attendance.update_one(
        {
            "session_id": s_oid,
            "student_id": u_oid,
            "joined_at": {"$ne": None},
            "left_at": None,
        },
        {"$set": {"left_at": now}},
    )


def log_vclass_warning(
    db,
    session_id,
    student_id,
    reason: str = "Face not detected for 3+ seconds",
) -> Dict[str, Any]:
    """Increment face-detection warning count and remove student at 5 warnings."""
    s_oid = to_object_id(session_id)
    u_oid = to_object_id(student_id)
    if not s_oid or not u_oid:
        return {"error": "Session not found", "status_code": 404}

    session_row = db.vclass_sessions.find_one({"_id": s_oid})
    if not session_row:
        return {"error": "Session not found", "status_code": 404}

    att = db.vclass_attendance.find_one({"session_id": s_oid, "student_id": u_oid})
    if not att:
        record_student_join(db, s_oid, u_oid)
        att = db.vclass_attendance.find_one({"session_id": s_oid, "student_id": u_oid})

    if att and int(att.get("removed_for_violation") or 0) == 1:
        return {
            "status": "ok",
            "warning_count": int(att.get("warning_count") or MAX_VCLASS_WARNINGS),
            "max_warnings": MAX_VCLASS_WARNINGS,
            "removed": True,
            "message": "You were removed from the V-Class after 5 face-detection warnings.",
        }

    if int(session_row.get("is_live") or 0) == 0:
        return {
            "status": "ended",
            "warning_count": int((att or {}).get("warning_count") or 0),
            "max_warnings": MAX_VCLASS_WARNINGS,
            "removed": False,
            "is_live": False,
            "message": "This V-Class session has already ended.",
        }

    now = _now_str()
    new_count = min(MAX_VCLASS_WARNINGS, int((att or {}).get("warning_count") or 0) + 1)
    removed = new_count >= MAX_VCLASS_WARNINGS

    db.vclass_warnings.insert_one({
        "session_id": s_oid,
        "student_id": u_oid,
        "warning_number": new_count,
        "reason": reason,
        "created_at": now,
    })

    if removed:
        note_text = f"Removed after {new_count} face-detection warnings ({reason})"
        db.vclass_attendance.update_one(
            {"_id": att["_id"]},
            {
                "$set": {
                    "warning_count": new_count,
                    "removed_for_violation": 1,
                    "status": "Removed",
                    "left_at": now,
                    "notes": note_text,
                }
            },
        )
        msg = "You were removed from the V-Class after 5 face-detection warnings."
    else:
        note_text = f"Face-detection warnings: {new_count}/{MAX_VCLASS_WARNINGS}"
        db.vclass_attendance.update_one(
            {"_id": att["_id"]},
            {"$set": {"warning_count": new_count, "notes": note_text}},
        )
        msg = f"Warning {new_count}/{MAX_VCLASS_WARNINGS}: Face not detected! Please stay in front of the camera."

    return {
        "status": "ok",
        "warning_count": new_count,
        "max_warnings": MAX_VCLASS_WARNINGS,
        "removed": removed,
        "is_live": True,
        "message": msg,
        "logged_at": now,
    }


def end_vclass_session(db, session_id, faculty_id) -> Optional[Dict[str, Any]]:
    """Mark a V-Class session as ended and finalize active participants' leave times."""
    s_oid = to_object_id(session_id)
    f_oid = to_object_id(faculty_id)
    if not s_oid or not f_oid:
        return None

    row = db.vclass_sessions.find_one({"_id": s_oid, "faculty_id": f_oid})
    if not row:
        return None

    now = _now_str()
    if int(row.get("is_live") or 0) == 1:
        db.vclass_sessions.update_one(
            {"_id": s_oid},
            {"$set": {"is_live": 0, "ended_at": now}},
        )
        db.vclass_attendance.update_many(
            {"session_id": s_oid, "joined_at": {"$ne": None}, "left_at": None},
            {"$set": {"left_at": now}},
        )
        db.notifications.update_many(
            {"notif_type": "vclass", "reference_id": s_oid},
            {"$set": {"is_read": 1}},
        )

    updated = db.vclass_sessions.find_one({"_id": s_oid})
    return serialize_doc(updated) if updated else None


def delete_vclass_session(db, session_id, faculty_id) -> Optional[Dict[str, Any]]:
    """Permanently delete a faculty-owned V-Class session and all associated logs/notifications."""
    s_oid = to_object_id(session_id)
    f_oid = to_object_id(faculty_id)
    if not s_oid or not f_oid:
        return None

    row = db.vclass_sessions.find_one({"_id": s_oid, "faculty_id": f_oid})
    if not row:
        return None

    notif_docs = list(
        db.notifications.find({"notif_type": "vclass", "reference_id": s_oid}, {"_id": 1})
    )
    notif_read_keys = [f"vclassnotif-{n['_id']}" for n in notif_docs]
    if notif_read_keys:
        db.notification_reads.delete_many({"notif_id": {"$in": notif_read_keys}})

    db.notifications.delete_many({"notif_type": "vclass", "reference_id": s_oid})
    db.vclass_warnings.delete_many({"session_id": s_oid})
    db.vclass_attendance.delete_many({"session_id": s_oid})
    db.vclass_sessions.delete_one({"_id": s_oid, "faculty_id": f_oid})
    return serialize_doc(row)


def get_vclass_attendance_roster(db, session_row) -> Tuple[List[Dict[str, Any]], Dict[str, int]]:
    """Build student-wise attendance & warning roster along with summary counts."""
    session_oid = to_object_id(session_row.get("_id") or session_row.get("id"))
    classroom_oid = to_object_id(session_row.get("classroom_id"))
    if not session_oid or not classroom_oid:
        return [], {
            "total_enrolled": 0,
            "total_present": 0,
            "total_absent": 0,
            "total_removed": 0,
            "total_warnings": 0,
        }

    members = list(db.classroom_members.find({"classroom_id": classroom_oid}, {"student_id": 1}))
    att_docs = list(db.vclass_attendance.find({"session_id": session_oid}))

    all_student_oids = list(
        {m["student_id"] for m in members if m.get("student_id")}
        | {a["student_id"] for a in att_docs if a.get("student_id")}
    )
    users_by_id = {
        u["_id"]: u
        for u in db.users.find({"_id": {"$in": all_student_oids}}, {"name": 1, "email": 1, "avatar": 1})
    }

    member_ids = {m["student_id"] for m in members if m.get("student_id") in users_by_id}
    att_by_sid = {a["student_id"]: a for a in att_docs}

    end_ref = _parse_dt(session_row.get("ended_at")) or datetime.now()
    is_live = int(session_row.get("is_live") or 0) == 1
    roster: List[Dict[str, Any]] = []

    def _append_student(sid_str: str, sname: str, semail: str, savatar: str, att: Optional[Dict[str, Any]]):
        if att:
            removed = int(att.get("removed_for_violation") or 0) == 1
            joined_dt = _parse_dt(att.get("joined_at"))
            left_dt = _parse_dt(att.get("left_at"))
            if removed:
                status = "Removed"
            elif joined_dt or att.get("status") == "Present":
                status = "Present"
            else:
                status = "Absent"

            duration_mins = 0.0
            if joined_dt:
                effective_end = left_dt or (end_ref if not is_live else datetime.now())
                secs = max(0.0, (effective_end - joined_dt).total_seconds())
                duration_mins = round(secs / 60.0, 1)

            roster.append({
                "student_id": sid_str,
                "student_name": sname,
                "student_email": semail,
                "avatar": savatar or "",
                "status": status,
                "joined_at": att.get("joined_at") or "",
                "left_at": att.get("left_at") or "",
                "duration_mins": duration_mins,
                "warning_count": int(att.get("warning_count") or 0),
                "removed_for_violation": removed,
                "notes": att.get("notes") or "",
                "is_currently_online": bool(joined_dt and not left_dt and not removed and is_live),
            })
        else:
            roster.append({
                "student_id": sid_str,
                "student_name": sname,
                "student_email": semail,
                "avatar": savatar or "",
                "status": "Absent",
                "joined_at": "",
                "left_at": "",
                "duration_mins": 0.0,
                "warning_count": 0,
                "removed_for_violation": False,
                "notes": "",
                "is_currently_online": False,
            })

    sorted_member_ids = sorted(member_ids, key=lambda oid: (users_by_id[oid].get("name") or "").lower())
    for sid_oid in sorted_member_ids:
        u = users_by_id[sid_oid]
        _append_student(str(sid_oid), u.get("name", ""), u.get("email", ""), u.get("avatar") or "", att_by_sid.get(sid_oid))

    extra_sids = sorted(
        [sid for sid in att_by_sid if sid not in member_ids and sid in users_by_id],
        key=lambda oid: (users_by_id[oid].get("name") or "").lower(),
    )
    for sid_oid in extra_sids:
        u = users_by_id[sid_oid]
        _append_student(str(sid_oid), u.get("name", ""), u.get("email", ""), u.get("avatar") or "", att_by_sid[sid_oid])

    summary = {
        "total_enrolled": len(roster),
        "total_present": sum(1 for r in roster if r["status"] == "Present"),
        "total_absent": sum(1 for r in roster if r["status"] == "Absent"),
        "total_removed": sum(1 for r in roster if r["status"] == "Removed"),
        "total_warnings": sum(r["warning_count"] for r in roster),
    }
    return roster, summary


def fetch_student_live_vclasses(db, student_id) -> List[Dict[str, Any]]:
    """Return live V-Class sessions for classrooms the student is enrolled in."""
    u_oid = to_object_id(student_id)
    if not u_oid:
        return []

    enrolled_cids = [
        m["classroom_id"]
        for m in db.classroom_members.find({"student_id": u_oid}, {"classroom_id": 1})
        if m.get("classroom_id")
    ]
    if not enrolled_cids:
        return []

    sessions = list(
        db.vclass_sessions.find({"classroom_id": {"$in": enrolled_cids}, "is_live": 1}).sort("_id", -1)
    )
    if not sessions:
        return []

    c_ids = list({s["classroom_id"] for s in sessions})
    f_ids = list({s["faculty_id"] for s in sessions})
    s_ids = [s["_id"] for s in sessions]

    classes_by_id = {c["_id"]: c for c in db.classrooms.find({"_id": {"$in": c_ids}}, {"class_name": 1})}
    faculty_by_id = {u["_id"]: u for u in db.users.find({"_id": {"$in": f_ids}}, {"name": 1})}
    att_by_session = {
        a["session_id"]: a
        for a in db.vclass_attendance.find({"session_id": {"$in": s_ids}, "student_id": u_oid})
    }

    results = []
    for s in sessions:
        doc = serialize_doc(s)
        cls = classes_by_id.get(s["classroom_id"], {})
        fac = faculty_by_id.get(s["faculty_id"], {})
        att = att_by_session.get(s["_id"], {})
        doc["class_name"] = cls.get("class_name", "")
        doc["faculty_name"] = fac.get("name", "")
        doc["removed_for_violation"] = int(att.get("removed_for_violation") or 0)
        doc["warning_count"] = int(att.get("warning_count") or 0)
        results.append(doc)
    return results


def fetch_faculty_vclass_sessions(db, faculty_id, limit: int = 12) -> List[Dict[str, Any]]:
    """Return a faculty user's live and recent V-Class sessions with attendance counts."""
    f_oid = to_object_id(faculty_id)
    if not f_oid:
        return []

    sessions = list(
        db.vclass_sessions.find({"faculty_id": f_oid})
        .sort([("is_live", -1), ("_id", -1)])
        .limit(limit)
    )
    if not sessions:
        return []

    c_ids = list({s["classroom_id"] for s in sessions})
    classes_by_id = {c["_id"]: c for c in db.classrooms.find({"_id": {"$in": c_ids}}, {"class_name": 1})}

    results = []
    for s in sessions:
        doc = serialize_doc(s)
        cls = classes_by_id.get(s["classroom_id"], {})
        doc["class_name"] = cls.get("class_name", "")
        doc["enrolled_count"] = db.classroom_members.count_documents({"classroom_id": s["classroom_id"]})
        doc["present_count"] = db.vclass_attendance.count_documents({"session_id": s["_id"], "status": "Present"})
        doc["removed_count"] = db.vclass_attendance.count_documents({"session_id": s["_id"], "removed_for_violation": 1})
        results.append(doc)
    return results


def build_vclass_excel_report(db, session_row) -> bytes:
    """Generate a formatted .xlsx attendance and proctoring report for a V-Class session."""
    s_oid = to_object_id(session_row.get("_id") or session_row.get("id"))
    f_oid = to_object_id(session_row.get("faculty_id"))
    c_oid = to_object_id(session_row.get("classroom_id"))

    faculty_row = db.users.find_one({"_id": f_oid}, {"name": 1}) if f_oid else None
    classroom_row = db.classrooms.find_one({"_id": c_oid}, {"class_name": 1}) if c_oid else None
    faculty_name = faculty_row.get("name", "Faculty") if faculty_row else "Faculty"
    class_name = classroom_row.get("class_name", "") if classroom_row else ""

    roster, summary = get_vclass_attendance_roster(db, session_row)
    warnings_raw = list(db.vclass_warnings.find({"session_id": s_oid}).sort("_id", 1)) if s_oid else []
    w_sids = list({w["student_id"] for w in warnings_raw if w.get("student_id")})
    w_users = {
        u["_id"]: u
        for u in db.users.find({"_id": {"$in": w_sids}}, {"name": 1, "email": 1})
    }

    wb = Workbook()
    ws = wb.active
    ws.title = "Attendance Report"

    header_fill = PatternFill(start_color="1E3A8A", end_color="1E3A8A", fill_type="solid")
    sub_fill = PatternFill(start_color="EFF6FF", end_color="EFF6FF", fill_type="solid")
    header_font = Font(color="FFFFFF", bold=True, size=11)
    title_font = Font(color="0F172A", bold=True, size=14)
    label_font = Font(color="1E293B", bold=True, size=10)
    present_fill = PatternFill(start_color="DCFCE7", end_color="DCFCE7", fill_type="solid")
    absent_fill = PatternFill(start_color="F1F5F9", end_color="F1F5F9", fill_type="solid")
    removed_fill = PatternFill(start_color="FEE2E2", end_color="FEE2E2", fill_type="solid")
    warn_fill = PatternFill(start_color="FEF3C7", end_color="FEF3C7", fill_type="solid")
    thin_border = Border(
        left=Side(style="thin", color="CBD5E1"),
        right=Side(style="thin", color="CBD5E1"),
        top=Side(style="thin", color="CBD5E1"),
        bottom=Side(style="thin", color="CBD5E1"),
    )

    started_dt = _parse_dt(session_row.get("started_at"))
    ended_dt = _parse_dt(session_row.get("ended_at"))
    date_str = started_dt.strftime("%Y-%m-%d") if started_dt else ""
    start_time_str = started_dt.strftime("%I:%M %p") if started_dt else (session_row.get("started_at") or "")
    end_time_str = ended_dt.strftime("%I:%M %p") if ended_dt else ("Live" if int(session_row.get("is_live") or 0) == 1 else "")

    ws.append([f"V-Class Attendance & Proctoring Report — {session_row.get('title', '')}"])
    ws["A1"].font = title_font
    ws.append([])

    ws.append(["Session Summary", ""])
    ws[ws.max_row][0].font = header_font
    ws[ws.max_row][0].fill = header_fill
    ws[ws.max_row][1].fill = header_fill

    summary_rows = [
        ("Class Code", f"{session_row.get('class_code', '')}" + (f" ({class_name})" if class_name else "")),
        ("Session Title", session_row.get("title", "")),
        ("Faculty Name", faculty_name),
        ("Date", date_str),
        ("Start Time", start_time_str),
        ("End Time", end_time_str),
        ("Proctored", "Yes" if int(session_row.get("proctored") or 0) == 1 else "No"),
        ("Total Enrolled", summary["total_enrolled"]),
        ("Total Present", summary["total_present"]),
        ("Total Absent", summary["total_absent"]),
        ("Total Removed", summary["total_removed"]),
    ]
    for k, v in summary_rows:
        ws.append([k, v])
        r = ws[ws.max_row]
        r[0].font = label_font
        r[0].fill = sub_fill
        r[0].border = thin_border
        r[1].border = thin_border

    ws.append([])
    ws.append(["Student Details"])
    ws[ws.max_row][0].font = Font(color="0F172A", bold=True, size=12)

    headers = [
        "Student Name",
        "User ID",
        "Status",
        "Join Time",
        "Leave Time",
        "Total Duration (mins)",
        "Warning Count (0-5)",
        "Notes / Violation Reason",
    ]
    ws.append(headers)
    header_row_idx = ws.max_row
    for cell in ws[header_row_idx]:
        cell.fill = header_fill
        cell.font = header_font
        cell.alignment = Alignment(horizontal="center", vertical="center")
        cell.border = thin_border
    ws.freeze_panes = f"A{header_row_idx + 1}"

    if roster:
        for r in roster:
            ws.append([
                r["student_name"],
                r["student_id"],
                r["status"],
                r["joined_at"] or "-",
                r["left_at"] or ("In Session" if r["status"] == "Present" and int(session_row.get("is_live") or 0) == 1 else "-"),
                r["duration_mins"],
                r["warning_count"],
                r["notes"] or "-",
            ])
            row_cells = ws[ws.max_row]
            for cell in row_cells:
                cell.border = thin_border
            if r["status"] == "Removed":
                for cell in row_cells:
                    cell.fill = removed_fill
            elif r["status"] == "Present":
                row_cells[2].fill = present_fill
            else:
                row_cells[2].fill = absent_fill
            if r["warning_count"] > 0 and r["status"] != "Removed":
                row_cells[6].fill = warn_fill
    else:
        ws.append(["No students enrolled in this class.", "", "", "", "", 0, 0, "-"])

    ws_warn = wb.create_sheet(title="Warning Log")
    ws_warn.append([f"Face-Detection Warning Log — {session_row.get('title', '')}"])
    ws_warn["A1"].font = title_font
    ws_warn.append([])
    warn_headers = ["Student Name", "User ID", "Student Email", "Warning #", "Timestamp", "Reason"]
    ws_warn.append(warn_headers)
    for cell in ws_warn[ws_warn.max_row]:
        cell.fill = header_fill
        cell.font = header_font
        cell.alignment = Alignment(horizontal="center", vertical="center")

    if warnings_raw:
        for w in warnings_raw:
            wu = w_users.get(w.get("student_id"), {})
            ws_warn.append([
                wu.get("name", ""),
                str(w.get("student_id", "")),
                wu.get("email", ""),
                w.get("warning_number", 0),
                w.get("created_at", ""),
                w.get("reason", ""),
            ])
    else:
        ws_warn.append(["No face-detection warnings recorded during this session."])

    for sheet in (ws, ws_warn):
        for col in sheet.columns:
            max_len = max((len(str(cell.value or "")) for cell in col), default=0)
            col_letter = get_column_letter(col[0].column)
            sheet.column_dimensions[col_letter].width = min(max(max_len + 4, 14), 52)

    buf = io.BytesIO()
    wb.save(buf)
    buf.seek(0)
    return buf.getvalue()
