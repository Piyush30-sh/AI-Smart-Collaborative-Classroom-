"""Practice quizzes, faculty live quizzes, CodeQuest, and quiz export routes."""

import json
import sys
import traceback
from datetime import datetime

from flask import current_app, flash, jsonify, redirect, render_template, request, send_from_directory, session, url_for
from werkzeug.utils import secure_filename

from classroom_app.auth_utils import login_required
from classroom_app.config import BASE_DIR
from classroom_app.database import get_db
from classroom_app.router import Router
from classroom_app.services.quiz_service import (
    build_generation_summary,
    build_quiz_questions,
    build_quiz_txt_content,
    build_quiz_with_summary,
    clamp_question_limit,
    extract_quiz_source_text,
    fetch_quiz_attempts,
    quiz_txt_response,
)

router = Router("quizzes")


def _call_build_quiz_with_summary(text: str, limit: int = 5, difficulty: str = "mixed") -> dict:
    """Delegate to `app._build_quiz_questions` if patched (tests), else `build_quiz_with_summary`."""
    clamped_limit = clamp_question_limit(limit)
    app_mod = sys.modules.get("app")
    builder = getattr(app_mod, "_build_quiz_questions", None) if app_mod is not None else None
    if callable(builder) and builder is not build_quiz_questions:
        try:
            questions = builder(text, limit=clamped_limit, difficulty=difficulty)
        except TypeError:
            questions = builder(text, limit=clamped_limit)
        questions = (questions or [])[:clamped_limit]
        return {
            "questions": questions,
            "summary": build_generation_summary(
                requested_count=clamped_limit,
                valid_count=len(questions),
                rejected_count=0,
                processing_time_ms=0.0,
                difficulty=difficulty,
                method="Local NLP",
            ),
        }
    return build_quiz_with_summary(text, limit=clamped_limit, difficulty=difficulty)


