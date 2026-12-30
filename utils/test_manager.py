"""
Utils — Test Management & Online Exam Proctoring Engine
=======================================================
Centralized helpers for test lifecycle, status resolution, backend timer
enforcement, safe coding execution, and automated MCQ/coding evaluation.
"""

from datetime import datetime, timedelta
import json
import os
import shutil
import subprocess
import sys
import tempfile

STATUS_UPCOMING = "Upcoming"
STATUS_ACTIVE = "Active"
STATUS_SUBMITTED = "Submitted"
STATUS_EVALUATED = "Evaluated"
STATUS_MISSED = "Missed"
STATUS_TERMINATED = "Terminated – Maximum Warnings Reached"

DEFAULT_MAX_WARNINGS = 5
FOCUS_DEBOUNCE_SECONDS = 2.0


def parse_dt(value):
    """Parse common ISO/SQLite datetime strings into a naive local datetime."""
    if not value:
        return None
    if isinstance(value, datetime):
        return value
    raw = str(value).strip()
    if not raw:
        return None
    for fmt in (
        "%Y-%m-%dT%H:%M:%S",
        "%Y-%m-%dT%H:%M",
        "%Y-%m-%d %H:%M:%S",
        "%Y-%m-%d %H:%M",
        "%Y-%m-%d",
    ):
        try:
            return datetime.strptime(raw[:19], fmt)
        except ValueError:
            continue
    try:
        return datetime.fromisoformat(raw.replace("Z", ""))
    except Exception:
        return None


def format_dt_display(value):
    """Format a datetime string into a clean human-readable representation."""
    dt = parse_dt(value)
    if not dt:
        return ""
    return dt.strftime("%d %b %Y, %I:%M %p")


def get_test_window_state(test_row, now=None):
    """Return ('Upcoming' | 'Active' | 'Closed') for the test schedule window."""
    now = now or datetime.now()
    manual_status = ""
    if test_row:
        try:
            manual_status = str(test_row["manual_status"] or "").strip().lower()
        except Exception:
            manual_status = ""
    if manual_status == "ended":
        return "Closed"

    start_dt = parse_dt(test_row["start_date"] if test_row else None)
    end_dt = parse_dt(test_row["deadline"] if test_row else None)

    if end_dt and now > end_dt:
        return "Closed"
    if start_dt and now < start_dt:
        return STATUS_UPCOMING
    return STATUS_ACTIVE


def compute_attempt_remaining_seconds(test_row, attempt_row, now=None):
    """Compute authoritative remaining seconds from backend started_at, paused time & deadline."""
    now = now or datetime.now()
    duration_minutes = int(test_row["duration_minutes"] or 0)
    end_dt = parse_dt(test_row["deadline"])

    paused_sec = 0
    if attempt_row:
        try:
            paused_sec = int(attempt_row["paused_seconds"] or 0)
        except Exception:
            paused_sec = 0
        try:
            pause_start = parse_dt(attempt_row["pause_started_at"])
            if pause_start:
                paused_sec += max(0, int((now - pause_start).total_seconds()))
        except Exception:
            pass

    candidates = []
    if duration_minutes > 0 and attempt_row and attempt_row["started_at"]:
        started_dt = parse_dt(attempt_row["started_at"])
        if started_dt:
            duration_end = started_dt + timedelta(minutes=duration_minutes, seconds=paused_sec)
            candidates.append((duration_end - now).total_seconds())
    elif duration_minutes > 0:
        candidates.append(duration_minutes * 60)

    if end_dt:
        candidates.append((end_dt - now).total_seconds())

    if not candidates:
        return 3600  # Fallback 60m if unconfigured
    return max(0, int(min(candidates)))


