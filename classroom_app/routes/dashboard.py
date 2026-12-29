"""Landing, student dashboard, faculty dashboard, and unified resources routes."""

from datetime import date
from flask import flash, jsonify, redirect, render_template, request, session, url_for

from classroom_app.auth_utils import login_required
from classroom_app.database import get_db
from classroom_app.router import Router
from classroom_app.services.classroom_service import enrich_assignment_row
from classroom_app.services.dashboard_service import build_dashboard_context
from classroom_app.services.vclass_service import fetch_faculty_vclass_sessions
from utils.productivity_tracker import (
    calculate_productivity_score,
    dismiss_streak_broken_alert,
    evaluate_student_streak_state,
    get_faculty_activity_metrics,
    get_faculty_weekly_analytics,
    get_student_today_hours,
    get_weekly_stats,
    log_user_activity,
)
from utils.test_manager import STATUS_TERMINATED as TEST_STATUS_TERMINATED

router = Router("dashboard")


@router.route("/")
def index():
    if "user_id" in session:
        return redirect(url_for("dashboard"))
    return render_template("index.html")


@router.route("/dashboard")
@login_required
def dashboard():
    if session.get("user_type") == "faculty":
        return redirect(url_for("faculty_dashboard"))
    if request.args.get("vclass_removed") == "1":
        flash("You were removed from the V-Class after 5 face-detection warnings.", "danger")
    context = build_dashboard_context(session["user_id"], session.get("user_type"))
    return render_template("dashboard.html", is_faculty=False, **context)


@router.route("/faculty-dashboard")
@login_required
def faculty_dashboard():
    if session.get("user_type") != "faculty":
        return redirect(url_for("dashboard"))

    uid = session["user_id"]
    conn = get_db()
    today_str = date.today().strftime("%Y-%m-%d")

    classrooms = conn.execute(
        """SELECT c.id, c.class_name, c.class_code, c.created_at,
                  COUNT(DISTINCT cm.student_id) AS student_count
           FROM classrooms c
           LEFT JOIN classroom_members cm ON cm.classroom_id = c.id
           WHERE c.faculty_id = ?
           GROUP BY c.id
           ORDER BY c.created_at DESC""",
        (uid,),
    ).fetchall()

    student_count_row = conn.execute(
        """SELECT COUNT(DISTINCT cm.student_id) AS total
           FROM classrooms c
           JOIN classroom_members cm ON cm.classroom_id = c.id
           WHERE c.faculty_id = ?""",
        (uid,),
    ).fetchone()
    total_students = student_count_row["total"] if student_count_row else 0

    raw_assignments = conn.execute(
        """SELECT ca.id, ca.classroom_id, ca.student_id, ca.task_name, ca.subject, ca.deadline,
                  ca.instructions, ca.status, ca.borrowed, ca.started, ca.created_at, ca.attachment_name,
                  u.name AS student_name, c.class_name,
                  sub.id AS submission_id,
                  sub.submitted_at AS submission_time,
                  COALESCE(sub.status, '') AS submission_status,
                  COALESCE(sub.is_late, 0) AS submission_is_late,
                  COALESCE(sub.grade, '') AS submission_grade
           FROM classroom_assignments ca
           JOIN classrooms c ON c.id = ca.classroom_id
           JOIN users u ON u.id = ca.student_id
           LEFT JOIN classroom_submissions sub ON sub.assignment_id = ca.id AND sub.student_id = ca.student_id
           WHERE ca.faculty_id = ?
           ORDER BY COALESCE(sub.submitted_at, ca.created_at) DESC
           LIMIT 10""",
        (uid,),
    ).fetchall()
    assignments = [enrich_assignment_row(r) for r in raw_assignments]

    analytics = get_faculty_weekly_analytics(uid, conn)
    faculty_metrics = get_faculty_activity_metrics(uid, conn)
    engagement_score = faculty_metrics["engagement_score"]
    faculty_streak = faculty_metrics["faculty_streak"]
    faculty_today_hours = faculty_metrics["faculty_today_hours"]

    faculty_tests_count = conn.execute(
        "SELECT COUNT(*) AS c FROM tests WHERE faculty_id = ?",
        (uid,),
    ).fetchone()["c"]
    faculty_terminated_count = conn.execute(
        """SELECT COUNT(*) AS c
           FROM test_attempts a
           JOIN tests t ON t.id = a.test_id
           WHERE t.faculty_id = ? AND a.status = ?""",
        (uid, TEST_STATUS_TERMINATED),
    ).fetchone()["c"]

    vclass_sessions = fetch_faculty_vclass_sessions(conn, uid, limit=12)

    conn.close()

    return render_template(
        "faculty_dashboard.html",
        classrooms=classrooms,
        total_students=total_students,
        assignments=assignments,
        engagement_score=engagement_score,
        faculty_streak=faculty_streak,
        faculty_today_hours=faculty_today_hours,
        analytics=analytics,
        today_str=today_str,
        faculty_tests_count=faculty_tests_count,
        faculty_terminated_count=faculty_terminated_count,
        vclass_sessions=vclass_sessions,
    )


