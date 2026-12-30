"""Study planner, subjects, tasks, study sessions, data management, and analytics export routes."""

import io
import zipfile
from collections import defaultdict
from datetime import date, datetime, timedelta

from flask import flash, jsonify, make_response, redirect, render_template, request, session, url_for
from pymongo.errors import PyMongoError

from ai_engine.schedule_generator import get_priority_breakdown
from classroom_app.auth_utils import login_required
from classroom_app.database import get_db, now_str, safe_get
from classroom_app.router import Router
from classroom_app.services.export_service import build_export_dataframe
from classroom_app.services.schedule_service import auto_reschedule_missed_sessions, regenerate_user_schedule
from classroom_app.utils.mongo_helpers import serialize_list, to_object_id

router = Router("planner")


def _build_planner_context(uid, active_tab: str = "planner") -> dict:
    """Build combined Planner (Schedule, Subjects & Tasks) template context."""
    user_oid = to_object_id(uid)
    db = get_db()
    subs = serialize_list(db.subjects.find({"user_id": user_oid}).sort("exam_date", 1)) if user_oid else []
    schedules = serialize_list(db.schedules.find({"user_id": user_oid}).sort("date", 1)) if user_oid else []
    all_tasks = serialize_list(db.tasks.find({"user_id": user_oid}).sort("deadline", 1)) if user_oid else []
    distinct_subs = sorted({s.get("subject_name", "") for s in subs if s.get("subject_name")})
    subject_names = [{"subject_name": s} for s in distinct_subs]

    subjects_data = [dict(s) for s in subs]
    schedule_rows = [dict(s) for s in schedules]

    scheduled_subjects = {row["subject"] for row in schedule_rows}
    schedule_table_rows = []

    for row in schedule_rows:
        row_copy = dict(row)
        row_copy["is_placeholder"] = False
        schedule_table_rows.append(row_copy)

    for sub in subjects_data:
        if sub["subject_name"] not in scheduled_subjects:
            schedule_table_rows.append({
                "id": None,
                "date": "",
                "subject": sub["subject_name"],
                "study_hours": 0,
                "completed": 0,
                "is_placeholder": True,
            })

    scheduled_part = [r for r in schedule_table_rows if not r["is_placeholder"]]
    placeholder_part = sorted(
        [r for r in schedule_table_rows if r["is_placeholder"]],
        key=lambda x: x["subject"].lower(),
    )
    schedule_table_rows = scheduled_part + placeholder_part
    schedule_unallocated_count = len(placeholder_part)

    priority_breakdown = get_priority_breakdown(subjects_data)

    allocated_by_subject = defaultdict(float)
    for row in schedule_rows:
        allocated_by_subject[row["subject"]] += float(row["study_hours"])

    subject_summary = []
    total_required = 0.0
    total_allocated = 0.0

    for sub in subjects_data:
        required_hours = round(float(sub["required_hours"]), 1)
        allocated_hours = round(float(allocated_by_subject.get(sub["subject_name"], 0.0)), 1)
        remaining_hours = round(max(required_hours - allocated_hours, 0.0), 1)

        try:
            days_left = (datetime.strptime(sub["exam_date"], "%Y-%m-%d").date() - date.today()).days
        except Exception:
            days_left = 0

        coverage_pct = round((allocated_hours / required_hours) * 100, 1) if required_hours > 0 else 0

        subject_summary.append({
            "subject": sub["subject_name"],
            "deadline": sub["exam_date"],
            "required_hours": required_hours,
            "allocated_hours": allocated_hours,
            "remaining_hours": remaining_hours,
            "daily_hours": round(float(sub["daily_hours"]), 1),
            "days_left": days_left,
            "coverage_pct": min(coverage_pct, 100.0),
        })

        total_required += required_hours
        total_allocated += allocated_hours

    subject_summary.sort(key=lambda x: x["deadline"])

    planner_productivity = {
        "dates": [],
        "planned": [],
        "completed": [],
        "completion_pct": [],
    }

    for i in range(6, -1, -1):
        d = (date.today() - timedelta(days=i)).strftime("%Y-%m-%d")
        day_rows = [r for r in schedule_rows if r["date"] == d]

        planned_hours = round(sum(float(r["study_hours"]) for r in day_rows), 2)
        completed_hours = round(
            sum(float(r["study_hours"]) for r in day_rows if int(r.get("completed") or 0) == 1),
            2,
        )
        completion_pct = round((completed_hours / planned_hours) * 100, 1) if planned_hours > 0 else 0

        planner_productivity["dates"].append(d)
        planner_productivity["planned"].append(planned_hours)
        planner_productivity["completed"].append(completed_hours)
        planner_productivity["completion_pct"].append(completion_pct)

    planner_metrics = {
        "total_required": round(total_required, 1),
        "total_allocated": round(total_allocated, 1),
        "coverage_pct": round((total_allocated / total_required) * 100, 1) if total_required > 0 else 0,
    }

    planner_subject_graph = {
        "labels": [row["subject"] for row in subject_summary],
        "required": [row["required_hours"] for row in subject_summary],
        "allocated": [row["allocated_hours"] for row in subject_summary],
    }

    today_str = date.today().strftime("%Y-%m-%d")
    if active_tab not in ("planner", "subjects", "tasks"):
        active_tab = "planner"

    return {
        "subjects": subs,
        "schedules": schedules,
        "tasks": all_tasks,
        "subject_names": subject_names,
        "schedule_table_rows": schedule_table_rows,
        "schedule_table_rows_today": [r for r in schedule_table_rows if (safe_get(r, "date") == today_str)],
        "schedule_table_rows_remaining": [r for r in schedule_table_rows if (safe_get(r, "date") != today_str)],
        "schedule_unallocated_count": schedule_unallocated_count,
        "priority_breakdown": priority_breakdown,
        "subject_summary": subject_summary,
        "planner_productivity": planner_productivity,
        "planner_metrics": planner_metrics,
        "planner_subject_graph": planner_subject_graph,
        "today": today_str,
        "today_str": today_str,
        "now_time": datetime.now().strftime("%H:%M"),
        "active_tab": active_tab,
    }


