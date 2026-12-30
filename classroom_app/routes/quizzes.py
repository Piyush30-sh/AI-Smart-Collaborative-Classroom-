"""Practice quizzes, faculty live quizzes, CodeQuest, and quiz export routes."""

import json
import sys
import traceback
from datetime import datetime

from flask import current_app, flash, jsonify, redirect, render_template, request, send_from_directory, session, url_for
from werkzeug.utils import secure_filename

from classroom_app.auth_utils import login_required
from classroom_app.config import BASE_DIR
from classroom_app.database import get_db, now_str
from classroom_app.router import Router
from classroom_app.services.quiz_service import (
    build_quiz_questions,
    build_quiz_txt_content,
    extract_quiz_source_text,
    fetch_quiz_attempts,
    quiz_txt_response,
)
from classroom_app.utils.mongo_helpers import serialize_doc, serialize_list, to_object_id

router = Router("quizzes")


def _call_build_quiz_questions(text: str, limit: int = 50):
    """Delegate to `app._build_quiz_questions` if present (supports test patching)."""
    app_mod = sys.modules.get("app")
    builder = getattr(app_mod, "_build_quiz_questions", None) if app_mod is not None else None
    if callable(builder):
        return builder(text, limit=limit)
    return build_quiz_questions(text, limit=limit)