@router.route("/resources")
@login_required
def resources():
    uid = session["user_id"]
    user_type = session.get("user_type", "student")
    conn = get_db()

    if user_type == "faculty":
        study_materials = conn.execute(
            """SELECT r.id, r.classroom_id, r.title, r.description, r.resource_type,
                      r.file_path, r.file_name, r.file_size, r.file_mime, r.external_url,
                      r.created_at, c.class_name, u.name AS uploader_name
               FROM classroom_resources r
               JOIN classrooms c ON c.id = r.classroom_id
               JOIN users u ON u.id = r.uploader_id
               WHERE c.faculty_id = ?
               ORDER BY r.created_at DESC""",
            (uid,),
        ).fetchall()

        attachments = conn.execute(
            """SELECT ca.attachment_name, ca.attachment_path, ca.subject, ca.created_at, c.class_name
               FROM classroom_assignments ca
               JOIN classrooms c ON c.id = ca.classroom_id
               WHERE ca.faculty_id = ? AND ca.attachment_path != ''
               GROUP BY ca.attachment_path
               ORDER BY ca.created_at DESC""",
            (uid,),
        ).fetchall()
    else:
        study_materials = conn.execute(
            """SELECT r.id, r.classroom_id, r.title, r.description, r.resource_type,
                      r.file_path, r.file_name, r.file_size, r.file_mime, r.external_url,
                      r.created_at, c.class_name, u.name AS uploader_name
               FROM classroom_resources r
               JOIN classrooms c ON c.id = r.classroom_id
               JOIN classroom_members cm ON cm.classroom_id = c.id
               JOIN users u ON u.id = r.uploader_id
               WHERE cm.student_id = ?
               ORDER BY r.created_at DESC""",
            (uid,),
        ).fetchall()

        attachments = conn.execute(
            """SELECT ca.attachment_name, ca.attachment_path, ca.subject, ca.created_at, c.class_name
               FROM classroom_assignments ca
               JOIN classrooms c ON c.id = ca.classroom_id
               JOIN classroom_members cm ON cm.classroom_id = c.id
               WHERE cm.student_id = ? AND ca.attachment_path != ''
               GROUP BY ca.attachment_path
               ORDER BY ca.created_at DESC""",
            (uid,),
        ).fetchall()

    conn.close()
    return render_template("resources.html", attachments=attachments, study_materials=study_materials)


def _build_live_analytics_payload(uid: int, user_type: str, conn) -> dict:
    if user_type == "faculty":
        metrics = get_faculty_activity_metrics(uid, conn)
        analytics = get_faculty_weekly_analytics(uid, conn)
        return {
            "role": "faculty",
            "faculty_streak": metrics["faculty_streak"],
            "faculty_today_hours": metrics["faculty_today_hours"],
            "engagement_score": metrics["engagement_score"],
            "analytics": analytics,
        }
    streak_state = evaluate_student_streak_state(uid, conn, commit=True)
    return {
        "role": "student",
        "streak": streak_state["display_streak"],
        "streak_state": streak_state,
        "today_hours": get_student_today_hours(uid, conn),
        "productivity": calculate_productivity_score(uid, conn),
        "weekly_data": get_weekly_stats(uid, conn),
    }


@router.route("/api/analytics/summary")
@login_required
def api_analytics_summary():
    """Return live streak, daily hours, score, and 7-day graph data for the current user."""
    uid = session["user_id"]
    user_type = session.get("user_type", "student")
    conn = get_db()
    try:
        payload = _build_live_analytics_payload(uid, user_type, conn)
        return jsonify({"ok": True, **payload})
    finally:
        conn.close()


@router.route("/api/activity/log", methods=["POST"])
@login_required
def api_log_activity():
    """
    Universal activity ingestion endpoint for current and upcoming features.
    Accepts JSON or form fields and immediately returns updated analytics metrics.
    """
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        data = request.form.to_dict() if request.form else {}

    activity_type = (data.get("activity_type") or "").strip()
    if not activity_type:
        return jsonify({"ok": False, "error": "activity_type is required"}), 400

    title = (data.get("title") or "").strip()
    category = (data.get("category") or "learning").strip() or "learning"
    activity_date = (data.get("activity_date") or "").strip() or None
    try:
        duration_hours = float(data.get("duration_hours", 0.25))
    except (TypeError, ValueError):
        duration_hours = 0.25
    try:
        weight = float(data.get("weight", 1.0))
    except (TypeError, ValueError):
        weight = 1.0

    uid = session["user_id"]
    user_type = session.get("user_type", "student")
    conn = get_db()
    try:
        prev_streak_state = (
            evaluate_student_streak_state(uid, conn, commit=False)
            if user_type != "faculty"
            else None
        )
        recorded = log_user_activity(
            user_id=uid,
            activity_type=activity_type,
            conn=conn,
            role=user_type,
            category=category,
            title=title,
            duration_hours=duration_hours,
            weight=weight,
            activity_date=activity_date,
        )
        if recorded:
            conn.commit()
        payload = _build_live_analytics_payload(uid, user_type, conn)
        if (
            prev_streak_state
            and isinstance(payload.get("streak_state"), dict)
            and prev_streak_state.get("status") == "pending"
            and payload["streak_state"].get("status") == "active"
            and payload["streak_state"].get("display_streak", 0) > prev_streak_state.get("display_streak", 0)
        ):
            payload["streak_state"]["just_incremented"] = True
        return jsonify({"ok": True, "recorded": recorded, **payload}), 201
    finally:
        conn.close()


@router.route("/api/streak/dismiss-broken", methods=["POST"])
@login_required
def api_dismiss_streak_broken():
    """Acknowledge the one-time Streak Broken alert and clear streak_broken_alert in SQLite."""
    uid = session["user_id"]
    conn = get_db()
    try:
        ok = dismiss_streak_broken_alert(uid, conn)
        return jsonify({"ok": ok, "streak_broken_alert": 0})
    finally:
        conn.close()
