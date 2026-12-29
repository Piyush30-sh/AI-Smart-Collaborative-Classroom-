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
from classroom_app.database import get_db
from classroom_app.router import Router
from classroom_app.services.test_service import (
    build_faculty_test_roster,
    fetch_student_tests_for_user,
    get_faculty_classrooms_and_students,
    parse_test_questions_payload,
    save_test_assignments_for_test,
)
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
    uid = session["user_id"]
    user_type = session.get("user_type", "student")
    conn = get_db()

    if user_type == "faculty":
        raw_tests = conn.execute(
            """SELECT t.*, c.class_name,
                      (SELECT COUNT(*) FROM test_questions q WHERE q.test_id = t.id) AS question_count
               FROM tests t
               LEFT JOIN classrooms c ON c.id = t.classroom_id
               WHERE t.faculty_id = ?
               ORDER BY t.id DESC""",
            (uid,),
        ).fetchall()

        faculty_tests = []
        total_submissions = 0
        pending_evaluations = 0
        active_tests_count = 0
        upcoming_tests_count = 0
        historical_tests_count = 0
        proctoring_alerts = 0

        for row in raw_tests:
            t_dict = dict(row)
            assigned_ids = _get_test_assigned_student_ids(conn, row)
            attempts = conn.execute(
                "SELECT * FROM test_attempts WHERE test_id = ?",
                (row["id"],),
            ).fetchall()

            finalized_attempts = [_finalize_expired_test_attempt(conn, row, att) for att in attempts]

            submitted_cnt = sum(
                1 for a in finalized_attempts
                if a["status"] in (TEST_STATUS_SUBMITTED, TEST_STATUS_EVALUATED, TEST_STATUS_TERMINATED)
            )
            in_progress_cnt = sum(1 for a in finalized_attempts if a["status"] == TEST_STATUS_ACTIVE)
            terminated_cnt = sum(1 for a in finalized_attempts if a["status"] == TEST_STATUS_TERMINATED)
            pending_eval_cnt = sum(
                1 for a in finalized_attempts
                if a["status"] == TEST_STATUS_SUBMITTED and not a["evaluated_at"]
            )
            warning_events_cnt = conn.execute(
                "SELECT COUNT(*) AS c FROM test_violations WHERE test_id = ? AND counted_as_warning = 1",
                (row["id"],),
            ).fetchone()["c"]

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
            t_dict["start_display"] = _format_test_dt(row["start_date"])
            t_dict["deadline_display"] = _format_test_dt(row["deadline"])
            faculty_tests.append(t_dict)

        conn.close()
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

    student_tests = fetch_student_tests_for_user(conn, uid)
    conn.close()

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

    uid = session["user_id"]
    conn = get_db()

    if request.method == "POST":
        data = request.get_json(silent=True) if request.is_json else request.form
        title = str(data.get("title") or "").strip()
        if not title:
            conn.close()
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
        classroom_id = int(raw_class_id) if raw_class_id and str(raw_class_id).isdigit() else None

        if classroom_id:
            owns_cls = conn.execute(
                "SELECT id FROM classrooms WHERE id = ? AND faculty_id = ?",
                (classroom_id, uid),
            ).fetchone()
            if not owns_cls:
                conn.close()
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
            conn.close()
            return jsonify({"status": "error", "message": "Add at least one valid MCQ, Q&A, or Coding question."}), 400

        computed_marks = round(sum(q["marks"] for q in questions), 2)
        try:
            total_marks = float(data.get("total_marks") or computed_marks)
            if total_marks <= 0:
                total_marks = computed_marks
        except (TypeError, ValueError):
            total_marks = computed_marks

        selected_students = data.get("selected_students") or []
        if assignment_scope == "classroom" and not classroom_id:
            conn.close()
            return jsonify({"status": "error", "message": "Select a classroom when assigning to an entire class."}), 400
        if assignment_scope == "selected" and not selected_students:
            conn.close()
            return jsonify({"status": "error", "message": "Select at least one student."}), 400

        cur = conn.execute(
            """INSERT INTO tests (
                   faculty_id, classroom_id, title, subject, description, instructions,
                   duration_minutes, total_marks, start_date, deadline, assignment_scope,
                   proctoring_enabled, require_camera, require_fullscreen, max_warnings
               ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                uid, classroom_id, title, subject, description, instructions,
                duration_minutes, total_marks, start_date, deadline, assignment_scope,
                proctoring_enabled, require_camera, require_fullscreen, max_warnings,
            ),
        )
        test_id = cur.lastrowid

        for q in questions:
            conn.execute(
                """INSERT INTO test_questions (
                       test_id, question_order, question_type, question_text, marks,
                       mcq_multiple, options_json, correct_answers_json,
                       qa_expected_answer, coding_problem_json
                   ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    test_id, q["question_order"], q["question_type"], q["question_text"], q["marks"],
                    q["mcq_multiple"], q["options_json"], q["correct_answers_json"],
                    q["qa_expected_answer"], q["coding_problem_json"],
                ),
            )

        save_test_assignments_for_test(conn, test_id, assignment_scope, classroom_id, selected_students)
        conn.commit()
        conn.close()

        return jsonify({
            "status": "ok",
            "test_id": test_id,
            "message": f'Test "{title}" created and assigned successfully!',
            "redirect_url": url_for("faculty_test_manage", test_id=test_id),
        })

    classrooms, students_list = get_faculty_classrooms_and_students(conn, uid)
    conn.close()
    return render_template(
        "test_builder.html",
        mode="create",
        test=None,
        questions=[],
        assigned_student_ids=[],
        classrooms=classrooms,
        students_list=students_list,
    )


