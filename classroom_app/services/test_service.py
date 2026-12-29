"""Proctored test management, assignment, roster, and evaluation query services."""

import json
from utils.test_manager import (
    STATUS_UPCOMING as TEST_STATUS_UPCOMING,
    STATUS_ACTIVE as TEST_STATUS_ACTIVE,
    STATUS_SUBMITTED as TEST_STATUS_SUBMITTED,
    STATUS_EVALUATED as TEST_STATUS_EVALUATED,
    STATUS_TERMINATED as TEST_STATUS_TERMINATED,
    DEFAULT_MAX_WARNINGS as TEST_MAX_WARNINGS,
    format_dt_display as _format_test_dt,
    get_test_window_state as _get_test_window_state,
    compute_attempt_remaining_seconds as _compute_test_remaining,
    resolve_student_test_status as _resolve_student_test_status,
    get_assigned_student_ids as _get_test_assigned_student_ids,
    finalize_expired_attempt_if_needed as _finalize_expired_test_attempt,
)


def parse_test_questions_payload(raw_questions):
    """Validate and normalize MCQ, Q&A, and Coding questions from JSON payload."""
    normalized = []
    if not isinstance(raw_questions, list):
        return normalized

    for idx, rq in enumerate(raw_questions):
        if not isinstance(rq, dict):
            continue
        q_type = str(rq.get("question_type") or "mcq").strip().lower()
        if q_type not in ("mcq", "qa", "coding"):
            q_type = "mcq"

        q_text = str(rq.get("question_text") or "").strip()
        if not q_text:
            continue

        try:
            marks = max(0.5, float(rq.get("marks") or 1))
        except (TypeError, ValueError):
            marks = 1.0

        mcq_multiple = 1 if rq.get("mcq_multiple") else 0
        options = []
        correct_answers = []
        qa_expected = ""
        coding_problem = {}

        if q_type == "mcq":
            options = [str(o).strip() for o in (rq.get("options") or []) if str(o).strip()]
            if len(options) < 2:
                continue
            raw_correct = rq.get("correct_answers") or []
            if isinstance(raw_correct, str):
                raw_correct = [raw_correct]
            for ans in raw_correct:
                ans_str = str(ans).strip()
                if ans_str.isdigit() and int(ans_str) < len(options):
                    val = options[int(ans_str)]
                    if val not in correct_answers:
                        correct_answers.append(val)
                elif ans_str in options and ans_str not in correct_answers:
                    correct_answers.append(ans_str)
            if not correct_answers:
                correct_answers = [options[0]]
            if not mcq_multiple and len(correct_answers) > 1:
                correct_answers = correct_answers[:1]

        elif q_type == "qa":
            qa_expected = str(rq.get("qa_expected_answer") or "").strip()

        elif q_type == "coding":
            raw_prob = rq.get("coding_problem") or {}
            if not isinstance(raw_prob, dict):
                raw_prob = {}
            langs = [str(l).strip().lower() for l in (raw_prob.get("languages") or ["python"]) if str(l).strip()]
            if not langs:
                langs = ["python"]
            test_cases = []
            for tc in (raw_prob.get("test_cases") or []):
                if not isinstance(tc, dict):
                    continue
                tc_in = str(tc.get("input") or "")
                tc_out = str(tc.get("expected_output") or "")
                if tc_in.strip() or tc_out.strip():
                    test_cases.append({
                        "input": tc_in,
                        "expected_output": tc_out,
                        "is_hidden": bool(tc.get("is_hidden", False)),
                    })
            coding_problem = {
                "title": str(raw_prob.get("title") or "").strip(),
                "difficulty": str(raw_prob.get("difficulty") or "Medium").strip(),
                "constraints": str(raw_prob.get("constraints") or "").strip(),
                "sample_input": str(raw_prob.get("sample_input") or "").strip(),
                "sample_output": str(raw_prob.get("sample_output") or "").strip(),
                "languages": langs,
                "starter_code": raw_prob.get("starter_code") if isinstance(raw_prob.get("starter_code"), dict) else {},
                "test_cases": test_cases,
            }

        normalized.append({
            "question_order": idx,
            "question_type": q_type,
            "question_text": q_text,
            "marks": marks,
            "mcq_multiple": mcq_multiple,
            "options_json": json.dumps(options),
            "correct_answers_json": json.dumps(correct_answers),
            "qa_expected_answer": qa_expected,
            "coding_problem_json": json.dumps(coding_problem),
        })

    return normalized


