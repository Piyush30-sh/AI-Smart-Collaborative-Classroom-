"""Online proctored test management, evaluation, reporting, and student exam routes."""

import io
import json
from collections import Counter
from datetime import datetime

from flask import flash, jsonify, make_response, redirect, render_template, request, session, url_for
from openpyxl import Workbook
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter

from classroom_app.auth_utils import login_required
from classroom_app.database import get_db, now_str
from classroom_app.router import Router
from classroom_app.services.test_service import (
    build_faculty_test_roster,
    fetch_student_tests_for_user,
    get_faculty_classrooms_and_students,
    parse_test_questions_payload,
    save_test_assignments_for_test,
)
from classroom_app.utils.mongo_helpers import serialize_doc, to_object_id
from utils.test_manager import (
    DEFAULT_MAX_WARNINGS as TEST_MAX_WARNINGS,
    FOCUS_DEBOUNCE_SECONDS as TEST_FOCUS_DEBOUNCE_SECONDS,
    STATUS_ACTIVE as TEST_STATUS_ACTIVE,
    STATUS_EVALUATED as TEST_STATUS_EVALUATED,
    STATUS_MISSED as TEST_STATUS_MISSED,
    STATUS_SUBMITTED as TEST_STATUS_SUBMITTED,
    STATUS_TERMINATED as TEST_STATUS_TERMINATED,
    STATUS_UPCOMING as TEST_STATUS_UPCOMING,
    compute_attempt_remaining_seconds as _compute_test_remaining,
    evaluate_coding_question as _evaluate_coding_question,
    finalize_attempt as _finalize_test_attempt,
    finalize_expired_attempt_if_needed as _finalize_expired_test_attempt,
    format_dt_display as _format_test_dt,
    get_assigned_student_ids as _get_test_assigned_student_ids,
    get_test_window_state as _get_test_window_state,
    is_student_assigned as _is_student_assigned_to_test,
    parse_dt as _parse_test_dt,
    resolve_student_test_status as _resolve_student_test_status,
    save_answer_payload as _save_test_answer_payload,
)

router = Router("tests")


@router.route("/tests")
@login_required
def tests_hub():
    uid = to_object_id(session["user_id"])
    user_type = session.get("user_type", "student")
    db = get_db()

    if user_type == "faculty":
        raw_tests = list(db.tests.find({"faculty_id": uid}).sort("_id", -1))
        c_ids = list({t["classroom_id"] for t in raw_tests if t.get("classroom_id")})
        c_map = {c["_id"]: c.get("class_name", "") for c in db.classrooms.find({"_id": {"$in": c_ids}}, {"class_name": 1})} if c_ids else {}

        faculty_tests = []
        total_submissions = 0
        pending_evaluations = 0
        active_tests_count = 0
        upcoming_tests_count = 0
        historical_tests_count = 0
        proctoring_alerts = 0

        for row in raw_tests:
            t_dict = serialize_doc(row)
            t_dict["class_name"] = c_map.get(row.get("classroom_id"), "")
            t_dict["question_count"] = db.test_questions.count_documents({"test_id": row["_id"]})

            assigned_ids = _get_test_assigned_student_ids(db, row)
            attempts = list(db.test_attempts.find({"test_id": row["_id"]}))
            finalized_attempts = [_finalize_expired_test_attempt(db, row, att) for att in attempts]

            submitted_cnt = sum(
                1 for a in finalized_attempts
                if a.get("status") in (TEST_STATUS_SUBMITTED, TEST_STATUS_EVALUATED, TEST_STATUS_TERMINATED)
            )
            in_progress_cnt = sum(1 for a in finalized_attempts if a.get("status") == TEST_STATUS_ACTIVE)
            terminated_cnt = sum(1 for a in finalized_attempts if a.get("status") == TEST_STATUS_TERMINATED)
            pending_eval_cnt = sum(
                1 for a in finalized_attempts
                if a.get("status") == TEST_STATUS_SUBMITTED and not a.get("evaluated_at")
            )
            warning_events_cnt = db.test_violations.count_documents({"test_id": row["_id"], "counted_as_warning": 1})

            window_state = _get_test_window_state(row)
            if window_state == TEST_STATUS_ACTIVE:
                active_tests_count += 1
            elif window_state == TEST_STATUS_UPCOMING:
                upcoming_tests_count += 1
            else:
                historical_tests_count += 1
            total_submissions += submitted_cnt
            pending_evaluations += pending_eval_cnt
            proctoring_alerts += terminated_cnt

            t_dict["assigned_count"] = len(assigned_ids)
            t_dict["submitted_count"] = submitted_cnt
            t_dict["in_progress_count"] = in_progress_cnt
            t_dict["terminated_count"] = terminated_cnt
            t_dict["pending_eval_count"] = pending_eval_cnt
            t_dict["warning_events_count"] = warning_events_cnt
            t_dict["window_state"] = window_state
            t_dict["start_display"] = _format_test_dt(row.get("start_date"))
            t_dict["deadline_display"] = _format_test_dt(row.get("deadline"))
            faculty_tests.append(t_dict)

        view_filter = request.args.get("view", "all").strip().lower()
        if view_filter not in ("all", "current", "upcoming", "historical"):
            view_filter = "all"

        return render_template(
            "tests_faculty.html",
            tests=faculty_tests,
            view_filter=view_filter,
            total_tests=len(faculty_tests),
            active_tests_count=active_tests_count,
            upcoming_tests_count=upcoming_tests_count,
            historical_tests_count=historical_tests_count,
            total_submissions=total_submissions,
            pending_evaluations=pending_evaluations,
            proctoring_alerts=proctoring_alerts,
        )

    student_tests = fetch_student_tests_for_user(db, uid)
    status_filter = request.args.get("status", "all").strip()
    counts = Counter(t["resolved_status"] for t in student_tests)

    return render_template(
        "tests_student.html",
        tests=student_tests,
        status_filter=status_filter,
        counts=counts,
        STATUS_UPCOMING=TEST_STATUS_UPCOMING,
        STATUS_ACTIVE=TEST_STATUS_ACTIVE,
        STATUS_SUBMITTED=TEST_STATUS_SUBMITTED,
        STATUS_EVALUATED=TEST_STATUS_EVALUATED,
        STATUS_MISSED=TEST_STATUS_MISSED,
        STATUS_TERMINATED=TEST_STATUS_TERMINATED,
    )


