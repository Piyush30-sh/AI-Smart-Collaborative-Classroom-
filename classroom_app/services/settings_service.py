"""Service helpers for Faculty & Student Settings, Cleanup, Cascade Deletes, and Data Exports."""

import csv
import io
import os
from typing import Any, Dict, Iterable, List, Optional

from bson import ObjectId
from openpyxl import Workbook
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.utils import get_column_letter

from classroom_app.services.vclass_service import delete_vclass_session
from classroom_app.sockets.vclass_sockets import emit_vclass_ended
from classroom_app.utils.mongo_helpers import serialize_doc, to_object_id


def _remove_upload_file(rel_path: Optional[str], upload_folder: str) -> None:
    """Safely delete an uploaded file under upload_folder if it exists on disk."""
    if not rel_path:
        return
    clean_rel = str(rel_path).strip().lstrip("/\\")
    if not clean_rel:
        return
    full_path = os.path.abspath(os.path.join(upload_folder, clean_rel))
    root_path = os.path.abspath(upload_folder)
    if not full_path.startswith(root_path):
        return
    try:
        if os.path.exists(full_path) and os.path.isfile(full_path):
            os.remove(full_path)
    except OSError:
        pass


def _normalize_ids(raw_ids: Iterable[Any]) -> List[ObjectId]:
    """Convert an iterable of IDs to a deduplicated list of valid ObjectIds."""
    out: List[ObjectId] = []
    seen: set[ObjectId] = set()
    for val in raw_ids or []:
        oid = to_object_id(val)
        if oid is not None and oid not in seen:
            seen.add(oid)
            out.append(oid)
    return out


# ── Faculty Cleanup & Cascade Deletes ─────────────────────────────────────────

def delete_vclass_sessions_bulk(db, session_ids: Iterable[Any], faculty_id, socketio=None) -> List[Dict[str, Any]]:
    """Delete one or more faculty-owned V-Class sessions and emit end notifications if live."""
    ids = _normalize_ids(session_ids)
    deleted: List[Dict[str, Any]] = []
    for sid in ids:
        row = delete_vclass_session(db, sid, faculty_id)
        if row:
            deleted.append(row)
            if socketio and int(row.get("is_live") or 0) == 1:
                emit_vclass_ended(socketio, row.get("room_name", ""), str(sid))
    return deleted


def delete_tests_bulk(db, test_ids: Iterable[Any], faculty_id) -> List[Dict[str, Any]]:
    """Cascade-delete one or more faculty-owned tests and all child records."""
    ids = _normalize_ids(test_ids)
    f_oid = to_object_id(faculty_id)
    if not ids or not f_oid:
        return []

    deleted: List[Dict[str, Any]] = []
    for tid in ids:
        row = db.tests.find_one({"_id": tid, "faculty_id": f_oid}, {"title": 1, "classroom_id": 1})
        if not row:
            continue
        tid_str = str(tid)
        db.test_violations.delete_many({"test_id": tid})
        db.test_answers.delete_many({"test_id": tid})
        db.test_attempts.delete_many({"test_id": tid})
        db.test_assignments.delete_many({"test_id": tid})
        db.test_questions.delete_many({"test_id": tid})
        db.notification_reads.delete_many({
            "$or": [
                {"notif_id": f"testactive-{tid_str}"},
                {"notif_id": {"$regex": f"^testres-{tid_str}-"}},
            ]
        })
        db.tests.delete_one({"_id": tid, "faculty_id": f_oid})
        deleted.append(serialize_doc(row))
    return deleted


def delete_quizzes_bulk(db, quiz_ids: Iterable[Any], faculty_id) -> List[Dict[str, Any]]:
    """Cascade-delete one or more faculty-owned quizzes and student submissions."""
    ids = _normalize_ids(quiz_ids)
    f_oid = to_object_id(faculty_id)
    if not ids or not f_oid:
        return []

    deleted: List[Dict[str, Any]] = []
    for qid in ids:
        row = db.quizzes.find_one({"_id": qid, "faculty_id": f_oid}, {"title": 1, "classroom_id": 1})
        if not row:
            continue
        subs = list(db.quiz_submissions.find({"quiz_id": qid}, {"_id": 1}))
        sub_notifs = [f"quizsub-{s['_id']}" for s in subs]
        db.quiz_submissions.delete_many({"quiz_id": qid})
        db.notification_reads.delete_many({
            "$or": [
                {"notif_id": f"livequiz-{qid}"},
                *([{"notif_id": {"$in": sub_notifs}}] if sub_notifs else []),
            ]
        })
        db.quizzes.delete_one({"_id": qid, "faculty_id": f_oid})
        deleted.append(serialize_doc(row))
    return deleted


