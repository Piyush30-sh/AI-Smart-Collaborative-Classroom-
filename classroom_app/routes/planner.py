"""Study planner, subjects, tasks, study sessions, data management, and analytics export routes."""

import io
import sqlite3
import zipfile
from collections import defaultdict
from datetime import date, datetime, timedelta

from flask import flash, jsonify, make_response, redirect, render_template, request, session, url_for

from ai_engine.schedule_generator import get_priority_breakdown
from classroom_app.auth_utils import login_required
from classroom_app.database import get_db, safe_get
from classroom_app.router import Router
from classroom_app.services.export_service import build_export_dataframe
from classroom_app.services.schedule_service import auto_reschedule_missed_sessions, regenerate_user_schedule

router = Router("planner")


def _build_planner_context(uid: int, active_tab: str = "planner") -> dict:
    """Build combined Planner (Schedule, Subjects & Tasks) template context."""
    conn = get_db()
    subs = conn.execute(
        "SELECT * FROM subjects WHERE user_id=? ORDER BY exam_date", (uid,)
    ).fetchall()
    schedules = conn.execute(
        "SELECT * FROM schedules WHERE user_id=? ORDER BY date", (uid,)
    ).fetchall()
    all_tasks = conn.execute(
        "SELECT * FROM tasks WHERE user_id=? ORDER BY deadline", (uid,)
    ).fetchall()
    subject_names = conn.execute(
        "SELECT DISTINCT subject_name FROM subjects WHERE user_id=?", (uid,)
    ).fetchall()
    conn.close()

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
            sum(float(r["study_hours"]) for r in day_rows if int(r["completed"]) == 1),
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
    uid = session["user_id"]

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

        conn = get_db()
        conn.execute(
            """INSERT INTO subjects
               (user_id, subject_name, difficulty, exam_date, required_hours, daily_hours)
               VALUES (?, ?, ?, ?, ?, ?)""",
            (uid, sname, diff, edate, req_hrs, day_hrs),
        )
        scheduled_sessions = regenerate_user_schedule(uid, conn)
        conn.commit()
        conn.close()
        flash(f'Subject "{sname}" added!', "success")
        flash(f"Schedule auto-updated with {scheduled_sessions} planned session(s).", "info")
        return redirect(url_for("planner", tab=target_tab))

    return render_template("planner.html", **_build_planner_context(uid, active_tab="subjects"))


@router.route("/subjects/delete/<int:sid>")
@login_required
def delete_subject(sid):
    conn = get_db()
    conn.execute(
        "DELETE FROM subjects WHERE id=? AND user_id=?", (sid, session["user_id"])
    )
    scheduled_sessions = regenerate_user_schedule(session["user_id"], conn)
    conn.commit()
    conn.close()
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
    uid = session["user_id"]
    conn = get_db()

    subs = conn.execute(
        "SELECT * FROM subjects WHERE user_id=? ORDER BY exam_date", (uid,)
    ).fetchall()
    schedules = conn.execute(
        "SELECT * FROM schedules WHERE user_id=? ORDER BY date", (uid,)
    ).fetchall()
    conn.close()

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
    conn = get_db()
    moved = auto_reschedule_missed_sessions(session["user_id"], conn)
    conn.commit()
    conn.close()

    if moved > 0:
        flash(f"📅 Rescheduled {moved} missed study session(s).", "success")
    else:
        flash("No missed sessions to reschedule.", "info")
    return redirect(url_for("planner"))


@router.route("/generate-schedule", methods=["POST"])
@login_required
def generate_schedule_route():
    uid = session["user_id"]
    conn = get_db()
    subs = conn.execute("SELECT * FROM subjects WHERE user_id=?", (uid,)).fetchall()

    if not subs:
        flash("Add at least one subject before generating a schedule.", "warning")
        conn.close()
        return redirect(url_for("planner", tab="subjects"))

    schedule_count = regenerate_user_schedule(uid, conn)
    conn.commit()
    conn.close()
    flash(f"✅ Schedule generated — {schedule_count} study sessions planned!", "success")
    return redirect(url_for("planner"))


