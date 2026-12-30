"""
Utils — Productivity & Activity Tracker
=======================================
Centralized engine for computing student and faculty analytics graphs, streaks,
productivity/engagement scores, and daily activity hours across all features.
"""

from datetime import date, datetime, timedelta
from typing import Optional

from classroom_app.utils.mongo_helpers import to_object_id


def _parse_iso_dt(value) -> Optional[datetime]:
    if not value:
        return None
    if isinstance(value, datetime):
        return value
    raw = str(value).strip()
    if not raw:
        return None
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%d"):
        try:
            return datetime.strptime(raw[:19], fmt)
        except ValueError:
            continue
    try:
        return datetime.fromisoformat(raw[:19].replace(" ", "T"))
    except Exception:
        return None


def _duration_hours_between(start_val, end_val, min_hours: float = 0.25, max_hours: float = 4.0) -> float:
    """Compute bounded duration in hours between two timestamps."""
    s_dt = _parse_iso_dt(start_val)
    if not s_dt:
        return min_hours
    e_dt = _parse_iso_dt(end_val) or datetime.now()
    elapsed_h = max(0.0, (e_dt - s_dt).total_seconds() / 3600.0)
    return round(max(min_hours, min(elapsed_h, max_hours)), 2)


def _day_prefix(day_str: str) -> dict:
    return {"$regex": f"^{day_str}"}


def log_user_activity(
    user_id,
    activity_type: str,
    db=None,
    role: str = "student",
    category: str = "learning",
    title: str = "",
    duration_hours: float = 0.25,
    weight: float = 1.0,
    reference_table: str = "",
    reference_id=None,
    activity_date: Optional[str] = None,
    conn=None,
) -> bool:
    """Record an activity event into `user_activities`."""
    uid = to_object_id(user_id)
    if not uid or not activity_type:
        return False

    if db is None:
        db = conn
    if db is None:
        from classroom_app.database import get_db
        db = get_db()

    day_str = activity_date or date.today().strftime("%Y-%m-%d")
    now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    ref_oid = to_object_id(reference_id) if reference_id is not None else None
    ref_val = ref_oid if ref_oid is not None else reference_id

    try:
        if reference_table and ref_val is not None:
            exists = db.user_activities.find_one(
                {"user_id": uid, "reference_table": reference_table, "reference_id": ref_val},
                {"_id": 1},
            )
            if exists:
                return False

        db.user_activities.insert_one({
            "user_id": uid,
            "role": role or "student",
            "activity_type": activity_type,
            "category": category or "learning",
            "title": (title or "")[:200],
            "duration_hours": max(0.0, float(duration_hours or 0.0)),
            "weight": max(0.0, float(weight or 1.0)),
            "reference_table": reference_table or "",
            "reference_id": ref_val,
            "activity_date": day_str,
            "created_at": now_str,
        })
        if (role or "student").lower() != "faculty":
            try:
                evaluate_student_streak_state(uid, db, commit=True)
            except Exception:
                pass
        return True
    except Exception:
        return False