def save_test_assignments_for_test(conn, test_id, assignment_scope, classroom_id, selected_student_ids):
    """Sync test_assignments rows for a classroom or explicitly selected students."""
    conn.execute("DELETE FROM test_assignments WHERE test_id = ?", (test_id,))
    student_ids = set()

    if assignment_scope == "classroom" and classroom_id:
        members = conn.execute(
            "SELECT student_id FROM classroom_members WHERE classroom_id = ?",
            (classroom_id,),
        ).fetchall()
        for m in members:
            student_ids.add(int(m["student_id"]))
    else:
        for sid in (selected_student_ids or []):
            if str(sid).isdigit():
                student_ids.add(int(sid))

    for sid in sorted(student_ids):
        conn.execute(
            """INSERT OR IGNORE INTO test_assignments (test_id, student_id, classroom_id)
               VALUES (?, ?, ?)""",
            (test_id, sid, classroom_id),
        )


def fetch_student_tests_for_user(conn, student_id):
    """Return all tests assigned to a student with resolved status and attempt summary."""
    rows = conn.execute(
        """SELECT DISTINCT t.*, c.class_name, u.name AS faculty_name
           FROM tests t
           JOIN users u ON u.id = t.faculty_id
           LEFT JOIN classrooms c ON c.id = t.classroom_id
           LEFT JOIN test_assignments ta ON ta.test_id = t.id AND ta.student_id = ?
           LEFT JOIN classroom_members cm ON cm.classroom_id = t.classroom_id AND cm.student_id = ?
           WHERE ta.student_id = ?
              OR (t.assignment_scope = 'classroom' AND t.classroom_id IS NOT NULL AND cm.student_id = ?)
           ORDER BY COALESCE(NULLIF(t.start_date, ''), t.created_at) DESC, t.id DESC""",
        (student_id, student_id, student_id, student_id),
    ).fetchall()

    result = []
    for row in rows:
        t_dict = dict(row)
        attempt = conn.execute(
            "SELECT * FROM test_attempts WHERE test_id = ? AND student_id = ?",
            (row["id"], student_id),
        ).fetchone()
        attempt = _finalize_expired_test_attempt(conn, row, attempt)

        q_counts = conn.execute(
            """SELECT COUNT(*) AS total,
                      SUM(CASE WHEN question_type = 'mcq' THEN 1 ELSE 0 END) AS mcq_count,
                      SUM(CASE WHEN question_type = 'qa' THEN 1 ELSE 0 END) AS qa_count,
                      SUM(CASE WHEN question_type = 'coding' THEN 1 ELSE 0 END) AS coding_count
               FROM test_questions WHERE test_id = ?""",
            (row["id"],),
        ).fetchone()

        resolved_status = _resolve_student_test_status(row, attempt)
        t_dict["resolved_status"] = resolved_status
        t_dict["window_state"] = _get_test_window_state(row)
        t_dict["question_count"] = q_counts["total"] if q_counts else 0
        t_dict["mcq_count"] = q_counts["mcq_count"] or 0 if q_counts else 0
        t_dict["qa_count"] = q_counts["qa_count"] or 0 if q_counts else 0
        t_dict["coding_count"] = q_counts["coding_count"] or 0 if q_counts else 0
        t_dict["start_display"] = _format_test_dt(row["start_date"])
        t_dict["deadline_display"] = _format_test_dt(row["deadline"])
        t_dict["attempt"] = dict(attempt) if attempt else None
        t_dict["results_available"] = bool(
            attempt
            and (int(row["results_published"] or 0) == 1 or int(attempt["results_published"] or 0) == 1)
            and attempt["status"] in (TEST_STATUS_SUBMITTED, TEST_STATUS_EVALUATED, TEST_STATUS_TERMINATED)
        )
        result.append(t_dict)
    return result


