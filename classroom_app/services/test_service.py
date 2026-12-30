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


def save_test_assignments_for_test(db, test_id, assignment_scope, classroom_id, selected_student_ids):
    """Sync test_assignments documents for a classroom or explicitly selected students."""
    from classroom_app.utils.mongo_helpers import to_object_id

    test_oid = to_object_id(test_id)
    if not test_oid:
        return
    db.test_assignments.delete_many({"test_id": test_oid})

    c_oid = to_object_id(classroom_id) if classroom_id else None
    student_oids = set()

    if assignment_scope == "classroom" and c_oid:
        for m in db.classroom_members.find({"classroom_id": c_oid}, {"student_id": 1}):
            if m.get("student_id"):
                student_oids.add(m["student_id"])
    else:
        for sid in (selected_student_ids or []):
            s_oid = to_object_id(sid)
            if s_oid:
                student_oids.add(s_oid)

    for s_oid in student_oids:
        db.test_assignments.update_one(
            {"test_id": test_oid, "student_id": s_oid},
            {"$setOnInsert": {"test_id": test_oid, "student_id": s_oid, "classroom_id": c_oid}},
            upsert=True,
        )


def fetch_student_tests_for_user(db, student_id):
    """Return all tests assigned to a student with resolved status and attempt summary."""
    from classroom_app.utils.mongo_helpers import serialize_doc, to_object_id

    stu_oid = to_object_id(student_id)
    if not stu_oid:
        return []

    explicit_tids = {
        ta["test_id"]
        for ta in db.test_assignments.find({"student_id": stu_oid}, {"test_id": 1})
        if ta.get("test_id")
    }
    member_cids = [
        cm["classroom_id"]
        for cm in db.classroom_members.find({"student_id": stu_oid}, {"classroom_id": 1})
        if cm.get("classroom_id")
    ]

    or_clauses = []
    if explicit_tids:
        or_clauses.append({"_id": {"$in": list(explicit_tids)}})
    if member_cids:
        or_clauses.append({"assignment_scope": "classroom", "classroom_id": {"$in": member_cids}})
    if not or_clauses:
        return []

    rows = list(db.tests.find({"$or": or_clauses}))
    rows.sort(
        key=lambda r: (str(r.get("start_date") or r.get("created_at") or ""), str(r["_id"])),
        reverse=True,
    )

    c_ids = list({r["classroom_id"] for r in rows if r.get("classroom_id")})
    f_ids = list({r["faculty_id"] for r in rows if r.get("faculty_id")})
    classes_map = {c["_id"]: c.get("class_name", "") for c in db.classrooms.find({"_id": {"$in": c_ids}}, {"class_name": 1})}
    faculty_map = {u["_id"]: u.get("name", "") for u in db.users.find({"_id": {"$in": f_ids}}, {"name": 1})}

    result = []
    for row in rows:
        t_dict = serialize_doc(row)
        t_dict["class_name"] = classes_map.get(row.get("classroom_id"), "")
        t_dict["faculty_name"] = faculty_map.get(row.get("faculty_id"), "")

        attempt = db.test_attempts.find_one({"test_id": row["_id"], "student_id": stu_oid})
        attempt = _finalize_expired_test_attempt(db, row, attempt)

        questions = list(db.test_questions.find({"test_id": row["_id"]}, {"question_type": 1}))
        mcq_count = sum(1 for q in questions if q.get("question_type") == "mcq")
        qa_count = sum(1 for q in questions if q.get("question_type") == "qa")
        coding_count = sum(1 for q in questions if q.get("question_type") == "coding")

        resolved_status = _resolve_student_test_status(row, attempt)
        t_dict["resolved_status"] = resolved_status
        t_dict["window_state"] = _get_test_window_state(row)
        t_dict["question_count"] = len(questions)
        t_dict["mcq_count"] = mcq_count
        t_dict["qa_count"] = qa_count
        t_dict["coding_count"] = coding_count
        t_dict["start_display"] = _format_test_dt(row.get("start_date"))
        t_dict["deadline_display"] = _format_test_dt(row.get("deadline"))
        t_dict["attempt"] = serialize_doc(attempt) if attempt else None
        t_dict["results_available"] = bool(
            attempt
            and (int(row.get("results_published") or 0) == 1 or int(attempt.get("results_published") or 0) == 1)
            and attempt.get("status") in (TEST_STATUS_SUBMITTED, TEST_STATUS_EVALUATED, TEST_STATUS_TERMINATED)
        )
        result.append(t_dict)
    return result