def delete_assignments_bulk(db, assignment_ids: Iterable[Any], faculty_id, upload_folder: str) -> List[Dict[str, Any]]:
    """Cascade-delete one or more faculty-owned classroom assignments, submissions, and files."""
    ids = _normalize_ids(assignment_ids)
    f_oid = to_object_id(faculty_id)
    if not ids or not f_oid:
        return []

    deleted: List[Dict[str, Any]] = []
    files_to_remove: List[str] = []
    for aid in ids:
        row = db.classroom_assignments.find_one(
            {"_id": aid, "faculty_id": f_oid},
            {"task_name": 1, "classroom_id": 1, "student_id": 1, "attachment_path": 1},
        )
        if not row:
            continue
        if row.get("attachment_path"):
            files_to_remove.append(row["attachment_path"])

        notif_keys = [f"cassign-{aid}"]
        for s in db.classroom_submissions.find({"assignment_id": aid}, {"file_path": 1}):
            if s.get("file_path"):
                files_to_remove.append(s["file_path"])
            notif_keys.extend([f"sub-{s['_id']}", f"grade-{s['_id']}"])

        db.classroom_submissions.delete_many({"assignment_id": aid})
        db.notification_reads.delete_many({"notif_id": {"$in": notif_keys}})
        db.classroom_assignments.delete_one({"_id": aid, "faculty_id": f_oid})
        deleted.append(serialize_doc(row))

    for fp in files_to_remove:
        _remove_upload_file(fp, upload_folder)
    return deleted


def delete_resources_bulk(db, resource_ids: Iterable[Any], faculty_id, upload_folder: str) -> List[Dict[str, Any]]:
    """Delete one or more faculty-owned classroom resources, view logs, and uploaded files."""
    ids = _normalize_ids(resource_ids)
    f_oid = to_object_id(faculty_id)
    if not ids or not f_oid:
        return []

    deleted: List[Dict[str, Any]] = []
    files_to_remove: List[str] = []
    faculty_class_ids = {
        c["_id"] for c in db.classrooms.find({"faculty_id": f_oid}, {"_id": 1})
    }

    for rid in ids:
        row = db.classroom_resources.find_one(
            {"_id": rid},
            {"title": 1, "classroom_id": 1, "file_path": 1},
        )
        if not row or row.get("classroom_id") not in faculty_class_ids:
            continue
        if row.get("file_path"):
            files_to_remove.append(row["file_path"])
        db.resource_views.delete_many({"resource_id": rid})
        db.notification_reads.delete_many({"notif_id": f"res-{rid}"})
        db.classroom_resources.delete_one({"_id": rid})
        deleted.append(serialize_doc(row))

    for fp in files_to_remove:
        _remove_upload_file(fp, upload_folder)
    return deleted


def _collect_classroom_files(db, class_oid: ObjectId) -> List[str]:
    """Collect all uploaded file paths belonging to a classroom across collections."""
    files: List[str] = []
    for coll_name, field in (
        ("classroom_assignments", "attachment_path"),
        ("classroom_messages", "attachment_path"),
        ("classroom_resources", "file_path"),
        ("classroom_submissions", "file_path"),
        ("revision_notes", "file_path"),
    ):
        for row in db[coll_name].find({"classroom_id": class_oid}, {field: 1}):
            if row.get(field):
                files.append(row[field])
    return files


def delete_classroom_cascade(db, class_id, faculty_id, upload_folder: str) -> Optional[Dict[str, Any]]:
    """Delete an entire faculty-owned classroom, all dependent documents, and uploaded files."""
    c_oid = to_object_id(class_id)
    f_oid = to_object_id(faculty_id)
    if not c_oid or not f_oid:
        return None

    classroom = db.classrooms.find_one(
        {"_id": c_oid, "faculty_id": f_oid},
        {"class_name": 1, "class_code": 1},
    )
    if not classroom:
        return None

    files_to_remove = _collect_classroom_files(db, c_oid)

    vc_ids = [s["_id"] for s in db.vclass_sessions.find({"classroom_id": c_oid}, {"_id": 1})]
    if vc_ids:
        notif_docs = list(
            db.notifications.find({"notif_type": "vclass", "reference_id": {"$in": vc_ids}}, {"_id": 1})
        )
        notif_keys = [f"vclassnotif-{n['_id']}" for n in notif_docs]
        if notif_keys:
            db.notification_reads.delete_many({"notif_id": {"$in": notif_keys}})
        db.notifications.delete_many({"notif_type": "vclass", "reference_id": {"$in": vc_ids}})
        db.vclass_warnings.delete_many({"session_id": {"$in": vc_ids}})
        db.vclass_attendance.delete_many({"session_id": {"$in": vc_ids}})
        db.vclass_sessions.delete_many({"classroom_id": c_oid})

    test_ids = [t["_id"] for t in db.tests.find({"classroom_id": c_oid}, {"_id": 1})]
    if test_ids:
        db.test_violations.delete_many({"test_id": {"$in": test_ids}})
        db.test_answers.delete_many({"test_id": {"$in": test_ids}})
        db.test_attempts.delete_many({"test_id": {"$in": test_ids}})
        db.test_assignments.delete_many({"test_id": {"$in": test_ids}})
        db.test_questions.delete_many({"test_id": {"$in": test_ids}})
        db.tests.delete_many({"classroom_id": c_oid})

    db.resource_views.delete_many({"classroom_id": c_oid})
    db.classroom_submissions.delete_many({"classroom_id": c_oid})
    db.classroom_resources.delete_many({"classroom_id": c_oid})
    db.classroom_messages.delete_many({"classroom_id": c_oid})
    db.classroom_assignments.delete_many({"classroom_id": c_oid})
    db.classroom_members.delete_many({"classroom_id": c_oid})
    db.quiz_submissions.delete_many({"classroom_id": c_oid})
    db.quizzes.delete_many({"classroom_id": c_oid, "faculty_id": f_oid})
    db.revision_notes.delete_many({"classroom_id": c_oid})
    db.classrooms.delete_one({"_id": c_oid, "faculty_id": f_oid})

    for fp in files_to_remove:
        _remove_upload_file(fp, upload_folder)
    return serialize_doc(classroom)


