"""Service helpers for Faculty & Student Settings, Cleanup, Cascade Deletes, and Data Exports."""

import csv
import io
import os
from typing import Any, Dict, Iterable, List, Optional

from openpyxl import Workbook
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.utils import get_column_letter

from classroom_app.services.vclass_service import delete_vclass_session
from classroom_app.sockets.vclass_sockets import emit_vclass_ended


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


def _normalize_ids(raw_ids: Iterable[Any]) -> List[int]:
    """Convert an iterable of IDs to a deduplicated list of positive ints."""
    out: List[int] = []
    seen = set()
    for val in raw_ids or []:
        try:
            iv = int(val)
        except (TypeError, ValueError):
            continue
        if iv > 0 and iv not in seen:
            seen.add(iv)
            out.append(iv)
    return out


# ── Faculty Cleanup & Cascade Deletes ─────────────────────────────────────────

def delete_vclass_sessions_bulk(conn, session_ids: Iterable[Any], faculty_id: int, socketio=None) -> List[Dict[str, Any]]:
    """Delete one or more faculty-owned V-Class sessions and emit end notifications if live."""
    ids = _normalize_ids(session_ids)
    deleted: List[Dict[str, Any]] = []
    for sid in ids:
        row = delete_vclass_session(conn, sid, faculty_id)
        if row:
            deleted.append(row)
            if socketio and int(row.get("is_live") or 0) == 1:
                emit_vclass_ended(socketio, row.get("room_name", ""), sid)
    return deleted


def delete_tests_bulk(conn, test_ids: Iterable[Any], faculty_id: int) -> List[Dict[str, Any]]:
    """Cascade-delete one or more faculty-owned tests and all child records."""
    ids = _normalize_ids(test_ids)
    if not ids:
        return []
    deleted: List[Dict[str, Any]] = []
    with conn:
        for tid in ids:
            row = conn.execute(
                "SELECT id, title, classroom_id FROM tests WHERE id = ? AND faculty_id = ?",
                (tid, faculty_id),
            ).fetchone()
            if not row:
                continue
            conn.execute("DELETE FROM test_violations WHERE test_id = ?", (tid,))
            conn.execute("DELETE FROM test_answers WHERE test_id = ?", (tid,))
            conn.execute("DELETE FROM test_attempts WHERE test_id = ?", (tid,))
            conn.execute("DELETE FROM test_assignments WHERE test_id = ?", (tid,))
            conn.execute("DELETE FROM test_questions WHERE test_id = ?", (tid,))
            conn.execute("DELETE FROM notification_reads WHERE notif_id = ? OR notif_id LIKE ?", (f"testactive-{tid}", f"testres-{tid}-%"))
            conn.execute("DELETE FROM tests WHERE id = ? AND faculty_id = ?", (tid, faculty_id))
            deleted.append(dict(row))
    return deleted


def delete_quizzes_bulk(conn, quiz_ids: Iterable[Any], faculty_id: int) -> List[Dict[str, Any]]:
    """Cascade-delete one or more faculty-owned quizzes and student submissions."""
    ids = _normalize_ids(quiz_ids)
    if not ids:
        return []
    deleted: List[Dict[str, Any]] = []
    with conn:
        for qid in ids:
            row = conn.execute(
                "SELECT id, title, classroom_id FROM quizzes WHERE id = ? AND faculty_id = ?",
                (qid, faculty_id),
            ).fetchone()
            if not row:
                continue
            conn.execute("DELETE FROM quiz_submissions WHERE quiz_id = ?", (qid,))
            conn.execute("DELETE FROM notification_reads WHERE notif_id = ? OR notif_id LIKE ?", (f"livequiz-{qid}", f"quizsub-%"))
            conn.execute("DELETE FROM quizzes WHERE id = ? AND faculty_id = ?", (qid, faculty_id))
            deleted.append(dict(row))
    return deleted