@router.route("/quiz", methods=["GET", "POST"])
@login_required
def quiz():
    uid = to_object_id(session["user_id"])
    user_type = session.get("user_type", "student")
    db = get_db()

    quiz_questions = None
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
            try:
                question_count = max(1, min(50, int(request.form.get("question_count", "10"))))
            except (TypeError, ValueError):
                question_count = 10
            if not pdf_file or not pdf_file.filename:
                flash("Please choose a PDF, Word, or TXT file to generate a quiz.", "warning")
            elif not pdf_file.filename.lower().endswith((".pdf", ".docx", ".txt")):
                flash("Only PDF, DOCX, and TXT files are supported.", "danger")
            else:
                try:
                    extracted_text = extract_quiz_source_text(pdf_file)
                    quiz_questions = _call_build_quiz_questions(extracted_text, limit=question_count)
                    source_name = secure_filename(pdf_file.filename)
                    if not quiz_questions:
                        flash("No quiz questions could be generated from that document. Try a clearer text-heavy file.", "warning")
                    else:
                        session["quiz_draft"] = {
                            "source_name": source_name,
                            "quiz_questions": quiz_questions,
                        }
                        flash(f"Generated {len(quiz_questions)} quiz question(s) from {source_name}.", "success")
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
                inserted = db.quiz_attempts.insert_one({
                    "user_id": uid,
                    "source_name": source_name or "",
                    "total_questions": total,
                    "correct_answers": correct_count,
                    "score": score,
                    "quiz_data": json.dumps(quiz_questions),
                    "quiz_results": json.dumps(quiz_results),
                    "created_at": now_str(),
                })
                attempt_id = str(inserted.inserted_id)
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
                return quiz_txt_response(filename, txt_bytes)

    if user_type == "faculty":
        raw_classes = list(db.classrooms.find({"faculty_id": uid}, {"class_name": 1, "class_code": 1}).sort("class_name", 1))
        faculty_classrooms = serialize_list(raw_classes)
        c_map = {c["_id"]: c.get("class_name", "") for c in raw_classes}

        raw_quizzes = list(db.quizzes.find({"faculty_id": uid}).sort("_id", -1))
        for q_doc in raw_quizzes:
            fq = serialize_doc(q_doc)
            fq["class_name"] = c_map.get(q_doc.get("classroom_id"), "")
            subs = list(db.quiz_submissions.find({"quiz_id": q_doc["_id"]}, {"score": 1}))
            fq["submissions_count"] = len(subs)
            fq["avg_score"] = round(sum(s.get("score", 0) for s in subs) / len(subs), 1) if subs else None
            fq["max_score"] = max((s.get("score", 0) for s in subs), default=None)
            try:
                data_list = json.loads(fq.get("quiz_data") or "[]")
                fq["question_count"] = len(data_list) if isinstance(data_list, list) else 0
            except Exception:
                fq["question_count"] = 0
            faculty_quizzes.append(fq)

        view_quiz_id = request.args.get("view_quiz") or request.args.get("view_results")
        vq_oid = to_object_id(view_quiz_id) if view_quiz_id else None
        if vq_oid:
            try:
                q_row = db.quizzes.find_one({"_id": vq_oid, "faculty_id": uid})
                if q_row:
                    selected_quiz = serialize_doc(q_row)
                    cls_doc = db.classrooms.find_one({"_id": q_row.get("classroom_id")}, {"class_name": 1}) if q_row.get("classroom_id") else None
                    fac_doc = db.users.find_one({"_id": q_row.get("faculty_id")}, {"name": 1})
                    selected_quiz["class_name"] = cls_doc.get("class_name", "") if cls_doc else ""
                    selected_quiz["faculty_name"] = fac_doc.get("name", "") if fac_doc else ""
                    try:
                        selected_quiz["parsed_data"] = json.loads(selected_quiz.get("quiz_data") or "[]")
                    except Exception:
                        selected_quiz["parsed_data"] = []

                    subs = list(
                        db.quiz_submissions.find({"quiz_id": vq_oid}).sort([("score", -1), ("submitted_at", 1)])
                    )
                    s_uids = list({s["student_id"] for s in subs if s.get("student_id")})
                    u_map = {
                        u["_id"]: u
                        for u in db.users.find({"_id": {"$in": s_uids}}, {"name": 1, "email": 1, "avatar": 1})
                    } if s_uids else {}

                    selected_quiz_results = []
                    quiz_questions_map = {}
                    if isinstance(selected_quiz.get("parsed_data"), list):
                        for q_idx_item, q_item in enumerate(selected_quiz["parsed_data"]):
                            quiz_questions_map[q_idx_item] = q_item

                    for s_doc in subs:
                        s = serialize_doc(s_doc)
                        u = u_map.get(s_doc.get("student_id"), {})
                        s["student_name"] = u.get("name") or s.get("student_name", "")
                        s["student_email"] = u.get("email") or s.get("student_email", "")
                        s["avatar"] = u.get("avatar", "")
                        try:
                            s["parsed_results"] = json.loads(s.get("results_json") or "[]")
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
                        selected_quiz_results.append(s)
            except Exception as e:
                current_app.logger.error(f"[quiz view_results] Error loading results for quiz {view_quiz_id}: {e}\n{traceback.format_exc()}")

    else:
        my_cids = [m["classroom_id"] for m in db.classroom_members.find({"student_id": uid}, {"classroom_id": 1})]
        live_rows = list(
            db.quizzes.find({
                "status": "active",
                "$or": [{"classroom_id": None}, *([{"classroom_id": {"$in": my_cids}}] if my_cids else [])],
            }).sort("_id", -1)
        )
        my_subs = list(db.quiz_submissions.find({"student_id": uid}).sort("_id", -1))
        my_sub_by_qid = {s["quiz_id"]: s for s in my_subs if s.get("quiz_id")}

        all_q_cids = list(
            {q["classroom_id"] for q in live_rows if q.get("classroom_id")}
            | {s["classroom_id"] for s in my_subs if s.get("classroom_id")}
        )
        all_q_fids = list({q["faculty_id"] for q in live_rows if q.get("faculty_id")})
        sub_qids = list({s["quiz_id"] for s in my_subs if s.get("quiz_id")})
        sub_quizzes_map = {q["_id"]: q for q in db.quizzes.find({"_id": {"$in": sub_qids}})} if sub_qids else {}
        all_q_fids.extend([q["faculty_id"] for q in sub_quizzes_map.values() if q.get("faculty_id")])
        all_q_cids.extend([q["classroom_id"] for q in sub_quizzes_map.values() if q.get("classroom_id")])

        c_map = {c["_id"]: c.get("class_name", "") for c in db.classrooms.find({"_id": {"$in": list(set(all_q_cids))}}, {"class_name": 1})} if all_q_cids else {}
        f_map = {u["_id"]: u.get("name", "") for u in db.users.find({"_id": {"$in": list(set(all_q_fids))}}, {"name": 1})} if all_q_fids else {}

        for r in live_rows:
            alq = serialize_doc(r)
            alq["class_name"] = c_map.get(r.get("classroom_id"), "")
            alq["faculty_name"] = f_map.get(r.get("faculty_id"), "")
            my_sub = my_sub_by_qid.get(r["_id"])
            alq["my_score"] = my_sub.get("score") if my_sub else None
            alq["my_submission_id"] = str(my_sub["_id"]) if my_sub else None
            try:
                data_list = json.loads(alq.get("quiz_data") or "[]")
                alq["question_count"] = len(data_list) if isinstance(data_list, list) else 0
            except Exception:
                alq["question_count"] = 0
            active_live_quizzes.append(alq)

        for s_doc in my_subs:
            s = serialize_doc(s_doc)
            q_doc = sub_quizzes_map.get(s_doc.get("quiz_id"), {})
            s["quiz_title"] = q_doc.get("title", "")
            s["subject"] = q_doc.get("subject", "")
            s["class_name"] = c_map.get(q_doc.get("classroom_id"), "")
            s["faculty_name"] = f_map.get(q_doc.get("faculty_id"), "")
            try:
                s["parsed_results"] = json.loads(s.get("results_json") or "[]")
            except Exception:
                s["parsed_results"] = []
            student_live_submissions.append(s)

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
        source_name=source_name or "",
        quiz_results=quiz_results,
        score=score,
        total=total,
        attempt_id=attempt_id,
    )