@router.route("/faculty/tests/create", methods=["GET", "POST"])
@login_required
def faculty_test_create():
    if session.get("user_type") != "faculty":
        if request.is_json:
            return jsonify({"status": "error", "message": "Only faculty can create tests."}), 403
        flash("Only faculty members can create tests.", "danger")
        return redirect(url_for("tests_hub"))

    uid = to_object_id(session["user_id"])
    db = get_db()

    if request.method == "POST":
        data = request.get_json(silent=True) if request.is_json else request.form
        title = str(data.get("title") or "").strip()
        if not title:
            return jsonify({"status": "error", "message": "Test title is required."}), 400

        subject = str(data.get("subject") or "").strip()
        description = str(data.get("description") or "").strip()
        instructions = str(data.get("instructions") or "").strip()
        start_date = str(data.get("start_date") or "").strip()
        deadline = str(data.get("deadline") or "").strip()
        assignment_scope = str(data.get("assignment_scope") or "classroom").strip().lower()
        if assignment_scope not in ("classroom", "selected"):
            assignment_scope = "classroom"

        raw_class_id = data.get("classroom_id")
        classroom_oid = to_object_id(raw_class_id) if raw_class_id else None

        if classroom_oid:
            owns_cls = db.classrooms.find_one({"_id": classroom_oid, "faculty_id": uid}, {"_id": 1})
            if not owns_cls:
                return jsonify({"status": "error", "message": "Invalid classroom selected."}), 403

        try:
            duration_minutes = max(1, int(data.get("duration_minutes") or 30))
        except (TypeError, ValueError):
            duration_minutes = 30

        proctoring_enabled = 1 if data.get("proctoring_enabled", True) else 0
        require_camera = 1 if (proctoring_enabled and data.get("require_camera", True)) else 0
        require_fullscreen = 1 if (proctoring_enabled and data.get("require_fullscreen", True)) else 0
        try:
            max_warnings = max(1, min(10, int(data.get("max_warnings") or TEST_MAX_WARNINGS)))
        except (TypeError, ValueError):
            max_warnings = TEST_MAX_WARNINGS

        raw_questions = data.get("questions")
        if isinstance(raw_questions, str):
            try:
                raw_questions = json.loads(raw_questions)
            except Exception:
                raw_questions = []
        questions = parse_test_questions_payload(raw_questions or [])
        if not questions:
            return jsonify({"status": "error", "message": "Add at least one valid MCQ, Q&A, or Coding question."}), 400

        computed_marks = round(sum(q["marks"] for q in questions), 2)
        try:
            total_marks = float(data.get("total_marks") or computed_marks)
            if total_marks <= 0:
                total_marks = computed_marks
        except (TypeError, ValueError):
            total_marks = computed_marks

        selected_students = data.get("selected_students") or []
        if assignment_scope == "classroom" and not classroom_oid:
            return jsonify({"status": "error", "message": "Select a classroom when assigning to an entire class."}), 400
        if assignment_scope == "selected" and not selected_students:
            return jsonify({"status": "error", "message": "Select at least one student."}), 400

        ts = now_str()
        inserted = db.tests.insert_one({
            "faculty_id": uid,
            "classroom_id": classroom_oid,
            "title": title,
            "subject": subject,
            "description": description,
            "instructions": instructions,
            "duration_minutes": duration_minutes,
            "total_marks": total_marks,
            "start_date": start_date,
            "deadline": deadline,
            "assignment_scope": assignment_scope,
            "proctoring_enabled": proctoring_enabled,
            "require_camera": require_camera,
            "require_fullscreen": require_fullscreen,
            "max_warnings": max_warnings,
            "results_published": 0,
            "manual_status": "",
            "created_at": ts,
            "updated_at": ts,
        })
        test_oid = inserted.inserted_id
        test_id = str(test_oid)

        db.test_questions.insert_many([
            {
                "test_id": test_oid,
                "question_order": q["question_order"],
                "question_type": q["question_type"],
                "question_text": q["question_text"],
                "marks": q["marks"],
                "mcq_multiple": q["mcq_multiple"],
                "options_json": q["options_json"],
                "correct_answers_json": q["correct_answers_json"],
                "qa_expected_answer": q["qa_expected_answer"],
                "coding_problem_json": q["coding_problem_json"],
            }
            for q in questions
        ])

        save_test_assignments_for_test(db, test_oid, assignment_scope, classroom_oid, selected_students)

        return jsonify({
            "status": "ok",
            "test_id": test_id,
            "message": f'Test "{title}" created and assigned successfully!',
            "redirect_url": url_for("faculty_test_manage", test_id=test_id),
        })

    classrooms, students_list = get_faculty_classrooms_and_students(db, uid)
    return render_template(
        "test_builder.html",
        mode="create",
        test=None,
        questions=[],
        assigned_student_ids=[],
        classrooms=classrooms,
        students_list=students_list,
    )


@router.route("/faculty/tests/<test_id>/edit", methods=["GET", "POST"])
@login_required
def faculty_test_edit(test_id):
    if session.get("user_type") != "faculty":
        flash("Unauthorized access.", "danger")
        return redirect(url_for("tests_hub"))

    uid = to_object_id(session["user_id"])
    t_oid = to_object_id(test_id)
    db = get_db()
    test_row = db.tests.find_one({"_id": t_oid, "faculty_id": uid}) if t_oid else None
    if not test_row:
        if request.is_json:
            return jsonify({"status": "error", "message": "Test not found."}), 404
        flash("Test not found.", "danger")
        return redirect(url_for("tests_hub"))

    if request.method == "POST":
        data = request.get_json(silent=True) if request.is_json else request.form
        title = str(data.get("title") or "").strip()
        if not title:
            return jsonify({"status": "error", "message": "Test title is required."}), 400

        subject = str(data.get("subject") or "").strip()
        description = str(data.get("description") or "").strip()
        instructions = str(data.get("instructions") or "").strip()
        start_date = str(data.get("start_date") or "").strip()
        deadline = str(data.get("deadline") or "").strip()
        assignment_scope = str(data.get("assignment_scope") or "classroom").strip().lower()
        if assignment_scope not in ("classroom", "selected"):
            assignment_scope = "classroom"

        raw_class_id = data.get("classroom_id")
        classroom_oid = to_object_id(raw_class_id) if raw_class_id else None

        try:
            duration_minutes = max(1, int(data.get("duration_minutes") or 30))
        except (TypeError, ValueError):
            duration_minutes = 30

        proctoring_enabled = 1 if data.get("proctoring_enabled", True) else 0
        require_camera = 1 if (proctoring_enabled and data.get("require_camera", True)) else 0
        require_fullscreen = 1 if (proctoring_enabled and data.get("require_fullscreen", True)) else 0
        try:
            max_warnings = max(1, min(10, int(data.get("max_warnings") or TEST_MAX_WARNINGS)))
        except (TypeError, ValueError):
            max_warnings = TEST_MAX_WARNINGS

        raw_questions = data.get("questions")
        if isinstance(raw_questions, str):
            try:
                raw_questions = json.loads(raw_questions)
            except Exception:
                raw_questions = []
        questions = parse_test_questions_payload(raw_questions or [])
        if not questions:
            return jsonify({"status": "error", "message": "Add at least one valid question."}), 400

        computed_marks = round(sum(q["marks"] for q in questions), 2)
        try:
            total_marks = float(data.get("total_marks") or computed_marks)
            if total_marks <= 0:
                total_marks = computed_marks
        except (TypeError, ValueError):
            total_marks = computed_marks

        selected_students = data.get("selected_students") or []
        if assignment_scope == "classroom" and not classroom_oid:
            return jsonify({"status": "error", "message": "Select a classroom."}), 400
        if assignment_scope == "selected" and not selected_students:
            return jsonify({"status": "error", "message": "Select at least one student."}), 400

        has_attempts = db.test_attempts.count_documents({"test_id": t_oid}) > 0

        db.tests.update_one(
            {"_id": t_oid, "faculty_id": uid},
            {
                "$set": {
                    "classroom_id": classroom_oid,
                    "title": title,
                    "subject": subject,
                    "description": description,
                    "instructions": instructions,
                    "duration_minutes": duration_minutes,
                    "total_marks": total_marks,
                    "start_date": start_date,
                    "deadline": deadline,
                    "assignment_scope": assignment_scope,
                    "proctoring_enabled": proctoring_enabled,
                    "require_camera": require_camera,
                    "require_fullscreen": require_fullscreen,
                    "max_warnings": max_warnings,
                    "manual_status": "",
                    "updated_at": now_str(),
                }
            },
        )

        if not has_attempts:
            db.test_questions.delete_many({"test_id": t_oid})
            db.test_questions.insert_many([
                {
                    "test_id": t_oid,
                    "question_order": q["question_order"],
                    "question_type": q["question_type"],
                    "question_text": q["question_text"],
                    "marks": q["marks"],
                    "mcq_multiple": q["mcq_multiple"],
                    "options_json": q["options_json"],
                    "correct_answers_json": q["correct_answers_json"],
                    "qa_expected_answer": q["qa_expected_answer"],
                    "coding_problem_json": q["coding_problem_json"],
                }
                for q in questions
            ])

        save_test_assignments_for_test(db, t_oid, assignment_scope, classroom_oid, selected_students)

        msg = "Test updated successfully."
        if has_attempts:
            msg = "Test settings and student assignments updated (questions locked because attempts already exist)."
        return jsonify({
            "status": "ok",
            "test_id": str(t_oid),
            "message": msg,
            "redirect_url": url_for("faculty_test_manage", test_id=str(t_oid)),
        })

    q_rows = list(db.test_questions.find({"test_id": t_oid}).sort([("question_order", 1), ("_id", 1)]))
    parsed_questions = []
    for qr in q_rows:
        parsed_questions.append({
            "id": str(qr["_id"]),
            "question_type": qr.get("question_type", "mcq"),
            "question_text": qr.get("question_text", ""),
            "marks": qr.get("marks", 1),
            "mcq_multiple": bool(qr.get("mcq_multiple")),
            "options": json.loads(qr.get("options_json") or "[]"),
            "correct_answers": json.loads(qr.get("correct_answers_json") or "[]"),
            "qa_expected_answer": qr.get("qa_expected_answer") or "",
            "coding_problem": json.loads(qr.get("coding_problem_json") or "{}"),
        })

    assigned_ids = [
        str(r["student_id"])
        for r in db.test_assignments.find({"test_id": t_oid}, {"student_id": 1})
        if r.get("student_id")
    ]
    has_attempts = db.test_attempts.count_documents({"test_id": t_oid}) > 0

    classrooms, students_list = get_faculty_classrooms_and_students(db, uid)
    return render_template(
        "test_builder.html",
        mode="edit",
        test=serialize_doc(test_row),
        questions=parsed_questions,
        assigned_student_ids=assigned_ids,
        has_attempts=has_attempts,
        classrooms=classrooms,
        students_list=students_list,
    )