def delete_assignments_bulk(conn, assignment_ids: Iterable[Any], faculty_id: int, upload_folder: str) -> List[Dict[str, Any]]:
    """Cascade-delete one or more faculty-owned classroom assignments, submissions, and files."""
    ids = _normalize_ids(assignment_ids)
    if not ids:
        return []
    deleted: List[Dict[str, Any]] = []
    files_to_remove: List[str] = []
    with conn:
        for aid in ids:
            row = conn.execute(
                "SELECT id, task_name, classroom_id, student_id, attachment_path FROM classroom_assignments WHERE id = ? AND faculty_id = ?",
                (aid, faculty_id),
            ).fetchone()
            if not row:
                continue
            if row["attachment_path"]:
                files_to_remove.append(row["attachment_path"])
            for s in conn.execute("SELECT id, file_path FROM classroom_submissions WHERE assignment_id = ?", (aid,)).fetchall():
                if s["file_path"]:
                    files_to_remove.append(s["file_path"])
                conn.execute("DELETE FROM notification_reads WHERE notif_id = ? OR notif_id = ?", (f"sub-{s['id']}", f"grade-{s['id']}"))
            conn.execute("DELETE FROM classroom_submissions WHERE assignment_id = ?", (aid,))
            conn.execute("DELETE FROM notification_reads WHERE notif_id = ?", (f"cassign-{aid}",))
            conn.execute("DELETE FROM classroom_assignments WHERE id = ? AND faculty_id = ?", (aid, faculty_id))
            deleted.append(dict(row))

    for fp in files_to_remove:
        _remove_upload_file(fp, upload_folder)
    return deleted


def delete_resources_bulk(conn, resource_ids: Iterable[Any], faculty_id: int, upload_folder: str) -> List[Dict[str, Any]]:
    """Delete one or more faculty-owned classroom resources, view logs, and uploaded files."""
    ids = _normalize_ids(resource_ids)
    if not ids:
        return []
    deleted: List[Dict[str, Any]] = []
    files_to_remove: List[str] = []
    with conn:
        for rid in ids:
            row = conn.execute(
                """SELECT r.id, r.title, r.classroom_id, r.file_path
                   FROM classroom_resources r
                   JOIN classrooms c ON c.id = r.classroom_id
                   WHERE r.id = ? AND c.faculty_id = ?""",
                (rid, faculty_id),
            ).fetchone()
            if not row:
                continue
            if row["file_path"]:
                files_to_remove.append(row["file_path"])
            conn.execute("DELETE FROM resource_views WHERE resource_id = ?", (rid,))
            conn.execute("DELETE FROM notification_reads WHERE notif_id = ?", (f"res-{rid}",))
            conn.execute("DELETE FROM classroom_resources WHERE id = ?", (rid,))
            deleted.append(dict(row))

    for fp in files_to_remove:
        _remove_upload_file(fp, upload_folder)
    return deleted


def _collect_classroom_files(conn, class_id: int) -> List[str]:
    """Collect all uploaded file paths belonging to a classroom across tables."""
    files: List[str] = []
    for table, col in (
        ("classroom_assignments", "attachment_path"),
        ("classroom_messages", "attachment_path"),
        ("classroom_resources", "file_path"),
        ("classroom_submissions", "file_path"),
        ("revision_notes", "file_path"),
    ):
        for row in conn.execute(f"SELECT {col} FROM {table} WHERE classroom_id = ?", (class_id,)).fetchall():
            if row and row[col]:
                files.append(row[col])
    return files