@router.route("/subjects", methods=["GET", "POST"])
@login_required
def subjects():
    uid = to_object_id(session["user_id"])

    if request.method == "POST":
        sname = request.form.get("subject_name", "").strip()
        diff = request.form.get("difficulty", "").strip()
        edate = request.form.get("exam_date", "").strip()
        req_raw = request.form.get("required_hours", "").strip()
        day_raw = request.form.get("daily_hours", "").strip()
        target_tab = request.form.get("next_tab", "subjects").strip()
        if target_tab not in ("planner", "subjects"):
            target_tab = "subjects"

        if not all([sname, diff, edate, req_raw, day_raw]):
            flash("Please fill all required subject fields.", "warning")
            return redirect(url_for("planner", tab=target_tab))

        if diff not in {"Easy", "Medium", "Hard"}:
            flash("Invalid difficulty selected.", "danger")
            return redirect(url_for("planner", tab=target_tab))

        try:
            req_hrs = float(req_raw)
            day_hrs = float(day_raw)
        except ValueError:
            flash("Please enter valid numeric hours.", "danger")
            return redirect(url_for("planner", tab=target_tab))

        if req_hrs <= 0 or day_hrs <= 0:
            flash("Study hours must be greater than 0.", "warning")
            return redirect(url_for("planner", tab=target_tab))

        try:
            exam_dt = datetime.strptime(edate, "%Y-%m-%d").date()
        except ValueError:
            flash("Please choose a valid exam date.", "danger")
            return redirect(url_for("planner", tab=target_tab))

        if exam_dt < date.today():
            flash("Exam date cannot be in the past.", "warning")
            return redirect(url_for("planner", tab=target_tab))

        days_left = max((exam_dt - date.today()).days, 1)
        min_daily_needed = req_hrs / days_left
        if day_hrs < min_daily_needed:
            day_hrs = round(min_daily_needed, 1)
            flash(
                f"Daily hours auto-adjusted to minimum {day_hrs}h/day based on total hours and exam date.",
                "info",
            )

        db = get_db()
        db.subjects.insert_one({
            "user_id": uid,
            "subject_name": sname,
            "difficulty": diff,
            "exam_date": edate,
            "required_hours": req_hrs,
            "daily_hours": day_hrs,
        })
        scheduled_sessions = regenerate_user_schedule(uid, db)
        flash(f'Subject "{sname}" added!', "success")
        flash(f"Schedule auto-updated with {scheduled_sessions} planned session(s).", "info")
        return redirect(url_for("planner", tab=target_tab))

    return render_template("planner.html", **_build_planner_context(uid, active_tab="subjects"))


@router.route("/subjects/delete/<sid>")
@login_required
def delete_subject(sid):
    uid = to_object_id(session["user_id"])
    s_oid = to_object_id(sid)
    db = get_db()
    if s_oid:
        db.subjects.delete_one({"_id": s_oid, "user_id": uid})
    scheduled_sessions = regenerate_user_schedule(uid, db)
    flash("Subject removed.", "info")
    flash(f"Schedule re-generated with {scheduled_sessions} session(s).", "info")
    return redirect(url_for("planner", tab="subjects"))