@router.route("/faculty/tests/<test_id>")
@login_required
def faculty_test_manage(test_id):
    if session.get("user_type") != "faculty":
        flash("Unauthorized access.", "danger")
        return redirect(url_for("tests_hub"))

    uid = to_object_id(session["user_id"])
    t_oid = to_object_id(test_id)
    db = get_db()
    test_row = db.tests.find_one({"_id": t_oid, "faculty_id": uid}) if t_oid else None
    if not test_row:
        flash("Test not found.", "danger")
        return redirect(url_for("tests_hub"))

    cls_doc = db.classrooms.find_one({"_id": test_row.get("classroom_id")}, {"class_name": 1}) if test_row.get("classroom_id") else None
    test_dict = serialize_doc(test_row)
    test_dict["class_name"] = cls_doc.get("class_name", "") if cls_doc else ""

    questions = list(db.test_questions.find({"test_id": t_oid}).sort([("question_order", 1), ("_id", 1)]))
    parsed_questions = []
    for q in questions:
        qd = serialize_doc(q)
        qd["options"] = json.loads(q.get("options_json") or "[]")
        qd["correct_answers"] = json.loads(q.get("correct_answers_json") or "[]")
        qd["coding_problem"] = json.loads(q.get("coding_problem_json") or "{}")
        parsed_questions.append(qd)

    roster = build_faculty_test_roster(db, test_row)
    raw_violations = list(db.test_violations.find({"test_id": t_oid}).sort("_id", -1).limit(200))
    v_sids = list({v["student_id"] for v in raw_violations if v.get("student_id")})
    u_map = {u["_id"]: u for u in db.users.find({"_id": {"$in": v_sids}}, {"name": 1, "email": 1})} if v_sids else {}
    violations = []
    for v in raw_violations:
        vd = serialize_doc(v)
        u = u_map.get(v.get("student_id"), {})
        vd["student_name"] = u.get("name", "")
        vd["student_email"] = u.get("email", "")
        violations.append(vd)

    active_tab = request.args.get("tab", "submissions").strip()
    if active_tab not in ("submissions", "proctoring", "questions", "violations"):
        active_tab = "submissions"

    stats = {
        "assigned": len(roster),
        "active": sum(1 for r in roster if r["status"] == TEST_STATUS_ACTIVE),
        "submitted": sum(1 for r in roster if r["status"] in (TEST_STATUS_SUBMITTED, TEST_STATUS_EVALUATED)),
        "terminated": sum(1 for r in roster if r["status"] == TEST_STATUS_TERMINATED),
        "missed": sum(1 for r in roster if r["status"] == TEST_STATUS_MISSED),
        "total_warnings": sum(r["warning_count"] for r in roster),
        "avg_score": round(
            sum(r["total_score"] for r in roster if r["attempt_id"] and r["status"] in (TEST_STATUS_SUBMITTED, TEST_STATUS_EVALUATED, TEST_STATUS_TERMINATED))
            / max(1, sum(1 for r in roster if r["attempt_id"] and r["status"] in (TEST_STATUS_SUBMITTED, TEST_STATUS_EVALUATED, TEST_STATUS_TERMINATED))),
            2,
        ),
    }

    return render_template(
        "test_faculty_manage.html",
        test=test_dict,
        window_state=_get_test_window_state(test_row),
        start_display=_format_test_dt(test_row.get("start_date")),
        deadline_display=_format_test_dt(test_row.get("deadline")),
        questions=parsed_questions,
        roster=roster,
        violations=violations,
        stats=stats,
        active_tab=active_tab,
        STATUS_TERMINATED=TEST_STATUS_TERMINATED,
        STATUS_ACTIVE=TEST_STATUS_ACTIVE,
    )


@router.route("/faculty/tests/<test_id>/proctoring")
@login_required
def faculty_test_proctoring(test_id):
    return redirect(url_for("faculty_test_manage", test_id=test_id, tab="proctoring"))


@router.route("/api/faculty/tests/<test_id>/proctoring-feed")
@login_required
def api_faculty_proctoring_feed(test_id):
    if session.get("user_type") != "faculty":
        return jsonify({"status": "error", "message": "Unauthorized"}), 403

    uid = to_object_id(session["user_id"])
    t_oid = to_object_id(test_id)
    db = get_db()
    test_row = db.tests.find_one({"_id": t_oid, "faculty_id": uid}) if t_oid else None
    if not test_row:
        return jsonify({"status": "error", "message": "Test not found"}), 404

    roster = build_faculty_test_roster(db, test_row)
    raw_violations = list(db.test_violations.find({"test_id": t_oid}).sort("_id", -1).limit(30))
    v_sids = list({v["student_id"] for v in raw_violations if v.get("student_id")})
    u_map = {u["_id"]: u.get("name", "") for u in db.users.find({"_id": {"$in": v_sids}}, {"name": 1})} if v_sids else {}
    recent_violations = []
    for v in raw_violations:
        vd = serialize_doc(v)
        vd["student_name"] = u_map.get(v.get("student_id"), "")
        recent_violations.append(vd)

    return jsonify({
        "status": "ok",
        "server_time": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "roster": roster,
        "recent_violations": recent_violations,
    })


@router.route("/faculty/tests/<test_id>/evaluate/<attempt_id>", methods=["GET", "POST"])
@login_required
def faculty_test_evaluate(test_id, attempt_id):
    if session.get("user_type") != "faculty":
        flash("Unauthorized access.", "danger")
        return redirect(url_for("tests_hub"))

    uid = to_object_id(session["user_id"])
    t_oid = to_object_id(test_id)
    att_oid = to_object_id(attempt_id)
    db = get_db()
    test_row = db.tests.find_one({"_id": t_oid, "faculty_id": uid}) if t_oid else None
    if not test_row:
        flash("Test not found.", "danger")
        return redirect(url_for("tests_hub"))

    attempt_row = db.test_attempts.find_one({"_id": att_oid, "test_id": t_oid}) if att_oid else None
    if not attempt_row:
        flash("Submission not found.", "danger")
        return redirect(url_for("faculty_test_manage", test_id=str(t_oid)))

    stu_doc = db.users.find_one({"_id": attempt_row.get("student_id")}, {"name": 1, "email": 1})
    attempt_dict = serialize_doc(attempt_row)
    attempt_dict["student_name"] = stu_doc.get("name", "") if stu_doc else ""
    attempt_dict["student_email"] = stu_doc.get("email", "") if stu_doc else ""

    questions = list(db.test_questions.find({"test_id": t_oid}).sort([("question_order", 1), ("_id", 1)]))

    if request.method == "POST":
        auto_score = 0.0
        manual_score = 0.0
        max_marks = 0.0

        for q in questions:
            q_oid = q["_id"]
            q_id_str = str(q_oid)
            q_marks = float(q.get("marks") or 0)
            max_marks += q_marks

            ans = db.test_answers.find_one({"attempt_id": att_oid, "question_id": q_oid})
            if not ans:
                ins = db.test_answers.insert_one({
                    "attempt_id": att_oid,
                    "test_id": t_oid,
                    "question_id": q_oid,
                    "student_id": attempt_row["student_id"],
                    "answer_text": "",
                    "selected_options_json": "[]",
                    "code_submission": "",
                    "code_language": "python",
                    "code_output_json": "{}",
                    "is_auto_evaluated": 0,
                    "marks_awarded": None,
                    "max_marks": q_marks,
                    "evaluator_comment": "",
                    "updated_at": now_str(),
                })
                ans = db.test_answers.find_one({"_id": ins.inserted_id})

            raw_mark = request.form.get(f"marks_{q_id_str}", "").strip()
            comment = request.form.get(f"comment_{q_id_str}", "").strip()

            if raw_mark != "":
                try:
                    awarded = max(0.0, min(q_marks, float(raw_mark)))
                except ValueError:
                    awarded = float(ans.get("marks_awarded") or 0)
            else:
                awarded = float(ans.get("marks_awarded") or 0)

            db.test_answers.update_one(
                {"_id": ans["_id"]},
                {"$set": {"marks_awarded": round(awarded, 2), "evaluator_comment": comment}},
            )
            if int(ans.get("is_auto_evaluated") or 0) == 1 and q.get("question_type") == "mcq":
                auto_score += awarded
            elif int(ans.get("is_auto_evaluated") or 0) == 1 and raw_mark == "":
                auto_score += awarded
            else:
                manual_score += awarded

        faculty_feedback = request.form.get("faculty_feedback", "").strip()
        publish_now = 1 if request.form.get("publish_now") == "1" else int(attempt_row.get("results_published") or 0)
        total_score = round(auto_score + manual_score, 2)
        new_status = attempt_row.get("status")
        if new_status != TEST_STATUS_TERMINATED:
            new_status = TEST_STATUS_EVALUATED

        db.test_attempts.update_one(
            {"_id": att_oid},
            {
                "$set": {
                    "auto_score": round(auto_score, 2),
                    "manual_score": round(manual_score, 2),
                    "total_score": total_score,
                    "max_marks": round(max_marks, 2),
                    "faculty_feedback": faculty_feedback,
                    "evaluated_by": uid,
                    "evaluated_at": now_str(),
                    "status": new_status,
                    "results_published": publish_now,
                }
            },
        )
        flash("Evaluation saved successfully.", "success")
        return redirect(url_for("faculty_test_manage", test_id=str(t_oid)))

    answers_rows = list(db.test_answers.find({"attempt_id": att_oid}))
    answers_by_qid = {a["question_id"]: serialize_doc(a) for a in answers_rows}

    qa_items = []
    for q in questions:
        qd = serialize_doc(q)
        qd["options"] = json.loads(q.get("options_json") or "[]")
        qd["correct_answers"] = json.loads(q.get("correct_answers_json") or "[]")
        qd["coding_problem"] = json.loads(q.get("coding_problem_json") or "{}")
        ans = answers_by_qid.get(q["_id"], {})
        if ans:
            try:
                ans["selected_options"] = json.loads(ans.get("selected_options_json") or "[]")
            except Exception:
                ans["selected_options"] = []
            try:
                ans["code_output"] = json.loads(ans.get("code_output_json") or "{}")
            except Exception:
                ans["code_output"] = {}
        else:
            ans = {"selected_options": [], "code_output": {}, "answer_text": "", "code_submission": ""}
        qa_items.append({"question": qd, "answer": ans})

    violations = [
        serialize_doc(v)
        for v in db.test_violations.find({"attempt_id": att_oid}).sort("_id", 1)
    ]

    return render_template(
        "test_evaluate.html",
        test=serialize_doc(test_row),
        attempt=attempt_dict,
        qa_items=qa_items,
        violations=violations,
        STATUS_TERMINATED=TEST_STATUS_TERMINATED,
    )