def resolve_student_test_status(test_row, attempt_row, now=None):
    """Resolve the student-facing status using the canonical 6-status taxonomy."""
    now = now or datetime.now()
    if attempt_row:
        raw_status = attempt_row["status"] or STATUS_UPCOMING
        if raw_status == STATUS_TERMINATED:
            return STATUS_TERMINATED
        if raw_status == STATUS_EVALUATED:
            return STATUS_EVALUATED
        if raw_status == STATUS_SUBMITTED:
            if int(attempt_row["results_published"] or 0) == 1 or int(test_row["results_published"] or 0) == 1:
                # Only treat as Evaluated once faculty has published/graded or auto-graded finalized
                if attempt_row["evaluated_at"]:
                    return STATUS_EVALUATED
            return STATUS_SUBMITTED
        if raw_status == STATUS_ACTIVE:
            rem = compute_attempt_remaining_seconds(test_row, attempt_row, now=now)
            if rem <= 0:
                return STATUS_SUBMITTED
            return STATUS_ACTIVE
        if raw_status == STATUS_MISSED:
            return STATUS_MISSED

    window = get_test_window_state(test_row, now=now)
    if window == "Closed":
        return STATUS_MISSED
    if window == STATUS_UPCOMING:
        return STATUS_UPCOMING
    return STATUS_ACTIVE


def get_assigned_student_ids(db, test_row):
    """Return sorted distinct student ID strings assigned to a test."""
    from classroom_app.utils.mongo_helpers import to_object_id

    test_oid = to_object_id(test_row.get("_id") or test_row.get("id"))
    scope = (test_row.get("assignment_scope") or "classroom").strip().lower()
    classroom_oid = to_object_id(test_row.get("classroom_id"))

    ids = set()
    if test_oid:
        for r in db.test_assignments.find({"test_id": test_oid}, {"student_id": 1}):
            if r.get("student_id"):
                ids.add(str(r["student_id"]))

    if scope == "classroom" and classroom_oid:
        for r in db.classroom_members.find({"classroom_id": classroom_oid}, {"student_id": 1}):
            if r.get("student_id"):
                ids.add(str(r["student_id"]))

    return sorted(ids)


def is_student_assigned(db, test_row, student_id):
    """Verify whether a given student is assigned to the test."""
    from classroom_app.utils.mongo_helpers import to_object_id

    test_oid = to_object_id(test_row.get("_id") or test_row.get("id"))
    stu_oid = to_object_id(student_id)
    if not test_oid or not stu_oid:
        return False

    explicit = db.test_assignments.find_one({"test_id": test_oid, "student_id": stu_oid}, {"_id": 1})
    if explicit:
        return True

    scope = (test_row.get("assignment_scope") or "classroom").strip().lower()
    classroom_oid = to_object_id(test_row.get("classroom_id"))
    if scope == "classroom" and classroom_oid:
        member = db.classroom_members.find_one(
            {"classroom_id": classroom_oid, "student_id": stu_oid}, {"_id": 1}
        )
        if member:
            return True
    return False


def _minimal_subprocess_env():
    """Return a clean environment dictionary for sandboxed subprocess execution."""
    env = {}
    for key in ("PATH", "SYSTEMROOT", "WINDIR", "COMSPEC", "TEMP", "TMP", "HOME"):
        if os.environ.get(key):
            env[key] = os.environ[key]
    env["PYTHONIOENCODING"] = "utf-8"
    return env