# ── Faculty Settings & Manage Data Queries ────────────────────────────────────

def get_faculty_cleanup_items(db, faculty_id) -> Dict[str, List[Dict[str, Any]]]:
    """Fetch all faculty-owned V-Class sessions, tests, quizzes, assignments, and resources for cleanup."""
    f_oid = to_object_id(faculty_id)
    if not f_oid:
        return {"vclass_sessions": [], "tests": [], "quizzes": [], "assignments": [], "resources": []}

    classes_by_id = {
        c["_id"]: c
        for c in db.classrooms.find({"faculty_id": f_oid}, {"class_name": 1, "class_code": 1})
    }

    vclass_sessions = []
    for vs in db.vclass_sessions.find({"faculty_id": f_oid}).sort([("is_live", -1), ("_id", -1)]):
        cls = classes_by_id.get(vs.get("classroom_id"), {})
        doc = serialize_doc(vs)
        doc["class_name"] = cls.get("class_name")
        doc["participant_count"] = db.vclass_attendance.count_documents(
            {"session_id": vs["_id"], "status": {"$ne": "Absent"}}
        )
        vclass_sessions.append(doc)

    tests = []
    for t in db.tests.find({"faculty_id": f_oid}).sort("_id", -1):
        cls = classes_by_id.get(t.get("classroom_id"), {})
        doc = serialize_doc(t)
        doc["class_code"] = cls.get("class_code") or "ALL"
        doc["class_name"] = cls.get("class_name") or "General"
        doc["submissions_count"] = db.test_attempts.count_documents(
            {"test_id": t["_id"], "status": {"$in": ["Submitted", "Evaluated", "Terminated"]}}
        )
        tests.append(doc)

    quizzes = []
    for q in db.quizzes.find({"faculty_id": f_oid}).sort("_id", -1):
        cls = classes_by_id.get(q.get("classroom_id"), {})
        doc = serialize_doc(q)
        doc["class_code"] = cls.get("class_code") or "ALL"
        doc["class_name"] = cls.get("class_name") or "All Classes"
        doc["submissions_count"] = db.quiz_submissions.count_documents({"quiz_id": q["_id"]})
        quizzes.append(doc)

    raw_assignments = list(db.classroom_assignments.find({"faculty_id": f_oid}).sort("_id", -1).limit(100))
    stu_ids = list({a["student_id"] for a in raw_assignments if a.get("student_id")})
    users_by_id = {u["_id"]: u.get("name", "") for u in db.users.find({"_id": {"$in": stu_ids}}, {"name": 1})}
    assignments = []
    for ca in raw_assignments:
        cls = classes_by_id.get(ca.get("classroom_id"), {})
        doc = serialize_doc(ca)
        doc["class_code"] = cls.get("class_code", "")
        doc["class_name"] = cls.get("class_name", "")
        doc["student_name"] = users_by_id.get(ca.get("student_id"), "")
        doc["submissions_count"] = db.classroom_submissions.count_documents({"assignment_id": ca["_id"]})
        assignments.append(doc)

    faculty_cids = list(classes_by_id.keys())
    resources = []
    if faculty_cids:
        for r in db.classroom_resources.find({"classroom_id": {"$in": faculty_cids}}).sort("_id", -1).limit(100):
            cls = classes_by_id.get(r.get("classroom_id"), {})
            doc = serialize_doc(r)
            doc["class_code"] = cls.get("class_code", "")
            doc["class_name"] = cls.get("class_name", "")
            resources.append(doc)

    return {
        "vclass_sessions": vclass_sessions,
        "tests": tests,
        "quizzes": quizzes,
        "assignments": assignments,
        "resources": resources,
    }


def get_classroom_data_overview(db, class_id, faculty_id) -> Optional[Dict[str, Any]]:
    """Return classroom metadata and category counts for the selected faculty classroom."""
    c_oid = to_object_id(class_id)
    f_oid = to_object_id(faculty_id)
    if not c_oid or not f_oid:
        return None

    classroom = db.classrooms.find_one(
        {"_id": c_oid, "faculty_id": f_oid},
        {"class_name": 1, "class_code": 1, "created_at": 1},
    )
    if not classroom:
        return None

    notes_count = (
        db.classroom_resources.count_documents({"classroom_id": c_oid})
        + db.revision_notes.count_documents({"classroom_id": c_oid})
    )
    test_ids = [t["_id"] for t in db.tests.find({"classroom_id": c_oid}, {"_id": 1})]
    test_submissions = (
        db.test_attempts.count_documents({
            "test_id": {"$in": test_ids},
            "status": {"$in": ["Submitted", "Evaluated", "Terminated"]},
        })
        if test_ids
        else 0
    )

    counts = {
        "students": db.classroom_members.count_documents({"classroom_id": c_oid}),
        "assignments": db.classroom_assignments.count_documents({"classroom_id": c_oid}),
        "resources": notes_count,
        "tests": len(test_ids),
        "test_submissions": test_submissions,
        "quizzes": db.quizzes.count_documents({"classroom_id": c_oid}),
        "vclass_sessions": db.vclass_sessions.count_documents({"classroom_id": c_oid}),
    }
    return {"classroom": serialize_doc(classroom), "counts": counts}