@router.route("/quiz", methods=["GET", "POST"])
@login_required
def quiz():
    uid = session["user_id"]
    user_type = session.get("user_type", "student")
    conn = get_db()

    quiz_questions = None
    generation_summary = None
    quiz_results = None
    score = None
    total = 0
    source_name = None
    attempt_id = None
    quiz_history = fetch_quiz_attempts(uid)

    faculty_quizzes = []
    faculty_classrooms = []
    selected_quiz_results = None
    selected_quiz = None

    active_live_quizzes = []
    student_live_submissions = []

    if request.method == "POST":
        action = request.form.get("action", "generate")
        quiz_draft = session.get("quiz_draft") or {}

        if action == "generate":
            pdf_file = request.files.get("quiz_pdf")
            difficulty = request.form.get("difficulty", "mixed")
            question_count = clamp_question_limit(request.form.get("question_count", "5"))
            if not pdf_file or not pdf_file.filename:
                flash("Please choose a PDF, Word, or TXT file to generate a quiz.", "warning")
            elif not pdf_file.filename.lower().endswith((".pdf", ".docx", ".txt")):
                flash("Only PDF, DOCX, and TXT files are supported.", "danger")
            else:
                try:
                    extracted_text = extract_quiz_source_text(pdf_file)
                    result = _call_build_quiz_with_summary(extracted_text, limit=question_count, difficulty=difficulty)
                    quiz_questions = result["questions"]
                    generation_summary = result["summary"]
                    source_name = secure_filename(pdf_file.filename)
                    if not quiz_questions:
                        flash(generation_summary["quality_message"], "warning")
                    else:
                        session["quiz_draft"] = {
                            "source_name": source_name,
                            "quiz_questions": quiz_questions,
                            "generation_summary": generation_summary,
                        }
                        flash_cat = "success" if generation_summary["quality_status"] == "GOOD CONTENT" else "warning"
                        flash(
                            f"{generation_summary['quality_status']}: Generated {len(quiz_questions)} of {question_count} requested question(s) from {source_name}.",
                            flash_cat,
                        )
                except ValueError as exc:
                    flash(str(exc), "warning")
                except Exception as exc:
                    flash(f"Could not read or generate a quiz from the selected file: {exc}", "danger")

        elif action == "grade":
            quiz_data_raw = request.form.get("quiz_data", "[]")
            source_name = request.form.get("source_name", "").strip() or quiz_draft.get("source_name")
            try:
                quiz_questions = json.loads(quiz_data_raw)
            except json.JSONDecodeError:
                quiz_questions = quiz_draft.get("quiz_questions")

            if not isinstance(quiz_questions, list) or not quiz_questions:
                quiz_questions = quiz_draft.get("quiz_questions")

            if isinstance(quiz_questions, list) and quiz_questions:
                quiz_results = []
                correct_count = 0
                total = len(quiz_questions)

                for index, question in enumerate(quiz_questions):
                    selected = request.form.get(f"answer_{index}", "")
                    correct_answer = str(question.get("answer", "")).strip()
                    is_correct = selected.strip().lower() == correct_answer.lower()
                    if is_correct:
                        correct_count += 1

                    quiz_results.append({
                        "question": question.get("question", ""),
                        "selected": selected,
                        "correct": correct_answer,
                        "is_correct": is_correct,
                        "options": question.get("options", []),
                    })

                score = round((correct_count / total) * 100) if total else 0
                quiz_results_payload = json.dumps(quiz_results)
                quiz_data_payload = json.dumps(quiz_questions)

                cursor = conn.execute(
                    """
                    INSERT INTO quiz_attempts (
                        user_id, source_name, total_questions, correct_answers, score,
                        quiz_data, quiz_results
                    ) VALUES (?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        uid,
                        source_name,
                        total,
                        correct_count,
                        score,
                        quiz_data_payload,
                        quiz_results_payload,
                    ),
                )
                attempt_id = cursor.lastrowid
                conn.commit()
                quiz_history = fetch_quiz_attempts(uid)
                session.pop("quiz_draft", None)
                flash(f"You scored {correct_count}/{total} ({score}%).", "info")

        elif action == "export":
            source_name = request.form.get("source_name", "").strip() or quiz_draft.get("source_name") or "Generated Quiz"
            quiz_data_raw = request.form.get("quiz_data", "[]")
            try:
                quiz_questions = json.loads(quiz_data_raw)
            except json.JSONDecodeError:
                quiz_questions = quiz_draft.get("quiz_questions")

            if isinstance(quiz_questions, list) and quiz_questions:
                txt_bytes = build_quiz_txt_content(
                    title="AI Study Planner Quiz Export",
                    quiz_questions=quiz_questions,
                    source_name=source_name,
                )
                filename = f"quiz_export_{datetime.now().strftime('%Y%m%d_%H%M%S')}.txt"
                conn.close()
                return quiz_txt_response(filename, txt_bytes)

    if user_type == "faculty":
        faculty_classrooms = conn.execute(
            "SELECT id, class_name, class_code FROM classrooms WHERE faculty_id = ? ORDER BY class_name ASC",
            (uid,),
        ).fetchall()

        faculty_quizzes_rows = conn.execute(
            """
            SELECT q.id, q.faculty_id, q.classroom_id, q.title, q.subject, q.description,
                   q.duration_minutes, q.status, q.quiz_data, q.started_at, q.created_at,
                   c.class_name,
                   (SELECT COUNT(*) FROM quiz_submissions qs WHERE qs.quiz_id = q.id) as submissions_count,
                   (SELECT ROUND(AVG(qs.score), 1) FROM quiz_submissions qs WHERE qs.quiz_id = q.id) as avg_score,
                   (SELECT MAX(qs.score) FROM quiz_submissions qs WHERE qs.quiz_id = q.id) as max_score
            FROM quizzes q
            LEFT JOIN classrooms c ON q.classroom_id = c.id
            WHERE q.faculty_id = ?
            ORDER BY q.id DESC
            """,
            (uid,),
        ).fetchall()
        faculty_quizzes = [dict(row) for row in faculty_quizzes_rows]
        for fq in faculty_quizzes:
            try:
                data_list = json.loads(fq["quiz_data"])
                fq["question_count"] = len(data_list) if isinstance(data_list, list) else 0
            except Exception:
                fq["question_count"] = 0

        view_quiz_id = request.args.get("view_quiz") or request.args.get("view_results")
        if view_quiz_id:
            try:
                vq_id = int(view_quiz_id)
                q_row = conn.execute(
                    """SELECT q.*, c.class_name, u.name as faculty_name
                       FROM quizzes q
                       LEFT JOIN classrooms c ON q.classroom_id = c.id
                       LEFT JOIN users u ON u.id = q.faculty_id
                       WHERE q.id = ? AND q.faculty_id = ?""",
                    (vq_id, uid),
                ).fetchone()
                if q_row:
                    selected_quiz = dict(q_row)
                    try:
                        selected_quiz["parsed_data"] = json.loads(selected_quiz["quiz_data"])
                    except Exception:
                        selected_quiz["parsed_data"] = []

                    subs = conn.execute(
                        """SELECT qs.id, qs.quiz_id, qs.student_id, qs.classroom_id,
                                  qs.score, qs.correct_answers, qs.total_questions,
                                  qs.answers_json, qs.results_json, qs.submitted_at,
                                  COALESCE(u.name,  qs.student_name)  AS student_name,
                                  COALESCE(u.email, qs.student_email) AS student_email,
                                  u.avatar
                           FROM quiz_submissions qs
                           LEFT JOIN users u ON qs.student_id = u.id
                           WHERE qs.quiz_id = ?
                           ORDER BY qs.score DESC, qs.submitted_at ASC""",
                        (vq_id,),
                    ).fetchall()
                    selected_quiz_results = [dict(s) for s in subs]
                    quiz_questions_map = {}
                    if selected_quiz and isinstance(selected_quiz.get("parsed_data"), list):
                        for q_idx_item, q_item in enumerate(selected_quiz["parsed_data"]):
                            quiz_questions_map[q_idx_item] = q_item

                    for s in selected_quiz_results:
                        try:
                            s["parsed_results"] = json.loads(s["results_json"])
                        except Exception:
                            s["parsed_results"] = []

                        if not s["parsed_results"] and s.get("answers_json"):
                            try:
                                ans_map = json.loads(s["answers_json"])
                                reconstructed = []
                                for q_idx_item, q_item in enumerate(selected_quiz.get("parsed_data", [])):
                                    sel_raw = str(ans_map.get(str(q_idx_item), "")).strip()
                                    corr_raw = str(q_item.get("answer", "")).strip()
                                    opts = q_item.get("options", [])
                                    sel = opts[int(sel_raw)] if (sel_raw.isdigit() and int(sel_raw) < len(opts)) else sel_raw
                                    corr = opts[int(corr_raw)] if (corr_raw.isdigit() and int(corr_raw) < len(opts)) else corr_raw
                                    is_c = sel.lower() == corr.lower()
                                    reconstructed.append({
                                        "question": q_item.get("question", ""),
                                        "selected": sel,
                                        "correct": corr,
                                        "is_correct": is_c,
                                        "options": opts,
                                    })
                                s["parsed_results"] = reconstructed
                            except Exception:
                                pass

                        for r_idx, r_item in enumerate(s["parsed_results"]):
                            if not r_item.get("options") and r_idx in quiz_questions_map:
                                r_item["options"] = quiz_questions_map[r_idx].get("options", [])
            except Exception as e:
                current_app.logger.error(f"[quiz view_results] Error loading results for quiz {view_quiz_id}: {e}\n{traceback.format_exc()}")

    else:
        live_rows = conn.execute(
            """
            SELECT q.id, q.faculty_id, q.classroom_id, q.title, q.subject, q.description,
                   q.duration_minutes, q.status, q.started_at, q.created_at, q.quiz_data,
                   c.class_name, u.name as faculty_name,
                   (SELECT qs.score FROM quiz_submissions qs WHERE qs.quiz_id = q.id AND qs.student_id = ?) as my_score,
                   (SELECT qs.id FROM quiz_submissions qs WHERE qs.quiz_id = q.id AND qs.student_id = ?) as my_submission_id
            FROM quizzes q
            JOIN users u ON q.faculty_id = u.id
            LEFT JOIN classrooms c ON q.classroom_id = c.id
            WHERE q.status = 'active'
              AND (q.classroom_id IS NULL OR q.classroom_id IN (
                  SELECT classroom_id FROM classroom_members WHERE student_id = ?
              ))
            ORDER BY q.id DESC
            """,
            (uid, uid, uid),
        ).fetchall()
        active_live_quizzes = [dict(r) for r in live_rows]
        for alq in active_live_quizzes:
            try:
                data_list = json.loads(alq["quiz_data"])
                alq["question_count"] = len(data_list) if isinstance(data_list, list) else 0
            except Exception:
                alq["question_count"] = 0

        sub_rows = conn.execute(
            """
            SELECT qs.id, qs.quiz_id, qs.score, qs.correct_answers, qs.total_questions,
                   qs.submitted_at, qs.results_json,
                   q.title as quiz_title, q.subject, c.class_name, u.name as faculty_name
            FROM quiz_submissions qs
            JOIN quizzes q ON qs.quiz_id = q.id
            JOIN users u ON q.faculty_id = u.id
            LEFT JOIN classrooms c ON q.classroom_id = c.id
            WHERE qs.student_id = ?
            ORDER BY qs.id DESC
            """,
            (uid,),
        ).fetchall()
        student_live_submissions = [dict(r) for r in sub_rows]
        for s in student_live_submissions:
            try:
                s["parsed_results"] = json.loads(s["results_json"])
            except Exception:
                s["parsed_results"] = []

    conn.close()

    return render_template(
        "quiz.html",
        user_type=user_type,
        is_faculty=(user_type == "faculty"),
        faculty_quizzes=faculty_quizzes,
        faculty_classrooms=faculty_classrooms,
        selected_quiz=selected_quiz,
        selected_quiz_results=selected_quiz_results,
        active_live_quizzes=active_live_quizzes,
        student_live_submissions=student_live_submissions,
        quiz_history=quiz_history,
        quiz_questions=quiz_questions or [],
        generation_summary=generation_summary,
        source_name=source_name or "",
        quiz_results=quiz_results,
        score=score,
        total=total,
        attempt_id=attempt_id,
    )


@router.route("/quiz/create", methods=["POST"])
@login_required
def quiz_create():
    uid = session["user_id"]
    if session.get("user_type") != "faculty":
        return jsonify({"status": "error", "message": "Only faculty members can create quizzes."}), 403

    is_json = request.is_json
    data = request.get_json(silent=True) if is_json else request.form

    title = (data.get("title") or "").strip()
    if not title:
        if is_json:
            return jsonify({"status": "error", "message": "Quiz title is required."}), 400
        flash("Quiz title is required.", "danger")
        return redirect(url_for("quiz"))

    subject = (data.get("subject") or "").strip()
    description = (data.get("description") or "").strip()
    raw_class_id = data.get("classroom_id")
    classroom_id = int(raw_class_id) if raw_class_id and str(raw_class_id).isdigit() else None

    try:
        duration_minutes = int(data.get("duration_minutes") or 0)
    except (ValueError, TypeError):
        duration_minutes = 0

    status = (data.get("status") or "draft").strip().lower()
    if status not in ("draft", "active", "ended"):
        status = "draft"

    questions = []
    if is_json:
        raw_questions = data.get("questions") or []
        if isinstance(raw_questions, list):
            for rq in raw_questions:
                q_text = str(rq.get("question", "")).strip()
                opts = [str(o).strip() for o in rq.get("options", []) if str(o).strip()]
                ans_raw = str(rq.get("answer", "")).strip()
                if ans_raw.isdigit() and int(ans_raw) < len(opts):
                    ans = opts[int(ans_raw)]
                elif ans_raw in opts:
                    ans = ans_raw
                elif opts:
                    ans = opts[0]
                else:
                    ans = ""
                if q_text and opts:
                    questions.append({
                        "question": q_text,
                        "options": opts,
                        "answer": ans,
                    })
    else:
        raw_json = data.get("quiz_data_json")
        if raw_json:
            try:
                parsed_json = json.loads(raw_json)
                if isinstance(parsed_json, list):
                    for rq in parsed_json:
                        q_text = str(rq.get("question", "")).strip()
                        opts = [str(o).strip() for o in rq.get("options", []) if str(o).strip()]
                        ans_raw = str(rq.get("answer", "")).strip()
                        if ans_raw.isdigit() and int(ans_raw) < len(opts):
                            ans = opts[int(ans_raw)]
                        elif ans_raw in opts:
                            ans = ans_raw
                        elif opts:
                            ans = opts[0]
                        else:
                            ans = ""
                        if q_text and opts:
                            questions.append({
                                "question": q_text,
                                "options": opts,
                                "answer": ans,
                            })
            except Exception:
                questions = []

        if not questions:
            q_idx = 0
            while f"q_text_{q_idx}" in request.form:
                q_text = request.form.get(f"q_text_{q_idx}", "").strip()
                if q_text:
                    opts = []
                    for opt_idx in range(4):
                        opt_val = request.form.get(f"q_opt_{q_idx}_{opt_idx}", "").strip()
                        if opt_val:
                            opts.append(opt_val)
                    ans_raw = request.form.get(f"q_ans_{q_idx}", "").strip()
                    if ans_raw.isdigit() and int(ans_raw) < len(opts):
                        ans = opts[int(ans_raw)]
                    elif ans_raw in opts:
                        ans = ans_raw
                    elif opts:
                        ans = opts[0]
                    else:
                        ans = ""
                    questions.append({
                        "question": q_text,
                        "options": opts,
                        "answer": ans,
                    })
                q_idx += 1

    if not questions:
        if is_json:
            return jsonify({"status": "error", "message": "Please add at least one question to the quiz."}), 400
        flash("Please add at least one question to the quiz.", "warning")
        return redirect(url_for("quiz"))

    started_at = datetime.now().strftime("%Y-%m-%d %H:%M:%S") if status == "active" else None

    conn = get_db()
    cursor = conn.execute(
        """
        INSERT INTO quizzes (
            faculty_id, classroom_id, title, subject, description,
            duration_minutes, status, quiz_data, started_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            uid,
            classroom_id,
            title,
            subject,
            description,
            duration_minutes,
            status,
            json.dumps(questions),
            started_at,
        ),
    )
    quiz_id = cursor.lastrowid
    conn.commit()
    conn.close()

    if is_json:
        return jsonify({
            "status": "ok",
            "message": "Quiz created successfully." if status != "active" else "Live quiz started and published!",
            "quiz_id": quiz_id,
        })

    msg = f"Quiz \"{title}\" created and started live for students!" if status == "active" else f"Quiz \"{title}\" saved as draft."
    flash(msg, "success")
    return redirect(url_for("quiz"))