def get_faculty_classrooms_and_students(db, faculty_id):
    """Return a faculty user's classrooms and deduplicated enrolled students."""
    from classroom_app.utils.mongo_helpers import serialize_list, to_object_id

    f_oid = to_object_id(faculty_id)
    if not f_oid:
        return [], []

    classrooms = list(
        db.classrooms.find({"faculty_id": f_oid}, {"class_name": 1, "class_code": 1}).sort("class_name", 1)
    )
    c_map = {c["_id"]: c for c in classrooms}
    c_ids = list(c_map.keys())
    members = list(db.classroom_members.find({"classroom_id": {"$in": c_ids}})) if c_ids else []
    s_ids = list({m["student_id"] for m in members if m.get("student_id")})
    users_map = {u["_id"]: u for u in db.users.find({"_id": {"$in": s_ids}}, {"name": 1, "email": 1})} if s_ids else {}

    students_by_id = {}
    for m in members:
        s_oid = m.get("student_id")
        u = users_map.get(s_oid)
        c = c_map.get(m.get("classroom_id"))
        if not u or not c:
            continue
        sid = str(s_oid)
        if sid not in students_by_id:
            students_by_id[sid] = {
                "id": sid,
                "name": u.get("name", ""),
                "email": u.get("email", ""),
                "classroom_ids": [],
                "class_names": [],
            }
        students_by_id[sid]["classroom_ids"].append(str(c["_id"]))
        students_by_id[sid]["class_names"].append(c.get("class_name", ""))

    student_list = sorted(students_by_id.values(), key=lambda x: (x["name"] or "").lower())
    return serialize_list(classrooms), student_list


def build_faculty_test_roster(db, test_row):
    """Build complete student-wise performance and proctoring roster for a test."""
    from classroom_app.utils.mongo_helpers import serialize_list, to_object_id

    test_oid = to_object_id(test_row.get("_id") or test_row.get("id"))
    if not test_oid:
        return []

    assigned_ids = _get_test_assigned_student_ids(db, test_row)
    attempts = list(db.test_attempts.find({"test_id": test_oid}))
    attempt_by_sid = {}
    for att in attempts:
        att = _finalize_expired_test_attempt(db, test_row, att)
        sid_str = str(att["student_id"])
        attempt_by_sid[sid_str] = att
        if sid_str not in assigned_ids:
            assigned_ids.append(sid_str)

    s_oids = [to_object_id(sid) for sid in assigned_ids if to_object_id(sid)]
    users_map = {
        str(u["_id"]): u
        for u in db.users.find({"_id": {"$in": s_oids}}, {"name": 1, "email": 1, "avatar": 1})
    } if s_oids else {}

    roster = []
    for sid in assigned_ids:
        user_row = users_map.get(sid)
        if not user_row:
            continue
        att = attempt_by_sid.get(sid)
        resolved_status = _resolve_student_test_status(test_row, att)
        rem_sec = _compute_test_remaining(test_row, att) if (att and att.get("status") == TEST_STATUS_ACTIVE) else 0

        violations = []
        if att:
            v_rows = list(db.test_violations.find({"attempt_id": att["_id"]}).sort("_id", -1))
            violations = serialize_list(v_rows)

        tab_switches = sum(1 for v in violations if v.get("violation_type") in ("tab_switch", "window_hidden", "window_blur"))
        fullscreen_exits = sum(1 for v in violations if v.get("violation_type") == "fullscreen_exit")
        copy_attempts = sum(1 for v in violations if v.get("violation_type") in ("copy_paste", "context_menu", "drag_drop"))
        camera_drops = sum(1 for v in violations if v.get("violation_type") in ("camera_disconnected", "camera_denied"))

        roster.append({
            "student_id": sid,
            "student_name": user_row.get("name", ""),
            "student_email": user_row.get("email", ""),
            "avatar": user_row.get("avatar") or "",
            "attempt_id": str(att["_id"]) if att else None,
            "status": resolved_status,
            "raw_status": att.get("status") if att else resolved_status,
            "started_at": att.get("started_at") if att else None,
            "ended_at": att.get("ended_at") if att else None,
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