def run_code_single_case(language, code, stdin_text="", timeout_sec=3):
    """Execute code for one test case in a temp directory with strict timeout."""
    lang = (language or "python").strip().lower()
    source = code or ""
    if not source.strip():
        return {
            "supported": True,
            "ok": False,
            "stdout": "",
            "stderr": "No code submitted.",
            "timed_out": False,
            "error": "No code submitted.",
        }

    env = _minimal_subprocess_env()
    try:
        with tempfile.TemporaryDirectory() as tmpdir:
            if lang in ("python", "py", "python3"):
                src_path = os.path.join(tmpdir, "solution.py")
                with open(src_path, "w", encoding="utf-8") as fh:
                    fh.write(source)
                cmd = [sys.executable, "-I", src_path]

            elif lang in ("javascript", "js", "node"):
                node_bin = shutil.which("node")
                if not node_bin:
                    return {
                        "supported": False,
                        "ok": False,
                        "stdout": "",
                        "stderr": "",
                        "timed_out": False,
                        "error": "Node.js runtime is not installed on this server; queued for manual review.",
                    }
                src_path = os.path.join(tmpdir, "solution.js")
                with open(src_path, "w", encoding="utf-8") as fh:
                    fh.write(source)
                cmd = [node_bin, src_path]

            elif lang in ("cpp", "c++"):
                gpp_bin = shutil.which("g++")
                if not gpp_bin:
                    return {
                        "supported": False,
                        "ok": False,
                        "stdout": "",
                        "stderr": "",
                        "timed_out": False,
                        "error": "C++ compiler (g++) is not installed on this server; queued for manual review.",
                    }
                src_path = os.path.join(tmpdir, "solution.cpp")
                exe_path = os.path.join(tmpdir, "solution.exe" if os.name == "nt" else "solution")
                with open(src_path, "w", encoding="utf-8") as fh:
                    fh.write(source)
                comp = subprocess.run(
                    [gpp_bin, src_path, "-O2", "-std=c++17", "-o", exe_path],
                    cwd=tmpdir,
                    env=env,
                    capture_output=True,
                    text=True,
                    timeout=8,
                )
                if comp.returncode != 0:
                    return {
                        "supported": True,
                        "ok": False,
                        "stdout": comp.stdout,
                        "stderr": comp.stderr or "Compilation failed.",
                        "timed_out": False,
                        "error": "Compilation error",
                    }
                cmd = [exe_path]

            elif lang == "java":
                javac_bin = shutil.which("javac")
                java_bin = shutil.which("java")
                if not (javac_bin and java_bin):
                    return {
                        "supported": False,
                        "ok": False,
                        "stdout": "",
                        "stderr": "",
                        "timed_out": False,
                        "error": "Java JDK is not installed on this server; queued for manual review.",
                    }
                src_path = os.path.join(tmpdir, "Solution.java")
                with open(src_path, "w", encoding="utf-8") as fh:
                    fh.write(source)
                comp = subprocess.run(
                    [javac_bin, src_path],
                    cwd=tmpdir,
                    env=env,
                    capture_output=True,
                    text=True,
                    timeout=8,
                )
                if comp.returncode != 0:
                    return {
                        "supported": True,
                        "ok": False,
                        "stdout": comp.stdout,
                        "stderr": comp.stderr or "Java compilation failed.",
                        "timed_out": False,
                        "error": "Compilation error",
                    }
                cmd = [java_bin, "-cp", tmpdir, "Solution"]

            else:
                return {
                    "supported": False,
                    "ok": False,
                    "stdout": "",
                    "stderr": "",
                    "timed_out": False,
                    "error": f"Language '{lang}' execution is not configured for auto-grading; queued for manual review.",
                }

            proc = subprocess.run(
                cmd,
                input=stdin_text or "",
                cwd=tmpdir,
                env=env,
                capture_output=True,
                text=True,
                timeout=timeout_sec,
            )
            return {
                "supported": True,
                "ok": proc.returncode == 0,
                "stdout": (proc.stdout or "")[:4000],
                "stderr": (proc.stderr or "")[:2000],
                "timed_out": False,
                "error": "" if proc.returncode == 0 else (proc.stderr or f"Exited with code {proc.returncode}"),
            }

    except subprocess.TimeoutExpired:
        return {
            "supported": True,
            "ok": False,
            "stdout": "",
            "stderr": f"Execution timed out after {timeout_sec}s.",
            "timed_out": True,
            "error": "Time Limit Exceeded",
        }
    except Exception as exc:
        return {
            "supported": False,
            "ok": False,
            "stdout": "",
            "stderr": str(exc),
            "timed_out": False,
            "error": str(exc),
        }


def _normalize_output(text):
    lines = [line.rstrip() for line in (text or "").replace("\r\n", "\n").strip().split("\n")]
    return "\n".join(lines).strip()