@router.route("/quiz/<int:quiz_id>/status", methods=["POST"])
@login_required
def quiz_toggle_status(quiz_id):
    uid = session["user_id"]
    if session.get("user_type") != "faculty":
        return jsonify({"status": "error", "message": "Unauthorized"}), 403

    data = request.get_json(silent=True) if request.is_json else request.form
    new_status = (data.get("status") or "active").strip().lower()
    if new_status not in ("draft", "active", "ended"):
        new_status = "active"

    conn = get_db()
    quiz_row = conn.execute("SELECT id, title FROM quizzes WHERE id = ? AND faculty_id = ?", (quiz_id, uid)).fetchone()
    if not quiz_row:
        conn.close()
        return jsonify({"status": "error", "message": "Quiz not found"}), 404

    started_at = datetime.now().strftime("%Y-%m-%d %H:%M:%S") if new_status == "active" else None
    if started_at:
        conn.execute("UPDATE quizzes SET status = ?, started_at = ? WHERE id = ?", (new_status, started_at, quiz_id))
    else:
        conn.execute("UPDATE quizzes SET status = ? WHERE id = ?", (new_status, quiz_id))
    conn.commit()
    conn.close()

    if request.is_json:
        return jsonify({
            "status": "ok",
            "new_status": new_status,
            "message": f"Quiz is now {new_status.capitalize()}.",
        })

    flash(f"Quiz \"{quiz_row['title']}\" status updated to {new_status.capitalize()}.", "info")
    return redirect(url_for("quiz"))