@router.route("/quiz/create", methods=["POST"])
@login_required
def quiz_create():
    uid = to_object_id(session["user_id"])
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
    classroom_id = to_object_id(raw_class_id) if raw_class_id else None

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

    started_at = now_str() if status == "active" else None

    db = get_db()
    inserted = db.quizzes.insert_one({
        "faculty_id": uid,
        "classroom_id": classroom_id,
        "title": title,
        "subject": subject,
        "description": description,
        "duration_minutes": duration_minutes,
        "status": status,
        "quiz_data": json.dumps(questions),
        "started_at": started_at,
        "created_at": now_str(),
    })
    quiz_id = str(inserted.inserted_id)

    if is_json:
        return jsonify({
            "status": "ok",
            "message": "Quiz created successfully." if status != "active" else "Live quiz started and published!",
            "quiz_id": quiz_id,
        })

    msg = f"Quiz \"{title}\" created and started live for students!" if status == "active" else f"Quiz \"{title}\" saved as draft."
    flash(msg, "success")
    return redirect(url_for("quiz"))


@router.route("/quiz/<quiz_id>/status", methods=["POST"])
@login_required
def quiz_toggle_status(quiz_id):
    uid = to_object_id(session["user_id"])
    if session.get("user_type") != "faculty":
        return jsonify({"status": "error", "message": "Unauthorized"}), 403

    q_oid = to_object_id(quiz_id)
    data = request.get_json(silent=True) if request.is_json else request.form
    new_status = (data.get("status") or "active").strip().lower()
    if new_status not in ("draft", "active", "ended"):
        new_status = "active"

    db = get_db()
    quiz_row = db.quizzes.find_one({"_id": q_oid, "faculty_id": uid}, {"title": 1}) if q_oid else None
    if not quiz_row:
        return jsonify({"status": "error", "message": "Quiz not found"}), 404

    update_fields = {"status": new_status}
    if new_status == "active":
        update_fields["started_at"] = now_str()
    db.quizzes.update_one({"_id": q_oid}, {"$set": update_fields})

    if request.is_json:
        return jsonify({
            "status": "ok",
            "new_status": new_status,
            "message": f"Quiz is now {new_status.capitalize()}.",
        })

    flash(f"Quiz \"{quiz_row['title']}\" status updated to {new_status.capitalize()}.", "info")
    return redirect(url_for("quiz"))