@router.route("/planner")
@login_required
def planner():
    uid = session["user_id"]
    active_tab = request.args.get("tab", "planner").strip().lower()
    return render_template("planner.html", **_build_planner_context(uid, active_tab=active_tab))


@router.route("/planner/remaining")
@login_required
def planner_remaining():
    uid = to_object_id(session["user_id"])
    db = get_db()

    subs = serialize_list(db.subjects.find({"user_id": uid}).sort("exam_date", 1))
    schedules = serialize_list(db.schedules.find({"user_id": uid}).sort("date", 1))

    subjects_data = [dict(s) for s in subs]
    schedule_rows = [dict(s) for s in schedules]

    scheduled_subjects = {row["subject"] for row in schedule_rows}
    schedule_table_rows = []
    for row in schedule_rows:
        row_copy = dict(row)
        row_copy["is_placeholder"] = False
        schedule_table_rows.append(row_copy)
    for sub in subjects_data:
        if sub["subject_name"] not in scheduled_subjects:
            schedule_table_rows.append({
                "id": None,
                "date": "",
                "subject": sub["subject_name"],
                "study_hours": 0,
                "completed": 0,
                "is_placeholder": True,
            })

    today_str = date.today().strftime("%Y-%m-%d")
    remaining_rows = [r for r in schedule_table_rows if safe_get(r, "date") != today_str]

    return render_template(
        "remaining_schedule.html",
        subjects=subs,
        schedules=schedules,
        remaining_rows=remaining_rows,
        today_str=today_str,
        now_time=datetime.now().strftime("%H:%M"),
    )


@router.route("/planner/reschedule-missed", methods=["POST"])
@login_required
def planner_reschedule_missed():
    """Manual trigger for missed-session auto-rescheduling."""
    db = get_db()
    moved = auto_reschedule_missed_sessions(session["user_id"], db)

    if moved > 0:
        flash(f"📅 Rescheduled {moved} missed study session(s).", "success")
    else:
        flash("No missed sessions to reschedule.", "info")
    return redirect(url_for("planner"))


@router.route("/generate-schedule", methods=["POST"])
@login_required
def generate_schedule_route():
    uid = to_object_id(session["user_id"])
    db = get_db()
    has_sub = db.subjects.find_one({"user_id": uid}, {"_id": 1})

    if not has_sub:
        flash("Add at least one subject before generating a schedule.", "warning")
        return redirect(url_for("planner", tab="subjects"))

    schedule_count = regenerate_user_schedule(uid, db)
    flash(f"✅ Schedule generated — {schedule_count} study sessions planned!", "success")
    return redirect(url_for("planner"))


@router.route("/schedule/toggle/<sid>", methods=["POST"])
@login_required
def toggle_schedule_status(sid):
    """Toggle a schedule session between Pending and Done."""
    uid = to_object_id(session["user_id"])
    s_oid = to_object_id(sid)
    db = get_db()

    row = db.schedules.find_one({"_id": s_oid, "user_id": uid}, {"completed": 1, "date": 1}) if s_oid else None

    if row:
        new_state = 0 if int(row.get("completed") or 0) == 1 else 1
        if new_state == 1:
            try:
                session_date = datetime.strptime(row["date"], "%Y-%m-%d").date()
            except ValueError:
                session_date = date.today()

            if session_date > date.today():
                flash("You can mark a session as done only on or after its scheduled date.", "warning")
                return redirect(request.referrer or url_for("planner"))

        db.schedules.update_one({"_id": s_oid, "user_id": uid}, {"$set": {"completed": new_state}})
        flash("Schedule session updated.", "success")

    return redirect(request.referrer or url_for("planner"))


@router.route("/schedule/time/<sid>", methods=["POST"])
@login_required
def update_schedule_time(sid):
    """Save a study time for one schedule row."""
    time_value = request.form.get("scheduled_time", "").strip()

    if time_value:
        try:
            datetime.strptime(time_value, "%H:%M")
        except ValueError:
            flash("Please enter a valid time in HH:MM format.", "warning")
            return redirect(request.referrer or url_for("planner"))

    uid = to_object_id(session["user_id"])
    s_oid = to_object_id(sid)
    db = get_db()
    try:
        if s_oid:
            db.schedules.update_one(
                {"_id": s_oid, "user_id": uid},
                {"$set": {"scheduled_time": time_value or None}},
            )
        flash("Schedule time saved.", "success")
    except PyMongoError as e:
        flash(f"Failed to save schedule time: {e}", "danger")

    return redirect(request.referrer or url_for("planner"))