def clear_classroom_categories(
    db,
    class_id,
    faculty_id,
    categories: Iterable[str],
    upload_folder: str,
    socketio=None,
) -> Optional[Dict[str, int]]:
    """Clear selected data categories (vclass, quizzes, test_submissions, assignments, resources) for a classroom."""
    c_oid = to_object_id(class_id)
    f_oid = to_object_id(faculty_id)
    if not c_oid or not f_oid:
        return None

    classroom = db.classrooms.find_one({"_id": c_oid, "faculty_id": f_oid}, {"_id": 1})
    if not classroom:
        return None

    selected = {str(c).strip() for c in (categories or []) if str(c).strip()}
    summary: Dict[str, int] = {}
    files_to_remove: List[str] = []

    if "vclass" in selected:
        sids = [s["_id"] for s in db.vclass_sessions.find({"classroom_id": c_oid, "faculty_id": f_oid}, {"_id": 1})]
        removed_vc = delete_vclass_sessions_bulk(db, sids, f_oid, socketio=socketio)
        summary["vclass"] = len(removed_vc)

    if "quizzes" in selected:
        qids = [q["_id"] for q in db.quizzes.find({"classroom_id": c_oid, "faculty_id": f_oid}, {"_id": 1})]
        removed_q = delete_quizzes_bulk(db, qids, f_oid)
        summary["quizzes"] = len(removed_q)

    if "test_submissions" in selected:
        tids = [t["_id"] for t in db.tests.find({"classroom_id": c_oid, "faculty_id": f_oid}, {"_id": 1})]
        removed_attempts = 0
        if tids:
            removed_attempts = db.test_attempts.count_documents({"test_id": {"$in": tids}})
            db.test_violations.delete_many({"test_id": {"$in": tids}})
            db.test_answers.delete_many({"test_id": {"$in": tids}})
            db.test_attempts.delete_many({"test_id": {"$in": tids}})
        summary["test_submissions"] = removed_attempts

    if "assignments" in selected:
        aids = [a["_id"] for a in db.classroom_assignments.find({"classroom_id": c_oid, "faculty_id": f_oid}, {"_id": 1})]
        removed_a = delete_assignments_bulk(db, aids, f_oid, upload_folder)
        summary["assignments"] = len(removed_a)

    if "resources" in selected:
        rids = [r["_id"] for r in db.classroom_resources.find({"classroom_id": c_oid}, {"_id": 1})]
        removed_r = delete_resources_bulk(db, rids, f_oid, upload_folder)
        note_docs = list(db.revision_notes.find({"classroom_id": c_oid}, {"file_path": 1}))
        for nd in note_docs:
            if nd.get("file_path"):
                files_to_remove.append(nd["file_path"])
        notes_deleted = db.revision_notes.delete_many({"classroom_id": c_oid}).deleted_count
        summary["resources"] = len(removed_r) + notes_deleted

    for fp in files_to_remove:
        _remove_upload_file(fp, upload_folder)

    return summary


# ── Classroom Export (Excel & CSV) ────────────────────────────────────────────