def _get_student_daily_activity_breakdown(user_id, db, day_str: str) -> dict:
    """Return study hours and learning activity equivalents for a student on one day."""
    uid = to_object_id(user_id)
    if not uid:
        return {
            "direct_study": 0.0, "activity_hours": 0.0, "total_hours": 0.0,
            "task_cnt": 0, "sub_cnt": 0, "quiz_cnt": 0, "test_cnt": 0,
            "vclass_cnt": 0, "notes_cnt": 0, "msg_cnt": 0, "custom_cnt": 0,
        }

    study_hours = sum(
        float(s.get("hours") or 0)
        for s in db.study_sessions.find({"user_id": uid, "date": day_str}, {"hours": 1})
    )
    completed_schedule_hours = sum(
        float(s.get("study_hours") or 0)
        for s in db.schedules.find({"user_id": uid, "date": day_str, "completed": 1}, {"study_hours": 1})
    )
    direct_study = max(study_hours, completed_schedule_hours)

    task_cnt = 0
    for t in db.tasks.find({"user_id": uid, "status": "Completed"}, {"completed_at": 1, "created_at": 1}):
        ts = str(t.get("completed_at") or t.get("created_at") or "")[:10]
        if ts == day_str:
            task_cnt += 1

    sub_cnt = db.classroom_submissions.count_documents({"student_id": uid, "submitted_at": _day_prefix(day_str)})
    submitted_aids = {
        s["assignment_id"]
        for s in db.classroom_submissions.find({"student_id": uid}, {"assignment_id": 1})
        if s.get("assignment_id")
    }
    ca_done_cnt = db.classroom_assignments.count_documents({
        "student_id": uid,
        "status": "Completed",
        "created_at": _day_prefix(day_str),
        **({"_id": {"$nin": list(submitted_aids)}} if submitted_aids else {}),
    })

    qa_cnt = db.quiz_attempts.count_documents({"user_id": uid, "created_at": _day_prefix(day_str)})
    qs_cnt = db.quiz_submissions.count_documents({"student_id": uid, "submitted_at": _day_prefix(day_str)})

    test_hours = 0.0
    test_cnt = 0
    for tr in db.test_attempts.find(
        {"student_id": uid, "status": {"$ne": "Upcoming"}},
        {"started_at": 1, "ended_at": 1, "enrolled_at": 1},
    ):
        ref_date = str(tr.get("ended_at") or tr.get("started_at") or tr.get("enrolled_at") or "")[:10]
        if ref_date == day_str:
            test_cnt += 1
            test_hours += _duration_hours_between(tr.get("started_at"), tr.get("ended_at"), min_hours=0.25, max_hours=4.0)

    vclass_hours = 0.0
    vclass_cnt = 0
    vc_atts = list(
        db.vclass_attendance.find(
            {"student_id": uid, "joined_at": _day_prefix(day_str)},
            {"session_id": 1, "joined_at": 1, "left_at": 1},
        )
    )
    if vc_atts:
        s_ids = list({a["session_id"] for a in vc_atts if a.get("session_id")})
        sess_map = {
            s["_id"]: s.get("ended_at")
            for s in db.vclass_sessions.find({"_id": {"$in": s_ids}}, {"ended_at": 1})
        }
        vclass_cnt = len(vc_atts)
        for vr in vc_atts:
            vclass_hours += _duration_hours_between(
                vr.get("joined_at"),
                vr.get("left_at") or sess_map.get(vr.get("session_id")),
                min_hours=0.25,
                max_hours=4.0,
            )

    notes_cnt = db.revision_notes.count_documents({"uploader_id": uid, "created_at": _day_prefix(day_str)})
    msg_cnt = db.classroom_messages.count_documents({"sender_id": uid, "created_at": _day_prefix(day_str)})
    msg_hours = min(0.5, msg_cnt * 0.1)

    custom_cnt = 0
    custom_hours = 0.0
    for ua in db.user_activities.find(
        {"user_id": uid, "activity_date": day_str, "reference_table": {"$in": ["", None]}},
        {"duration_hours": 1},
    ):
        custom_cnt += 1
        custom_hours += float(ua.get("duration_hours") or 0.0)

    activity_hours = (
        (task_cnt * 0.5)
        + ((sub_cnt + ca_done_cnt) * 0.5)
        + ((qa_cnt + qs_cnt) * 0.25)
        + test_hours
        + vclass_hours
        + (notes_cnt * 0.25)
        + msg_hours
        + custom_hours
    )

    total_hours = round(direct_study + activity_hours, 2)
    return {
        "direct_study": round(direct_study, 2),
        "activity_hours": round(activity_hours, 2),
        "total_hours": total_hours,
        "task_cnt": task_cnt,
        "sub_cnt": sub_cnt + ca_done_cnt,
        "quiz_cnt": qa_cnt + qs_cnt,
        "test_cnt": test_cnt,
        "vclass_cnt": vclass_cnt,
        "notes_cnt": notes_cnt,
        "msg_cnt": msg_cnt,
        "custom_cnt": custom_cnt,
    }


def get_student_today_hours(user_id, db) -> float:
    """Return total study + learning activity hours for the student today."""
    today_str = date.today().strftime("%Y-%m-%d")
    return _get_student_daily_activity_breakdown(user_id, db, today_str)["total_hours"]