def delete_classroom_cascade(conn, class_id: int, faculty_id: int, upload_folder: str) -> Optional[Dict[str, Any]]:
    """Delete an entire faculty-owned classroom, all dependent database rows, and uploaded files."""
    classroom = conn.execute(
        "SELECT id, class_name, class_code FROM classrooms WHERE id = ? AND faculty_id = ?",
        (class_id, faculty_id),
    ).fetchone()
    if not classroom:
        return None

    files_to_remove = _collect_classroom_files(conn, class_id)
    with conn:
        notif_rows = conn.execute(
            """SELECT id FROM notifications
               WHERE notif_type = 'vclass'
                 AND reference_id IN (SELECT id FROM vclass_sessions WHERE classroom_id = ?)""",
            (class_id,),
        ).fetchall()
        for n in notif_rows:
            conn.execute("DELETE FROM notification_reads WHERE notif_id = ?", (f"vclassnotif-{n['id']}",))

        conn.execute(
            """DELETE FROM notifications
               WHERE notif_type = 'vclass'
                 AND reference_id IN (SELECT id FROM vclass_sessions WHERE classroom_id = ?)""",
            (class_id,),
        )
        conn.execute("DELETE FROM vclass_warnings WHERE session_id IN (SELECT id FROM vclass_sessions WHERE classroom_id = ?)", (class_id,))
        conn.execute("DELETE FROM vclass_attendance WHERE session_id IN (SELECT id FROM vclass_sessions WHERE classroom_id = ?)", (class_id,))
        conn.execute("DELETE FROM vclass_sessions WHERE classroom_id = ?", (class_id,))

        test_ids = [r["id"] for r in conn.execute("SELECT id FROM tests WHERE classroom_id = ?", (class_id,)).fetchall()]
        for tid in test_ids:
            conn.execute("DELETE FROM test_violations WHERE test_id = ?", (tid,))
            conn.execute("DELETE FROM test_answers WHERE test_id = ?", (tid,))
            conn.execute("DELETE FROM test_attempts WHERE test_id = ?", (tid,))
            conn.execute("DELETE FROM test_assignments WHERE test_id = ?", (tid,))
            conn.execute("DELETE FROM test_questions WHERE test_id = ?", (tid,))
        conn.execute("DELETE FROM tests WHERE classroom_id = ?", (class_id,))

        conn.execute("DELETE FROM resource_views WHERE classroom_id = ?", (class_id,))
        conn.execute("DELETE FROM classroom_submissions WHERE classroom_id = ?", (class_id,))
        conn.execute("DELETE FROM classroom_resources WHERE classroom_id = ?", (class_id,))
        conn.execute("DELETE FROM classroom_messages WHERE classroom_id = ?", (class_id,))
        conn.execute("DELETE FROM classroom_assignments WHERE classroom_id = ?", (class_id,))
        conn.execute("DELETE FROM classroom_members WHERE classroom_id = ?", (class_id,))
        conn.execute("DELETE FROM quiz_submissions WHERE classroom_id = ?", (class_id,))
        conn.execute("DELETE FROM quizzes WHERE classroom_id = ? AND faculty_id = ?", (class_id, faculty_id))
        conn.execute("DELETE FROM revision_notes WHERE classroom_id = ?", (class_id,))
        conn.execute("DELETE FROM classrooms WHERE id = ? AND faculty_id = ?", (class_id, faculty_id))

    for fp in files_to_remove:
        _remove_upload_file(fp, upload_folder)
    return dict(classroom)


# ── Faculty Settings & Manage Data Queries ────────────────────────────────────