@router.route("/faculty/tests/<test_id>/publish-results", methods=["POST"])
@login_required
def faculty_test_publish_results(test_id):
    if session.get("user_type") != "faculty":
        flash("Unauthorized.", "danger")
        return redirect(url_for("tests_hub"))

    uid = to_object_id(session["user_id"])
    t_oid = to_object_id(test_id)
    db = get_db()
    test_row = db.tests.find_one({"_id": t_oid, "faculty_id": uid}) if t_oid else None
    if not test_row:
        flash("Test not found.", "danger")
        return redirect(url_for("tests_hub"))

    db.tests.update_one({"_id": t_oid}, {"$set": {"results_published": 1}})
    attempts = list(db.test_attempts.find({"test_id": t_oid}))
    ts = now_str()
    for att in attempts:
        att = _finalize_expired_test_attempt(db, test_row, att)
        if att.get("status") in (TEST_STATUS_SUBMITTED, TEST_STATUS_EVALUATED, TEST_STATUS_TERMINATED):
            next_status = TEST_STATUS_TERMINATED if att.get("status") == TEST_STATUS_TERMINATED else TEST_STATUS_EVALUATED
            db.test_attempts.update_one(
                {"_id": att["_id"]},
                {
                    "$set": {
                        "results_published": 1,
                        "status": next_status,
                        "evaluated_at": att.get("evaluated_at") or ts,
                        "evaluated_by": att.get("evaluated_by") or uid,
                    }
                },
            )
    flash("Test results and feedback published to students.", "success")
    return redirect(url_for("faculty_test_manage", test_id=str(t_oid)))


@router.route("/faculty/tests/<test_id>/status", methods=["POST"])
@login_required
def faculty_test_toggle_status(test_id):
    if session.get("user_type") != "faculty":
        flash("Unauthorized.", "danger")
        return redirect(url_for("tests_hub"))

    uid = to_object_id(session["user_id"])
    t_oid = to_object_id(test_id)
    action = (request.form.get("action") or "end").strip().lower()
    next_url = request.form.get("next") or url_for("tests_hub")

    db = get_db()
    test_row = db.tests.find_one({"_id": t_oid, "faculty_id": uid}) if t_oid else None
    if not test_row:
        flash("Test not found.", "danger")
        return redirect(url_for("tests_hub"))

    now = datetime.now()
    if action == "end":
        db.tests.update_one(
            {"_id": t_oid},
            {"$set": {"manual_status": "ended", "updated_at": now_str()}},
        )
        active_attempts = list(db.test_attempts.find({"test_id": t_oid, "status": TEST_STATUS_ACTIVE}))
        for att in active_attempts:
            _finalize_test_attempt(
                db,
                test_row,
                att,
                final_status=TEST_STATUS_SUBMITTED,
                reason="Test ended manually by faculty.",
            )
        flash(f'Test "{test_row["title"]}" has been ended.', "info")
        return redirect(next_url)

    start_dt = _parse_test_dt(test_row.get("start_date"))
    end_dt = _parse_test_dt(test_row.get("deadline"))
    new_start = test_row.get("start_date") or ""
    new_deadline = test_row.get("deadline") or ""

    if start_dt and start_dt > now:
        new_start = now.strftime("%Y-%m-%dT%H:%M")
    if end_dt and end_dt <= now:
        new_deadline = ""

    db.tests.update_one(
        {"_id": t_oid},
        {
            "$set": {
                "manual_status": "active",
                "start_date": new_start,
                "deadline": new_deadline,
                "updated_at": now_str(),
            }
        },
    )
    flash(f'Test "{test_row["title"]}" is now live and active for students.', "success")
    return redirect(next_url)


@router.route("/faculty/tests/<test_id>/delete", methods=["POST"])
@login_required
def faculty_test_delete(test_id):
    if session.get("user_type") != "faculty":
        flash("Unauthorized.", "danger")
        return redirect(url_for("tests_hub"))

    uid = session["user_id"]
    db = get_db()
    from classroom_app.services.settings_service import delete_tests_bulk

    deleted = delete_tests_bulk(db, [test_id], uid)
    if not deleted:
        flash("Test not found.", "danger")
        return redirect(url_for("tests_hub"))

    flash(f'Test "{deleted[0]["title"]}" deleted.', "info")
    return redirect(url_for("tests_hub"))