def _fetch_classroom_export_datasets(db, class_id, faculty_id) -> Optional[Dict[str, Any]]:
    """Collect Students, V-Class Attendance, Test Scores, Quiz Scores, and Assignments for a classroom."""
    c_oid = to_object_id(class_id)
    f_oid = to_object_id(faculty_id)
    if not c_oid or not f_oid:
        return None

    classroom = db.classrooms.find_one({"_id": c_oid, "faculty_id": f_oid})
    if not classroom:
        return None

    faculty_doc = db.users.find_one({"_id": f_oid}, {"name": 1})
    cls_dict = serialize_doc(classroom)
    cls_dict["faculty_name"] = faculty_doc.get("name", "") if faculty_doc else ""

    members = list(db.classroom_members.find({"classroom_id": c_oid}))
    vc_sessions = list(db.vclass_sessions.find({"classroom_id": c_oid}).sort("_id", -1))
    vc_map = {s["_id"]: s for s in vc_sessions}
    vc_att_docs = list(db.vclass_attendance.find({"session_id": {"$in": list(vc_map.keys())}})) if vc_map else []

    tests = list(db.tests.find({"classroom_id": c_oid}).sort("_id", -1))
    test_map = {t["_id"]: t for t in tests}
    test_attempts = list(db.test_attempts.find({"test_id": {"$in": list(test_map.keys())}})) if test_map else []

    quizzes = list(db.quizzes.find({"classroom_id": c_oid}).sort("_id", -1))
    quiz_map = {q["_id"]: q for q in quizzes}
    quiz_subs = list(db.quiz_submissions.find({"quiz_id": {"$in": list(quiz_map.keys())}}).sort("submitted_at", -1)) if quiz_map else []

    assignments_raw = list(db.classroom_assignments.find({"classroom_id": c_oid}).sort("deadline", 1))
    sub_by_assign = {
        s["assignment_id"]: s
        for s in db.classroom_submissions.find({"classroom_id": c_oid})
        if s.get("assignment_id")
    }

    all_sids = list(
        {m["student_id"] for m in members if m.get("student_id")}
        | {a["student_id"] for a in vc_att_docs if a.get("student_id")}
        | {ta["student_id"] for ta in test_attempts if ta.get("student_id")}
        | {ca["student_id"] for ca in assignments_raw if ca.get("student_id")}
    )
    users_by_id = {
        u["_id"]: u
        for u in db.users.find({"_id": {"$in": all_sids}}, {"name": 1, "email": 1, "current_streak": 1})
    }

    students = []
    for m in members:
        u = users_by_id.get(m.get("student_id"))
        if u:
            students.append({
                "user_id": str(u["_id"]),
                "name": u.get("name", ""),
                "email": u.get("email", ""),
                "joined_at": m.get("joined_at", ""),
                "streak": int(u.get("current_streak") or 0),
            })
    students.sort(key=lambda x: x["name"].lower())

    vclass_att = []
    for va in vc_att_docs:
        vs = vc_map.get(va.get("session_id"), {})
        u = users_by_id.get(va.get("student_id"), {})
        vclass_att.append({
            "session_title": vs.get("title", ""),
            "started_at": vs.get("started_at", ""),
            "ended_at": vs.get("ended_at", ""),
            "user_id": str(va.get("student_id", "")),
            "student_name": u.get("name", ""),
            "status": va.get("status", ""),
            "joined_at": va.get("joined_at", ""),
            "left_at": va.get("left_at", ""),
            "warning_count": int(va.get("warning_count") or 0),
            "removed_for_violation": int(va.get("removed_for_violation") or 0),
            "notes": va.get("notes", ""),
        })

    test_scores = []
    for ta in test_attempts:
        t = test_map.get(ta.get("test_id"), {})
        u = users_by_id.get(ta.get("student_id"), {})
        test_scores.append({
            "test_title": t.get("title", ""),
            "subject": t.get("subject", ""),
            "total_marks": t.get("total_marks", 0),
            "user_id": str(ta.get("student_id", "")),
            "student_name": u.get("name", ""),
            "status": ta.get("status", ""),
            "total_score": ta.get("total_score", 0),
            "max_marks": ta.get("max_marks", 0),
            "warning_count": int(ta.get("warning_count") or 0),
            "ended_at": ta.get("ended_at", ""),
        })

    quiz_scores = []
    for qs in quiz_subs:
        q = quiz_map.get(qs.get("quiz_id"), {})
        quiz_scores.append({
            "quiz_title": q.get("title", ""),
            "subject": q.get("subject", ""),
            "user_id": str(qs.get("student_id", "")),
            "student_name": qs.get("student_name", ""),
            "score": qs.get("score", 0),
            "correct_answers": qs.get("correct_answers", 0),
            "total_questions": qs.get("total_questions", 0),
            "submitted_at": qs.get("submitted_at", ""),
        })

    assignments = []
    for ca in assignments_raw:
        u = users_by_id.get(ca.get("student_id"), {})
        cs = sub_by_assign.get(ca["_id"], {})
        assignments.append({
            "task_name": ca.get("task_name", ""),
            "subject": ca.get("subject", ""),
            "deadline": ca.get("deadline", ""),
            "user_id": str(ca.get("student_id", "")),
            "student_name": u.get("name", ""),
            "status": cs.get("status") or ca.get("status", ""),
            "submitted_at": cs.get("submitted_at") or "",
            "grade": cs.get("grade") or "",
        })

    return {
        "classroom": cls_dict,
        "students": students,
        "vclass_attendance": vclass_att,
        "test_scores": test_scores,
        "quiz_scores": quiz_scores,
        "assignments": assignments,
    }