def get_faculty_cleanup_items(conn, faculty_id: int) -> Dict[str, List[Dict[str, Any]]]:
    """Fetch all faculty-owned V-Class sessions, tests, quizzes, assignments, and resources for cleanup."""
    vclass_rows = conn.execute(
        """SELECT vs.id, vs.title, vs.class_code, vs.started_at, vs.ended_at, vs.is_live, vs.proctored,
                  c.class_name,
                  (SELECT COUNT(*) FROM vclass_attendance va WHERE va.session_id = vs.id AND va.status != 'Absent') AS participant_count
           FROM vclass_sessions vs
           LEFT JOIN classrooms c ON c.id = vs.classroom_id
           WHERE vs.faculty_id = ?
           ORDER BY vs.is_live DESC, vs.id DESC""",
        (faculty_id,),
    ).fetchall()

    test_rows = conn.execute(
        """SELECT t.id, t.title, t.subject, t.deadline, t.start_date, t.total_marks, t.manual_status,
                  COALESCE(c.class_code, 'ALL') AS class_code,
                  COALESCE(c.class_name, 'General') AS class_name,
                  (SELECT COUNT(*) FROM test_attempts ta WHERE ta.test_id = t.id AND ta.status IN ('Submitted', 'Evaluated', 'Terminated')) AS submissions_count
           FROM tests t
           LEFT JOIN classrooms c ON c.id = t.classroom_id
           WHERE t.faculty_id = ?
           ORDER BY t.id DESC""",
        (faculty_id,),
    ).fetchall()

    quiz_rows = conn.execute(
        """SELECT q.id, q.title, q.subject, q.status, q.duration_minutes, q.created_at,
                  COALESCE(c.class_code, 'ALL') AS class_code,
                  COALESCE(c.class_name, 'All Classes') AS class_name,
                  (SELECT COUNT(*) FROM quiz_submissions qs WHERE qs.quiz_id = q.id) AS submissions_count
           FROM quizzes q
           LEFT JOIN classrooms c ON c.id = q.classroom_id
           WHERE q.faculty_id = ?
           ORDER BY q.id DESC""",
        (faculty_id,),
    ).fetchall()

    assignment_rows = conn.execute(
        """SELECT ca.id, ca.task_name, ca.subject, ca.deadline, ca.status, ca.created_at,
                  c.class_code, c.class_name, u.name AS student_name,
                  (SELECT COUNT(*) FROM classroom_submissions cs WHERE cs.assignment_id = ca.id) AS submissions_count
           FROM classroom_assignments ca
           JOIN classrooms c ON c.id = ca.classroom_id
           JOIN users u ON u.id = ca.student_id
           WHERE ca.faculty_id = ?
           ORDER BY ca.id DESC LIMIT 100""",
        (faculty_id,),
    ).fetchall()

    resource_rows = conn.execute(
        """SELECT r.id, r.title, r.resource_type, r.file_name, r.file_size, r.created_at,
                  c.class_code, c.class_name
           FROM classroom_resources r
           JOIN classrooms c ON c.id = r.classroom_id
           WHERE c.faculty_id = ?
           ORDER BY r.id DESC LIMIT 100""",
        (faculty_id,),
    ).fetchall()

    return {
        "vclass_sessions": [dict(r) for r in vclass_rows],
        "tests": [dict(r) for r in test_rows],
        "quizzes": [dict(r) for r in quiz_rows],
        "assignments": [dict(r) for r in assignment_rows],
        "resources": [dict(r) for r in resource_rows],
    }


def get_classroom_data_overview(conn, class_id: int, faculty_id: int) -> Optional[Dict[str, Any]]:
    """Return classroom metadata and category counts for the selected faculty classroom."""
    classroom = conn.execute(
        "SELECT id, class_name, class_code, created_at FROM classrooms WHERE id = ? AND faculty_id = ?",
        (class_id, faculty_id),
    ).fetchone()
    if not classroom:
        return None

    notes_count = conn.execute(
        "SELECT COUNT(*) FROM classroom_resources WHERE classroom_id = ?", (class_id,)
    ).fetchone()[0] + conn.execute(
        "SELECT COUNT(*) FROM revision_notes WHERE classroom_id = ?", (class_id,)
    ).fetchone()[0]

    counts = {
        "students": conn.execute("SELECT COUNT(*) FROM classroom_members WHERE classroom_id = ?", (class_id,)).fetchone()[0],
        "assignments": conn.execute("SELECT COUNT(*) FROM classroom_assignments WHERE classroom_id = ?", (class_id,)).fetchone()[0],
        "resources": notes_count,
        "tests": conn.execute("SELECT COUNT(*) FROM tests WHERE classroom_id = ?", (class_id,)).fetchone()[0],
        "test_submissions": conn.execute(
            """SELECT COUNT(*) FROM test_attempts ta
               JOIN tests t ON t.id = ta.test_id
               WHERE t.classroom_id = ? AND ta.status IN ('Submitted', 'Evaluated', 'Terminated')""",
            (class_id,),
        ).fetchone()[0],
        "quizzes": conn.execute("SELECT COUNT(*) FROM quizzes WHERE classroom_id = ?", (class_id,)).fetchone()[0],
        "vclass_sessions": conn.execute("SELECT COUNT(*) FROM vclass_sessions WHERE classroom_id = ?", (class_id,)).fetchone()[0],
    }
    return {"classroom": dict(classroom), "counts": counts}