@router.route("/faculty/tests/<int:test_id>/edit", methods=["GET", "POST"])
@login_required
def faculty_test_edit(test_id):
    if session.get("user_type") != "faculty":
        flash("Unauthorized access.", "danger")
        return redirect(url_for("tests_hub"))

    uid = session["user_id"]
    conn = get_db()
    test_row = conn.execute(
        "SELECT * FROM tests WHERE id = ? AND faculty_id = ?",
        (test_id, uid),
    ).fetchone()
    if not test_row:
        conn.close()
        if request.is_json:
            return jsonify({"status": "error", "message": "Test not found."}), 404
        flash("Test not found.", "danger")
        return redirect(url_for("tests_hub"))

    if request.method == "POST":
        data = request.get_json(silent=True) if request.is_json else request.form
        title = str(data.get("title") or "").strip()
        if not title:
            conn.close()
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
        classroom_id = int(raw_class_id) if raw_class_id and str(raw_class_id).isdigit() else None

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
            conn.close()
            return jsonify({"status": "error", "message": "Add at least one valid question."}), 400

        computed_marks = round(sum(q["marks"] for q in questions), 2)
        try:
            total_marks = float(data.get("total_marks") or computed_marks)
            if total_marks <= 0:
                total_marks = computed_marks
        except (TypeError, ValueError):
            total_marks = computed_marks

        selected_students = data.get("selected_students") or []
        if assignment_scope == "classroom" and not classroom_id:
            conn.close()
            return jsonify({"status": "error", "message": "Select a classroom."}), 400
        if assignment_scope == "selected" and not selected_students:
            conn.close()
            return jsonify({"status": "error", "message": "Select at least one student."}), 400

        has_attempts = conn.execute(
            "SELECT COUNT(*) AS c FROM test_attempts WHERE test_id = ?",
            (test_id,),
        ).fetchone()["c"] > 0

        conn.execute(
            """UPDATE tests
               SET classroom_id = ?, title = ?, subject = ?, description = ?, instructions = ?,
                   duration_minutes = ?, total_marks = ?, start_date = ?, deadline = ?,
                   assignment_scope = ?, proctoring_enabled = ?, require_camera = ?,
                   require_fullscreen = ?, max_warnings = ?, manual_status = '', updated_at = CURRENT_TIMESTAMP
               WHERE id = ? AND faculty_id = ?""",
            (
                classroom_id, title, subject, description, instructions,
                duration_minutes, total_marks, start_date, deadline,
                assignment_scope, proctoring_enabled, require_camera,
                require_fullscreen, max_warnings, test_id, uid,
            ),
        )

        if not has_attempts:
            conn.execute("DELETE FROM test_questions WHERE test_id = ?", (test_id,))
            for q in questions:
                conn.execute(
                    """INSERT INTO test_questions (
                           test_id, question_order, question_type, question_text, marks,
                           mcq_multiple, options_json, correct_answers_json,
                           qa_expected_answer, coding_problem_json
                       ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                    (
                        test_id, q["question_order"], q["question_type"], q["question_text"], q["marks"],
                        q["mcq_multiple"], q["options_json"], q["correct_answers_json"],
                        q["qa_expected_answer"], q["coding_problem_json"],
                    ),
                )

        save_test_assignments_for_test(conn, test_id, assignment_scope, classroom_id, selected_students)
        conn.commit()
        conn.close()

        msg = "Test updated successfully."
        if has_attempts:
            msg = "Test settings and student assignments updated (questions locked because attempts already exist)."
        return jsonify({
            "status": "ok",
            "test_id": test_id,
            "message": msg,
            "redirect_url": url_for("faculty_test_manage", test_id=test_id),
        })

    q_rows = conn.execute(
        "SELECT * FROM test_questions WHERE test_id = ? ORDER BY question_order ASC, id ASC",
        (test_id,),
    ).fetchall()
    parsed_questions = []
    for qr in q_rows:
        parsed_questions.append({
            "id": qr["id"],
            "question_type": qr["question_type"],
            "question_text": qr["question_text"],
            "marks": qr["marks"],
            "mcq_multiple": bool(qr["mcq_multiple"]),
            "options": json.loads(qr["options_json"] or "[]"),
            "correct_answers": json.loads(qr["correct_answers_json"] or "[]"),
            "qa_expected_answer": qr["qa_expected_answer"] or "",
            "coding_problem": json.loads(qr["coding_problem_json"] or "{}"),
        })

    assigned_ids = [
        r["student_id"]
        for r in conn.execute("SELECT student_id FROM test_assignments WHERE test_id = ?", (test_id,)).fetchall()
    ]
    has_attempts = conn.execute(
        "SELECT COUNT(*) AS c FROM test_attempts WHERE test_id = ?",
        (test_id,),
    ).fetchone()["c"] > 0

    classrooms, students_list = get_faculty_classrooms_and_students(conn, uid)
    conn.close()
    return render_template(
        "test_builder.html",
        mode="edit",
        test=dict(test_row),
        questions=parsed_questions,
        assigned_student_ids=assigned_ids,
        has_attempts=has_attempts,
        classrooms=classrooms,
        students_list=students_list,
    )


@router.route("/faculty/tests/<int:test_id>")
@login_required
def faculty_test_manage(test_id):
    if session.get("user_type") != "faculty":
        flash("Unauthorized access.", "danger")
        return redirect(url_for("tests_hub"))

    uid = session["user_id"]
    conn = get_db()
    test_row = conn.execute(
        """SELECT t.*, c.class_name
           FROM tests t
           LEFT JOIN classrooms c ON c.id = t.classroom_id
           WHERE t.id = ? AND t.faculty_id = ?""",
        (test_id, uid),
    ).fetchone()
    if not test_row:
        conn.close()
        flash("Test not found.", "danger")
        return redirect(url_for("tests_hub"))

    questions = conn.execute(
        "SELECT * FROM test_questions WHERE test_id = ? ORDER BY question_order ASC, id ASC",
        (test_id,),
    ).fetchall()
    parsed_questions = []
    for q in questions:
        qd = dict(q)
        qd["options"] = json.loads(q["options_json"] or "[]")
        qd["correct_answers"] = json.loads(q["correct_answers_json"] or "[]")
        qd["coding_problem"] = json.loads(q["coding_problem_json"] or "{}")
        parsed_questions.append(qd)

    roster = build_faculty_test_roster(conn, test_row)
    all_violations = conn.execute(
        """SELECT v.*, u.name AS student_name, u.email AS student_email
           FROM test_violations v
           JOIN users u ON u.id = v.student_id
           WHERE v.test_id = ?
           ORDER BY v.id DESC LIMIT 200""",
        (test_id,),
    ).fetchall()
    conn.close()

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
        test=dict(test_row),
        window_state=_get_test_window_state(test_row),
        start_display=_format_test_dt(test_row["start_date"]),
        deadline_display=_format_test_dt(test_row["deadline"]),
        questions=parsed_questions,
        roster=roster,
        violations=[dict(v) for v in all_violations],
        stats=stats,
        active_tab=active_tab,
        STATUS_TERMINATED=TEST_STATUS_TERMINATED,
        STATUS_ACTIVE=TEST_STATUS_ACTIVE,
    )


@router.route("/faculty/tests/<int:test_id>/proctoring")
@login_required
def faculty_test_proctoring(test_id):
    return redirect(url_for("faculty_test_manage", test_id=test_id, tab="proctoring"))


@router.route("/api/faculty/tests/<int:test_id>/proctoring-feed")
@login_required
def api_faculty_proctoring_feed(test_id):
    if session.get("user_type") != "faculty":
        return jsonify({"status": "error", "message": "Unauthorized"}), 403

    uid = session["user_id"]
    conn = get_db()
    test_row = conn.execute(
        "SELECT * FROM tests WHERE id = ? AND faculty_id = ?",
        (test_id, uid),
    ).fetchone()
    if not test_row:
        conn.close()
        return jsonify({"status": "error", "message": "Test not found"}), 404

    roster = build_faculty_test_roster(conn, test_row)
    recent_violations = conn.execute(
        """SELECT v.*, u.name AS student_name
           FROM test_violations v
           JOIN users u ON u.id = v.student_id
           WHERE v.test_id = ?
           ORDER BY v.id DESC LIMIT 30""",
        (test_id,),
    ).fetchall()
    conn.close()

    return jsonify({
        "status": "ok",
        "server_time": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "roster": roster,
        "recent_violations": [dict(v) for v in recent_violations],
    })


@router.route("/faculty/tests/<int:test_id>/evaluate/<int:attempt_id>", methods=["GET", "POST"])
@login_required
def faculty_test_evaluate(test_id, attempt_id):
    if session.get("user_type") != "faculty":
        flash("Unauthorized access.", "danger")
        return redirect(url_for("tests_hub"))

    uid = session["user_id"]
    conn = get_db()
    test_row = conn.execute(
        "SELECT * FROM tests WHERE id = ? AND faculty_id = ?",
        (test_id, uid),
    ).fetchone()
    if not test_row:
        conn.close()
        flash("Test not found.", "danger")
        return redirect(url_for("tests_hub"))

    attempt_row = conn.execute(
        """SELECT a.*, u.name AS student_name, u.email AS student_email
           FROM test_attempts a
           JOIN users u ON u.id = a.student_id
           WHERE a.id = ? AND a.test_id = ?""",
        (attempt_id, test_id),
    ).fetchone()
    if not attempt_row:
        conn.close()
        flash("Submission not found.", "danger")
        return redirect(url_for("faculty_test_manage", test_id=test_id))

    questions = conn.execute(
        "SELECT * FROM test_questions WHERE test_id = ? ORDER BY question_order ASC, id ASC",
        (test_id,),
    ).fetchall()

    if request.method == "POST":
        auto_score = 0.0
        manual_score = 0.0
        max_marks = 0.0

        for q in questions:
            q_id = q["id"]
            q_marks = float(q["marks"] or 0)
            max_marks += q_marks

            ans = conn.execute(
                "SELECT * FROM test_answers WHERE attempt_id = ? AND question_id = ?",
                (attempt_id, q_id),
            ).fetchone()
            if not ans:
                conn.execute(
                    """INSERT INTO test_answers (attempt_id, test_id, question_id, student_id, max_marks)
                       VALUES (?, ?, ?, ?, ?)""",
                    (attempt_id, test_id, q_id, attempt_row["student_id"], q_marks),
                )
                ans = conn.execute(
                    "SELECT * FROM test_answers WHERE attempt_id = ? AND question_id = ?",
                    (attempt_id, q_id),
                ).fetchone()

            raw_mark = request.form.get(f"marks_{q_id}", "").strip()
            comment = request.form.get(f"comment_{q_id}", "").strip()

            if raw_mark != "":
                try:
                    awarded = max(0.0, min(q_marks, float(raw_mark)))
                except ValueError:
                    awarded = float(ans["marks_awarded"] or 0)
            else:
                awarded = float(ans["marks_awarded"] or 0)

            conn.execute(
                "UPDATE test_answers SET marks_awarded = ?, evaluator_comment = ? WHERE id = ?",
                (round(awarded, 2), comment, ans["id"]),
            )
            if int(ans["is_auto_evaluated"] or 0) == 1 and q["question_type"] == "mcq":
                auto_score += awarded
            elif int(ans["is_auto_evaluated"] or 0) == 1 and raw_mark == "":
                auto_score += awarded
            else:
                manual_score += awarded

        faculty_feedback = request.form.get("faculty_feedback", "").strip()
        publish_now = 1 if request.form.get("publish_now") == "1" else int(attempt_row["results_published"] or 0)
        total_score = round(auto_score + manual_score, 2)
        new_status = attempt_row["status"]
        if new_status != TEST_STATUS_TERMINATED:
            new_status = TEST_STATUS_EVALUATED

        conn.execute(
            """UPDATE test_attempts
               SET auto_score = ?, manual_score = ?, total_score = ?, max_marks = ?,
                   faculty_feedback = ?, evaluated_by = ?, evaluated_at = CURRENT_TIMESTAMP,
                   status = ?, results_published = ?
               WHERE id = ?""",
            (
                round(auto_score, 2), round(manual_score, 2), total_score, round(max_marks, 2),
                faculty_feedback, uid, new_status, publish_now, attempt_id,
            ),
        )
        conn.commit()
        conn.close()
        flash("Evaluation saved successfully.", "success")
        return redirect(url_for("faculty_test_manage", test_id=test_id))

    answers_rows = conn.execute("SELECT * FROM test_answers WHERE attempt_id = ?", (attempt_id,)).fetchall()
    answers_by_qid = {a["question_id"]: dict(a) for a in answers_rows}

    qa_items = []
    for q in questions:
        qd = dict(q)
        qd["options"] = json.loads(q["options_json"] or "[]")
        qd["correct_answers"] = json.loads(q["correct_answers_json"] or "[]")
        qd["coding_problem"] = json.loads(q["coding_problem_json"] or "{}")
        ans = answers_by_qid.get(q["id"], {})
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

    violations = conn.execute(
        "SELECT * FROM test_violations WHERE attempt_id = ? ORDER BY id ASC",
        (attempt_id,),
    ).fetchall()
    conn.close()

    return render_template(
        "test_evaluate.html",
        test=dict(test_row),
        attempt=dict(attempt_row),
        qa_items=qa_items,
        violations=[dict(v) for v in violations],
        STATUS_TERMINATED=TEST_STATUS_TERMINATED,
    )


@router.route("/faculty/tests/<int:test_id>/publish-results", methods=["POST"])
@login_required
def faculty_test_publish_results(test_id):
    if session.get("user_type") != "faculty":
        flash("Unauthorized.", "danger")
        return redirect(url_for("tests_hub"))

    uid = session["user_id"]
    conn = get_db()
    test_row = conn.execute("SELECT * FROM tests WHERE id = ? AND faculty_id = ?", (test_id, uid)).fetchone()
    if not test_row:
        conn.close()
        flash("Test not found.", "danger")
        return redirect(url_for("tests_hub"))

    conn.execute("UPDATE tests SET results_published = 1 WHERE id = ?", (test_id,))
    attempts = conn.execute("SELECT * FROM test_attempts WHERE test_id = ?", (test_id,)).fetchall()
    for att in attempts:
        att = _finalize_expired_test_attempt(conn, test_row, att)
        if att["status"] in (TEST_STATUS_SUBMITTED, TEST_STATUS_EVALUATED, TEST_STATUS_TERMINATED):
            next_status = TEST_STATUS_TERMINATED if att["status"] == TEST_STATUS_TERMINATED else TEST_STATUS_EVALUATED
            conn.execute(
                """UPDATE test_attempts
                   SET results_published = 1,
                       status = ?,
                       evaluated_at = COALESCE(evaluated_at, CURRENT_TIMESTAMP),
                       evaluated_by = COALESCE(evaluated_by, ?)
                   WHERE id = ?""",
                (next_status, uid, att["id"]),
            )
    conn.commit()
    conn.close()
    flash("Test results and feedback published to students.", "success")
    return redirect(url_for("faculty_test_manage", test_id=test_id))


@router.route("/faculty/tests/<int:test_id>/status", methods=["POST"])
@login_required
def faculty_test_toggle_status(test_id):
    if session.get("user_type") != "faculty":
        flash("Unauthorized.", "danger")
        return redirect(url_for("tests_hub"))

    uid = session["user_id"]
    action = (request.form.get("action") or "end").strip().lower()
    next_url = request.form.get("next") or url_for("tests_hub")

    conn = get_db()
    test_row = conn.execute("SELECT * FROM tests WHERE id = ? AND faculty_id = ?", (test_id, uid)).fetchone()
    if not test_row:
        conn.close()
        flash("Test not found.", "danger")
        return redirect(url_for("tests_hub"))

    now = datetime.now()
    if action == "end":
        conn.execute(
            "UPDATE tests SET manual_status = 'ended', updated_at = CURRENT_TIMESTAMP WHERE id = ?",
            (test_id,),
        )
        active_attempts = conn.execute(
            "SELECT * FROM test_attempts WHERE test_id = ? AND status = ?",
            (test_id, TEST_STATUS_ACTIVE),
        ).fetchall()
        for att in active_attempts:
            _finalize_test_attempt(
                conn,
                test_row,
                att,
                final_status=TEST_STATUS_SUBMITTED,
                reason="Test ended manually by faculty.",
            )
        conn.commit()
        conn.close()
        flash(f'Test "{test_row["title"]}" has been ended.', "info")
        return redirect(next_url)

    start_dt = _parse_test_dt(test_row["start_date"])
    end_dt = _parse_test_dt(test_row["deadline"])
    new_start = test_row["start_date"]
    new_deadline = test_row["deadline"]

    if start_dt and start_dt > now:
        new_start = now.strftime("%Y-%m-%dT%H:%M")
    if end_dt and end_dt <= now:
        new_deadline = ""

    conn.execute(
        """UPDATE tests
           SET manual_status = 'active',
               start_date = ?,
               deadline = ?,
               updated_at = CURRENT_TIMESTAMP
           WHERE id = ?""",
        (new_start, new_deadline, test_id),
    )
    conn.commit()
    conn.close()
    flash(f'Test "{test_row["title"]}" is now live and active for students.', "success")
    return redirect(next_url)


@router.route("/faculty/tests/<int:test_id>/delete", methods=["POST"])
@login_required
def faculty_test_delete(test_id):
    if session.get("user_type") != "faculty":
        flash("Unauthorized.", "danger")
        return redirect(url_for("tests_hub"))

    uid = session["user_id"]
    conn = get_db()
    test_row = conn.execute("SELECT id, title FROM tests WHERE id = ? AND faculty_id = ?", (test_id, uid)).fetchone()
    if not test_row:
        conn.close()
        flash("Test not found.", "danger")
        return redirect(url_for("tests_hub"))

    conn.execute("DELETE FROM test_violations WHERE test_id = ?", (test_id,))
    conn.execute("DELETE FROM test_answers WHERE test_id = ?", (test_id,))
    conn.execute("DELETE FROM test_attempts WHERE test_id = ?", (test_id,))
    conn.execute("DELETE FROM test_assignments WHERE test_id = ?", (test_id,))
    conn.execute("DELETE FROM test_questions WHERE test_id = ?", (test_id,))
    conn.execute("DELETE FROM tests WHERE id = ?", (test_id,))
    conn.commit()
    conn.close()
    flash(f'Test "{test_row["title"]}" deleted.', "info")
    return redirect(url_for("tests_hub"))


@router.route("/faculty/tests/<int:test_id>/export-report")
@login_required
def faculty_test_export_report(test_id):
    if session.get("user_type") != "faculty":
        flash("Unauthorized.", "danger")
        return redirect(url_for("tests_hub"))

    uid = session["user_id"]
    conn = get_db()
    test_row = conn.execute(
        """SELECT t.*, c.class_name FROM tests t
           LEFT JOIN classrooms c ON c.id = t.classroom_id
           WHERE t.id = ? AND t.faculty_id = ?""",
        (test_id, uid),
    ).fetchone()
    if not test_row:
        conn.close()
        flash("Test not found.", "danger")
        return redirect(url_for("tests_hub"))

    roster = build_faculty_test_roster(conn, test_row)
    all_violations = conn.execute(
        """SELECT v.*, u.name AS student_name, u.email AS student_email
           FROM test_violations v
           JOIN users u ON u.id = v.student_id
           WHERE v.test_id = ?
           ORDER BY v.id ASC""",
        (test_id,),
    ).fetchall()
    conn.close()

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
        f"Subject: {test_row['subject'] or 'General'}",
        f"Classroom: {test_row['class_name'] or 'Selected Students'}",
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

    if all_violations:
        for v in all_violations:
            is_warn = bool(v["counted_as_warning"])
            ws_violations.append([
                v["student_name"],
                v["student_email"],
                v["created_at"] or "",
                v["violation_type"],
                "Yes" if is_warn else "No (Info)",
                v["warning_number"] if is_warn else 0,
                v["message"],
                v["details"] or "",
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
        ("Subject", test_row["subject"] or "General"),
        ("Classroom / Scope", test_row["class_name"] or "Selected Students"),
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


@router.route("/tests/<int:test_id>/enroll", methods=["POST"])
@login_required
def student_test_enroll(test_id):
    if session.get("user_type") == "faculty":
        return redirect(url_for("faculty_test_manage", test_id=test_id))

    uid = session["user_id"]
    conn = get_db()
    test_row = conn.execute("SELECT * FROM tests WHERE id = ?", (test_id,)).fetchone()
    if not test_row or not _is_student_assigned_to_test(conn, test_row, uid):
        conn.close()
        flash("You are not assigned to this test.", "danger")
        return redirect(url_for("tests_hub"))

    if _get_test_window_state(test_row) == "Closed":
        conn.close()
        flash("This test deadline has already passed.", "warning")
        return redirect(url_for("tests_hub"))

    existing = conn.execute(
        "SELECT id FROM test_attempts WHERE test_id = ? AND student_id = ?",
        (test_id, uid),
    ).fetchone()
    if not existing:
        initial_status = _get_test_window_state(test_row)
        conn.execute(
            """INSERT INTO test_attempts (
                   test_id, student_id, status, enrolled_at, max_warnings, max_marks
               ) VALUES (?, ?, ?, CURRENT_TIMESTAMP, ?, ?)""",
            (test_id, uid, initial_status, int(test_row["max_warnings"] or TEST_MAX_WARNINGS), float(test_row["total_marks"] or 0)),
        )
        conn.commit()
    conn.close()
    flash(f'Enrolled in "{test_row["title"]}".', "success")
    if _get_test_window_state(test_row) == TEST_STATUS_ACTIVE:
        return redirect(url_for("student_test_take", test_id=test_id))
    return redirect(url_for("tests_hub"))


@router.route("/tests/<int:test_id>/take")
@login_required
def student_test_take(test_id):
    if session.get("user_type") == "faculty":
        return redirect(url_for("faculty_test_manage", test_id=test_id))

    uid = session["user_id"]
    conn = get_db()
    test_row = conn.execute(
        """SELECT t.*, c.class_name, u.name AS faculty_name
           FROM tests t
           JOIN users u ON u.id = t.faculty_id
           LEFT JOIN classrooms c ON c.id = t.classroom_id
           WHERE t.id = ?""",
        (test_id,),
    ).fetchone()

    if not test_row or not _is_student_assigned_to_test(conn, test_row, uid):
        conn.close()
        flash("Test not found or not assigned to you.", "danger")
        return redirect(url_for("tests_hub"))

    attempt = conn.execute(
        "SELECT * FROM test_attempts WHERE test_id = ? AND student_id = ?",
        (test_id, uid),
    ).fetchone()
    attempt = _finalize_expired_test_attempt(conn, test_row, attempt)

    resolved_status = _resolve_student_test_status(test_row, attempt)
    if resolved_status in (TEST_STATUS_SUBMITTED, TEST_STATUS_EVALUATED, TEST_STATUS_TERMINATED):
        conn.close()
        return redirect(url_for("student_test_result", test_id=test_id))
    if resolved_status == TEST_STATUS_MISSED:
        conn.close()
        flash("The deadline for this test has passed (Missed).", "warning")
        return redirect(url_for("tests_hub"))

    if not attempt:
        conn.execute(
            """INSERT INTO test_attempts (
                   test_id, student_id, status, enrolled_at, max_warnings, max_marks
               ) VALUES (?, ?, ?, CURRENT_TIMESTAMP, ?, ?)""",
            (test_id, uid, resolved_status, int(test_row["max_warnings"] or TEST_MAX_WARNINGS), float(test_row["total_marks"] or 0)),
        )
        conn.commit()
        attempt = conn.execute(
            "SELECT * FROM test_attempts WHERE test_id = ? AND student_id = ?",
            (test_id, uid),
        ).fetchone()

    q_rows = conn.execute(
        "SELECT * FROM test_questions WHERE test_id = ? ORDER BY question_order ASC, id ASC",
        (test_id,),
    ).fetchall()

    safe_questions = []
    for idx, q in enumerate(q_rows):
        q_item = {
            "id": q["id"],
            "index": idx,
            "question_type": q["question_type"],
            "question_text": q["question_text"],
            "marks": q["marks"],
            "mcq_multiple": bool(q["mcq_multiple"]),
            "options": json.loads(q["options_json"] or "[]"),
        }
        if q["question_type"] == "coding":
            prob = json.loads(q["coding_problem_json"] or "{}")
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

    ans_rows = conn.execute("SELECT * FROM test_answers WHERE attempt_id = ?", (attempt["id"],)).fetchall()
    saved_answers = {}
    for a in ans_rows:
        saved_answers[str(a["question_id"])] = {
            "selected_options": json.loads(a["selected_options_json"] or "[]"),
            "answer_text": a["answer_text"] or "",
            "code_submission": a["code_submission"] or "",
            "code_language": a["code_language"] or "python",
        }

    violations = conn.execute(
        "SELECT * FROM test_violations WHERE attempt_id = ? ORDER BY id DESC",
        (attempt["id"],),
    ).fetchall()

    remaining_seconds = _compute_test_remaining(test_row, attempt) if attempt["status"] == TEST_STATUS_ACTIVE else int(test_row["duration_minutes"] or 30) * 60
    conn.close()

    return render_template(
        "test_take.html",
        test=dict(test_row),
        attempt=dict(attempt),
        questions=safe_questions,
        saved_answers=saved_answers,
        violations=[dict(v) for v in violations],
        remaining_seconds=remaining_seconds,
        window_state=_get_test_window_state(test_row),
        start_display=_format_test_dt(test_row["start_date"]),
        deadline_display=_format_test_dt(test_row["deadline"]),
        STATUS_ACTIVE=TEST_STATUS_ACTIVE,
        STATUS_UPCOMING=TEST_STATUS_UPCOMING,
    )


@router.route("/tests/<int:test_id>/results")
@login_required
def student_test_result(test_id):
    uid = session["user_id"]
    conn = get_db()
    test_row = conn.execute(
        """SELECT t.*, c.class_name, u.name AS faculty_name
           FROM tests t
           JOIN users u ON u.id = t.faculty_id
           LEFT JOIN classrooms c ON c.id = t.classroom_id
           WHERE t.id = ?""",
        (test_id,),
    ).fetchone()
    if not test_row or not _is_student_assigned_to_test(conn, test_row, uid):
        conn.close()
        flash("Test not found.", "danger")
        return redirect(url_for("tests_hub"))

    attempt = conn.execute(
        "SELECT * FROM test_attempts WHERE test_id = ? AND student_id = ?",
        (test_id, uid),
    ).fetchone()
    if not attempt:
        conn.close()
        flash("You have not attempted this test yet.", "info")
        return redirect(url_for("tests_hub"))

    attempt = _finalize_expired_test_attempt(conn, test_row, attempt)
    results_published = bool(int(test_row["results_published"] or 0) == 1 or int(attempt["results_published"] or 0) == 1)

    questions = conn.execute(
        "SELECT * FROM test_questions WHERE test_id = ? ORDER BY question_order ASC, id ASC",
        (test_id,),
    ).fetchall()
    ans_rows = conn.execute("SELECT * FROM test_answers WHERE attempt_id = ?", (attempt["id"],)).fetchall()
    ans_map = {a["question_id"]: dict(a) for a in ans_rows}

    review_items = []
    if results_published:
        for q in questions:
            qd = dict(q)
            qd["options"] = json.loads(q["options_json"] or "[]")
            qd["correct_answers"] = json.loads(q["correct_answers_json"] or "[]")
            qd["coding_problem"] = json.loads(q["coding_problem_json"] or "{}")
            ans = ans_map.get(q["id"], {})
            if ans:
                ans["selected_options"] = json.loads(ans.get("selected_options_json") or "[]")
                try:
                    ans["code_output"] = json.loads(ans.get("code_output_json") or "{}")
                except Exception:
                    ans["code_output"] = {}
            review_items.append({"question": qd, "answer": ans})

    violations = conn.execute(
        "SELECT * FROM test_violations WHERE attempt_id = ? ORDER BY id ASC",
        (attempt["id"],),
    ).fetchall()
    conn.close()

    return render_template(
        "test_result.html",
        test=dict(test_row),
        attempt=dict(attempt),
        results_published=results_published,
        review_items=review_items,
        violations=[dict(v) for v in violations],
        STATUS_TERMINATED=TEST_STATUS_TERMINATED,
    )


@router.route("/api/tests/<int:test_id>/start", methods=["POST"])
@login_required
def api_test_start(test_id):
    if session.get("user_type") == "faculty":
        return jsonify({"status": "error", "message": "Faculty cannot take tests as a student."}), 403

    uid = session["user_id"]
    data = request.get_json(silent=True) or {}
    camera_permission = str(data.get("camera_permission") or "pending").strip().lower()
    fullscreen_active = 1 if data.get("fullscreen_active") else 0

    conn = get_db()
    test_row = conn.execute("SELECT * FROM tests WHERE id = ?", (test_id,)).fetchone()
    if not test_row or not _is_student_assigned_to_test(conn, test_row, uid):
        conn.close()
        return jsonify({"status": "error", "message": "Test not found or unauthorized."}), 404

    window = _get_test_window_state(test_row)
    if window == TEST_STATUS_UPCOMING:
        conn.close()
        return jsonify({"status": "error", "message": "This test has not started yet."}), 400
    if window == "Closed":
        conn.close()
        return jsonify({"status": "error", "message": "The deadline for this test has passed."}), 400

    if int(test_row["proctoring_enabled"] or 0) == 1 and int(test_row["require_camera"] or 0) == 1:
        if camera_permission != "granted":
            conn.close()
            return jsonify({
                "status": "error",
                "message": "Camera permission is required before starting this proctored test.",
            }), 400

    attempt = conn.execute(
        "SELECT * FROM test_attempts WHERE test_id = ? AND student_id = ?",
        (test_id, uid),
    ).fetchone()

    if attempt and attempt["status"] in (TEST_STATUS_SUBMITTED, TEST_STATUS_EVALUATED, TEST_STATUS_TERMINATED):
        conn.close()
        return jsonify({"status": "error", "message": f"Test already finalized ({attempt['status']})."}), 400

    now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    if not attempt:
        conn.execute(
            """INSERT INTO test_attempts (
                   test_id, student_id, status, enrolled_at, started_at, last_heartbeat_at,
                   camera_permission, camera_connected, fullscreen_active, max_warnings, max_marks
               ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                test_id, uid, TEST_STATUS_ACTIVE, now_str, now_str, now_str,
                camera_permission, 1 if camera_permission == "granted" else 0,
                fullscreen_active, int(test_row["max_warnings"] or TEST_MAX_WARNINGS),
                float(test_row["total_marks"] or 0),
            ),
        )
    else:
        conn.execute(
            """UPDATE test_attempts
               SET status = ?,
                   started_at = COALESCE(started_at, ?),
                   last_heartbeat_at = ?,
                   camera_permission = ?,
                   camera_connected = ?,
                   fullscreen_active = ?
               WHERE id = ?""",
            (
                TEST_STATUS_ACTIVE, now_str, now_str,
                camera_permission, 1 if camera_permission == "granted" else 0,
                fullscreen_active, attempt["id"],
            ),
        )
    conn.commit()

    updated = conn.execute(
        "SELECT * FROM test_attempts WHERE test_id = ? AND student_id = ?",
        (test_id, uid),
    ).fetchone()
    rem = _compute_test_remaining(test_row, updated)
    conn.execute("UPDATE test_attempts SET time_remaining_seconds = ? WHERE id = ?", (rem, updated["id"]))
    conn.commit()
    conn.close()

    return jsonify({
        "status": "ok",
        "attempt_id": updated["id"],
        "remaining_seconds": rem,
        "warning_count": updated["warning_count"],
        "max_warnings": updated["max_warnings"],
    })