@router.route("/faculty/tests/<test_id>/export-report")
@login_required
def faculty_test_export_report(test_id):
    if session.get("user_type") != "faculty":
        flash("Unauthorized.", "danger")
        return redirect(url_for("tests_hub"))

    uid = to_object_id(session["user_id"])
    t_oid = to_object_id(test_id)
    db = get_db()
    test_row = db.tests.find_one({"_id": t_oid, "faculty_id": uid}) if t_oid else None
    if not test_row:
        flash("Test not found.", "danger")
        return redirect(url_for("tests_hub"))

    cls_doc = db.classrooms.find_one({"_id": test_row.get("classroom_id")}, {"class_name": 1}) if test_row.get("classroom_id") else None
    class_name = cls_doc.get("class_name", "") if cls_doc else ""

    roster = build_faculty_test_roster(db, test_row)
    raw_violations = list(db.test_violations.find({"test_id": t_oid}).sort("_id", 1))
    v_sids = list({v["student_id"] for v in raw_violations if v.get("student_id")})
    u_map = {u["_id"]: u for u in db.users.find({"_id": {"$in": v_sids}}, {"name": 1, "email": 1})} if v_sids else {}

    wb = Workbook()

    header_fill = PatternFill(start_color="1E3A8A", end_color="1E3A8A", fill_type="solid")
    header_font = Font(color="FFFFFF", bold=True, size=11)
    title_font = Font(color="0F172A", bold=True, size=14)
    meta_font = Font(color="475569", italic=True, size=10)
    danger_fill = PatternFill(start_color="FEE2E2", end_color="FEE2E2", fill_type="solid")
    warn_fill = PatternFill(start_color="FEF3C7", end_color="FEF3C7", fill_type="solid")
    success_fill = PatternFill(start_color="DCFCE7", end_color="DCFCE7", fill_type="solid")

    def _autosize(ws):
        for col in ws.columns:
            max_len = 0
            col_letter = get_column_letter(col[0].column)
            for cell in col:
                val = str(cell.value or "")
                if len(val) > max_len:
                    max_len = len(val)
            ws.column_dimensions[col_letter].width = min(max(max_len + 4, 12), 55)

    ws_summary = wb.active
    ws_summary.title = "Student Summary"
    ws_summary.append([f"CLassroom Test Report : {test_row['title']}"])
    ws_summary["A1"].font = title_font
    ws_summary.append([
        f"Subject: {test_row.get('subject') or 'General'}",
        f"Classroom: {class_name or 'Selected Students'}",
        f"Duration: {test_row['duration_minutes']} mins",
        f"Total Marks: {test_row['total_marks']}",
        f"Generated: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}",
    ])
    for cell in ws_summary[2]:
        cell.font = meta_font
    ws_summary.append([])

    summary_headers = [
        "Student Name",
        "Student Email",
        "Status",
        "Auto Score",
        "Manual Score",
        "Total Score",
        "Max Marks",
        "Percentage (%)",
        "Warnings Used",
        "Max Warnings",
        "Camera Permission",
        "Camera Connected",
        "Tab Switches",
        "Full-Screen Exits",
        "Copy/Paste Attempts",
        "Camera Drops",
        "Started At",
        "Ended At",
        "Termination Reason",
        "Faculty Feedback",
    ]
    ws_summary.append(summary_headers)
    header_row_idx = ws_summary.max_row
    for cell in ws_summary[header_row_idx]:
        cell.fill = header_fill
        cell.font = header_font
        cell.alignment = Alignment(horizontal="center", vertical="center")
    ws_summary.freeze_panes = f"A{header_row_idx + 1}"

    for r in roster:
        max_m = float(r["max_marks"] or 0)
        tot_s = float(r["total_score"] or 0)
        pct = round((tot_s / max_m) * 100, 1) if max_m > 0 else 0.0
        ws_summary.append([
            r["student_name"],
            r["student_email"],
            r["status"],
            r["auto_score"],
            r["manual_score"],
            tot_s,
            max_m,
            pct,
            r["warning_count"],
            r["max_warnings"],
            r["camera_permission"],
            "Yes" if r["camera_connected"] else "No",
            r["tab_switches"],
            r["fullscreen_exits"],
            r["copy_attempts"],
            r["camera_drops"],
            r["started_at"] or "",
            r["ended_at"] or "",
            r["termination_reason"] or "",
            r["faculty_feedback"] or "",
        ])
        cur_row = ws_summary[ws_summary.max_row]
        if r["status"] == TEST_STATUS_TERMINATED:
            for cell in cur_row:
                cell.fill = danger_fill
        elif r["warning_count"] > 0:
            cur_row[8].fill = warn_fill
        elif r["status"] in (TEST_STATUS_EVALUATED, TEST_STATUS_SUBMITTED):
            cur_row[2].fill = success_fill

    _autosize(ws_summary)

    ws_violations = wb.create_sheet(title="Violation Log")
    ws_violations.append([f"DETAILED PROCTORING VIOLATION LOG: {test_row['title']}"])
    ws_violations["A1"].font = title_font
    ws_violations.append([])

    v_headers = [
        "Student Name",
        "Student Email",
        "Timestamp",
        "Violation Type",
        "Counted As Warning",
        "Warning #",
        "Message",
        "Details",
    ]
    ws_violations.append(v_headers)
    v_header_idx = ws_violations.max_row
    for cell in ws_violations[v_header_idx]:
        cell.fill = header_fill
        cell.font = header_font
        cell.alignment = Alignment(horizontal="center", vertical="center")
    ws_violations.freeze_panes = f"A{v_header_idx + 1}"

    if raw_violations:
        for v in raw_violations:
            u = u_map.get(v.get("student_id"), {})
            is_warn = bool(v.get("counted_as_warning"))
            ws_violations.append([
                u.get("name", ""),
                u.get("email", ""),
                v.get("created_at") or "",
                v.get("violation_type", ""),
                "Yes" if is_warn else "No (Info)",
                v.get("warning_number", 0) if is_warn else 0,
                v.get("message", ""),
                v.get("details") or "",
            ])
            if is_warn:
                ws_violations[ws_violations.max_row][4].fill = warn_fill
    else:
        ws_violations.append(["No proctoring violations recorded for this test."])

    _autosize(ws_violations)

    ws_overview = wb.create_sheet(title="Test Overview")
    ws_overview.append(["Metric", "Value"])
    for cell in ws_overview[1]:
        cell.fill = header_fill
        cell.font = header_font

    submitted_list = [
        r for r in roster
        if r["attempt_id"] and r["status"] in (TEST_STATUS_SUBMITTED, TEST_STATUS_EVALUATED, TEST_STATUS_TERMINATED)
    ]
    avg_score = round(sum(r["total_score"] for r in submitted_list) / len(submitted_list), 2) if submitted_list else 0.0
    overview_rows = [
        ("Test Title", test_row["title"]),
        ("Subject", test_row.get("subject") or "General"),
        ("Classroom / Scope", class_name or "Selected Students"),
        ("Duration (Minutes)", test_row["duration_minutes"]),
        ("Total Marks", test_row["total_marks"]),
        ("Assigned Students", len(roster)),
        ("Active Attempts", sum(1 for r in roster if r["status"] == TEST_STATUS_ACTIVE)),
        ("Submitted / Evaluated", sum(1 for r in roster if r["status"] in (TEST_STATUS_SUBMITTED, TEST_STATUS_EVALUATED))),
        ("Terminated (Max Warnings)", sum(1 for r in roster if r["status"] == TEST_STATUS_TERMINATED)),
        ("Missed", sum(1 for r in roster if r["status"] == TEST_STATUS_MISSED)),
        ("Total Counted Warnings", sum(r["warning_count"] for r in roster)),
        ("Average Score", avg_score),
        ("Report Generated At", datetime.now().strftime("%Y-%m-%d %H:%M:%S")),
    ]
    for metric, val in overview_rows:
        ws_overview.append([metric, val])
    _autosize(ws_overview)

    output = io.BytesIO()
    wb.save(output)
    output.seek(0)

    filename = f"test_{test_id}_violation_report_{datetime.now().strftime('%Y%m%d_%H%M%S')}.xlsx"
    response = make_response(output.getvalue())
    response.headers["Content-Type"] = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
    response.headers["Content-Disposition"] = f'attachment; filename="{filename}"'
    return response


@router.route("/tests/<test_id>/enroll", methods=["POST"])
@login_required
def student_test_enroll(test_id):
    if session.get("user_type") == "faculty":
        return redirect(url_for("faculty_test_manage", test_id=test_id))

    uid = to_object_id(session["user_id"])
    t_oid = to_object_id(test_id)
    db = get_db()
    test_row = db.tests.find_one({"_id": t_oid}) if t_oid else None
    if not test_row or not _is_student_assigned_to_test(db, test_row, uid):
        flash("You are not assigned to this test.", "danger")
        return redirect(url_for("tests_hub"))

    if _get_test_window_state(test_row) == "Closed":
        flash("This test deadline has already passed.", "warning")
        return redirect(url_for("tests_hub"))

    existing = db.test_attempts.find_one({"test_id": t_oid, "student_id": uid}, {"_id": 1})
    if not existing:
        initial_status = _get_test_window_state(test_row)
        db.test_attempts.insert_one({
            "test_id": t_oid,
            "student_id": uid,
            "status": initial_status,
            "enrolled_at": now_str(),
            "started_at": None,
            "ended_at": None,
            "last_heartbeat_at": None,
            "time_remaining_seconds": None,
            "camera_permission": "pending",
            "camera_connected": 0,
            "fullscreen_active": 0,
            "warning_count": 0,
            "max_warnings": int(test_row.get("max_warnings") or TEST_MAX_WARNINGS),
            "termination_reason": "",
            "auto_score": 0,
            "manual_score": 0,
            "total_score": 0,
            "max_marks": float(test_row.get("total_marks") or 0),
            "faculty_feedback": "",
            "evaluated_by": None,
            "evaluated_at": None,
            "results_published": 0,
            "paused_seconds": 0,
            "pause_started_at": None,
        })
    flash(f'Enrolled in "{test_row["title"]}".', "success")
    if _get_test_window_state(test_row) == TEST_STATUS_ACTIVE:
        return redirect(url_for("student_test_take", test_id=str(t_oid)))
    return redirect(url_for("tests_hub"))