def clear_classroom_categories(
    conn,
    class_id: int,
    faculty_id: int,
    categories: Iterable[str],
    upload_folder: str,
    socketio=None,
) -> Optional[Dict[str, int]]:
    """Clear selected data categories (vclass, quizzes, test_submissions, assignments, resources) for a classroom."""
    classroom = conn.execute(
        "SELECT id FROM classrooms WHERE id = ? AND faculty_id = ?",
        (class_id, faculty_id),
    ).fetchone()
    if not classroom:
        return None

    selected = {str(c).strip() for c in (categories or []) if str(c).strip()}
    summary: Dict[str, int] = {}
    files_to_remove: List[str] = []

    if "vclass" in selected:
        sids = [r["id"] for r in conn.execute("SELECT id FROM vclass_sessions WHERE classroom_id = ? AND faculty_id = ?", (class_id, faculty_id)).fetchall()]
        removed_vc = delete_vclass_sessions_bulk(conn, sids, faculty_id, socketio=socketio)
        summary["vclass"] = len(removed_vc)

    if "quizzes" in selected:
        qids = [r["id"] for r in conn.execute("SELECT id FROM quizzes WHERE classroom_id = ? AND faculty_id = ?", (class_id, faculty_id)).fetchall()]
        removed_q = delete_quizzes_bulk(conn, qids, faculty_id)
        summary["quizzes"] = len(removed_q)

    if "test_submissions" in selected:
        with conn:
            tids = [r["id"] for r in conn.execute("SELECT id FROM tests WHERE classroom_id = ? AND faculty_id = ?", (class_id, faculty_id)).fetchall()]
            removed_attempts = 0
            for tid in tids:
                removed_attempts += conn.execute("SELECT COUNT(*) FROM test_attempts WHERE test_id = ?", (tid,)).fetchone()[0]
                conn.execute("DELETE FROM test_violations WHERE test_id = ?", (tid,))
                conn.execute("DELETE FROM test_answers WHERE test_id = ?", (tid,))
                conn.execute("DELETE FROM test_attempts WHERE test_id = ?", (tid,))
            summary["test_submissions"] = removed_attempts

    if "assignments" in selected:
        aids = [r["id"] for r in conn.execute("SELECT id FROM classroom_assignments WHERE classroom_id = ? AND faculty_id = ?", (class_id, faculty_id)).fetchall()]
        removed_a = delete_assignments_bulk(conn, aids, faculty_id, upload_folder)
        summary["assignments"] = len(removed_a)

    if "resources" in selected:
        rids = [r["id"] for r in conn.execute("SELECT id FROM classroom_resources WHERE classroom_id = ?", (class_id,)).fetchall()]
        removed_r = delete_resources_bulk(conn, rids, faculty_id, upload_folder)
        note_files = [
            r["file_path"]
            for r in conn.execute("SELECT file_path FROM revision_notes WHERE classroom_id = ?", (class_id,)).fetchall()
            if r["file_path"]
        ]
        files_to_remove.extend(note_files)
        with conn:
            notes_deleted = conn.execute("SELECT COUNT(*) FROM revision_notes WHERE classroom_id = ?", (class_id,)).fetchone()[0]
            conn.execute("DELETE FROM revision_notes WHERE classroom_id = ?", (class_id,))
        summary["resources"] = len(removed_r) + notes_deleted

    for fp in files_to_remove:
        _remove_upload_file(fp, upload_folder)

    return summary


# ── Classroom Export (Excel & CSV) ────────────────────────────────────────────