@router.route("/api/tests/<int:test_id>/autosave", methods=["POST"])
@login_required
def api_test_autosave(test_id):
    uid = session["user_id"]
    data = request.get_json(silent=True) or {}
    conn = get_db()

    test_row = conn.execute("SELECT * FROM tests WHERE id = ?", (test_id,)).fetchone()
    attempt = conn.execute(
        "SELECT * FROM test_attempts WHERE test_id = ? AND student_id = ?",
        (test_id, uid),
    ).fetchone()
    if not test_row or not attempt:
        conn.close()
        return jsonify({"status": "error", "message": "Active attempt not found."}), 404

    attempt = _finalize_expired_test_attempt(conn, test_row, attempt)
    if attempt["status"] != TEST_STATUS_ACTIVE:
        conn.close()
        return jsonify({"status": "closed", "attempt_status": attempt["status"]}), 409

    answers_payload = data.get("answers")
    if isinstance(answers_payload, dict):
        questions = conn.execute("SELECT * FROM test_questions WHERE test_id = ?", (test_id,)).fetchall()
        q_by_id = {str(q["id"]): q for q in questions}
        for qid_key, payload in answers_payload.items():
            q_row = q_by_id.get(str(qid_key))
            if q_row and isinstance(payload, dict):
                _save_test_answer_payload(conn, attempt["id"], test_id, uid, q_row, payload)
    elif data.get("question_id"):
        q_row = conn.execute(
            "SELECT * FROM test_questions WHERE id = ? AND test_id = ?",
            (int(data["question_id"]), test_id),
        ).fetchone()
        if q_row:
            _save_test_answer_payload(conn, attempt["id"], test_id, uid, q_row, data)

    rem = _compute_test_remaining(test_row, attempt)
    conn.execute(
        "UPDATE test_attempts SET last_heartbeat_at = CURRENT_TIMESTAMP, time_remaining_seconds = ? WHERE id = ?",
        (rem, attempt["id"]),
    )
    conn.commit()
    conn.close()

    return jsonify({
        "status": "ok",
        "saved_at": datetime.now().strftime("%H:%M:%S"),
        "remaining_seconds": rem,
    })