def calculate_productivity_score(user_id, db) -> float:
    """Return a blended productivity score (0-100) for a student."""
    uid = to_object_id(user_id)
    if not uid:
        return 0.0

    today_str = date.today().strftime("%Y-%m-%d")
    breakdown = _get_student_daily_activity_breakdown(uid, db, today_str)
    daily_study_total = breakdown["total_hours"]

    planned_today = sum(
        float(s.get("study_hours") or 0)
        for s in db.schedules.find({"user_id": uid, "date": today_str}, {"study_hours": 1})
    )

    dl_row = db.users.find_one({"_id": uid}, {"daily_hours_allowed": 1})
    daily_target = float(dl_row["daily_hours_allowed"]) if dl_row and dl_row.get("daily_hours_allowed") else 4.0

    study_denominator = planned_today if planned_today > 0 else max(2.0, min(daily_target, 4.0))
    study_progress = min((daily_study_total / study_denominator) * 100.0, 100.0) if daily_study_total > 0 else 0.0

    total_tasks = db.tasks.count_documents({"user_id": uid})
    completed_tasks = db.tasks.count_documents({"user_id": uid, "status": "Completed"})
    ca_total = db.classroom_assignments.count_documents({"student_id": uid})
    ca_done = db.classroom_assignments.count_documents({"student_id": uid, "status": {"$in": ["Completed", "Submitted"]}})

    all_tasks_total = total_tasks + ca_total
    all_tasks_done = completed_tasks + ca_done
    task_progress = ((all_tasks_done / all_tasks_total) * 100.0) if all_tasks_total > 0 else 0.0

    quiz_count = (
        db.quiz_attempts.count_documents({"user_id": uid})
        + db.quiz_submissions.count_documents({"student_id": uid})
    )
    test_done_count = db.test_attempts.count_documents(
        {"student_id": uid, "status": {"$in": ["Submitted", "Evaluated", "Active"]}}
    )
    vclass_count = db.vclass_attendance.count_documents({"student_id": uid, "joined_at": {"$ne": None}})
    notes_count = db.revision_notes.count_documents({"uploader_id": uid})
    custom_count = db.user_activities.count_documents({"user_id": uid, "reference_table": {"$in": ["", None]}})

    assessment_progress = min(
        100.0,
        (quiz_count * 25.0) + (test_done_count * 35.0) + (vclass_count * 25.0) + (notes_count * 15.0) + (custom_count * 20.0),
    )

    has_tasks = all_tasks_total > 0
    has_assessments = (quiz_count + test_done_count + vclass_count + notes_count + custom_count) > 0

    if has_tasks and has_assessments:
        score = (study_progress * 0.45) + (task_progress * 0.30) + (assessment_progress * 0.25)
    elif has_tasks:
        score = (study_progress * 0.60) + (task_progress * 0.40)
    elif has_assessments:
        score = (study_progress * 0.55) + (assessment_progress * 0.45)
    else:
        score = study_progress

    return round(min(score, 100.0), 1)


def get_weekly_stats(user_id, db) -> dict:
    """Return 'dates' and 'hours' arrays for the last 7 days."""
    dates, hours = [], []
    for i in range(6, -1, -1):
        d = (date.today() - timedelta(days=i)).strftime("%Y-%m-%d")
        day_info = _get_student_daily_activity_breakdown(user_id, db, d)
        dates.append(d)
        hours.append(round(day_info["total_hours"], 2))
    return {"dates": dates, "hours": hours}


def get_student_activity_days(user_id, db) -> set[str]:
    """Collect all distinct YYYY-MM-DD dates where a student completed a qualifying learning activity."""
    uid = to_object_id(user_id)
    if not uid:
        return set()

    activity_days: set[str] = set()

    def _add(val):
        if val:
            s = str(val).strip()[:10]
            if len(s) == 10 and s[4] == "-":
                activity_days.add(s)

    for r in db.study_sessions.find({"user_id": uid}, {"date": 1}):
        _add(r.get("date"))
    for r in db.schedules.find({"user_id": uid, "completed": 1}, {"date": 1}):
        _add(r.get("date"))
    for r in db.tasks.find({"user_id": uid, "status": "Completed"}, {"completed_at": 1, "created_at": 1}):
        _add(r.get("completed_at") or r.get("created_at"))
    for r in db.classroom_submissions.find({"student_id": uid}, {"submitted_at": 1}):
        _add(r.get("submitted_at"))
    for r in db.classroom_assignments.find(
        {"student_id": uid, "status": {"$in": ["Completed", "Submitted", "Submitted Late", "Reviewed"]}},
        {"created_at": 1},
    ):
        _add(r.get("created_at"))
    for r in db.quiz_attempts.find({"user_id": uid}, {"created_at": 1}):
        _add(r.get("created_at"))
    for r in db.quiz_submissions.find({"student_id": uid}, {"submitted_at": 1}):
        _add(r.get("submitted_at"))
    for r in db.test_attempts.find(
        {"student_id": uid, "status": {"$ne": "Upcoming"}},
        {"ended_at": 1, "started_at": 1, "enrolled_at": 1},
    ):
        _add(r.get("ended_at") or r.get("started_at") or r.get("enrolled_at"))
    for r in db.vclass_attendance.find({"student_id": uid, "joined_at": {"$ne": None}}, {"joined_at": 1}):
        _add(r.get("joined_at"))
    for r in db.revision_notes.find({"uploader_id": uid}, {"created_at": 1}):
        _add(r.get("created_at"))
    for r in db.classroom_messages.find({"sender_id": uid}, {"created_at": 1}):
        _add(r.get("created_at"))
    for r in db.user_activities.find({"user_id": uid}, {"activity_date": 1}):
        _add(r.get("activity_date"))

    return activity_days