@router.route("/quiz/<int:quiz_id>/delete", methods=["POST"])
@login_required
def quiz_delete(quiz_id):
    uid = session["user_id"]
    if session.get("user_type") != "faculty":
        return jsonify({"status": "error", "message": "Unauthorized"}), 403

    conn = get_db()
    from classroom_app.services.settings_service import delete_quizzes_bulk

    deleted = delete_quizzes_bulk(conn, [quiz_id], uid)
    conn.close()
    if not deleted:
        flash("Quiz not found.", "danger")
        return redirect(url_for("quiz"))

    flash(f"Quiz \"{deleted[0]['title']}\" has been deleted.", "success")
    return redirect(url_for("quiz"))


@router.route("/quiz/take/<int:quiz_id>", methods=["GET"])
@login_required
def quiz_take(quiz_id):
    uid = session["user_id"]
    conn = get_db()

    quiz_row = conn.execute(
        """SELECT q.*, c.class_name, u.name as faculty_name
           FROM quizzes q
           JOIN users u ON q.faculty_id = u.id
           LEFT JOIN classrooms c ON q.classroom_id = c.id
           WHERE q.id = ?""",
        (quiz_id,),
    ).fetchone()

    if not quiz_row:
        conn.close()
        flash("Quiz not found or has been removed.", "danger")
        return redirect(url_for("quiz"))

    quiz_data = dict(quiz_row)
    try:
        raw_questions = json.loads(quiz_data["quiz_data"])
    except Exception:
        raw_questions = []

    existing_sub = conn.execute(
        "SELECT * FROM quiz_submissions WHERE quiz_id = ? AND student_id = ?",
        (quiz_id, uid),
    ).fetchone()
    conn.close()

    sub_dict = None
    if existing_sub:
        sub_dict = dict(existing_sub)
        try:
            sub_dict["parsed_results"] = json.loads(sub_dict["results_json"])
        except Exception:
            sub_dict["parsed_results"] = []

    safe_questions = []
    for idx, q in enumerate(raw_questions):
        safe_questions.append({
            "id": idx,
            "question": q.get("question", ""),
            "options": q.get("options", []),
        })

    return render_template(
        "quiz_take.html",
        quiz=quiz_data,
        questions=safe_questions,
        total_questions=len(safe_questions),
        existing_submission=sub_dict,
    )