@router.route("/tests/<test_id>/take")
@login_required
def student_test_take(test_id):
    if session.get("user_type") == "faculty":
        return redirect(url_for("faculty_test_manage", test_id=test_id))

    uid = to_object_id(session["user_id"])
    t_oid = to_object_id(test_id)
    db = get_db()
    test_row = db.tests.find_one({"_id": t_oid}) if t_oid else None

    if not test_row or not _is_student_assigned_to_test(db, test_row, uid):
        flash("Test not found or not assigned to you.", "danger")
        return redirect(url_for("tests_hub"))

    cls_doc = db.classrooms.find_one({"_id": test_row.get("classroom_id")}, {"class_name": 1}) if test_row.get("classroom_id") else None
    fac_doc = db.users.find_one({"_id": test_row.get("faculty_id")}, {"name": 1})
    test_dict = serialize_doc(test_row)
    test_dict["class_name"] = cls_doc.get("class_name", "") if cls_doc else ""
    test_dict["faculty_name"] = fac_doc.get("name", "") if fac_doc else ""

    attempt = db.test_attempts.find_one({"test_id": t_oid, "student_id": uid})
    attempt = _finalize_expired_test_attempt(db, test_row, attempt)

    resolved_status = _resolve_student_test_status(test_row, attempt)
    if resolved_status in (TEST_STATUS_SUBMITTED, TEST_STATUS_EVALUATED, TEST_STATUS_TERMINATED):
        return redirect(url_for("student_test_result", test_id=str(t_oid)))
    if resolved_status == TEST_STATUS_MISSED:
        flash("The deadline for this test has passed (Missed).", "warning")
        return redirect(url_for("tests_hub"))

    if not attempt:
        ins = db.test_attempts.insert_one({
            "test_id": t_oid,
            "student_id": uid,
            "status": resolved_status,
            "enrolled_at": now_str(),
            "started_at": None,
            "ended_at": None,
            "last_heartbeat_at": None,
            "time_remaining_seconds": None,
            "camera_permission": "pending",
            "camera_connected": 0,
            "fullscreen_active": 0,
            "warning_count": 0,
            "max_warnings": int(test_row.get("max_warnings") or TEST_MAX_WARNINGS),
            "termination_reason": "",
            "auto_score": 0,
            "manual_score": 0,
            "total_score": 0,
            "max_marks": float(test_row.get("total_marks") or 0),
            "faculty_feedback": "",
            "evaluated_by": None,
            "evaluated_at": None,
            "results_published": 0,
            "paused_seconds": 0,
            "pause_started_at": None,
        })
        attempt = db.test_attempts.find_one({"_id": ins.inserted_id})

    q_rows = list(db.test_questions.find({"test_id": t_oid}).sort([("question_order", 1), ("_id", 1)]))
    safe_questions = []
    for idx, q in enumerate(q_rows):
        q_item = {
            "id": str(q["_id"]),
            "index": idx,
            "question_type": q.get("question_type", "mcq"),
            "question_text": q.get("question_text", ""),
            "marks": q.get("marks", 1),
            "mcq_multiple": bool(q.get("mcq_multiple")),
            "options": json.loads(q.get("options_json") or "[]"),
        }
        if q.get("question_type") == "coding":
            prob = json.loads(q.get("coding_problem_json") or "{}")
            sample_cases = [
                {"input": tc.get("input", ""), "expected_output": tc.get("expected_output", "")}
                for tc in (prob.get("test_cases") or [])
                if not tc.get("is_hidden")
            ]
            q_item["coding_problem"] = {
                "title": prob.get("title", ""),
                "difficulty": prob.get("difficulty", "Medium"),
                "constraints": prob.get("constraints", ""),
                "sample_input": prob.get("sample_input", ""),
                "sample_output": prob.get("sample_output", ""),
                "languages": prob.get("languages") or ["python"],
                "starter_code": prob.get("starter_code") or {},
                "sample_cases": sample_cases,
                "total_test_cases": len(prob.get("test_cases") or []),
            }
        safe_questions.append(q_item)

    ans_rows = list(db.test_answers.find({"attempt_id": attempt["_id"]}))
    saved_answers = {}
    for a in ans_rows:
        saved_answers[str(a["question_id"])] = {
            "selected_options": json.loads(a.get("selected_options_json") or "[]"),
            "answer_text": a.get("answer_text") or "",
            "code_submission": a.get("code_submission") or "",
            "code_language": a.get("code_language") or "python",
        }

    violations = [
        serialize_doc(v)
        for v in db.test_violations.find({"attempt_id": attempt["_id"]}).sort("_id", -1)
    ]

    remaining_seconds = _compute_test_remaining(test_row, attempt) if attempt.get("status") == TEST_STATUS_ACTIVE else int(test_row.get("duration_minutes") or 30) * 60

    return render_template(
        "test_take.html",
        test=test_dict,
        attempt=serialize_doc(attempt),
        questions=safe_questions,
        saved_answers=saved_answers,
        violations=violations,
        remaining_seconds=remaining_seconds,
        window_state=_get_test_window_state(test_row),
        start_display=_format_test_dt(test_row.get("start_date")),
        deadline_display=_format_test_dt(test_row.get("deadline")),
        STATUS_ACTIVE=TEST_STATUS_ACTIVE,
        STATUS_UPCOMING=TEST_STATUS_UPCOMING,
    )


@router.route("/tests/<test_id>/results")
@login_required
def student_test_result(test_id):
    uid = to_object_id(session["user_id"])
    t_oid = to_object_id(test_id)
    db = get_db()
    test_row = db.tests.find_one({"_id": t_oid}) if t_oid else None
    if not test_row or not _is_student_assigned_to_test(db, test_row, uid):
        flash("Test not found.", "danger")
        return redirect(url_for("tests_hub"))

    cls_doc = db.classrooms.find_one({"_id": test_row.get("classroom_id")}, {"class_name": 1}) if test_row.get("classroom_id") else None
    fac_doc = db.users.find_one({"_id": test_row.get("faculty_id")}, {"name": 1})
    test_dict = serialize_doc(test_row)
    test_dict["class_name"] = cls_doc.get("class_name", "") if cls_doc else ""
    test_dict["faculty_name"] = fac_doc.get("name", "") if fac_doc else ""

    attempt = db.test_attempts.find_one({"test_id": t_oid, "student_id": uid})
    if not attempt:
        flash("You have not attempted this test yet.", "info")
        return redirect(url_for("tests_hub"))

    attempt = _finalize_expired_test_attempt(db, test_row, attempt)
    results_published = bool(int(test_row.get("results_published") or 0) == 1 or int(attempt.get("results_published") or 0) == 1)

    questions = list(db.test_questions.find({"test_id": t_oid}).sort([("question_order", 1), ("_id", 1)]))
    ans_rows = list(db.test_answers.find({"attempt_id": attempt["_id"]}))
    ans_map = {a["question_id"]: serialize_doc(a) for a in ans_rows}

    review_items = []
    if results_published:
        for q in questions:
            qd = serialize_doc(q)
            qd["options"] = json.loads(q.get("options_json") or "[]")
            qd["correct_answers"] = json.loads(q.get("correct_answers_json") or "[]")
            qd["coding_problem"] = json.loads(q.get("coding_problem_json") or "{}")
            ans = ans_map.get(q["_id"], {})
            if ans:
                ans["selected_options"] = json.loads(ans.get("selected_options_json") or "[]")
                try:
                    ans["code_output"] = json.loads(ans.get("code_output_json") or "{}")
                except Exception:
                    ans["code_output"] = {}
            review_items.append({"question": qd, "answer": ans})

    violations = [
        serialize_doc(v)
        for v in db.test_violations.find({"attempt_id": attempt["_id"]}).sort("_id", 1)
    ]

    return render_template(
        "test_result.html",
        test=test_dict,
        attempt=serialize_doc(attempt),
        results_published=results_published,
        review_items=review_items,
        violations=violations,
        STATUS_TERMINATED=TEST_STATUS_TERMINATED,
    )