@router.route("/quiz/<quiz_id>/delete", methods=["POST"])
@login_required
def quiz_delete(quiz_id):
    uid = session["user_id"]
    if session.get("user_type") != "faculty":
        return jsonify({"status": "error", "message": "Unauthorized"}), 403

    db = get_db()
    from classroom_app.services.settings_service import delete_quizzes_bulk

    deleted = delete_quizzes_bulk(db, [quiz_id], uid)
    if not deleted:
        flash("Quiz not found.", "danger")
        return redirect(url_for("quiz"))

    flash(f"Quiz \"{deleted[0]['title']}\" has been deleted.", "success")
    return redirect(url_for("quiz"))


@router.route("/quiz/take/<quiz_id>", methods=["GET"])
@login_required
def quiz_take(quiz_id):
    uid = to_object_id(session["user_id"])
    q_oid = to_object_id(quiz_id)
    db = get_db()

    quiz_row = db.quizzes.find_one({"_id": q_oid}) if q_oid else None
    if not quiz_row:
        flash("Quiz not found or has been removed.", "danger")
        return redirect(url_for("quiz"))

    quiz_data = serialize_doc(quiz_row)
    cls_doc = db.classrooms.find_one({"_id": quiz_row.get("classroom_id")}, {"class_name": 1}) if quiz_row.get("classroom_id") else None
    fac_doc = db.users.find_one({"_id": quiz_row.get("faculty_id")}, {"name": 1})
    quiz_data["class_name"] = cls_doc.get("class_name", "") if cls_doc else ""
    quiz_data["faculty_name"] = fac_doc.get("name", "") if fac_doc else ""

    try:
        raw_questions = json.loads(quiz_data.get("quiz_data") or "[]")
    except Exception:
        raw_questions = []

    existing_sub = db.quiz_submissions.find_one({"quiz_id": q_oid, "student_id": uid})
    sub_dict = None
    if existing_sub:
        sub_dict = serialize_doc(existing_sub)
        try:
            sub_dict["parsed_results"] = json.loads(sub_dict.get("results_json") or "[]")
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


@router.route("/quiz/submit/<quiz_id>", methods=["POST"])
@login_required
def quiz_submit_live(quiz_id):
    uid = to_object_id(session["user_id"])
    q_oid = to_object_id(quiz_id)
    db = get_db()

    quiz_row = db.quizzes.find_one({"_id": q_oid}) if q_oid else None
    if not quiz_row:
        if request.is_json:
            return jsonify({"status": "error", "message": "Quiz not found."}), 404
        flash("Quiz not found.", "danger")
        return redirect(url_for("quiz"))

    if quiz_row.get("status") != "active":
        if request.is_json:
            return jsonify({"status": "error", "message": "This quiz is no longer active."}), 400
        flash("This quiz is no longer accepting submissions.", "warning")
        return redirect(url_for("quiz"))

    try:
        stored_questions = json.loads(quiz_row.get("quiz_data") or "[]")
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

    student_row = db.users.find_one({"_id": uid}, {"name": 1, "email": 1})
    student_name = student_row["name"] if student_row else session.get("user_name", "Student")
    student_email = student_row["email"] if student_row else session.get("user_email", "")

    ts = now_str()
    inserted = db.quiz_submissions.insert_one({
        "quiz_id": q_oid,
        "student_id": uid,
        "student_name": student_name,
        "student_email": student_email,
        "classroom_id": quiz_row.get("classroom_id"),
        "score": score,
        "correct_answers": correct_count,
        "total_questions": total,
        "answers_json": json.dumps(answers_map),
        "results_json": json.dumps(results),
        "submitted_at": ts,
    })
    submission_id = str(inserted.inserted_id)

    db.quiz_attempts.insert_one({
        "user_id": uid,
        "source_name": f"Live Quiz: {quiz_row['title']}",
        "total_questions": total,
        "correct_answers": correct_count,
        "score": score,
        "quiz_data": quiz_row.get("quiz_data", "[]"),
        "quiz_results": json.dumps(results),
        "created_at": ts,
    })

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
    return redirect(url_for("quiz_take", quiz_id=str(q_oid)))


