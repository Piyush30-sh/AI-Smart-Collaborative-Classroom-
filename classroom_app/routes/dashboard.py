"""Landing, student dashboard, faculty dashboard, and unified resources routes."""

from datetime import date
from flask import flash, jsonify, redirect, render_template, request, session, url_for

from classroom_app.auth_utils import login_required
from classroom_app.database import get_db
from classroom_app.router import Router
from classroom_app.services.classroom_service import enrich_assignment_row
from classroom_app.services.dashboard_service import build_dashboard_context
from classroom_app.services.vclass_service import fetch_faculty_vclass_sessions
from classroom_app.utils.mongo_helpers import serialize_doc, to_object_id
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

    uid = to_object_id(session["user_id"])
    if not uid:
        return redirect(url_for("login"))

    db = get_db()
    today_str = date.today().strftime("%Y-%m-%d")

    raw_classes = list(db.classrooms.find({"faculty_id": uid}).sort("created_at", -1))
    classrooms = []
    enrolled_student_ids = set()
    class_map = {}
    for c in raw_classes:
        c_dict = serialize_doc(c)
        members = list(db.classroom_members.find({"classroom_id": c["_id"]}, {"student_id": 1}))
        c_dict["student_count"] = len({m["student_id"] for m in members if m.get("student_id")})
        for m in members:
            if m.get("student_id"):
                enrolled_student_ids.add(m["student_id"])
        classrooms.append(c_dict)
        class_map[c["_id"]] = c.get("class_name", "")

    total_students = len(enrolled_student_ids)

    raw_assigns = list(db.classroom_assignments.find({"faculty_id": uid}))
    a_ids = [a["_id"] for a in raw_assigns]
    subs_by_key = {
        (s["assignment_id"], s["student_id"]): s
        for s in db.classroom_submissions.find({"assignment_id": {"$in": a_ids}})
    } if a_ids else {}
    stu_ids = list({a["student_id"] for a in raw_assigns if a.get("student_id")})
    users_map = {u["_id"]: u.get("name", "") for u in db.users.find({"_id": {"$in": stu_ids}}, {"name": 1})} if stu_ids else {}

    enriched_rows = []
    for a in raw_assigns:
        sub = subs_by_key.get((a["_id"], a.get("student_id")))
        row_dict = {
            "id": str(a["_id"]),
            "classroom_id": str(a["classroom_id"]) if a.get("classroom_id") else "",
            "student_id": str(a["student_id"]) if a.get("student_id") else "",
            "task_name": a.get("task_name", ""),
            "subject": a.get("subject", ""),
            "deadline": a.get("deadline", ""),
            "instructions": a.get("instructions", ""),
            "status": a.get("status", ""),
            "borrowed": a.get("borrowed", 0),
            "started": a.get("started", 0),
            "created_at": a.get("created_at", ""),
            "attachment_name": a.get("attachment_name", ""),
            "student_name": users_map.get(a.get("student_id"), ""),
            "class_name": class_map.get(a.get("classroom_id"), ""),
            "submission_id": str(sub["_id"]) if sub else None,
            "submission_time": sub.get("submitted_at") if sub else None,
            "submission_status": (sub.get("status") or "") if sub else "",
            "submission_is_late": int(sub.get("is_late") or 0) if sub else 0,
            "submission_grade": (sub.get("grade") or "") if sub else "",
            "_sort_ts": str((sub.get("submitted_at") if sub else None) or a.get("created_at") or ""),
        }
        enriched_rows.append(row_dict)

    enriched_rows.sort(key=lambda r: r["_sort_ts"], reverse=True)
    assignments = [enrich_assignment_row(r) for r in enriched_rows[:10]]

    analytics = get_faculty_weekly_analytics(uid, db)
    faculty_metrics = get_faculty_activity_metrics(uid, db)
    engagement_score = faculty_metrics["engagement_score"]
    faculty_streak = faculty_metrics["faculty_streak"]
    faculty_today_hours = faculty_metrics["faculty_today_hours"]

    test_ids = [t["_id"] for t in db.tests.find({"faculty_id": uid}, {"_id": 1})]
    faculty_tests_count = len(test_ids)
    faculty_terminated_count = (
        db.test_attempts.count_documents({"test_id": {"$in": test_ids}, "status": TEST_STATUS_TERMINATED})
        if test_ids else 0
    )

    vclass_sessions = fetch_faculty_vclass_sessions(db, uid, limit=12)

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
    uid = to_object_id(session["user_id"])
    user_type = session.get("user_type", "student")
    db = get_db()

    if user_type == "faculty":
        classes = list(db.classrooms.find({"faculty_id": uid}, {"class_name": 1}))
    else:
        member_cids = [m["classroom_id"] for m in db.classroom_members.find({"student_id": uid}, {"classroom_id": 1})]
        classes = list(db.classrooms.find({"_id": {"$in": member_cids}}, {"class_name": 1})) if member_cids else []

    class_map = {c["_id"]: c.get("class_name", "") for c in classes}
    c_ids = list(class_map.keys())

    study_materials = []
    attachments = []
    if c_ids:
        res_docs = list(db.classroom_resources.find({"classroom_id": {"$in": c_ids}}).sort("created_at", -1))
        up_ids = list({r["uploader_id"] for r in res_docs if r.get("uploader_id")})
        up_map = {u["_id"]: u.get("name", "") for u in db.users.find({"_id": {"$in": up_ids}}, {"name": 1})} if up_ids else {}
        for r in res_docs:
            doc = serialize_doc(r)
            doc["class_name"] = class_map.get(r.get("classroom_id"), "")
            doc["uploader_name"] = up_map.get(r.get("uploader_id"), "")
            study_materials.append(doc)

        assign_query = {"classroom_id": {"$in": c_ids}, "attachment_path": {"$nin": ["", None]}}
        if user_type == "faculty":
            assign_query["faculty_id"] = uid
        seen_paths = set()
        for ca in db.classroom_assignments.find(assign_query).sort("created_at", -1):
            ap = ca.get("attachment_path", "")
            if ap and ap not in seen_paths:
                seen_paths.add(ap)
                attachments.append({
                    "attachment_name": ca.get("attachment_name", ""),
                    "attachment_path": ap,
                    "subject": ca.get("subject", ""),
                    "created_at": ca.get("created_at", ""),
                    "class_name": class_map.get(ca.get("classroom_id"), ""),
                })

    return render_template("resources.html", attachments=attachments, study_materials=study_materials)