def _fetch_classroom_export_datasets(conn, class_id: int, faculty_id: int) -> Optional[Dict[str, Any]]:
    """Collect Students, V-Class Attendance, Test Scores, Quiz Scores, and Assignments for a classroom."""
    classroom = conn.execute(
        """SELECT c.*, u.name AS faculty_name
           FROM classrooms c
           JOIN users u ON u.id = c.faculty_id
           WHERE c.id = ? AND c.faculty_id = ?""",
        (class_id, faculty_id),
    ).fetchone()
    if not classroom:
        return None

    students = conn.execute(
        """SELECT u.id AS user_id, u.name, u.email, cm.joined_at, COALESCE(u.current_streak, 0) AS streak
           FROM classroom_members cm
           JOIN users u ON u.id = cm.student_id
           WHERE cm.classroom_id = ?
           ORDER BY u.name COLLATE NOCASE""",
        (class_id,),
    ).fetchall()

    vclass_att = conn.execute(
        """SELECT vs.title AS session_title, vs.started_at, vs.ended_at,
                  u.id AS user_id, u.name AS student_name, va.status,
                  va.joined_at, va.left_at, va.warning_count, va.removed_for_violation, va.notes
           FROM vclass_attendance va
           JOIN vclass_sessions vs ON vs.id = va.session_id
           JOIN users u ON u.id = va.student_id
           WHERE vs.classroom_id = ?
           ORDER BY vs.id DESC, u.name COLLATE NOCASE""",
        (class_id,),
    ).fetchall()

    test_scores = conn.execute(
        """SELECT t.title AS test_title, t.subject, t.total_marks,
                  u.id AS user_id, u.name AS student_name, ta.status,
                  ta.total_score, ta.max_marks, ta.warning_count, ta.ended_at
           FROM test_attempts ta
           JOIN tests t ON t.id = ta.test_id
           JOIN users u ON u.id = ta.student_id
           WHERE t.classroom_id = ?
           ORDER BY t.id DESC, u.name COLLATE NOCASE""",
        (class_id,),
    ).fetchall()

    quiz_scores = conn.execute(
        """SELECT q.title AS quiz_title, q.subject,
                  qs.student_id AS user_id, qs.student_name,
                  qs.score, qs.correct_answers, qs.total_questions, qs.submitted_at
           FROM quiz_submissions qs
           JOIN quizzes q ON q.id = qs.quiz_id
           WHERE q.classroom_id = ?
           ORDER BY q.id DESC, qs.submitted_at DESC""",
        (class_id,),
    ).fetchall()

    assignments = conn.execute(
        """SELECT ca.task_name, ca.subject, ca.deadline,
                  u.id AS user_id, u.name AS student_name,
                  COALESCE(cs.status, ca.status) AS status,
                  COALESCE(cs.submitted_at, '') AS submitted_at,
                  COALESCE(cs.grade, '') AS grade
           FROM classroom_assignments ca
           JOIN users u ON u.id = ca.student_id
           LEFT JOIN classroom_submissions cs ON cs.assignment_id = ca.id
           WHERE ca.classroom_id = ?
           ORDER BY ca.deadline ASC, u.name COLLATE NOCASE""",
        (class_id,),
    ).fetchall()

    return {
        "classroom": dict(classroom),
        "students": [dict(r) for r in students],
        "vclass_attendance": [dict(r) for r in vclass_att],
        "test_scores": [dict(r) for r in test_scores],
        "quiz_scores": [dict(r) for r in quiz_scores],
        "assignments": [dict(r) for r in assignments],
    }


def export_classroom_xlsx(conn, class_id: int, faculty_id: int) -> Optional[bytes]:
    """Generate a styled multi-sheet Excel (.xlsx) export of all records for a classroom."""
    data = _fetch_classroom_export_datasets(conn, class_id, faculty_id)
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


def export_classroom_csv(conn, class_id: int, faculty_id: int) -> Optional[str]:
    """Generate a UTF-8 CSV export covering Students, Attendance, Tests, Quizzes, and Assignments."""
    data = _fetch_classroom_export_datasets(conn, class_id, faculty_id)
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