@router.route("/api/quiz/<quiz_id>/results", methods=["GET"])
@login_required
def api_quiz_results(quiz_id):
    uid = to_object_id(session["user_id"])
    q_oid = to_object_id(quiz_id)
    db = get_db()

    quiz_row = db.quizzes.find_one({"_id": q_oid, "faculty_id": uid}) if q_oid else None
    if not quiz_row:
        return jsonify({"status": "error", "message": "Quiz not found or unauthorized"}), 404

    subs = list(db.quiz_submissions.find({"quiz_id": q_oid}).sort([("score", -1), ("submitted_at", 1)]))
    s_uids = list({s["student_id"] for s in subs if s.get("student_id")})
    u_map = {u["_id"]: u for u in db.users.find({"_id": {"$in": s_uids}}, {"avatar": 1})} if s_uids else {}

    submission_list = []
    total_score = 0
    highest_score = 0
    passed_count = 0

    for s in subs:
        sc = s.get("score", 0)
        total_score += sc
        if sc > highest_score:
            highest_score = sc
        if sc >= 50:
            passed_count += 1

        try:
            parsed_res = json.loads(s.get("results_json") or "[]")
        except Exception:
            parsed_res = []

        u = u_map.get(s.get("student_id"), {})
        submission_list.append({
            "id": str(s["_id"]),
            "student_id": str(s.get("student_id", "")),
            "student_name": s.get("student_name", ""),
            "student_email": s.get("student_email", ""),
            "score": sc,
            "correct_answers": s.get("correct_answers", 0),
            "total_questions": s.get("total_questions", 0),
            "submitted_at": s.get("submitted_at", ""),
            "avatar": u.get("avatar") or "",
            "results": parsed_res,
        })

    count = len(submission_list)
    avg_score = round(total_score / count, 1) if count else 0
    pass_rate = round((passed_count / count) * 100) if count else 0

    return jsonify({
        "status": "ok",
        "quiz_id": str(q_oid),
        "title": quiz_row.get("title", ""),
        "status_code": quiz_row.get("status", "draft"),
        "total_submissions": count,
        "average_score": avg_score,
        "highest_score": highest_score,
        "pass_rate": pass_rate,
        "submissions": submission_list,
    })