def _consecutive_run_ending(activity_days: set[str], end_day: date) -> int:
    streak = 0
    cursor = end_day
    while cursor.strftime("%Y-%m-%d") in activity_days:
        streak += 1
        cursor -= timedelta(days=1)
    return streak


def evaluate_student_streak_state(
    user_id,
    db,
    commit: bool = True,
    today_override: Optional[date] = None,
) -> dict:
    """Evaluate and persist a student's dynamic streak state against today's date."""
    uid = to_object_id(user_id)
    today_dt = today_override or date.today()
    yesterday_dt = today_dt - timedelta(days=1)
    today_str = today_dt.strftime("%Y-%m-%d")
    yesterday_str = yesterday_dt.strftime("%Y-%m-%d")

    row = (
        db.users.find_one(
            {"_id": uid},
            {
                "current_streak": 1,
                "longest_streak": 1,
                "last_activity_date": 1,
                "streak_broken_alert": 1,
                "previous_streak": 1,
            },
        )
        if uid
        else None
    )

    stored_current = int((row or {}).get("current_streak") or 0)
    stored_longest = int((row or {}).get("longest_streak") or 0)
    stored_last = str((row or {}).get("last_activity_date") or "")[:10]
    stored_broken_alert = int((row or {}).get("streak_broken_alert") or 0)
    stored_previous = int((row or {}).get("previous_streak") or 0)

    activity_days = get_student_activity_days(uid, db) if uid else set()
    today_done = today_str in activity_days
    yesterday_done = yesterday_str in activity_days

    valid_past_or_today = [d for d in activity_days if d <= today_str]
    actual_last_date = max(valid_past_or_today) if valid_past_or_today else ""

    run_today = _consecutive_run_ending(activity_days, today_dt) if today_done else 0
    run_yesterday = _consecutive_run_ending(activity_days, yesterday_dt) if yesterday_done else 0

    candidates = [d for d in (stored_last, actual_last_date) if d and d <= today_str]
    effective_last = max(candidates) if candidates else ""

    new_current = stored_current
    new_longest = stored_longest
    new_last = effective_last
    new_broken_alert = stored_broken_alert
    new_previous = stored_previous
    just_incremented = False

    if effective_last == today_str:
        if stored_last == yesterday_str:
            prev_base = max(stored_current, run_yesterday)
            new_current = max(prev_base + 1, run_today, 1)
            new_previous = prev_base
            just_incremented = True
            new_broken_alert = 0
        elif stored_last and stored_last < yesterday_str and stored_current > 0:
            new_previous = stored_current
            new_current = max(run_today, 1)
            new_broken_alert = 1
        else:
            new_current = max(stored_current, run_today, 1)
        new_last = today_str
        status = "active"

    elif effective_last == yesterday_str:
        new_current = max(stored_current, run_yesterday, 1)
        new_last = yesterday_str
        status = "pending"

    else:
        lost_count = 0
        if stored_current > 0 and stored_last and stored_last < yesterday_str:
            lost_count = stored_current
        elif not stored_last and actual_last_date and actual_last_date < yesterday_str:
            try:
                old_dt = date.fromisoformat(actual_last_date)
                lost_count = _consecutive_run_ending(activity_days, old_dt)
            except Exception:
                lost_count = 0

        if lost_count > 0:
            new_previous = lost_count
            new_current = 0
            new_broken_alert = 1
            new_last = actual_last_date or stored_last
        elif stored_current > 0 and not stored_last and not actual_last_date:
            new_previous = stored_current
            new_current = 0
            new_broken_alert = 1
        else:
            new_current = 0

        status = "broken" if new_broken_alert else "pending"

    if new_current > new_longest:
        new_longest = new_current

    if row is not None and (
        new_current != stored_current
        or new_longest != stored_longest
        or new_last != stored_last
        or new_broken_alert != stored_broken_alert
        or new_previous != stored_previous
    ):
        try:
            db.users.update_one(
                {"_id": uid},
                {
                    "$set": {
                        "current_streak": new_current,
                        "longest_streak": new_longest,
                        "last_activity_date": new_last,
                        "streak_broken_alert": new_broken_alert,
                        "previous_streak": new_previous,
                    }
                },
            )
        except Exception:
            pass

    return {
        "status": status,
        "display_streak": new_current,
        "current_streak": new_current,
        "longest_streak": new_longest,
        "last_activity_date": new_last,
        "next_streak": new_current + 1,
        "streak_broken": bool(new_broken_alert),
        "previous_streak": new_previous if new_broken_alert else 0,
        "just_incremented": just_incremented,
    }