def export_classroom_xlsx(db, class_id, faculty_id) -> Optional[bytes]:
    """Generate a styled multi-sheet Excel (.xlsx) export of all records for a classroom."""
    data = _fetch_classroom_export_datasets(db, class_id, faculty_id)
    if not data:
        return None

    wb = Workbook()
    header_fill = PatternFill(start_color="0F766E", end_color="0F766E", fill_type="solid")
    header_font = Font(color="FFFFFF", bold=True, size=10)
    title_font = Font(color="0F172A", bold=True, size=13)
    thin_border = Border(
        left=Side(style="thin", color="CBD5E1"),
        right=Side(style="thin", color="CBD5E1"),
        top=Side(style="thin", color="CBD5E1"),
        bottom=Side(style="thin", color="CBD5E1"),
    )

    def _populate_sheet(ws, title_text: str, headers: List[str], rows: List[List[Any]]) -> None:
        ws.append([title_text])
        ws["A1"].font = title_font
        ws.append([])
        ws.append(headers)
        hdr_row = ws.max_row
        for cell in ws[hdr_row]:
            cell.fill = header_fill
            cell.font = header_font
            cell.alignment = Alignment(horizontal="left", vertical="center")
            cell.border = thin_border
        for r in rows:
            ws.append(r)
            for cell in ws[ws.max_row]:
                cell.border = thin_border
        for col_idx in range(1, len(headers) + 1):
            col_letter = get_column_letter(col_idx)
            max_len = max((len(str(ws.cell(row=r_idx, column=col_idx).value or "")) for r_idx in range(hdr_row, ws.max_row + 1)), default=10)
            ws.column_dimensions[col_letter].width = min(45, max(14, max_len + 4))

    cls = data["classroom"]
    ws_summary = wb.active
    ws_summary.title = "Summary"
    _populate_sheet(
        ws_summary,
        f"Classroom Export — {cls['class_name']} ({cls['class_code']})",
        ["Metric", "Value"],
        [
            ["Classroom Name", cls["class_name"]],
            ["Class Code", cls["class_code"]],
            ["Faculty", cls["faculty_name"]],
            ["Total Enrolled Students", len(data["students"])],
            ["V-Class Attendance Records", len(data["vclass_attendance"])],
            ["Test Score Records", len(data["test_scores"])],
            ["Quiz Score Records", len(data["quiz_scores"])],
            ["Assignment Records", len(data["assignments"])],
        ],
    )

    _populate_sheet(
        wb.create_sheet("Students"),
        "Enrolled Students",
        ["User ID", "Student Name", "Email", "Joined At", "Streak (Days)"],
        [[s["user_id"], s["name"], s["email"], s["joined_at"] or "", s["streak"]] for s in data["students"]],
    )
    _populate_sheet(
        wb.create_sheet("V-Class Attendance"),
        "V-Class Attendance",
        ["Session Title", "User ID", "Student Name", "Status", "Joined At", "Left At", "Warnings", "Removed", "Notes"],
        [
            [
                v["session_title"], v["user_id"], v["student_name"], v["status"],
                v["joined_at"] or "", v["left_at"] or "", v["warning_count"],
                "Yes" if v["removed_for_violation"] else "No", v["notes"] or "",
            ]
            for v in data["vclass_attendance"]
        ],
    )
    _populate_sheet(
        wb.create_sheet("Test Scores"),
        "Proctored Test Scores",
        ["Test Title", "Subject", "User ID", "Student Name", "Status", "Score", "Max Marks", "Warnings", "Submitted At"],
        [
            [
                t["test_title"], t["subject"] or "", t["user_id"], t["student_name"],
                t["status"], t["total_score"], t["max_marks"], t["warning_count"], t["ended_at"] or "",
            ]
            for t in data["test_scores"]
        ],
    )
    _populate_sheet(
        wb.create_sheet("Quiz Scores"),
        "Quiz Scores",
        ["Quiz Title", "Subject", "User ID", "Student Name", "Score (%)", "Correct", "Total Questions", "Submitted At"],
        [
            [
                q["quiz_title"], q["subject"] or "", q["user_id"], q["student_name"],
                q["score"], q["correct_answers"], q["total_questions"], q["submitted_at"] or "",
            ]
            for q in data["quiz_scores"]
        ],
    )
    _populate_sheet(
        wb.create_sheet("Assignments"),
        "Assignment Status",
        ["Task Name", "Subject", "Deadline", "User ID", "Student Name", "Status", "Submitted At", "Grade"],
        [
            [
                a["task_name"], a["subject"], a["deadline"], a["user_id"],
                a["student_name"], a["status"], a["submitted_at"], a["grade"],
            ]
            for a in data["assignments"]
        ],
    )

    buf = io.BytesIO()
    wb.save(buf)
    buf.seek(0)
    return buf.getvalue()


def export_classroom_csv(db, class_id, faculty_id) -> Optional[str]:
    """Generate a UTF-8 CSV export covering Students, Attendance, Tests, Quizzes, and Assignments."""
    data = _fetch_classroom_export_datasets(db, class_id, faculty_id)
    if not data:
        return None

    cls = data["classroom"]
    out = io.StringIO()
    writer = csv.writer(out)
    writer.writerow(["Classroom", f"{cls['class_name']} ({cls['class_code']})", "Faculty", cls["faculty_name"]])
    writer.writerow([])

    writer.writerow(["=== ENROLLED STUDENTS ==="])
    writer.writerow(["User ID", "Student Name", "Email", "Joined At", "Streak (Days)"])
    for s in data["students"]:
        writer.writerow([s["user_id"], s["name"], s["email"], s["joined_at"] or "", s["streak"]])
    writer.writerow([])

    writer.writerow(["=== V-CLASS ATTENDANCE ==="])
    writer.writerow(["Session Title", "User ID", "Student Name", "Status", "Joined At", "Left At", "Warnings", "Removed", "Notes"])
    for v in data["vclass_attendance"]:
        writer.writerow([
            v["session_title"], v["user_id"], v["student_name"], v["status"],
            v["joined_at"] or "", v["left_at"] or "", v["warning_count"],
            "Yes" if v["removed_for_violation"] else "No", v["notes"] or "",
        ])
    writer.writerow([])

    writer.writerow(["=== TEST SCORES ==="])
    writer.writerow(["Test Title", "Subject", "User ID", "Student Name", "Status", "Score", "Max Marks", "Warnings", "Submitted At"])
    for t in data["test_scores"]:
        writer.writerow([
            t["test_title"], t["subject"] or "", t["user_id"], t["student_name"],
            t["status"], t["total_score"], t["max_marks"], t["warning_count"], t["ended_at"] or "",
        ])
    writer.writerow([])

    writer.writerow(["=== QUIZ SCORES ==="])
    writer.writerow(["Quiz Title", "Subject", "User ID", "Student Name", "Score (%)", "Correct", "Total Questions", "Submitted At"])
    for q in data["quiz_scores"]:
        writer.writerow([
            q["quiz_title"], q["subject"] or "", q["user_id"], q["student_name"],
            q["score"], q["correct_answers"], q["total_questions"], q["submitted_at"] or "",
        ])
    writer.writerow([])

    writer.writerow(["=== ASSIGNMENTS ==="])
    writer.writerow(["Task Name", "Subject", "Deadline", "User ID", "Student Name", "Status", "Submitted At", "Grade"])
    for a in data["assignments"]:
        writer.writerow([
            a["task_name"], a["subject"], a["deadline"], a["user_id"],
            a["student_name"], a["status"], a["submitted_at"], a["grade"],
        ])

    return out.getvalue()