@router.route("/quiz/submit/<int:quiz_id>", methods=["POST"])
@login_required
def quiz_submit_live(quiz_id):
    uid = session["user_id"]
    conn = get_db()

    quiz_row = conn.execute(
        """SELECT q.*, c.class_name, u.name as faculty_name
           FROM quizzes q
           JOIN users u ON q.faculty_id = u.id
           LEFT JOIN classrooms c ON q.classroom_id = c.id
           WHERE q.id = ?""",
        (quiz_id,),
    ).fetchone()

    if not quiz_row:
        conn.close()
        if request.is_json:
            return jsonify({"status": "error", "message": "Quiz not found."}), 404
        flash("Quiz not found.", "danger")
        return redirect(url_for("quiz"))

    if quiz_row["status"] != "active":
        conn.close()
        if request.is_json:
            return jsonify({"status": "error", "message": "This quiz is no longer active."}), 400
        flash("This quiz is no longer accepting submissions.", "warning")
        return redirect(url_for("quiz"))

    try:
        stored_questions = json.loads(quiz_row["quiz_data"])
    except Exception:
        stored_questions = []

    is_json = request.is_json
    answers_map = {}
    if is_json:
        data = request.get_json(silent=True) or {}
        answers_map = data.get("answers", {})
    else:
        for idx in range(len(stored_questions)):
            val = request.form.get(f"answer_{idx}", "")
            answers_map[str(idx)] = val

    correct_count = 0
    total = len(stored_questions)
    results = []

    for idx, q in enumerate(stored_questions):
        selected_raw = str(answers_map.get(str(idx), "")).strip()
        correct_raw = str(q.get("answer", "")).strip()
        opts = q.get("options", [])

        selected = selected_raw
        if selected_raw.isdigit() and int(selected_raw) < len(opts):
            selected = opts[int(selected_raw)]

        correct = correct_raw
        if correct_raw.isdigit() and int(correct_raw) < len(opts):
            correct = opts[int(correct_raw)]

        is_correct = selected.strip().lower() == correct.strip().lower()
        if is_correct:
            correct_count += 1

        results.append({
            "question": q.get("question", ""),
            "selected": selected,
            "correct": correct,
            "is_correct": is_correct,
            "options": opts,
        })

    score = round((correct_count / total) * 100) if total else 0

    student_row = conn.execute("SELECT name, email FROM users WHERE id = ?", (uid,)).fetchone()
    student_name = student_row["name"] if student_row else session.get("user_name", "Student")
    student_email = student_row["email"] if student_row else session.get("user_email", "")

    cursor = conn.execute(
        """
        INSERT INTO quiz_submissions (
            quiz_id, student_id, student_name, student_email, classroom_id,
            score, correct_answers, total_questions, answers_json, results_json
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            quiz_id,
            uid,
            student_name,
            student_email,
            quiz_row["classroom_id"],
            score,
            correct_count,
            total,
            json.dumps(answers_map),
            json.dumps(results),
        ),
    )
    submission_id = cursor.lastrowid

    conn.execute(
        """
        INSERT INTO quiz_attempts (
            user_id, source_name, total_questions, correct_answers, score,
            quiz_data, quiz_results
        ) VALUES (?, ?, ?, ?, ?, ?, ?)
        """,
        (
            uid,
            f"Live Quiz: {quiz_row['title']}",
            total,
            correct_count,
            score,
            quiz_row["quiz_data"],
            json.dumps(results),
        ),
    )
    conn.commit()
    conn.close()

    if is_json:
        return jsonify({
            "status": "ok",
            "submission_id": submission_id,
            "score": score,
            "correct_answers": correct_count,
            "total_questions": total,
            "results": results,
            "message": f"Quiz submitted successfully! Your score: {score}%",
        })

    flash(f"Quiz submitted! You scored {correct_count}/{total} ({score}%).", "success")
    return redirect(url_for("quiz_take", quiz_id=quiz_id))


@router.route("/api/quiz/<int:quiz_id>/results", methods=["GET"])
@login_required
def api_quiz_results(quiz_id):
    uid = session["user_id"]
    conn = get_db()

    quiz_row = conn.execute(
        "SELECT * FROM quizzes WHERE id = ? AND faculty_id = ?",
        (quiz_id, uid),
    ).fetchone()

    if not quiz_row:
        conn.close()
        return jsonify({"status": "error", "message": "Quiz not found or unauthorized"}), 404

    subs = conn.execute(
        """
        SELECT qs.id, qs.student_id, qs.student_name, qs.student_email,
               qs.score, qs.correct_answers, qs.total_questions,
               qs.results_json, qs.submitted_at, u.avatar
        FROM quiz_submissions qs
        JOIN users u ON qs.student_id = u.id
        WHERE qs.quiz_id = ?
        ORDER BY qs.score DESC, qs.submitted_at ASC
        """,
        (quiz_id,),
    ).fetchall()
    conn.close()

    submission_list = []
    total_score = 0
    highest_score = 0
    passed_count = 0

    for s in subs:
        sc = s["score"]
        total_score += sc
        if sc > highest_score:
            highest_score = sc
        if sc >= 50:
            passed_count += 1

        try:
            parsed_res = json.loads(s["results_json"])
        except Exception:
            parsed_res = []

        submission_list.append({
            "id": s["id"],
            "student_id": s["student_id"],
            "student_name": s["student_name"],
            "student_email": s["student_email"],
            "score": sc,
            "correct_answers": s["correct_answers"],
            "total_questions": s["total_questions"],
            "submitted_at": s["submitted_at"],
            "avatar": s["avatar"] or "",
            "results": parsed_res,
        })

    count = len(submission_list)
    avg_score = round(total_score / count, 1) if count else 0
    pass_rate = round((passed_count / count) * 100) if count else 0

    return jsonify({
        "status": "ok",
        "quiz_id": quiz_id,
        "title": quiz_row["title"],
        "status_code": quiz_row["status"],
        "total_submissions": count,
        "average_score": avg_score,
        "highest_score": highest_score,
        "pass_rate": pass_rate,
        "submissions": submission_list,
    })


@router.route("/quiz/export/results/<int:quiz_id>")
@login_required
def quiz_export_results(quiz_id):
    uid = session["user_id"]
    conn = get_db()

    quiz_row = conn.execute(
        """SELECT q.*, c.class_name FROM quizzes q
           LEFT JOIN classrooms c ON q.classroom_id = c.id
           WHERE q.id = ? AND q.faculty_id = ?""",
        (quiz_id, uid),
    ).fetchone()

    if not quiz_row:
        conn.close()
        flash("Quiz not found.", "danger")
        return redirect(url_for("quiz"))

    subs = conn.execute(
        """SELECT qs.*, u.name as student_name, u.email as student_email
           FROM quiz_submissions qs
           JOIN users u ON qs.student_id = u.id
           WHERE qs.quiz_id = ?
           ORDER BY qs.score DESC, qs.submitted_at ASC""",
        (quiz_id,),
    ).fetchall()
    conn.close()

    lines = [
        "=" * 60,
        f"QUIZ RESULTS REPORT: {quiz_row['title'].upper()}",
        f"Subject: {quiz_row['subject'] or 'General'}",
        f"Classroom: {quiz_row['class_name'] or 'All Students'}",
        f"Generated at: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}",
        f"Total Submissions: {len(subs)}",
        "=" * 60,
        "",
        f"{'Student Name':<25} | {'Email':<25} | {'Score (%)':<10} | {'Correct':<8} | {'Date & Time'}",
        "-" * 90,
    ]

    for s in subs:
        correct_ratio = f"{s['correct_answers']}/{s['total_questions']}"
        lines.append(
            f"{s['student_name']:<25} | {s['student_email']:<25} | "
            f"{str(s['score']) + '%':<10} | {correct_ratio:<8} | {s['submitted_at']}"
        )

    content = "\n".join(lines)
    filename = f"quiz_{quiz_id}_results_{datetime.now().strftime('%Y%m%d_%H%M%S')}.txt"
    return quiz_txt_response(filename, content)


@router.route("/quiz/generate", methods=["POST"])
@login_required
def quiz_generate_api():
    pdf_file = request.files.get("quiz_pdf")
    difficulty = request.form.get("difficulty", "mixed")
    question_count = clamp_question_limit(request.form.get("question_count", "5"))
    if not pdf_file or not pdf_file.filename:
        return jsonify({"status": "error", "message": "Please choose a PDF, Word, or TXT file to generate a quiz."}), 400

    if not pdf_file.filename.lower().endswith((".pdf", ".docx", ".txt")):
        return jsonify({"status": "error", "message": "Only PDF, DOCX, and TXT files are supported."}), 400

    try:
        extracted_text = extract_quiz_source_text(pdf_file)
    except ValueError as exc:
        return jsonify({"status": "error", "message": str(exc)}), 400
    except Exception as exc:
        return jsonify({"status": "error", "message": f"Could not read the document: {exc}"}), 400

    result = _call_build_quiz_with_summary(extracted_text, limit=question_count, difficulty=difficulty)
    quiz_questions = result["questions"]
    generation_summary = result["summary"]
    source_name = secure_filename(pdf_file.filename)

    if not quiz_questions:
        return jsonify({
            "status": "error",
            "quality_status": generation_summary["quality_status"],
            "generation_summary": generation_summary,
            "message": generation_summary["quality_message"],
        }), 400

    session["quiz_draft"] = {
        "source_name": source_name,
        "quiz_questions": quiz_questions,
        "generation_summary": generation_summary,
    }

    return jsonify({
        "status": "ok",
        "source_name": source_name,
        "quiz_questions": quiz_questions,
        "count": len(quiz_questions),
        "quality_status": generation_summary["quality_status"],
        "generation_summary": generation_summary,
    })


@router.route("/codequest")
@login_required
def codequest():
    return render_template("codequest.html")


@router.route("/codequest/raw")
@login_required
def codequest_raw():
    return send_from_directory(BASE_DIR, "codequest.html")


@router.route("/quiz/export/<int:attempt_id>")
@login_required
def quiz_export_attempt(attempt_id):
    conn = get_db()
    attempt = conn.execute(
        """
        SELECT id, user_id, source_name, total_questions, correct_answers, score,
               quiz_data, quiz_results, created_at
        FROM quiz_attempts
        WHERE id = ? AND user_id = ?
        """,
        (attempt_id, session["user_id"]),
    ).fetchone()
    conn.close()

    if not attempt:
        flash("Quiz attempt not found.", "danger")
        return redirect(url_for("quiz"))

    quiz_questions = json.loads(attempt["quiz_data"])
    quiz_results = json.loads(attempt["quiz_results"])
    txt_content = build_quiz_txt_content(
        title="AI Study Planner Quiz Attempt",
        quiz_questions=quiz_questions,
        source_name=attempt["source_name"],
        attempt=attempt,
        quiz_results=quiz_results,
    )
    filename = f"quiz_attempt_{attempt_id}.txt"
    return quiz_txt_response(filename, txt_content)