def dismiss_streak_broken_alert(user_id, db) -> bool:
    """Acknowledge/dismiss the one-time Streak Broken alert for a student."""
    uid = to_object_id(user_id)
    if not uid:
        return False
    try:
        db.users.update_one({"_id": uid}, {"$set": {"streak_broken_alert": 0}})
        return True
    except Exception:
        return False


def get_study_streak(user_id, db) -> int:
    """Return the student's evaluated streak count."""
    return int(evaluate_student_streak_state(user_id, db, commit=True).get("display_streak", 0))


def get_motivational_message(productivity_score: float) -> str:
    """Return an encouraging message based on the student's score."""
    if productivity_score >= 80:
        return "🌟 Excellent work! You're crushing your goals!"
    if productivity_score >= 60:
        return "💪 Great progress! Keep up the momentum!"
    if productivity_score >= 40:
        return "📚 You're on the right track! Stay consistent!"
    if productivity_score > 0:
        return "🚀 Every step counts! Let's pick up the pace!"
    return "👋 Welcome! Start your learning journey today!"


def _faculty_day_counts(faculty_id, db, d_str: str) -> dict:
    """Count faculty teaching actions and student classroom activity on a single day."""
    f_oid = to_object_id(faculty_id)
    if not f_oid:
        return {
            "assignments": 0, "quizzes": 0, "tests_resources": 0,
            "vclass": 0, "faculty_hours": 0.0, "has_activity": False,
        }

    c_ids = [c["_id"] for c in db.classrooms.find({"faculty_id": f_oid}, {"_id": 1})]
    quiz_ids = [q["_id"] for q in db.quizzes.find({"faculty_id": f_oid}, {"_id": 1})]
    test_ids = [t["_id"] for t in db.tests.find({"faculty_id": f_oid}, {"_id": 1})]
    vc_ids = [v["_id"] for v in db.vclass_sessions.find({"faculty_id": f_oid}, {"_id": 1})]

    assign_keys = set()
    for a in db.classroom_assignments.find(
        {"faculty_id": f_oid, "created_at": _day_prefix(d_str)},
        {"classroom_id": 1, "task_name": 1, "deadline": 1},
    ):
        assign_keys.add((str(a.get("classroom_id")), a.get("task_name"), a.get("deadline")))
    assign_dispatched = len(assign_keys)

    sub_cnt = (
        db.classroom_submissions.count_documents({"classroom_id": {"$in": c_ids}, "submitted_at": _day_prefix(d_str)})
        if c_ids else 0
    )
    graded_cnt = (
        db.classroom_submissions.count_documents({"classroom_id": {"$in": c_ids}, "graded_at": _day_prefix(d_str)})
        if c_ids else 0
    )
    quiz_created = db.quizzes.count_documents({"faculty_id": f_oid, "created_at": _day_prefix(d_str)})
    qs_cnt = (
        db.quiz_submissions.count_documents({"quiz_id": {"$in": quiz_ids}, "submitted_at": _day_prefix(d_str)})
        if quiz_ids else 0
    )

    enrolled_sids = (
        list({m["student_id"] for m in db.classroom_members.find({"classroom_id": {"$in": c_ids}}, {"student_id": 1}) if m.get("student_id")})
        if c_ids else []
    )
    enrolled_qa_cnt = (
        db.quiz_attempts.count_documents({"user_id": {"$in": enrolled_sids}, "created_at": _day_prefix(d_str)})
        if enrolled_sids else 0
    )

    tests_created = db.tests.count_documents({"faculty_id": f_oid, "created_at": _day_prefix(d_str)})
    test_att_cnt = 0
    eval_cnt = 0
    if test_ids:
        for a in db.test_attempts.find(
            {"test_id": {"$in": test_ids}},
            {"status": 1, "ended_at": 1, "started_at": 1, "enrolled_at": 1, "evaluated_at": 1},
        ):
            if a.get("status") != "Upcoming":
                ref_d = str(a.get("ended_at") or a.get("started_at") or a.get("enrolled_at") or "")[:10]
                if ref_d == d_str:
                    test_att_cnt += 1
            if str(a.get("evaluated_at") or "")[:10] == d_str:
                eval_cnt += 1

    res_cnt = (
        db.classroom_resources.count_documents({"classroom_id": {"$in": c_ids}, "created_at": _day_prefix(d_str)})
        if c_ids else 0
    )
    notes_cnt = db.revision_notes.count_documents({"uploader_id": f_oid, "created_at": _day_prefix(d_str)})

    vc_rows = list(db.vclass_sessions.find({"faculty_id": f_oid, "started_at": _day_prefix(d_str)}, {"started_at": 1, "ended_at": 1}))
    vclass_cnt = len(vc_rows)
    vclass_hours = sum(
        _duration_hours_between(vr.get("started_at"), vr.get("ended_at"), min_hours=0.5, max_hours=4.0)
        for vr in vc_rows
    )
    vclass_att_cnt = (
        db.vclass_attendance.count_documents({"session_id": {"$in": vc_ids}, "joined_at": _day_prefix(d_str)})
        if vc_ids else 0
    )

    msg_cnt = db.classroom_messages.count_documents({"sender_id": f_oid, "created_at": _day_prefix(d_str)})
    msg_hours = min(0.5, msg_cnt * 0.1)

    study_hrs = sum(
        float(s.get("hours") or 0)
        for s in db.study_sessions.find({"user_id": f_oid, "date": d_str}, {"hours": 1})
    )

    custom_cnt = 0
    custom_hours = 0.0
    for ua in db.user_activities.find(
        {"user_id": f_oid, "activity_date": d_str, "reference_table": {"$in": ["", None]}},
        {"duration_hours": 1},
    ):
        custom_cnt += 1
        custom_hours += float(ua.get("duration_hours") or 0.0)

    assignments_total = assign_dispatched + sub_cnt
    quizzes_total = quiz_created + qs_cnt + enrolled_qa_cnt
    tests_resources_total = tests_created + test_att_cnt + res_cnt + notes_cnt + vclass_cnt + vclass_att_cnt + custom_cnt

    faculty_hours = round(
        study_hrs
        + (assign_dispatched * 0.5)
        + (quiz_created * 0.5)
        + (tests_created * 0.75)
        + ((res_cnt + notes_cnt) * 0.25)
        + ((eval_cnt + graded_cnt) * 0.25)
        + vclass_hours
        + msg_hours
        + custom_hours,
        2,
    )

    has_activity = (
        assignments_total > 0
        or quizzes_total > 0
        or tests_resources_total > 0
        or eval_cnt > 0
        or graded_cnt > 0
        or msg_cnt > 0
        or study_hrs > 0
    )

    return {
        "assignments": assignments_total,
        "quizzes": quizzes_total,
        "tests_resources": tests_resources_total,
        "vclass": vclass_cnt + vclass_att_cnt,
        "faculty_hours": faculty_hours,
        "has_activity": has_activity,
    }