@router.route("/api/tests/<int:test_id>/run-code", methods=["POST"])
@login_required
def api_test_run_code(test_id):
    uid = session["user_id"]
    data = request.get_json(silent=True) or {}
    qid = data.get("question_id")
    code = str(data.get("code_submission") or "")
    language = str(data.get("code_language") or "python").strip().lower()

    conn = get_db()
    test_row = conn.execute("SELECT * FROM tests WHERE id = ?", (test_id,)).fetchone()
    attempt = conn.execute(
        "SELECT * FROM test_attempts WHERE test_id = ? AND student_id = ?",
        (test_id, uid),
    ).fetchone()
    if not test_row or not attempt or attempt["status"] != TEST_STATUS_ACTIVE:
        conn.close()
        return jsonify({"status": "error", "message": "Active test attempt required."}), 400

    q_row = conn.execute(
        "SELECT * FROM test_questions WHERE id = ? AND test_id = ? AND question_type = 'coding'",
        (int(qid or 0), test_id),
    ).fetchone()
    if not q_row:
        conn.close()
        return jsonify({"status": "error", "message": "Coding question not found."}), 404

    _save_test_answer_payload(conn, attempt["id"], test_id, uid, q_row, {
        "code_submission": code,
        "code_language": language,
    })
    conn.commit()
    conn.close()

    coding_prob = json.loads(q_row["coding_problem_json"] or "{}")
    eval_res = _evaluate_coding_question(code, language, coding_prob, marks=q_row["marks"], sample_only=True)
    return jsonify({"status": "ok", "run_result": eval_res})