def evaluate_coding_question(code, language, coding_problem, marks=0, sample_only=False):
    """Run a coding submission against sample or all configured test cases."""
    problem = coding_problem or {}
    test_cases = list(problem.get("test_cases") or [])

    if sample_only:
        sample_cases = [tc for tc in test_cases if not tc.get("is_hidden")]
        if not sample_cases and (problem.get("sample_input") or problem.get("sample_output")):
            sample_cases = [{
                "input": problem.get("sample_input", ""),
                "expected_output": problem.get("sample_output", ""),
                "is_hidden": False,
            }]
        cases_to_run = sample_cases
    else:
        if not test_cases and (problem.get("sample_input") or problem.get("sample_output")):
            test_cases = [{
                "input": problem.get("sample_input", ""),
                "expected_output": problem.get("sample_output", ""),
                "is_hidden": False,
            }]
        cases_to_run = test_cases

    if not cases_to_run:
        return {
            "supported": False,
            "auto_evaluated": False,
            "total_cases": 0,
            "passed_cases": 0,
            "marks_awarded": None,
            "message": "No automated test cases configured; requires faculty review.",
            "results": [],
        }

    results = []
    passed = 0
    supported = True

    for idx, tc in enumerate(cases_to_run, start=1):
        stdin_val = str(tc.get("input", ""))
        expected_val = str(tc.get("expected_output", ""))
        is_hidden = bool(tc.get("is_hidden", False))

        run_res = run_code_single_case(language, code, stdin_val)
        if not run_res["supported"]:
            supported = False
            results.append({
                "case_number": idx,
                "is_hidden": is_hidden,
                "passed": False,
                "error": run_res["error"],
            })
            break

        actual_norm = _normalize_output(run_res["stdout"])
        expected_norm = _normalize_output(expected_val)
        case_passed = run_res["ok"] and (actual_norm == expected_norm)
        if case_passed:
            passed += 1

        results.append({
            "case_number": idx,
            "is_hidden": is_hidden,
            "passed": case_passed,
            "input": "(Hidden)" if is_hidden else stdin_val,
            "expected": "(Hidden)" if is_hidden else expected_val,
            "actual": "(Hidden)" if is_hidden else run_res["stdout"],
            "stderr": run_res["stderr"],
            "timed_out": run_res["timed_out"],
            "error": run_res["error"],
        })

    if not supported:
        return {
            "supported": False,
            "auto_evaluated": False,
            "total_cases": len(cases_to_run),
            "passed_cases": 0,
            "marks_awarded": None,
            "message": results[0]["error"] if results else "Runtime unavailable; manual evaluation required.",
            "results": results,
        }

    total_cases = len(cases_to_run)
    awarded = round((passed / total_cases) * float(marks or 0), 2) if total_cases else 0.0
    return {
        "supported": True,
        "auto_evaluated": True,
        "total_cases": total_cases,
        "passed_cases": passed,
        "marks_awarded": awarded,
        "message": f"Passed {passed}/{total_cases} test case(s).",
        "results": results,
    }


def save_answer_payload(db, attempt_id, test_id, student_id, question_row, payload):
    """Persist a student's answer for a single question (autosave or submit)."""
    from classroom_app.utils.mongo_helpers import to_object_id

    att_oid = to_object_id(attempt_id)
    test_oid = to_object_id(test_id)
    stu_oid = to_object_id(student_id)
    q_oid = to_object_id(question_row.get("_id") or question_row.get("id"))
    if not (att_oid and test_oid and stu_oid and q_oid):
        return

    q_type = question_row.get("question_type", "mcq")
    q_marks = float(question_row.get("marks") or 0)

    answer_text = ""
    selected_options_json = "[]"
    code_submission = ""
    code_language = "python"

    if q_type == "mcq":
        raw_sel = payload.get("selected_options")
        if raw_sel is None and "selected" in payload:
            raw_sel = payload.get("selected")
        if isinstance(raw_sel, list):
            cleaned = [str(x).strip() for x in raw_sel if str(x).strip()]
        elif isinstance(raw_sel, str) and raw_sel.strip():
            cleaned = [raw_sel.strip()]
        else:
            cleaned = []
        if not int(question_row.get("mcq_multiple") or 0) and len(cleaned) > 1:
            cleaned = cleaned[:1]
        selected_options_json = json.dumps(cleaned)
    elif q_type == "qa":
        answer_text = str(payload.get("answer_text") or "")
    elif q_type == "coding":
        code_submission = str(payload.get("code_submission") or "")
        code_language = str(payload.get("code_language") or "python").strip().lower() or "python"

    now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    existing = db.test_answers.find_one({"attempt_id": att_oid, "question_id": q_oid}, {"_id": 1})

    if existing:
        db.test_answers.update_one(
            {"_id": existing["_id"]},
            {
                "$set": {
                    "answer_text": answer_text,
                    "selected_options_json": selected_options_json,
                    "code_submission": code_submission,
                    "code_language": code_language,
                    "max_marks": q_marks,
                    "updated_at": now_str,
                }
            },
        )
    else:
        db.test_answers.insert_one({
            "attempt_id": att_oid,
            "test_id": test_oid,
            "question_id": q_oid,
            "student_id": stu_oid,
            "answer_text": answer_text,
            "selected_options_json": selected_options_json,
            "code_submission": code_submission,
            "code_language": code_language,
            "code_output_json": "{}",
            "is_auto_evaluated": 0,
            "marks_awarded": None,
            "max_marks": q_marks,
            "evaluator_comment": "",
            "updated_at": now_str,
        })