@router.route("/tasks")
@login_required
def tasks():
    uid = session["user_id"]
    return render_template("planner.html", **_build_planner_context(uid, active_tab="tasks"))


@router.route("/tasks/add", methods=["POST"])
@login_required
def add_task():
    uid = to_object_id(session["user_id"])
    tname = request.form.get("task_name", "").strip()
    subject = request.form.get("subject", "").strip()
    deadline = request.form.get("deadline", "").strip()

    if not all([tname, subject, deadline]):
        flash("Please fill all required task fields.", "warning")
        return redirect(url_for("planner", tab="tasks"))

    try:
        deadline_dt = datetime.strptime(deadline, "%Y-%m-%d").date()
    except ValueError:
        flash("Please choose a valid deadline date.", "danger")
        return redirect(url_for("planner", tab="tasks"))

    if deadline_dt < date.today():
        flash("Deadline cannot be in the past.", "warning")
        return redirect(url_for("planner", tab="tasks"))

    db = get_db()
    try:
        db.tasks.insert_one({
            "user_id": uid,
            "task_name": tname,
            "subject": subject,
            "deadline": deadline,
            "status": "Pending",
            "attachment_path": "",
            "attachment_name": "",
            "attachment_mime": "",
            "completed_at": "",
            "created_at": now_str(),
        })
        flash("Task added!", "success")
        return redirect(url_for("planner", tab="tasks"))
    except PyMongoError as e:
        flash(f"Failed to add task: {e}", "danger")
        return redirect(url_for("planner", tab="tasks"))


@router.route("/tasks/edit/<tid>", methods=["POST"])
@login_required
def edit_task(tid):
    tname = request.form.get("task_name", "").strip()
    subject = request.form.get("subject", "").strip()
    deadline = request.form.get("deadline", "").strip()

    if not all([tname, subject, deadline]):
        flash("Please fill all required task fields.", "warning")
        return redirect(url_for("planner", tab="tasks"))

    try:
        deadline_dt = datetime.strptime(deadline, "%Y-%m-%d").date()
    except ValueError:
        flash("Please choose a valid deadline date.", "danger")
        return redirect(url_for("planner", tab="tasks"))

    if deadline_dt < date.today():
        flash("Deadline cannot be in the past.", "warning")
        return redirect(url_for("planner", tab="tasks"))

    uid = to_object_id(session["user_id"])
    t_oid = to_object_id(tid)
    db = get_db()
    try:
        if t_oid:
            db.tasks.update_one(
                {"_id": t_oid, "user_id": uid},
                {"$set": {"task_name": tname, "subject": subject, "deadline": deadline}},
            )
        flash("Task updated!", "success")
        return redirect(url_for("planner", tab="tasks"))
    except PyMongoError as e:
        flash(f"Failed to update task: {e}", "danger")
        return redirect(url_for("planner", tab="tasks"))


@router.route("/tasks/delete/<tid>")
@login_required
def delete_task(tid):
    uid = to_object_id(session["user_id"])
    t_oid = to_object_id(tid)
    db = get_db()
    try:
        if t_oid:
            db.tasks.delete_one({"_id": t_oid, "user_id": uid})
        flash("Task deleted.", "info")
        return redirect(url_for("planner", tab="tasks"))
    except PyMongoError as e:
        flash(f"Failed to delete task: {e}", "danger")
        return redirect(url_for("planner", tab="tasks"))


@router.route("/tasks/complete/<tid>")
@login_required
def complete_task(tid):
    uid = to_object_id(session["user_id"])
    t_oid = to_object_id(tid)
    db = get_db()
    try:
        if t_oid:
            db.tasks.update_one(
                {"_id": t_oid, "user_id": uid},
                {"$set": {"status": "Completed", "completed_at": now_str()}},
            )
        try:
            completed = db.tasks.count_documents({"user_id": uid, "status": "Completed"})
            total = db.tasks.count_documents({"user_id": uid})
            pct = round(completed / total * 100, 1) if total > 0 else 0
            flash(f"🎉 Task completed! Productivity: {pct}% ({completed}/{total} tasks completed)", "success")
        except Exception:
            flash("🎉 Task completed! Great work!", "success")
        return redirect(url_for("planner", tab="tasks"))
    except PyMongoError as e:
        flash(f"Failed to complete task: {e}", "danger")
        return redirect(url_for("planner", tab="tasks"))