# ── Student Personal Summary & Exports ────────────────────────────────────────

def get_student_personal_summary(db, student_id) -> Dict[str, Any]:
    """Build student study summary, official scores, submissions, and cleanup counts."""
    s_oid = to_object_id(student_id)
    if not s_oid:
        return {
            "streak": {"current_streak": 0, "longest_streak": 0, "last_activity_date": ""},
            "test_scores": [],
            "quiz_scores": [],
            "practice_quizzes": [],
            "assignments": [],
            "study_sessions": [],
            "extra_counts": {
                "practice_quizzes": 0,
                "notifications": 0,
                "official_tests": 0,
                "official_quizzes": 0,
                "assignment_submissions": 0,
            },
        }

    user_row = db.users.find_one(
        {"_id": s_oid},
        {"name": 1, "email": 1, "current_streak": 1, "longest_streak": 1, "last_activity_date": 1},
    )

    attempts = list(db.test_attempts.find({"student_id": s_oid}).sort("_id", -1))
    test_ids = list({a["test_id"] for a in attempts if a.get("test_id")})
    tests_map = {t["_id"]: t for t in db.tests.find({"_id": {"$in": test_ids}})} if test_ids else {}

    quiz_subs = list(db.quiz_submissions.find({"student_id": s_oid}).sort("_id", -1))
    quiz_ids = list({qs["quiz_id"] for qs in quiz_subs if qs.get("quiz_id")})
    quizzes_map = {q["_id"]: q for q in db.quizzes.find({"_id": {"$in": quiz_ids}})} if quiz_ids else {}

    ca_docs = list(db.classroom_assignments.find({"student_id": s_oid}).sort("_id", -1))
    all_cids = list(
        {t["classroom_id"] for t in tests_map.values() if t.get("classroom_id")}
        | {q["classroom_id"] for q in quizzes_map.values() if q.get("classroom_id")}
        | {ca["classroom_id"] for ca in ca_docs if ca.get("classroom_id")}
    )
    classes_map = {
        c["_id"]: c.get("class_code", "")
        for c in db.classrooms.find({"_id": {"$in": all_cids}}, {"class_code": 1})
    } if all_cids else {}

    test_scores = []
    for ta in attempts:
        t = tests_map.get(ta.get("test_id"), {})
        test_scores.append({
            "test_id": str(ta.get("test_id", "")),
            "title": t.get("title", ""),
            "subject": t.get("subject", ""),
            "class_code": classes_map.get(t.get("classroom_id"), ""),
            "status": ta.get("status", ""),
            "total_score": ta.get("total_score", 0),
            "max_marks": ta.get("max_marks", 0),
            "ended_at": ta.get("ended_at", ""),
        })

    quiz_scores = []
    for qs in quiz_subs:
        q = quizzes_map.get(qs.get("quiz_id"), {})
        quiz_scores.append({
            "quiz_id": str(qs.get("quiz_id", "")),
            "title": q.get("title", ""),
            "subject": q.get("subject", ""),
            "class_code": classes_map.get(q.get("classroom_id"), ""),
            "score": qs.get("score", 0),
            "correct_answers": qs.get("correct_answers", 0),
            "total_questions": qs.get("total_questions", 0),
            "submitted_at": qs.get("submitted_at", ""),
        })

    practice_quizzes = [
        {
            "id": str(pq["_id"]),
            "source_name": pq.get("source_name", ""),
            "total_questions": pq.get("total_questions", 0),
            "correct_answers": pq.get("correct_answers", 0),
            "score": pq.get("score", 0),
            "created_at": pq.get("created_at", ""),
        }
        for pq in db.quiz_attempts.find({"user_id": s_oid}).sort("_id", -1)
    ]

    ca_ids = [ca["_id"] for ca in ca_docs]
    subs_by_aid = {
        s["assignment_id"]: s
        for s in db.classroom_submissions.find({"assignment_id": {"$in": ca_ids}})
    } if ca_ids else {}

    assignments = []
    for ca in ca_docs:
        cs = subs_by_aid.get(ca["_id"], {})
        assignments.append({
            "assignment_id": str(ca["_id"]),
            "task_name": ca.get("task_name", ""),
            "subject": ca.get("subject", ""),
            "deadline": ca.get("deadline", ""),
            "class_code": classes_map.get(ca.get("classroom_id"), ""),
            "status": cs.get("status") or ca.get("status", ""),
            "submitted_at": cs.get("submitted_at") or "",
            "grade": cs.get("grade") or "",
        })

    study_sessions = [
        {
            "subject": s.get("subject", ""),
            "hours": s.get("hours", 0),
            "date": s.get("date", ""),
        }
        for s in db.study_sessions.find({"user_id": s_oid}).sort([("date", -1), ("_id", -1)]).limit(100)
    ]

    notif_count = (
        db.notifications.count_documents({"user_id": s_oid})
        + db.notification_reads.count_documents({"user_id": s_oid})
    )

    streak_dict = {
        "name": user_row.get("name", "") if user_row else "",
        "email": user_row.get("email", "") if user_row else "",
        "current_streak": int((user_row or {}).get("current_streak") or 0),
        "longest_streak": int((user_row or {}).get("longest_streak") or 0),
        "last_activity_date": (user_row or {}).get("last_activity_date") or "",
    }

    return {
        "streak": streak_dict,
        "test_scores": test_scores,
        "quiz_scores": quiz_scores,
        "practice_quizzes": practice_quizzes,
        "assignments": assignments,
        "study_sessions": study_sessions,
        "extra_counts": {
            "practice_quizzes": len(practice_quizzes),
            "notifications": notif_count,
            "official_tests": len(test_scores),
            "official_quizzes": len(quiz_scores),
            "assignment_submissions": sum(1 for a in assignments if a["submitted_at"]),
        },
    }