@router.route("/schedule/toggle/<int:sid>", methods=["POST"])
@login_required
def toggle_schedule_status(sid):
    """Toggle a schedule session between Pending and Done."""
    uid = session["user_id"]
    conn = get_db()

    row = conn.execute(
        "SELECT completed, date FROM schedules WHERE id=? AND user_id=?", (sid, uid)
    ).fetchone()

    if row:
        new_state = 0 if int(row["completed"]) == 1 else 1
        if new_state == 1:
            try:
                session_date = datetime.strptime(row["date"], "%Y-%m-%d").date()
            except ValueError:
                session_date = date.today()

            if session_date > date.today():
                conn.close()
                flash("You can mark a session as done only on or after its scheduled date.", "warning")
                return redirect(request.referrer or url_for("planner"))

        conn.execute(
            "UPDATE schedules SET completed=? WHERE id=? AND user_id=?",
            (new_state, sid, uid),
        )
        conn.commit()
        flash("Schedule session updated.", "success")

    conn.close()
    return redirect(request.referrer or url_for("planner"))


@router.route("/schedule/time/<int:sid>", methods=["POST"])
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

    conn = get_db()
    try:
        conn.execute(
            "UPDATE schedules SET scheduled_time=? WHERE id=? AND user_id=?",
            (time_value or None, sid, session["user_id"]),
        )
        conn.commit()
        flash("Schedule time saved.", "success")
    except sqlite3.Error as e:
        conn.rollback()
        flash(f"Failed to save schedule time: {e}", "danger")
    finally:
        conn.close()

    return redirect(request.referrer or url_for("planner"))


@router.route("/tasks")
@login_required
def tasks():
    uid = session["user_id"]
    return render_template("planner.html", **_build_planner_context(uid, active_tab="tasks"))


@router.route("/tasks/add", methods=["POST"])
@login_required
def add_task():
    uid = session["user_id"]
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

    conn = get_db()
    try:
        conn.execute(
            "INSERT INTO tasks (user_id, task_name, subject, deadline, status) VALUES (?,?,?,?,'Pending')",
            (uid, tname, subject, deadline),
        )
        conn.commit()
        conn.close()
        flash("Task added!", "success")
        return redirect(url_for("planner", tab="tasks"))
    except sqlite3.Error as e:
        try:
            conn.rollback()
        except Exception:
            pass
        conn.close()
        flash(f"Failed to add task: {e}", "danger")
        return redirect(url_for("planner", tab="tasks"))


@router.route("/tasks/edit/<int:tid>", methods=["POST"])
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

    conn = get_db()
    try:
        conn.execute(
            "UPDATE tasks SET task_name=?, subject=?, deadline=? WHERE id=? AND user_id=?",
            (tname, subject, deadline, tid, session["user_id"]),
        )
        conn.commit()
        conn.close()
        flash("Task updated!", "success")
        return redirect(url_for("planner", tab="tasks"))
    except sqlite3.Error as e:
        try:
            conn.rollback()
        except Exception:
            pass
        conn.close()
        flash(f"Failed to update task: {e}", "danger")
        return redirect(url_for("planner", tab="tasks"))


@router.route("/tasks/delete/<int:tid>")
@login_required
def delete_task(tid):
    conn = get_db()
    try:
        conn.execute(
            "DELETE FROM tasks WHERE id=? AND user_id=?", (tid, session["user_id"])
        )
        conn.commit()
        conn.close()
        flash("Task deleted.", "info")
        return redirect(url_for("planner", tab="tasks"))
    except sqlite3.Error as e:
        try:
            conn.rollback()
        except Exception:
            pass
        conn.close()
        flash(f"Failed to delete task: {e}", "danger")
        return redirect(url_for("planner", tab="tasks"))