def _build_live_analytics_payload(uid, user_type: str, db) -> dict:
    if user_type == "faculty":
        metrics = get_faculty_activity_metrics(uid, db)
        analytics = get_faculty_weekly_analytics(uid, db)
        return {
            "role": "faculty",
            "faculty_streak": metrics["faculty_streak"],
            "faculty_today_hours": metrics["faculty_today_hours"],
            "engagement_score": metrics["engagement_score"],
            "analytics": analytics,
        }
    streak_state = evaluate_student_streak_state(uid, db, commit=True)
    return {
        "role": "student",
        "streak": streak_state["display_streak"],
        "streak_state": streak_state,
        "today_hours": get_student_today_hours(uid, db),
        "productivity": calculate_productivity_score(uid, db),
        "weekly_data": get_weekly_stats(uid, db),
    }


@router.route("/api/analytics/summary")
@login_required
def api_analytics_summary():
    """Return live streak, daily hours, score, and 7-day graph data for the current user."""
    uid = session["user_id"]
    user_type = session.get("user_type", "student")
    db = get_db()
    payload = _build_live_analytics_payload(uid, user_type, db)
    return jsonify({"ok": True, **payload})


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
    db = get_db()
    prev_streak_state = (
        evaluate_student_streak_state(uid, db, commit=False)
        if user_type != "faculty"
        else None
    )
    recorded = log_user_activity(
        user_id=uid,
        activity_type=activity_type,
        db=db,
        role=user_type,
        category=category,
        title=title,
        duration_hours=duration_hours,
        weight=weight,
        activity_date=activity_date,
    )
    payload = _build_live_analytics_payload(uid, user_type, db)
    if (
        prev_streak_state
        and isinstance(payload.get("streak_state"), dict)
        and prev_streak_state.get("status") == "pending"
        and payload["streak_state"].get("status") == "active"
        and payload["streak_state"].get("display_streak", 0) > prev_streak_state.get("display_streak", 0)
    ):
        payload["streak_state"]["just_incremented"] = True
    return jsonify({"ok": True, "recorded": recorded, **payload}), 201


@router.route("/api/streak/dismiss-broken", methods=["POST"])
@login_required
def api_dismiss_streak_broken():
    """Acknowledge the one-time Streak Broken alert and clear streak_broken_alert."""
    uid = session["user_id"]
    db = get_db()
    ok = dismiss_streak_broken_alert(uid, db)
    return jsonify({"ok": ok, "streak_broken_alert": 0})