def get_faculty_classrooms_and_students(conn, faculty_id):
    """Return a faculty user's classrooms and deduplicated enrolled students."""
    classrooms = conn.execute(
        "SELECT id, class_name, class_code FROM classrooms WHERE faculty_id = ? ORDER BY class_name ASC",
        (faculty_id,),
    ).fetchall()
    students_rows = conn.execute(
        """SELECT u.id, u.name, u.email, cm.classroom_id, c.class_name
           FROM classrooms c
           JOIN classroom_members cm ON cm.classroom_id = c.id
           JOIN users u ON u.id = cm.student_id
           WHERE c.faculty_id = ?
           ORDER BY u.name COLLATE NOCASE""",
        (faculty_id,),
    ).fetchall()
    students_by_id = {}
    for sr in students_rows:
        sid = sr["id"]
        if sid not in students_by_id:
            students_by_id[sid] = {
                "id": sid,
                "name": sr["name"],
                "email": sr["email"],
                "classroom_ids": [],
                "class_names": [],
            }
        students_by_id[sid]["classroom_ids"].append(sr["classroom_id"])
        students_by_id[sid]["class_names"].append(sr["class_name"])
    return [dict(c) for c in classrooms], list(students_by_id.values())


def build_faculty_test_roster(conn, test_row):
    """Build complete student-wise performance and proctoring roster for a test."""
    test_id = test_row["id"]
    assigned_ids = _get_test_assigned_student_ids(conn, test_row)
    attempts = conn.execute(
        "SELECT * FROM test_attempts WHERE test_id = ?",
        (test_id,),
    ).fetchall()
    attempt_by_sid = {}
    for att in attempts:
        att = _finalize_expired_test_attempt(conn, test_row, att)
        attempt_by_sid[int(att["student_id"])] = att
        if int(att["student_id"]) not in assigned_ids:
            assigned_ids.append(int(att["student_id"]))

    roster = []
    for sid in assigned_ids:
        user_row = conn.execute(
            "SELECT id, name, email, avatar FROM users WHERE id = ?",
            (sid,),
        ).fetchone()
        if not user_row:
            continue
        att = attempt_by_sid.get(sid)
        resolved_status = _resolve_student_test_status(test_row, att)
        rem_sec = _compute_test_remaining(test_row, att) if (att and att["status"] == TEST_STATUS_ACTIVE) else 0

        violations = []
        if att:
            v_rows = conn.execute(
                """SELECT * FROM test_violations
                   WHERE attempt_id = ?
                   ORDER BY id DESC""",
                (att["id"],),
            ).fetchall()
            violations = [dict(v) for v in v_rows]

        tab_switches = sum(1 for v in violations if v["violation_type"] in ("tab_switch", "window_hidden", "window_blur"))
        fullscreen_exits = sum(1 for v in violations if v["violation_type"] == "fullscreen_exit")
        copy_attempts = sum(1 for v in violations if v["violation_type"] in ("copy_paste", "context_menu", "drag_drop"))
        camera_drops = sum(1 for v in violations if v["violation_type"] in ("camera_disconnected", "camera_denied"))

        roster.append({
            "student_id": sid,
            "student_name": user_row["name"],
            "student_email": user_row["email"],
            "avatar": user_row["avatar"] or "",
            "attempt_id": att["id"] if att else None,
            "status": resolved_status,
            "raw_status": att["status"] if att else resolved_status,
            "started_at": att["started_at"] if att else None,
            "ended_at": att["ended_at"] if att else None,
            "remaining_seconds": rem_sec,
            "camera_permission": att["camera_permission"] if att else "pending",
            "camera_connected": bool(att["camera_connected"]) if att else False,
            "fullscreen_active": bool(att["fullscreen_active"]) if att else False,
            "warning_count": att["warning_count"] if att else 0,
            "max_warnings": att["max_warnings"] if att else int(test_row["max_warnings"] or TEST_MAX_WARNINGS),
            "termination_reason": att["termination_reason"] if att else "",
            "auto_score": float(att["auto_score"] or 0) if att else 0.0,
            "manual_score": float(att["manual_score"] or 0) if att else 0.0,
            "total_score": float(att["total_score"] or 0) if att else 0.0,
            "max_marks": float(att["max_marks"] or test_row["total_marks"] or 0) if att else float(test_row["total_marks"] or 0),
            "faculty_feedback": att["faculty_feedback"] if att else "",
            "evaluated_at": att["evaluated_at"] if att else None,
            "results_published": bool(att["results_published"]) if att else bool(test_row["results_published"]),
            "tab_switches": tab_switches,
            "fullscreen_exits": fullscreen_exits,
            "copy_attempts": copy_attempts,
            "camera_drops": camera_drops,
            "violations": violations,
        })

    return roster