def get_faculty_weekly_analytics(faculty_id, db) -> dict:
    """Return 7-day weekly analytics for the faculty dashboard."""
    dates, labels, display_dates = [], [], []
    assignments, quizzes, tests_resources, vclass_series = [], [], [], []

    today = date.today()
    for i in range(6, -1, -1):
        d_obj = today - timedelta(days=i)
        d_str = d_obj.strftime("%Y-%m-%d")
        dates.append(d_str)
        labels.append(d_obj.strftime("%a"))
        display_dates.append(d_obj.strftime("%b %d"))

        day_counts = _faculty_day_counts(faculty_id, db, d_str)
        assignments.append(day_counts["assignments"])
        quizzes.append(day_counts["quizzes"])
        tests_resources.append(day_counts["tests_resources"])
        vclass_series.append(day_counts["vclass"])

    return {
        "dates": dates,
        "labels": labels,
        "display_dates": display_dates,
        "assignments": assignments,
        "quizzes": quizzes,
        "tests_resources": tests_resources,
        "vclass": vclass_series,
        "total_assignments": sum(assignments),
        "total_quizzes": sum(quizzes),
        "total_tests_resources": sum(tests_resources),
        "total_vclass": sum(vclass_series),
    }


def get_faculty_activity_metrics(faculty_id, db) -> dict:
    """Compute faculty streak, today's activity hours, and overall productivity/engagement score."""
    f_oid = to_object_id(faculty_id)
    if not f_oid:
        return {"faculty_streak": 0, "faculty_today_hours": 0.0, "engagement_score": 0}

    today_str = date.today().strftime("%Y-%m-%d")
    today_counts = _faculty_day_counts(f_oid, db, today_str)

    streak = 0
    for offset in range(60):
        d_str = (date.today() - timedelta(days=offset)).strftime("%Y-%m-%d")
        day_info = _faculty_day_counts(f_oid, db, d_str)
        if day_info["has_activity"]:
            streak += 1
        else:
            break

    weekly = get_faculty_weekly_analytics(f_oid, db)
    weekly_actions = weekly["total_assignments"] + weekly["total_quizzes"] + weekly["total_tests_resources"]
    faculty_output_score = min(1.0, weekly_actions / 5.0) if weekly_actions > 0 else 0.0

    c_ids = [c["_id"] for c in db.classrooms.find({"faculty_id": f_oid}, {"_id": 1})]
    enrolled_sids = (
        {m["student_id"] for m in db.classroom_members.find({"classroom_id": {"$in": c_ids}}, {"student_id": 1}) if m.get("student_id")}
        if c_ids else set()
    )
    total_students = len(enrolled_sids)

    total_assigned = db.classroom_assignments.count_documents({"faculty_id": f_oid})
    if total_assigned > 0:
        completed_cnt = db.classroom_assignments.count_documents(
            {"faculty_id": f_oid, "status": {"$in": ["Completed", "Submitted"]}}
        )
        assign_rate = completed_cnt / total_assigned
    else:
        assign_rate = 0.0

    if total_students > 0:
        assign_ids = [a["_id"] for a in db.classroom_assignments.find({"faculty_id": f_oid}, {"_id": 1})]
        submitted_students = (
            len(db.classroom_submissions.distinct("student_id", {"assignment_id": {"$in": assign_ids}}))
            if assign_ids else 0
        )
        quiz_ids = [q["_id"] for q in db.quizzes.find({"faculty_id": f_oid}, {"_id": 1})]
        quiz_participants = (
            len(db.quiz_submissions.distinct("student_id", {"quiz_id": {"$in": quiz_ids}}))
            if quiz_ids else 0
        )
        test_ids = [t["_id"] for t in db.tests.find({"faculty_id": f_oid}, {"_id": 1})]
        test_participants = (
            len(db.test_attempts.distinct("student_id", {"test_id": {"$in": test_ids}, "status": {"$ne": "Upcoming"}}))
            if test_ids else 0
        )
        vc_ids = [v["_id"] for v in db.vclass_sessions.find({"faculty_id": f_oid}, {"_id": 1})]
        vclass_participants = (
            len(db.vclass_attendance.distinct("student_id", {"session_id": {"$in": vc_ids}, "joined_at": {"$ne": None}}))
            if vc_ids else 0
        )
        participation_rate = min(
            1.0,
            max(submitted_students, quiz_participants, test_participants, vclass_participants) / total_students,
        )
    else:
        participation_rate = 0.0

    raw_score = (faculty_output_score * 0.45) + (assign_rate * 0.25) + (participation_rate * 0.30)
    engagement_score = min(100, max(0, round(raw_score * 100)))

    return {
        "faculty_streak": streak,
        "faculty_today_hours": today_counts["faculty_hours"],
        "engagement_score": engagement_score,
    }