@router.route("/api/tests/<test_id>/start", methods=["POST"])
@login_required
def api_test_start(test_id):
    if session.get("user_type") == "faculty":
        return jsonify({"status": "error", "message": "Faculty cannot take tests as a student."}), 403

    uid = to_object_id(session["user_id"])
    t_oid = to_object_id(test_id)
    data = request.get_json(silent=True) or {}
    camera_permission = str(data.get("camera_permission") or "pending").strip().lower()
    fullscreen_active = 1 if data.get("fullscreen_active") else 0

    db = get_db()
    test_row = db.tests.find_one({"_id": t_oid}) if t_oid else None
    if not test_row or not _is_student_assigned_to_test(db, test_row, uid):
        return jsonify({"status": "error", "message": "Test not found or unauthorized."}), 404

    window = _get_test_window_state(test_row)
    if window == TEST_STATUS_UPCOMING:
        return jsonify({"status": "error", "message": "This test has not started yet."}), 400
    if window == "Closed":
        return jsonify({"status": "error", "message": "The deadline for this test has passed."}), 400

    if int(test_row.get("proctoring_enabled") or 0) == 1 and int(test_row.get("require_camera") or 0) == 1:
        if camera_permission != "granted":
            return jsonify({
                "status": "error",
                "message": "Camera permission is required before starting this proctored test.",
            }), 400

    attempt = db.test_attempts.find_one({"test_id": t_oid, "student_id": uid})

    if attempt and attempt.get("status") in (TEST_STATUS_SUBMITTED, TEST_STATUS_EVALUATED, TEST_STATUS_TERMINATED):
        return jsonify({"status": "error", "message": f"Test already finalized ({attempt['status']})."}), 400

    ts = now_str()
    if not attempt:
        db.test_attempts.insert_one({
            "test_id": t_oid,
            "student_id": uid,
            "status": TEST_STATUS_ACTIVE,
            "enrolled_at": ts,
            "started_at": ts,
            "ended_at": None,
            "last_heartbeat_at": ts,
            "time_remaining_seconds": None,
            "camera_permission": camera_permission,
            "camera_connected": 1 if camera_permission == "granted" else 0,
            "fullscreen_active": fullscreen_active,
            "warning_count": 0,
            "max_warnings": int(test_row.get("max_warnings") or TEST_MAX_WARNINGS),
            "termination_reason": "",
            "auto_score": 0,
            "manual_score": 0,
            "total_score": 0,
            "max_marks": float(test_row.get("total_marks") or 0),
            "faculty_feedback": "",
            "evaluated_by": None,
            "evaluated_at": None,
            "results_published": 0,
            "paused_seconds": 0,
            "pause_started_at": None,
        })
    else:
        db.test_attempts.update_one(
            {"_id": attempt["_id"]},
            {
                "$set": {
                    "status": TEST_STATUS_ACTIVE,
                    "started_at": attempt.get("started_at") or ts,
                    "last_heartbeat_at": ts,
                    "camera_permission": camera_permission,
                    "camera_connected": 1 if camera_permission == "granted" else 0,
                    "fullscreen_active": fullscreen_active,
                }
            },
        )

    updated = db.test_attempts.find_one({"test_id": t_oid, "student_id": uid})
    rem = _compute_test_remaining(test_row, updated)
    db.test_attempts.update_one({"_id": updated["_id"]}, {"$set": {"time_remaining_seconds": rem}})

    return jsonify({
        "status": "ok",
        "attempt_id": str(updated["_id"]),
        "remaining_seconds": rem,
        "warning_count": updated.get("warning_count", 0),
        "max_warnings": updated.get("max_warnings", TEST_MAX_WARNINGS),
    })


@router.route("/api/tests/<test_id>/autosave", methods=["POST"])
@login_required
def api_test_autosave(test_id):
    uid = to_object_id(session["user_id"])
    t_oid = to_object_id(test_id)
    data = request.get_json(silent=True) or {}
    db = get_db()

    test_row = db.tests.find_one({"_id": t_oid}) if t_oid else None
    attempt = db.test_attempts.find_one({"test_id": t_oid, "student_id": uid}) if t_oid else None
    if not test_row or not attempt:
        return jsonify({"status": "error", "message": "Active attempt not found."}), 404

    attempt = _finalize_expired_test_attempt(db, test_row, attempt)
    if attempt.get("status") != TEST_STATUS_ACTIVE:
        return jsonify({"status": "closed", "attempt_status": attempt.get("status")}), 409

    answers_payload = data.get("answers")
    if isinstance(answers_payload, dict):
        questions = list(db.test_questions.find({"test_id": t_oid}))
        q_by_id = {str(q["_id"]): q for q in questions}
        for qid_key, payload in answers_payload.items():
            q_row = q_by_id.get(str(qid_key))
            if q_row and isinstance(payload, dict):
                _save_test_answer_payload(db, attempt["_id"], t_oid, uid, q_row, payload)
    elif data.get("question_id"):
        q_oid = to_object_id(data.get("question_id"))
        q_row = db.test_questions.find_one({"_id": q_oid, "test_id": t_oid}) if q_oid else None
        if q_row:
            _save_test_answer_payload(db, attempt["_id"], t_oid, uid, q_row, data)

    rem = _compute_test_remaining(test_row, attempt)
    db.test_attempts.update_one(
        {"_id": attempt["_id"]},
        {"$set": {"last_heartbeat_at": now_str(), "time_remaining_seconds": rem}},
    )

    return jsonify({
        "status": "ok",
        "saved_at": datetime.now().strftime("%H:%M:%S"),
        "remaining_seconds": rem,
    })


@router.route("/api/tests/<test_id>/run-code", methods=["POST"])
@login_required
def api_test_run_code(test_id):
    uid = to_object_id(session["user_id"])
    t_oid = to_object_id(test_id)
    data = request.get_json(silent=True) or {}
    q_oid = to_object_id(data.get("question_id"))
    code = str(data.get("code_submission") or "")
    language = str(data.get("code_language") or "python").strip().lower()

    db = get_db()
    test_row = db.tests.find_one({"_id": t_oid}) if t_oid else None
    attempt = db.test_attempts.find_one({"test_id": t_oid, "student_id": uid}) if t_oid else None
    if not test_row or not attempt or attempt.get("status") != TEST_STATUS_ACTIVE:
        return jsonify({"status": "error", "message": "Active test attempt required."}), 400

    q_row = (
        db.test_questions.find_one({"_id": q_oid, "test_id": t_oid, "question_type": "coding"})
        if q_oid else None
    )
    if not q_row:
        return jsonify({"status": "error", "message": "Coding question not found."}), 404

    _save_test_answer_payload(db, attempt["_id"], t_oid, uid, q_row, {
        "code_submission": code,
        "code_language": language,
    })

    coding_prob = json.loads(q_row.get("coding_problem_json") or "{}")
    eval_res = _evaluate_coding_question(code, language, coding_prob, marks=q_row.get("marks", 1), sample_only=True)
    return jsonify({"status": "ok", "run_result": eval_res})


@router.route("/api/tests/<test_id>/camera-status", methods=["POST"])
@login_required
def api_test_camera_status(test_id):
    uid = to_object_id(session["user_id"])
    t_oid = to_object_id(test_id)
    data = request.get_json(silent=True) or {}
    permission = str(data.get("camera_permission") or "pending").strip().lower()
    connected = 1 if data.get("camera_connected") else 0

    db = get_db()
    attempt = db.test_attempts.find_one({"test_id": t_oid, "student_id": uid}, {"_id": 1}) if t_oid else None
    if not attempt:
        return jsonify({"status": "ok"})

    db.test_attempts.update_one(
        {"_id": attempt["_id"]},
        {"$set": {"camera_permission": permission, "camera_connected": connected}},
    )
    return jsonify({"status": "ok", "camera_permission": permission, "camera_connected": bool(connected)})