@router.route("/tasks/complete/<int:tid>")
@login_required
def complete_task(tid):
    conn = get_db()
    try:
        conn.execute(
            "UPDATE tasks SET status='Completed', completed_at=CURRENT_TIMESTAMP WHERE id=? AND user_id=?",
            (tid, session["user_id"]),
        )
        conn.commit()
        try:
            completed = conn.execute(
                "SELECT COUNT(*) AS c FROM tasks WHERE user_id=? AND status='Completed'",
                (session["user_id"],),
            ).fetchone()["c"]
            total = conn.execute(
                "SELECT COUNT(*) AS c FROM tasks WHERE user_id=?",
                (session["user_id"],),
            ).fetchone()["c"]
            pct = round(completed / total * 100, 1) if total and total > 0 else 0
            flash(f"🎉 Task completed! Productivity: {pct}% ({completed}/{total} tasks completed)", "success")
        except Exception:
            flash("🎉 Task completed! Great work!", "success")
        finally:
            conn.close()
        return redirect(url_for("planner", tab="tasks"))
    except sqlite3.Error as e:
        try:
            conn.rollback()
        except Exception:
            pass
        conn.close()
        flash(f"Failed to complete task: {e}", "danger")
        return redirect(url_for("planner", tab="tasks"))


@router.route("/manage-data")
@login_required
def manage_data():
    uid = session["user_id"]
    conn = get_db()

    counts = {
        "subjects": conn.execute("SELECT COUNT(*) AS c FROM subjects WHERE user_id=?", (uid,)).fetchone()["c"],
        "tasks": conn.execute("SELECT COUNT(*) AS c FROM tasks WHERE user_id=?", (uid,)).fetchone()["c"],
        "completed_tasks": conn.execute("SELECT COUNT(*) AS c FROM tasks WHERE user_id=? AND status='Completed'", (uid,)).fetchone()["c"],
        "study_sessions": conn.execute("SELECT COUNT(*) AS c FROM study_sessions WHERE user_id=?", (uid,)).fetchone()["c"],
        "schedules": conn.execute("SELECT COUNT(*) AS c FROM schedules WHERE user_id=?", (uid,)).fetchone()["c"],
    }

    conn.close()
    return render_template("manage_data.html", counts=counts)


@router.route("/manage-data/action", methods=["POST"])
@login_required
def manage_data_action():
    uid = session["user_id"]
    action = request.form.get("action", "").strip()
    confirm = request.form.get("confirm", "").strip().upper()

    action_queries = {
        "clear_completed_tasks": [
            ("DELETE FROM tasks WHERE user_id=? AND status='Completed'", (uid,)),
        ],
        "clear_tasks": [
            ("DELETE FROM tasks WHERE user_id=?", (uid,)),
        ],
        "clear_sessions": [
            ("DELETE FROM study_sessions WHERE user_id=?", (uid,)),
        ],
        "clear_schedules": [
            ("DELETE FROM schedules WHERE user_id=?", (uid,)),
        ],
        "clear_subjects": [
            ("DELETE FROM schedules WHERE user_id=?", (uid,)),
            ("DELETE FROM subjects WHERE user_id=?", (uid,)),
        ],
        "reset_all": [
            ("DELETE FROM schedules WHERE user_id=?", (uid,)),
            ("DELETE FROM study_sessions WHERE user_id=?", (uid,)),
            ("DELETE FROM tasks WHERE user_id=?", (uid,)),
            ("DELETE FROM subjects WHERE user_id=?", (uid,)),
        ],
    }

    if action not in action_queries:
        flash("Invalid data action.", "danger")
        return redirect(url_for("manage_data"))

    if action == "reset_all" and confirm != "DELETE":
        flash("Type DELETE to confirm full reset.", "warning")
        return redirect(url_for("manage_data"))

    conn = get_db()
    before = conn.total_changes
    for sql, params in action_queries[action]:
        conn.execute(sql, params)
    conn.commit()
    affected = conn.total_changes - before
    conn.close()

    action_names = {
        "clear_completed_tasks": "completed tasks",
        "clear_tasks": "all tasks",
        "clear_sessions": "study sessions",
        "clear_schedules": "study schedules",
        "clear_subjects": "subjects and schedules",
        "reset_all": "all study data",
    }
    flash(f"Deleted {affected} record(s) from {action_names[action]}.", "success")
    return redirect(url_for("manage_data"))