@router.route("/api/tests/<int:test_id>/camera-status", methods=["POST"])
@login_required
def api_test_camera_status(test_id):
    uid = session["user_id"]
    data = request.get_json(silent=True) or {}
    permission = str(data.get("camera_permission") or "pending").strip().lower()
    connected = 1 if data.get("camera_connected") else 0

    conn = get_db()
    attempt = conn.execute(
        "SELECT * FROM test_attempts WHERE test_id = ? AND student_id = ?",
        (test_id, uid),
    ).fetchone()
    if not attempt:
        conn.close()
        return jsonify({"status": "ok"})

    conn.execute(
        "UPDATE test_attempts SET camera_permission = ?, camera_connected = ? WHERE id = ?",
        (permission, connected, attempt["id"]),
    )
    conn.commit()
    conn.close()
    return jsonify({"status": "ok", "camera_permission": permission, "camera_connected": bool(connected)})


@router.route("/api/tests/<int:test_id>/proctor-event", methods=["POST"])
@login_required
def api_test_proctor_event(test_id):
    uid = session["user_id"]
    data = request.get_json(silent=True) or {}
    violation_type = str(data.get("violation_type") or "unknown").strip().lower()
    raw_message = str(data.get("message") or "").strip()
    details = str(data.get("details") or "").strip()
    counted_as_warning = 0 if (data.get("counted_as_warning") is False or violation_type == "restriction_note") else 1
    answers_snapshot = data.get("answers")

    conn = get_db()
    test_row = conn.execute("SELECT * FROM tests WHERE id = ?", (test_id,)).fetchone()
    attempt = conn.execute(
        "SELECT * FROM test_attempts WHERE test_id = ? AND student_id = ?",
        (test_id, uid),
    ).fetchone()

    if not test_row or not attempt:
        conn.close()
        return jsonify({"status": "error", "message": "Attempt not found."}), 404

    attempt = _finalize_expired_test_attempt(conn, test_row, attempt)
    if attempt["status"] != TEST_STATUS_ACTIVE:
        conn.close()
        return jsonify({
            "status": "ok",
            "terminated": attempt["status"] == TEST_STATUS_TERMINATED,
            "attempt_status": attempt["status"],
            "warning_count": attempt["warning_count"],
            "max_warnings": attempt["max_warnings"],
        })

    focus_group = {"tab_switch", "window_blur", "window_hidden", "fullscreen_exit"}
    if counted_as_warning == 1:
        last_v = conn.execute(
            """SELECT violation_type, created_at
               FROM test_violations
               WHERE attempt_id = ? AND counted_as_warning = 1
               ORDER BY id DESC LIMIT 1""",
            (attempt["id"],),
        ).fetchone()
        if last_v and last_v["created_at"]:
            last_dt = _parse_test_dt(last_v["created_at"])
            if last_dt and (datetime.now() - last_dt).total_seconds() < TEST_FOCUS_DEBOUNCE_SECONDS:
                if violation_type in focus_group and last_v["violation_type"] in focus_group:
                    conn.close()
                    return jsonify({
                        "status": "ok",
                        "debounced": True,
                        "terminated": False,
                        "warning_count": attempt["warning_count"],
                        "max_warnings": attempt["max_warnings"],
                        "attempt_status": attempt["status"],
                    })

    max_warnings = int(attempt["max_warnings"] or test_row["max_warnings"] or TEST_MAX_WARNINGS)
    current_warnings = int(attempt["warning_count"] or 0)

    if counted_as_warning == 1:
        new_warnings = min(max_warnings, current_warnings + 1)
    else:
        new_warnings = current_warnings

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

    cur = conn.execute(
        """INSERT INTO test_violations (
               attempt_id, test_id, student_id, violation_type,
               warning_number, message, details, counted_as_warning
           ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
        (
            attempt["id"], test_id, uid, violation_type,
            new_warnings if counted_as_warning else 0,
            formatted_msg, details, counted_as_warning,
        ),
    )

    if violation_type == "camera_disconnected":
        conn.execute("UPDATE test_attempts SET camera_connected = 0, camera_permission = 'interrupted' WHERE id = ?", (attempt["id"],))
    elif violation_type == "fullscreen_exit":
        conn.execute("UPDATE test_attempts SET fullscreen_active = 0 WHERE id = ?", (attempt["id"],))
    elif violation_type == "face_not_detected":
        now_pause_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        conn.execute(
            "UPDATE test_attempts SET pause_started_at = COALESCE(pause_started_at, ?) WHERE id = ?",
            (now_pause_str, attempt["id"]),
        )

    terminated = False
    termination_reason = ""
    if counted_as_warning == 1:
        conn.execute("UPDATE test_attempts SET warning_count = ? WHERE id = ?", (new_warnings, attempt["id"]))
        if new_warnings >= max_warnings:
            terminated = True
            termination_reason = f"Terminated after {new_warnings}/{max_warnings} warnings (last trigger: {base_msg})"
            _finalize_test_attempt(
                conn,
                test_row,
                attempt,
                final_status=TEST_STATUS_TERMINATED,
                reason=termination_reason,
                answers_map=answers_snapshot,
            )

    conn.commit()
    v_row = conn.execute("SELECT * FROM test_violations WHERE id = ?", (cur.lastrowid,)).fetchone()
    conn.close()

    return jsonify({
        "status": "ok",
        "debounced": False,
        "terminated": terminated,
        "termination_reason": termination_reason,
        "warning_count": new_warnings,
        "max_warnings": max_warnings,
        "message": formatted_msg,
        "attempt_status": TEST_STATUS_TERMINATED if terminated else TEST_STATUS_ACTIVE,
        "violation": dict(v_row) if v_row else None,
        "redirect_url": url_for("student_test_result", test_id=test_id),
    })


@router.route("/api/tests/<int:test_id>/heartbeat", methods=["POST"])
@login_required
def api_test_heartbeat(test_id):
    uid = session["user_id"]
    data = request.get_json(silent=True) or {}
    conn = get_db()
    test_row = conn.execute("SELECT * FROM tests WHERE id = ?", (test_id,)).fetchone()
    attempt = conn.execute(
        "SELECT * FROM test_attempts WHERE test_id = ? AND student_id = ?",
        (test_id, uid),
    ).fetchone()
    if not test_row or not attempt:
        conn.close()
        return jsonify({"status": "error"}), 404

    attempt = _finalize_expired_test_attempt(conn, test_row, attempt)
    if attempt["status"] != TEST_STATUS_ACTIVE:
        conn.close()
        return jsonify({
            "status": "ok",
            "attempt_status": attempt["status"],
            "remaining_seconds": 0,
            "warning_count": attempt["warning_count"],
            "redirect_url": url_for("student_test_result", test_id=test_id),
        })

    now_dt = datetime.now()
    now_str = now_dt.strftime("%Y-%m-%d %H:%M:%S")
    is_paused = bool(data.get("is_paused"))

    if is_paused and not attempt["pause_started_at"]:
        conn.execute("UPDATE test_attempts SET pause_started_at = ? WHERE id = ?", (now_str, attempt["id"]))
        attempt = conn.execute("SELECT * FROM test_attempts WHERE id = ?", (attempt["id"],)).fetchone()
    elif not is_paused and attempt["pause_started_at"]:
        p_dt = _parse_test_dt(attempt["pause_started_at"])
        delta_sec = max(0, int((now_dt - p_dt).total_seconds())) if p_dt else 0
        new_paused = int(attempt["paused_seconds"] or 0) + delta_sec
        conn.execute(
            "UPDATE test_attempts SET paused_seconds = ?, pause_started_at = NULL WHERE id = ?",
            (new_paused, attempt["id"]),
        )
        attempt = conn.execute("SELECT * FROM test_attempts WHERE id = ?", (attempt["id"],)).fetchone()

    rem = _compute_test_remaining(test_row, attempt)
    fs_active = 1 if data.get("fullscreen_active") else 0
    cam_conn = 1 if data.get("camera_connected") else 0
    conn.execute(
        """UPDATE test_attempts
           SET last_heartbeat_at = CURRENT_TIMESTAMP,
               time_remaining_seconds = ?,
               fullscreen_active = ?,
               camera_connected = ?
           WHERE id = ?""",
        (rem, fs_active, cam_conn, attempt["id"]),
    )
    conn.commit()
    conn.close()
    return jsonify({
        "status": "ok",
        "attempt_status": TEST_STATUS_ACTIVE,
        "remaining_seconds": rem,
        "warning_count": attempt["warning_count"],
        "is_paused": bool(attempt["pause_started_at"]),
    })


@router.route("/api/tests/<int:test_id>/submit", methods=["POST"])
@login_required
def api_test_submit(test_id):
    uid = session["user_id"]
    data = request.get_json(silent=True) or {}
    answers_map = data.get("answers")

    conn = get_db()
    test_row = conn.execute("SELECT * FROM tests WHERE id = ?", (test_id,)).fetchone()
    attempt = conn.execute(
        "SELECT * FROM test_attempts WHERE test_id = ? AND student_id = ?",
        (test_id, uid),
    ).fetchone()
    if not test_row or not attempt:
        conn.close()
        return jsonify({"status": "error", "message": "Attempt not found."}), 404

    if attempt["status"] in (TEST_STATUS_SUBMITTED, TEST_STATUS_EVALUATED, TEST_STATUS_TERMINATED):
        conn.close()
        return jsonify({
            "status": "ok",
            "already_submitted": True,
            "attempt_status": attempt["status"],
            "redirect_url": url_for("student_test_result", test_id=test_id),
        })

    _finalize_test_attempt(
        conn,
        test_row,
        attempt,
        final_status=TEST_STATUS_SUBMITTED,
        reason=str(data.get("reason") or "Submitted by student."),
        answers_map=answers_map,
    )
    conn.commit()
    conn.close()

    return jsonify({
        "status": "ok",
        "attempt_status": TEST_STATUS_SUBMITTED,
        "message": "Test submitted successfully.",
        "redirect_url": url_for("student_test_result", test_id=test_id),
    })