@router.route("/api/tests/<test_id>/proctor-event", methods=["POST"])
@login_required
def api_test_proctor_event(test_id):
    uid = to_object_id(session["user_id"])
    t_oid = to_object_id(test_id)
    data = request.get_json(silent=True) or {}
    violation_type = str(data.get("violation_type") or "unknown").strip().lower()
    raw_message = str(data.get("message") or "").strip()
    details = str(data.get("details") or "").strip()
    counted_as_warning = 0 if (data.get("counted_as_warning") is False or violation_type == "restriction_note") else 1
    answers_snapshot = data.get("answers")

    db = get_db()
    test_row = db.tests.find_one({"_id": t_oid}) if t_oid else None
    attempt = db.test_attempts.find_one({"test_id": t_oid, "student_id": uid}) if t_oid else None

    if not test_row or not attempt:
        return jsonify({"status": "error", "message": "Attempt not found."}), 404

    attempt = _finalize_expired_test_attempt(db, test_row, attempt)
    if attempt.get("status") != TEST_STATUS_ACTIVE:
        return jsonify({
            "status": "ok",
            "terminated": attempt.get("status") == TEST_STATUS_TERMINATED,
            "attempt_status": attempt.get("status"),
            "warning_count": attempt.get("warning_count", 0),
            "max_warnings": attempt.get("max_warnings", TEST_MAX_WARNINGS),
        })

    focus_group = {"tab_switch", "window_blur", "window_hidden", "fullscreen_exit"}
    if counted_as_warning == 1:
        last_v = db.test_violations.find_one(
            {"attempt_id": attempt["_id"], "counted_as_warning": 1},
            sort=[("_id", -1)],
        )
        if last_v and last_v.get("created_at"):
            last_dt = _parse_test_dt(last_v["created_at"])
            if last_dt and (datetime.now() - last_dt).total_seconds() < TEST_FOCUS_DEBOUNCE_SECONDS:
                if violation_type in focus_group and last_v.get("violation_type") in focus_group:
                    return jsonify({
                        "status": "ok",
                        "debounced": True,
                        "terminated": False,
                        "warning_count": attempt.get("warning_count", 0),
                        "max_warnings": attempt.get("max_warnings", TEST_MAX_WARNINGS),
                        "attempt_status": attempt.get("status"),
                    })

    max_warnings = int(attempt.get("max_warnings") or test_row.get("max_warnings") or TEST_MAX_WARNINGS)
    current_warnings = int(attempt.get("warning_count") or 0)
    new_warnings = min(max_warnings, current_warnings + 1) if counted_as_warning == 1 else current_warnings

    default_msgs = {
        "tab_switch": "Tab switching detected. Please remain on the examination page.",
        "fullscreen_exit": "Full-screen mode exited.",
        "window_blur": "Browser window focus lost.",
        "window_hidden": "Browser window minimized or hidden.",
        "copy_paste": "Restricted copy-paste activity detected.",
        "context_menu": "Right-click / context menu is disabled during the exam.",
        "drag_drop": "Drag-and-drop action is disabled during the exam.",
        "camera_disconnected": "Camera access was interrupted or disconnected.",
        "face_not_detected": "Face not detected! Please return to the camera frame to resume the test.",
    }
    base_msg = raw_message or default_msgs.get(violation_type, "Exam proctoring violation detected.")

    if counted_as_warning == 1 and new_warnings >= max_warnings:
        formatted_msg = f"Warning {new_warnings}/{max_warnings}: Maximum warning limit reached. Your test has been terminated."
    elif counted_as_warning == 1:
        formatted_msg = f"Warning {new_warnings}/{max_warnings}: {base_msg}"
    else:
        formatted_msg = base_msg

    ts = now_str()
    ins_v = db.test_violations.insert_one({
        "attempt_id": attempt["_id"],
        "test_id": t_oid,
        "student_id": uid,
        "violation_type": violation_type,
        "warning_number": new_warnings if counted_as_warning else 0,
        "message": formatted_msg,
        "details": details,
        "counted_as_warning": counted_as_warning,
        "created_at": ts,
    })

    if violation_type == "camera_disconnected":
        db.test_attempts.update_one(
            {"_id": attempt["_id"]},
            {"$set": {"camera_connected": 0, "camera_permission": "interrupted"}},
        )
    elif violation_type == "fullscreen_exit":
        db.test_attempts.update_one({"_id": attempt["_id"]}, {"$set": {"fullscreen_active": 0}})
    elif violation_type == "face_not_detected":
        db.test_attempts.update_one(
            {"_id": attempt["_id"]},
            {"$set": {"pause_started_at": attempt.get("pause_started_at") or ts}},
        )

    terminated = False
    termination_reason = ""
    if counted_as_warning == 1:
        db.test_attempts.update_one({"_id": attempt["_id"]}, {"$set": {"warning_count": new_warnings}})
        if new_warnings >= max_warnings:
            terminated = True
            termination_reason = f"Terminated after {new_warnings}/{max_warnings} warnings (last trigger: {base_msg})"
            _finalize_test_attempt(
                db,
                test_row,
                attempt,
                final_status=TEST_STATUS_TERMINATED,
                reason=termination_reason,
                answers_map=answers_snapshot,
            )

    v_row = db.test_violations.find_one({"_id": ins_v.inserted_id})

    return jsonify({
        "status": "ok",
        "debounced": False,
        "terminated": terminated,
        "termination_reason": termination_reason,
        "warning_count": new_warnings,
        "max_warnings": max_warnings,
        "message": formatted_msg,
        "attempt_status": TEST_STATUS_TERMINATED if terminated else TEST_STATUS_ACTIVE,
        "violation": serialize_doc(v_row) if v_row else None,
        "redirect_url": url_for("student_test_result", test_id=str(t_oid)),
    })


@router.route("/api/tests/<test_id>/heartbeat", methods=["POST"])
@login_required
def api_test_heartbeat(test_id):
    uid = to_object_id(session["user_id"])
    t_oid = to_object_id(test_id)
    data = request.get_json(silent=True) or {}
    db = get_db()
    test_row = db.tests.find_one({"_id": t_oid}) if t_oid else None
    attempt = db.test_attempts.find_one({"test_id": t_oid, "student_id": uid}) if t_oid else None
    if not test_row or not attempt:
        return jsonify({"status": "error"}), 404

    attempt = _finalize_expired_test_attempt(db, test_row, attempt)
    if attempt.get("status") != TEST_STATUS_ACTIVE:
        return jsonify({
            "status": "ok",
            "attempt_status": attempt.get("status"),
            "remaining_seconds": 0,
            "warning_count": attempt.get("warning_count", 0),
            "redirect_url": url_for("student_test_result", test_id=str(t_oid)),
        })

    now_dt = datetime.now()
    ts = now_dt.strftime("%Y-%m-%d %H:%M:%S")
    is_paused = bool(data.get("is_paused"))

    if is_paused and not attempt.get("pause_started_at"):
        db.test_attempts.update_one({"_id": attempt["_id"]}, {"$set": {"pause_started_at": ts}})
        attempt = db.test_attempts.find_one({"_id": attempt["_id"]})
    elif not is_paused and attempt.get("pause_started_at"):
        p_dt = _parse_test_dt(attempt["pause_started_at"])
        delta_sec = max(0, int((now_dt - p_dt).total_seconds())) if p_dt else 0
        new_paused = int(attempt.get("paused_seconds") or 0) + delta_sec
        db.test_attempts.update_one(
            {"_id": attempt["_id"]},
            {"$set": {"paused_seconds": new_paused, "pause_started_at": None}},
        )
        attempt = db.test_attempts.find_one({"_id": attempt["_id"]})

    rem = _compute_test_remaining(test_row, attempt)
    fs_active = 1 if data.get("fullscreen_active") else 0
    cam_conn = 1 if data.get("camera_connected") else 0
    db.test_attempts.update_one(
        {"_id": attempt["_id"]},
        {
            "$set": {
                "last_heartbeat_at": ts,
                "time_remaining_seconds": rem,
                "fullscreen_active": fs_active,
                "camera_connected": cam_conn,
            }
        },
    )
    return jsonify({
        "status": "ok",
        "attempt_status": TEST_STATUS_ACTIVE,
        "remaining_seconds": rem,
        "warning_count": attempt.get("warning_count", 0),
        "is_paused": bool(attempt.get("pause_started_at")),
    })


@router.route("/api/tests/<test_id>/submit", methods=["POST"])
@login_required
def api_test_submit(test_id):
    uid = to_object_id(session["user_id"])
    t_oid = to_object_id(test_id)
    data = request.get_json(silent=True) or {}
    answers_map = data.get("answers")

    db = get_db()
    test_row = db.tests.find_one({"_id": t_oid}) if t_oid else None
    attempt = db.test_attempts.find_one({"test_id": t_oid, "student_id": uid}) if t_oid else None
    if not test_row or not attempt:
        return jsonify({"status": "error", "message": "Attempt not found."}), 404

    if attempt.get("status") in (TEST_STATUS_SUBMITTED, TEST_STATUS_EVALUATED, TEST_STATUS_TERMINATED):
        return jsonify({
            "status": "ok",
            "already_submitted": True,
            "attempt_status": attempt.get("status"),
            "redirect_url": url_for("student_test_result", test_id=str(t_oid)),
        })

    _finalize_test_attempt(
        db,
        test_row,
        attempt,
        final_status=TEST_STATUS_SUBMITTED,
        reason=str(data.get("reason") or "Submitted by student."),
        answers_map=answers_map,
    )

    return jsonify({
        "status": "ok",
        "attempt_status": TEST_STATUS_SUBMITTED,
        "message": "Test submitted successfully.",
        "redirect_url": url_for("student_test_result", test_id=str(t_oid)),
    })