def get_student_personal_summary(conn, student_id: int) -> Dict[str, Any]:
    """Build student study summary, official scores, submissions, and cleanup counts."""
    user_row = conn.execute(
        """SELECT name, email, COALESCE(current_streak, 0) AS current_streak,
                  COALESCE(longest_streak, 0) AS longest_streak,
                  COALESCE(last_activity_date, '') AS last_activity_date
           FROM users WHERE id = ?""",
        (student_id,),
    ).fetchone()

    test_scores = conn.execute(
        """SELECT t.id AS test_id, t.title, t.subject, COALESCE(c.class_code, '') AS class_code,
                  ta.status, ta.total_score, ta.max_marks, ta.ended_at
           FROM test_attempts ta
           JOIN tests t ON t.id = ta.test_id
           LEFT JOIN classrooms c ON c.id = t.classroom_id
           WHERE ta.student_id = ?
           ORDER BY ta.id DESC""",
        (student_id,),
    ).fetchall()

    quiz_scores = conn.execute(
        """SELECT q.id AS quiz_id, q.title, q.subject, COALESCE(c.class_code, '') AS class_code,
                  qs.score, qs.correct_answers, qs.total_questions, qs.submitted_at
           FROM quiz_submissions qs
           JOIN quizzes q ON q.id = qs.quiz_id
           LEFT JOIN classrooms c ON c.id = q.classroom_id
           WHERE qs.student_id = ?
           ORDER BY qs.id DESC""",
        (student_id,),
    ).fetchall()

    practice_quizzes = conn.execute(
        """SELECT id, source_name, total_questions, correct_answers, score, created_at
           FROM quiz_attempts
           WHERE user_id = ?
           ORDER BY id DESC""",
        (student_id,),
    ).fetchall()

    assignments = conn.execute(
        """SELECT ca.id AS assignment_id, ca.task_name, ca.subject, ca.deadline, c.class_code,
                  COALESCE(cs.status, ca.status) AS status,
                  COALESCE(cs.submitted_at, '') AS submitted_at,
                  COALESCE(cs.grade, '') AS grade
           FROM classroom_assignments ca
           JOIN classrooms c ON c.id = ca.classroom_id
           LEFT JOIN classroom_submissions cs ON cs.assignment_id = ca.id
           WHERE ca.student_id = ?
           ORDER BY ca.id DESC""",
        (student_id,),
    ).fetchall()

    study_sessions = conn.execute(
        "SELECT subject, hours, date FROM study_sessions WHERE user_id = ? ORDER BY date DESC, id DESC LIMIT 100",
        (student_id,),
    ).fetchall()

    notif_count = (
        conn.execute("SELECT COUNT(*) FROM notifications WHERE user_id = ?", (student_id,)).fetchone()[0]
        + conn.execute("SELECT COUNT(*) FROM notification_reads WHERE user_id = ?", (student_id,)).fetchone()[0]
    )

    return {
        "streak": dict(user_row) if user_row else {"current_streak": 0, "longest_streak": 0, "last_activity_date": ""},
        "test_scores": [dict(r) for r in test_scores],
        "quiz_scores": [dict(r) for r in quiz_scores],
        "practice_quizzes": [dict(r) for r in practice_quizzes],
        "assignments": [dict(r) for r in assignments],
        "study_sessions": [dict(r) for r in study_sessions],
        "extra_counts": {
            "practice_quizzes": len(practice_quizzes),
            "notifications": notif_count,
            "official_tests": len(test_scores),
            "official_quizzes": len(quiz_scores),
            "assignment_submissions": sum(1 for a in assignments if a["submitted_at"]),
        },
    }


def export_student_data_json(conn, student_id: int) -> Dict[str, Any]:
    """Return a JSON-serializable dictionary of a student's study history, scores, and streak."""
    summary = get_student_personal_summary(conn, student_id)
    tasks = conn.execute(
        "SELECT task_name, subject, deadline, status, created_at FROM tasks WHERE user_id = ? ORDER BY deadline",
        (student_id,),
    ).fetchall()
    return {
        "streak_summary": summary["streak"],
        "study_sessions": summary["study_sessions"],
        "planner_tasks": [dict(t) for t in tasks],
        "official_test_scores": summary["test_scores"],
        "official_quiz_scores": summary["quiz_scores"],
        "personal_practice_quizzes": summary["practice_quizzes"],
        "assignment_submissions": summary["assignments"],
    }


def export_student_data_csv(conn, student_id: int) -> str:
    """Return a structured UTF-8 CSV of a student's streak summary, study history, scores, and submissions."""
    payload = export_student_data_json(conn, student_id)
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