@router.route("/study-session/log", methods=["POST"])
@login_required
def log_study_session():
    data = request.get_json(silent=True) or {}
    uid = to_object_id(session["user_id"])
    subject = data.get("subject", "").strip()
    try:
        hours = float(data.get("hours", 0))
    except (TypeError, ValueError):
        return jsonify({"status": "error", "message": "Invalid hours value."}), 400
    today = date.today().strftime("%Y-%m-%d")

    if hours > 0 and subject:
        db = get_db()
        db.study_sessions.insert_one({
            "user_id": uid,
            "subject": subject,
            "hours": round(hours, 2),
            "date": today,
        })

        scheduled = db.schedules.find_one(
            {"user_id": uid, "subject": subject, "date": today, "completed": {"$in": [0, False, None]}},
            sort=[("_id", 1)],
        )

        linked = False
        if scheduled:
            db.schedules.update_one(
                {"_id": scheduled["_id"], "user_id": uid},
                {"$set": {"completed": 1}},
            )
            linked = True

        return jsonify({
            "status": "ok",
            "message": f"Logged {hours:.2f}h for {subject}!",
            "linked_schedule": linked,
        })

    return jsonify({"status": "error", "message": "Invalid data."}), 400


@router.route("/api/subjects-list")
@login_required
def subjects_list():
    """Return a JSON list of subject names for the AI Study Planner timer dropdown."""
    uid = to_object_id(session["user_id"])
    db = get_db()
    names = sorted({
        s.get("subject_name")
        for s in db.subjects.find({"user_id": uid}, {"subject_name": 1})
        if s.get("subject_name")
    })
    return jsonify(names)


@router.route("/api/schedule-info")
@login_required
def schedule_info():
    """Return the next planned schedule row for a subject."""
    uid = to_object_id(session["user_id"])
    subject = request.args.get("subject", "").strip()

    if not subject:
        return jsonify({"status": "error", "message": "Missing subject."}), 400

    db = get_db()
    rows = list(db.schedules.find({"user_id": uid, "subject": subject}))
    if not rows:
        return jsonify({"status": "ok", "found": False})

    rows.sort(
        key=lambda r: (
            str(r.get("date") or ""),
            1 if not r.get("scheduled_time") else 0,
            str(r.get("scheduled_time") or ""),
            str(r["_id"]),
        )
    )
    row = rows[0]
    return jsonify({
        "status": "ok",
        "found": True,
        "date": row.get("date", ""),
        "subject": row.get("subject", ""),
        "study_hours": row.get("study_hours", 0),
        "completed": int(row.get("completed") or 0),
        "scheduled_time": row.get("scheduled_time") or "",
    })


@router.route("/analytics/export/backup/all")
@login_required
def export_backup_zip():
    """Download one ZIP containing all analytics CSV exports."""
    uid = session["user_id"]
    db = get_db()

    datasets = [
        ("daily", "daily_hours.csv"),
        ("sessions", "study_sessions.csv"),
        ("tasks", "tasks.csv"),
        ("schedules", "schedules.csv"),
    ]

    zip_buffer = io.BytesIO()
    with zipfile.ZipFile(zip_buffer, mode="w", compression=zipfile.ZIP_DEFLATED) as zf:
        for dataset, filename in datasets:
            df = build_export_dataframe(uid, dataset, db)
            zf.writestr(filename, df.to_csv(index=False))

    zip_buffer.seek(0)

    response = make_response(zip_buffer.getvalue())
    response.headers["Content-Disposition"] = (
        f"attachment; filename=backup_user_{uid}_{date.today().strftime('%Y%m%d')}.zip"
    )
    response.mimetype = "application/zip"
    return response


@router.route("/analytics/export/<string:dataset>")
@login_required
def export_analytics_csv(dataset):
    """Download analytics-related user data as CSV (sessions/tasks/schedules/daily)."""
    uid = session["user_id"]
    allowed = {"sessions", "tasks", "schedules", "daily"}
    if dataset not in allowed:
        return jsonify({"status": "error", "message": "Invalid dataset"}), 400

    db = get_db()
    df = build_export_dataframe(uid, dataset, db)

    csv_data = df.to_csv(index=False)
    response = make_response(csv_data)
    response.headers["Content-Disposition"] = (
        f"attachment; filename={dataset}_user_{uid}_{date.today().strftime('%Y%m%d')}.csv"
    )
    response.mimetype = "text/csv"
    return response