@router.route("/quiz/export/results/<quiz_id>")
@login_required
def quiz_export_results(quiz_id):
    uid = to_object_id(session["user_id"])
    q_oid = to_object_id(quiz_id)
    db = get_db()

    quiz_row = db.quizzes.find_one({"_id": q_oid, "faculty_id": uid}) if q_oid else None
    if not quiz_row:
        flash("Quiz not found.", "danger")
        return redirect(url_for("quiz"))

    cls_doc = db.classrooms.find_one({"_id": quiz_row.get("classroom_id")}, {"class_name": 1}) if quiz_row.get("classroom_id") else None
    subs = list(db.quiz_submissions.find({"quiz_id": q_oid}).sort([("score", -1), ("submitted_at", 1)]))
    s_uids = list({s["student_id"] for s in subs if s.get("student_id")})
    u_map = {u["_id"]: u for u in db.users.find({"_id": {"$in": s_uids}}, {"name": 1, "email": 1})} if s_uids else {}

    lines = [
        "=" * 60,
        f"QUIZ RESULTS REPORT: {quiz_row['title'].upper()}",
        f"Subject: {quiz_row.get('subject') or 'General'}",
        f"Classroom: {cls_doc.get('class_name') if cls_doc else 'All Students'}",
        f"Generated at: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}",
        f"Total Submissions: {len(subs)}",
        "=" * 60,
        "",
        f"{'Student Name':<25} | {'Email':<25} | {'Score (%)':<10} | {'Correct':<8} | {'Date & Time'}",
        "-" * 90,
    ]

    for s in subs:
        u = u_map.get(s.get("student_id"), {})
        sname = u.get("name") or s.get("student_name", "")
        semail = u.get("email") or s.get("student_email", "")
        correct_ratio = f"{s.get('correct_answers', 0)}/{s.get('total_questions', 0)}"
        lines.append(
            f"{sname:<25} | {semail:<25} | "
            f"{str(s.get('score', 0)) + '%':<10} | {correct_ratio:<8} | {s.get('submitted_at', '')}"
        )

    content = "\n".join(lines)
    filename = f"quiz_{quiz_id}_results_{datetime.now().strftime('%Y%m%d_%H%M%S')}.txt"
    return quiz_txt_response(filename, content)


@router.route("/quiz/generate", methods=["POST"])
@login_required
def quiz_generate_api():
    pdf_file = request.files.get("quiz_pdf")
    try:
        question_count = max(1, min(50, int(request.form.get("question_count", "10"))))
    except (TypeError, ValueError):
        question_count = 10
    if not pdf_file or not pdf_file.filename:
        return jsonify({"status": "error", "message": "Please choose a PDF, Word, or TXT file to generate a quiz."}), 400

    if not pdf_file.filename.lower().endswith((".pdf", ".docx", ".txt")):
        return jsonify({"status": "error", "message": "Only PDF, DOCX, and TXT files are supported."}), 400

    try:
        extracted_text = extract_quiz_source_text(pdf_file)
    except Exception as exc:
        return jsonify({"status": "error", "message": f"Could not read the document: {exc}"}), 400

    quiz_questions = _call_build_quiz_questions(extracted_text, limit=question_count)
    source_name = secure_filename(pdf_file.filename)

    if not quiz_questions:
        return jsonify({
            "status": "error",
            "message": "No quiz questions could be generated from that PDF. Try a more text-heavy file.",
        }), 400

    session["quiz_draft"] = {
        "source_name": source_name,
        "quiz_questions": quiz_questions,
    }

    return jsonify({
        "status": "ok",
        "source_name": source_name,
        "quiz_questions": quiz_questions,
        "count": len(quiz_questions),
    })


@router.route("/codequest")
@login_required
def codequest():
    return render_template("codequest.html")


@router.route("/codequest/raw")
@login_required
def codequest_raw():
    return send_from_directory(BASE_DIR, "codequest.html")


@router.route("/quiz/export/<attempt_id>")
@login_required
def quiz_export_attempt(attempt_id):
    uid = to_object_id(session["user_id"])
    a_oid = to_object_id(attempt_id)
    db = get_db()
    attempt = db.quiz_attempts.find_one({"_id": a_oid, "user_id": uid}) if a_oid else None

    if not attempt:
        flash("Quiz attempt not found.", "danger")
        return redirect(url_for("quiz"))

    quiz_questions = json.loads(attempt.get("quiz_data") or "[]")
    quiz_results = json.loads(attempt.get("quiz_results") or "[]")
    txt_content = build_quiz_txt_content(
        title="AI Study Planner Quiz Attempt",
        quiz_questions=quiz_questions,
        source_name=attempt.get("source_name", ""),
        attempt=serialize_doc(attempt),
        quiz_results=quiz_results,
    )
    filename = f"quiz_attempt_{attempt_id}.txt"
    return quiz_txt_response(filename, txt_content)