def export_student_data_json(db, student_id) -> Dict[str, Any]:
    """Return a JSON-serializable dictionary of a student's study history, scores, and streak."""
    s_oid = to_object_id(student_id)
    summary = get_student_personal_summary(db, student_id)
    tasks = [
        {
            "task_name": t.get("task_name", ""),
            "subject": t.get("subject", ""),
            "deadline": t.get("deadline", ""),
            "status": t.get("status", ""),
            "created_at": t.get("created_at", ""),
        }
        for t in (db.tasks.find({"user_id": s_oid}).sort("deadline", 1) if s_oid else [])
    ]
    return {
        "streak_summary": summary["streak"],
        "study_sessions": summary["study_sessions"],
        "planner_tasks": tasks,
        "official_test_scores": summary["test_scores"],
        "official_quiz_scores": summary["quiz_scores"],
        "personal_practice_quizzes": summary["practice_quizzes"],
        "assignment_submissions": summary["assignments"],
    }


def export_student_data_csv(db, student_id) -> str:
    """Return a structured UTF-8 CSV of a student's streak summary, study history, scores, and submissions."""
    payload = export_student_data_json(db, student_id)
    out = io.StringIO()
    writer = csv.writer(out)

    st = payload["streak_summary"]
    writer.writerow(["=== STREAK SUMMARY ==="])
    writer.writerow(["Name", "Email", "Current Streak", "Longest Streak", "Last Activity Date"])
    writer.writerow([st.get("name", ""), st.get("email", ""), st.get("current_streak", 0), st.get("longest_streak", 0), st.get("last_activity_date", "")])
    writer.writerow([])

    writer.writerow(["=== STUDY SESSIONS ==="])
    writer.writerow(["Date", "Subject", "Hours"])
    for s in payload["study_sessions"]:
        writer.writerow([s["date"], s["subject"], s["hours"]])
    writer.writerow([])

    writer.writerow(["=== OFFICIAL TEST SCORES ==="])
    writer.writerow(["Title", "Subject", "Class Code", "Status", "Score", "Max Marks", "Ended At"])
    for t in payload["official_test_scores"]:
        writer.writerow([t["title"], t["subject"], t["class_code"], t["status"], t["total_score"], t["max_marks"], t["ended_at"] or ""])
    writer.writerow([])

    writer.writerow(["=== OFFICIAL QUIZ SCORES ==="])
    writer.writerow(["Title", "Subject", "Class Code", "Score (%)", "Correct", "Total Questions", "Submitted At"])
    for q in payload["official_quiz_scores"]:
        writer.writerow([q["title"], q["subject"], q["class_code"], q["score"], q["correct_answers"], q["total_questions"], q["submitted_at"] or ""])
    writer.writerow([])

    writer.writerow(["=== PRACTICE QUIZZES ==="])
    writer.writerow(["Source Name", "Score (%)", "Correct", "Total Questions", "Created At"])
    for pq in payload["personal_practice_quizzes"]:
        writer.writerow([pq["source_name"], pq["score"], pq["correct_answers"], pq["total_questions"], pq["created_at"] or ""])
    writer.writerow([])

    writer.writerow(["=== ASSIGNMENT SUBMISSIONS ==="])
    writer.writerow(["Task Name", "Subject", "Class Code", "Deadline", "Status", "Submitted At", "Grade"])
    for a in payload["assignment_submissions"]:
        writer.writerow([a["task_name"], a["subject"], a["class_code"], a["deadline"], a["status"], a["submitted_at"], a["grade"]])

    return out.getvalue()