@router.route("/study-session/log", methods=["POST"])
@login_required
def log_study_session():
    data = request.get_json(silent=True) or {}
    uid = session["user_id"]
    subject = data.get("subject", "").strip()
    try:
        hours = float(data.get("hours", 0))
    except (TypeError, ValueError):
        return jsonify({"status": "error", "message": "Invalid hours value."}), 400
    today = date.today().strftime("%Y-%m-%d")

    if hours > 0 and subject:
        conn = get_db()
        conn.execute(
            "INSERT INTO study_sessions (user_id, subject, hours, date) VALUES (?,?,?,?)",
            (uid, subject, round(hours, 2), today),
        )

        scheduled = conn.execute(
            """SELECT id FROM schedules
               WHERE user_id=? AND subject=? AND date=? AND completed=0
               ORDER BY id LIMIT 1""",
            (uid, subject, today),
        ).fetchone()

        linked = False
        if scheduled:
            conn.execute(
                "UPDATE schedules SET completed=1 WHERE id=? AND user_id=?",
                (scheduled["id"], uid),
            )
            linked = True

        conn.commit()
        conn.close()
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
    uid = session["user_id"]
    conn = get_db()
    rows = conn.execute(
        "SELECT DISTINCT subject_name FROM subjects WHERE user_id=?", (uid,)
    ).fetchall()
    conn.close()
    return jsonify([r["subject_name"] for r in rows])


@router.route("/api/schedule-info")
@login_required
def schedule_info():
    """Return the next planned schedule row for a subject."""
    uid = session["user_id"]
    subject = request.args.get("subject", "").strip()

    if not subject:
        return jsonify({"status": "error", "message": "Missing subject."}), 400

    conn = get_db()
    row = conn.execute(
        """
        SELECT date, subject, study_hours, completed, scheduled_time
        FROM schedules
        WHERE user_id=? AND subject=?
        ORDER BY date ASC, CASE WHEN scheduled_time IS NULL OR scheduled_time='' THEN 1 ELSE 0 END, scheduled_time ASC, id ASC
        LIMIT 1
        """,
        (uid, subject),
    ).fetchone()
    conn.close()

    if not row:
        return jsonify({"status": "ok", "found": False})

    return jsonify({
        "status": "ok",
        "found": True,
        "date": row["date"],
        "subject": row["subject"],
        "study_hours": row["study_hours"],
        "completed": int(row["completed"] or 0),
        "scheduled_time": row["scheduled_time"] or "",
    })


@router.route("/analytics/export/backup/all")
@login_required
def export_backup_zip():
    """Download one ZIP containing all analytics CSV exports."""
    uid = session["user_id"]
    conn = get_db()

    datasets = [
        ("daily", "daily_hours.csv"),
        ("sessions", "study_sessions.csv"),
        ("tasks", "tasks.csv"),
        ("schedules", "schedules.csv"),
    ]

    zip_buffer = io.BytesIO()
    with zipfile.ZipFile(zip_buffer, mode="w", compression=zipfile.ZIP_DEFLATED) as zf:
        for dataset, filename in datasets:
            df = build_export_dataframe(uid, dataset, conn)
            zf.writestr(filename, df.to_csv(index=False))

    conn.close()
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

    conn = get_db()
    df = build_export_dataframe(uid, dataset, conn)
    conn.close()

    csv_data = df.to_csv(index=False)
    response = make_response(csv_data)
    response.headers["Content-Disposition"] = (
        f"attachment; filename={dataset}_user_{uid}_{date.today().strftime('%Y%m%d')}.csv"
    )
    response.mimetype = "text/csv"
    return response