def evaluate_attempt_auto(db, test_row, attempt_row):
    """Auto-evaluate MCQ and supported coding answers and recompute attempt totals."""
    from classroom_app.utils.mongo_helpers import to_object_id

    test_oid = to_object_id(test_row.get("_id") or test_row.get("id"))
    att_oid = to_object_id(attempt_row.get("_id") or attempt_row.get("id"))
    stu_oid = to_object_id(attempt_row.get("student_id"))

    questions = list(
        db.test_questions.find({"test_id": test_oid}).sort([("question_order", 1), ("_id", 1)])
    )

    auto_score = 0.0
    manual_score = 0.0
    max_marks = 0.0
    needs_manual = False

    for q in questions:
        q_oid = q["_id"]
        q_type = q.get("question_type", "mcq")
        q_marks = float(q.get("marks") or 0)
        max_marks += q_marks

        ans = db.test_answers.find_one({"attempt_id": att_oid, "question_id": q_oid})
        if not ans:
            ins = db.test_answers.insert_one({
                "attempt_id": att_oid,
                "test_id": test_oid,
                "question_id": q_oid,
                "student_id": stu_oid,
                "answer_text": "",
                "selected_options_json": "[]",
                "code_submission": "",
                "code_language": "python",
                "code_output_json": "{}",
                "is_auto_evaluated": 0,
                "marks_awarded": None,
                "max_marks": q_marks,
                "evaluator_comment": "",
                "updated_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            })
            ans = db.test_answers.find_one({"_id": ins.inserted_id})

        if q_type == "mcq":
            try:
                correct_list = json.loads(q.get("correct_answers_json") or "[]")
            except Exception:
                correct_list = []
            try:
                selected_list = json.loads(ans.get("selected_options_json") or "[]")
            except Exception:
                selected_list = []

            correct_set = {str(x).strip().lower() for x in correct_list if str(x).strip()}
            selected_set = {str(x).strip().lower() for x in selected_list if str(x).strip()}
            awarded = q_marks if (correct_set and selected_set == correct_set) else 0.0

            db.test_answers.update_one(
                {"_id": ans["_id"]},
                {"$set": {"is_auto_evaluated": 1, "marks_awarded": awarded, "max_marks": q_marks}},
            )
            auto_score += awarded

        elif q_type == "coding":
            try:
                coding_prob = json.loads(q.get("coding_problem_json") or "{}")
            except Exception:
                coding_prob = {}

            code_text = ans.get("code_submission") or ""
            lang = ans.get("code_language") or "python"

            if not code_text.strip():
                eval_res = {
                    "supported": True,
                    "auto_evaluated": True,
                    "total_cases": len(coding_prob.get("test_cases") or []),
                    "passed_cases": 0,
                    "marks_awarded": 0.0,
                    "message": "No code submitted.",
                    "results": [],
                }
            else:
                eval_res = evaluate_coding_question(code_text, lang, coding_prob, marks=q_marks, sample_only=False)

            if eval_res["auto_evaluated"]:
                awarded = float(eval_res["marks_awarded"] or 0.0)
                db.test_answers.update_one(
                    {"_id": ans["_id"]},
                    {
                        "$set": {
                            "is_auto_evaluated": 1,
                            "marks_awarded": awarded,
                            "max_marks": q_marks,
                            "code_output_json": json.dumps(eval_res),
                        }
                    },
                )
                auto_score += awarded
            else:
                needs_manual = True
                existing_mark = ans.get("marks_awarded")
                if existing_mark is not None:
                    manual_score += float(existing_mark)
                db.test_answers.update_one(
                    {"_id": ans["_id"]},
                    {
                        "$set": {
                            "is_auto_evaluated": 0,
                            "max_marks": q_marks,
                            "code_output_json": json.dumps(eval_res),
                        }
                    },
                )

        else:  # 'qa'
            needs_manual = True
            existing_mark = ans.get("marks_awarded")
            if existing_mark is not None:
                manual_score += float(existing_mark)
            db.test_answers.update_one(
                {"_id": ans["_id"]},
                {"$set": {"is_auto_evaluated": 0, "max_marks": q_marks}},
            )

    total_score = round(auto_score + manual_score, 2)
    db.test_attempts.update_one(
        {"_id": att_oid},
        {
            "$set": {
                "auto_score": round(auto_score, 2),
                "manual_score": round(manual_score, 2),
                "total_score": total_score,
                "max_marks": round(max_marks, 2),
            }
        },
    )
    return {
        "auto_score": round(auto_score, 2),
        "manual_score": round(manual_score, 2),
        "total_score": total_score,
        "max_marks": round(max_marks, 2),
        "needs_manual": needs_manual,
    }


def finalize_attempt(db, test_row, attempt_row, final_status=STATUS_SUBMITTED, reason="", answers_map=None):
    """Save final answers, run auto-evaluation, and close out an exam attempt."""
    from classroom_app.utils.mongo_helpers import to_object_id

    test_oid = to_object_id(test_row.get("_id") or test_row.get("id"))
    att_oid = to_object_id(attempt_row.get("_id") or attempt_row.get("id"))
    stu_oid = to_object_id(attempt_row.get("student_id"))

    if answers_map and isinstance(answers_map, dict):
        questions = list(db.test_questions.find({"test_id": test_oid}))
        q_by_id = {str(q["_id"]): q for q in questions}
        for qid_key, payload in answers_map.items():
            q_row = q_by_id.get(str(qid_key))
            if q_row and isinstance(payload, dict):
                save_answer_payload(db, att_oid, test_oid, stu_oid, q_row, payload)

    now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    rem = compute_attempt_remaining_seconds(test_row, attempt_row)

    update_fields = {
        "status": final_status,
        "ended_at": attempt_row.get("ended_at") or now_str,
        "time_remaining_seconds": rem,
        "fullscreen_active": 0,
    }
    if reason:
        update_fields["termination_reason"] = reason

    db.test_attempts.update_one({"_id": att_oid}, {"$set": update_fields})
    updated_attempt = db.test_attempts.find_one({"_id": att_oid})
    scores = evaluate_attempt_auto(db, test_row, updated_attempt)
    return scores


def finalize_expired_attempt_if_needed(db, test_row, attempt_row):
    """Auto-submit an active attempt on the backend if duration or deadline expired."""
    from classroom_app.utils.mongo_helpers import to_object_id

    if not attempt_row or attempt_row.get("status") != STATUS_ACTIVE:
        return attempt_row
    rem = compute_attempt_remaining_seconds(test_row, attempt_row)
    if rem <= 0:
        finalize_attempt(
            db,
            test_row,
            attempt_row,
            final_status=STATUS_SUBMITTED,
            reason="Auto-submitted when time limit or deadline elapsed.",
        )
        att_oid = to_object_id(attempt_row.get("_id") or attempt_row.get("id"))
        return db.test_attempts.find_one({"_id": att_oid})
    return attempt_row
