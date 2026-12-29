"""
Utils — Productivity & Activity Tracker
=======================================
Centralized engine for computing student and faculty analytics graphs, streaks,
productivity/engagement scores, and daily activity hours across all features:
study sessions, AI schedules, personal tasks, classroom assignments/submissions,
practice & live quizzes, proctored tests, V-Class live sessions, revision notes,
classroom messaging, and any extensible `user_activities` logged by upcoming modules.
"""

from datetime import date, datetime, timedelta
from typing import Optional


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


def log_user_activity(
    user_id: int,
    activity_type: str,
    conn=None,
    role: str = "student",
    category: str = "learning",
    title: str = "",
    duration_hours: float = 0.25,
    weight: float = 1.0,
    reference_table: str = "",
    reference_id: Optional[int] = None,
    activity_date: Optional[str] = None,
) -> bool:
    """
    Record an activity event for any current or upcoming feature into `user_activities`.

    When `reference_table` and `reference_id` are supplied, duplicate entries for the
    same user/table/id are avoided automatically.
    """
    if not user_id or not activity_type:
        return False

    own_conn = conn is None
    if own_conn:
        from classroom_app.database import get_db
        conn = get_db()

    day_str = activity_date or date.today().strftime("%Y-%m-%d")
    now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")

    try:
        if reference_table and reference_id is not None:
            exists = conn.execute(
                """SELECT 1 FROM user_activities
                   WHERE user_id = ? AND reference_table = ? AND reference_id = ?""",
                (user_id, reference_table, reference_id),
            ).fetchone()
            if exists:
                return False

        conn.execute(
            """INSERT INTO user_activities (
                   user_id, role, activity_type, category, title,
                   duration_hours, weight, reference_table, reference_id,
                   activity_date, created_at
               ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                user_id,
                role or "student",
                activity_type,
                category or "learning",
                (title or "")[:200],
                max(0.0, float(duration_hours or 0.0)),
                max(0.0, float(weight or 1.0)),
                reference_table or "",
                reference_id,
                day_str,
                now_str,
            ),
        )
        if own_conn:
            conn.commit()
        if (role or "student").lower() != "faculty":
            try:
                evaluate_student_streak_state(user_id, conn, commit=own_conn)
            except Exception:
                pass
        return True
    except Exception:
        return False
    finally:
        if own_conn:
            conn.close()


def _get_student_daily_activity_breakdown(user_id: int, conn, day_str: str) -> dict:
    """Return study hours and learning activity equivalents for a student on one day."""
    study_hours = conn.execute(
        """
        SELECT COALESCE(SUM(hours), 0) AS t
        FROM study_sessions
        WHERE user_id = ? AND date = ?
        """,
        (user_id, day_str),
    ).fetchone()["t"]

    completed_schedule_hours = conn.execute(
        """
        SELECT COALESCE(SUM(study_hours), 0) AS t
        FROM schedules
        WHERE user_id = ? AND date = ? AND completed = 1
        """,
        (user_id, day_str),
    ).fetchone()["t"]

    direct_study = max(float(study_hours or 0), float(completed_schedule_hours or 0))

    # Completed personal tasks on day_str
    try:
        task_cnt = conn.execute(
            """
            SELECT COUNT(*) AS c
            FROM tasks
            WHERE user_id = ?
              AND status = 'Completed'
              AND date(COALESCE(NULLIF(completed_at, ''), created_at)) = ?
            """,
            (user_id, day_str),
        ).fetchone()["c"]
    except Exception:
        task_cnt = conn.execute(
            """
            SELECT COUNT(*) AS c
            FROM tasks
            WHERE user_id = ?
              AND status = 'Completed'
              AND date(created_at) = ?
            """,
            (user_id, day_str),
        ).fetchone()["c"]

    # Classroom assignment submissions on day_str
    try:
        sub_cnt = conn.execute(
            """
            SELECT COUNT(*) AS c
            FROM classroom_submissions
            WHERE student_id = ? AND date(submitted_at) = ?
            """,
            (user_id, day_str),
        ).fetchone()["c"]
    except Exception:
        sub_cnt = 0

    # Classroom assignments marked Completed directly without a separate submission row
    try:
        ca_done_cnt = conn.execute(
            """
            SELECT COUNT(*) AS c
            FROM classroom_assignments ca
            WHERE ca.student_id = ?
              AND ca.status = 'Completed'
              AND date(ca.created_at) = ?
              AND NOT EXISTS (
                  SELECT 1 FROM classroom_submissions cs
                  WHERE cs.assignment_id = ca.id AND cs.student_id = ca.student_id
              )
            """,
            (user_id, day_str),
        ).fetchone()["c"]
    except Exception:
        ca_done_cnt = 0

    # Practice quiz attempts & live quiz submissions on day_str
    try:
        qa_cnt = conn.execute(
            "SELECT COUNT(*) AS c FROM quiz_attempts WHERE user_id = ? AND date(created_at) = ?",
            (user_id, day_str),
        ).fetchone()["c"]
    except Exception:
        qa_cnt = 0

    try:
        qs_cnt = conn.execute(
            "SELECT COUNT(*) AS c FROM quiz_submissions WHERE student_id = ? AND date(submitted_at) = ?",
            (user_id, day_str),
        ).fetchone()["c"]
    except Exception:
        qs_cnt = 0

    # Proctored test attempts on day_str (actual duration, min 0.25h)
    test_hours = 0.0
    test_cnt = 0
    try:
        t_rows = conn.execute(
            """
            SELECT started_at, ended_at, status
            FROM test_attempts
            WHERE student_id = ?
              AND status != 'Upcoming'
              AND date(COALESCE(ended_at, started_at, enrolled_at)) = ?
            """,
            (user_id, day_str),
        ).fetchall()
        test_cnt = len(t_rows)
        for tr in t_rows:
            test_hours += _duration_hours_between(tr["started_at"], tr["ended_at"], min_hours=0.25, max_hours=4.0)
    except Exception:
        test_hours = 0.0
        test_cnt = 0

    # V-Class attendance sessions on day_str (actual duration, min 0.25h)
    vclass_hours = 0.0
    vclass_cnt = 0
    try:
        vc_rows = conn.execute(
            """
            SELECT va.joined_at, va.left_at, vs.ended_at
            FROM vclass_attendance va
            JOIN vclass_sessions vs ON vs.id = va.session_id
            WHERE va.student_id = ?
              AND va.joined_at IS NOT NULL
              AND date(va.joined_at) = ?
            """,
            (user_id, day_str),
        ).fetchall()
        vclass_cnt = len(vc_rows)
        for vr in vc_rows:
            vclass_hours += _duration_hours_between(
                vr["joined_at"],
                vr["left_at"] or vr["ended_at"],
                min_hours=0.25,
                max_hours=4.0,
            )
    except Exception:
        vclass_hours = 0.0
        vclass_cnt = 0

    # Revision notes created/uploaded on day_str
    try:
        notes_cnt = conn.execute(
            "SELECT COUNT(*) AS c FROM revision_notes WHERE uploader_id = ? AND date(created_at) = ?",
            (user_id, day_str),
        ).fetchone()["c"]
    except Exception:
        notes_cnt = 0

    # Classroom chat collaboration on day_str (capped modestly at 0.5h/day)
    try:
        msg_cnt = conn.execute(
            "SELECT COUNT(*) AS c FROM classroom_messages WHERE sender_id = ? AND date(created_at) = ?",
            (user_id, day_str),
        ).fetchone()["c"]
    except Exception:
        msg_cnt = 0
    msg_hours = min(0.5, int(msg_cnt or 0) * 0.1)

    # Extensible custom/upcoming feature activities (excluding rows linked to core tables above)
    custom_hours = 0.0
    custom_cnt = 0
    try:
        ua_row = conn.execute(
            """
            SELECT COUNT(*) AS cnt, COALESCE(SUM(duration_hours), 0) AS hrs
            FROM user_activities
            WHERE user_id = ?
              AND activity_date = ?
              AND COALESCE(reference_table, '') = ''
            """,
            (user_id, day_str),
        ).fetchone()
        custom_cnt = int(ua_row["cnt"] or 0)
        custom_hours = float(ua_row["hrs"] or 0.0)
    except Exception:
        custom_hours = 0.0
        custom_cnt = 0

    activity_hours = (
        (int(task_cnt or 0) * 0.5)
        + ((int(sub_cnt or 0) + int(ca_done_cnt or 0)) * 0.5)
        + ((int(qa_cnt or 0) + int(qs_cnt or 0)) * 0.25)
        + test_hours
        + vclass_hours
        + (int(notes_cnt or 0) * 0.25)
        + msg_hours
        + custom_hours
    )

    total_hours = round(direct_study + activity_hours, 2)
    return {
        "direct_study": round(direct_study, 2),
        "activity_hours": round(activity_hours, 2),
        "total_hours": total_hours,
        "task_cnt": int(task_cnt or 0),
        "sub_cnt": int(sub_cnt or 0) + int(ca_done_cnt or 0),
        "quiz_cnt": int(qa_cnt or 0) + int(qs_cnt or 0),
        "test_cnt": test_cnt,
        "vclass_cnt": vclass_cnt,
        "notes_cnt": int(notes_cnt or 0),
        "msg_cnt": int(msg_cnt or 0),
        "custom_cnt": custom_cnt,
    }


def get_student_today_hours(user_id: int, conn) -> float:
    """Return total study + learning activity hours for the student today."""
    today_str = date.today().strftime("%Y-%m-%d")
    return _get_student_daily_activity_breakdown(user_id, conn, today_str)["total_hours"]


def calculate_productivity_score(user_id: int, conn) -> float:
    """
    Return a blended productivity score (0-100) reflecting study hours,
    personal tasks, classroom assignments, quizzes, tests, V-Class, notes,
    and extensible user_activities.
    """
    today_str = date.today().strftime("%Y-%m-%d")
    breakdown = _get_student_daily_activity_breakdown(user_id, conn, today_str)
    daily_study_total = breakdown["total_hours"]

    planned_today = float(
        conn.execute(
            """
            SELECT COALESCE(SUM(study_hours), 0) AS t
            FROM schedules
            WHERE user_id = ? AND date = ?
            """,
            (user_id, today_str),
        ).fetchone()["t"]
        or 0
    )

    try:
        dl_row = conn.execute(
            "SELECT daily_hours_allowed FROM users WHERE id = ?",
            (user_id,),
        ).fetchone()
        daily_target = float(dl_row["daily_hours_allowed"]) if dl_row and dl_row["daily_hours_allowed"] else 4.0
    except Exception:
        daily_target = 4.0

    study_denominator = planned_today if planned_today > 0 else max(2.0, min(daily_target, 4.0))
    study_progress = min((daily_study_total / study_denominator) * 100.0, 100.0) if daily_study_total > 0 else 0.0

    total_tasks = int(conn.execute("SELECT COUNT(*) AS c FROM tasks WHERE user_id = ?", (user_id,)).fetchone()["c"] or 0)
    completed_tasks = int(
        conn.execute("SELECT COUNT(*) AS c FROM tasks WHERE user_id = ? AND status = 'Completed'", (user_id,)).fetchone()["c"]
        or 0
    )
    try:
        ca_total = int(
            conn.execute("SELECT COUNT(*) AS c FROM classroom_assignments WHERE student_id = ?", (user_id,)).fetchone()["c"]
            or 0
        )
        ca_done = int(
            conn.execute(
                "SELECT COUNT(*) AS c FROM classroom_assignments WHERE student_id = ? AND status IN ('Completed', 'Submitted')",
                (user_id,),
            ).fetchone()["c"]
            or 0
        )
    except Exception:
        ca_total, ca_done = 0, 0

    all_tasks_total = total_tasks + ca_total
    all_tasks_done = completed_tasks + ca_done
    task_progress = ((all_tasks_done / all_tasks_total) * 100.0) if all_tasks_total > 0 else 0.0

    try:
        quiz_count = int(
            conn.execute("SELECT COUNT(*) AS c FROM quiz_attempts WHERE user_id = ?", (user_id,)).fetchone()["c"] or 0
        ) + int(
            conn.execute("SELECT COUNT(*) AS c FROM quiz_submissions WHERE student_id = ?", (user_id,)).fetchone()["c"] or 0
        )
    except Exception:
        quiz_count = 0

    try:
        test_done_count = int(
            conn.execute(
                "SELECT COUNT(*) AS c FROM test_attempts WHERE student_id = ? AND status IN ('Submitted', 'Evaluated', 'Active')",
                (user_id,),
            ).fetchone()["c"]
            or 0
        )
    except Exception:
        test_done_count = 0

    try:
        vclass_count = int(
            conn.execute(
                "SELECT COUNT(*) AS c FROM vclass_attendance WHERE student_id = ? AND joined_at IS NOT NULL",
                (user_id,),
            ).fetchone()["c"]
            or 0
        )
    except Exception:
        vclass_count = 0

    try:
        notes_count = int(
            conn.execute("SELECT COUNT(*) AS c FROM revision_notes WHERE uploader_id = ?", (user_id,)).fetchone()["c"] or 0
        )
    except Exception:
        notes_count = 0

    try:
        custom_count = int(
            conn.execute(
                "SELECT COUNT(*) AS c FROM user_activities WHERE user_id = ? AND COALESCE(reference_table, '') = ''",
                (user_id,),
            ).fetchone()["c"]
            or 0
        )
    except Exception:
        custom_count = 0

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


def get_weekly_stats(user_id: int, conn) -> dict:
    """
    Return dicts with 'dates' and 'hours' arrays for the last 7 days,
    combining all student study & collaborative learning activities.
    """
    dates, hours = [], []
    for i in range(6, -1, -1):
        d = (date.today() - timedelta(days=i)).strftime("%Y-%m-%d")
        day_info = _get_student_daily_activity_breakdown(user_id, conn, d)
        dates.append(d)
        hours.append(round(day_info["total_hours"], 2))

    return {"dates": dates, "hours": hours}


def get_student_activity_days(user_id: int, conn) -> set[str]:
    """
    Collect all distinct YYYY-MM-DD dates where a student completed a qualifying
    learning activity across all platform modules and extensible user_activities.
    """
    activity_days: set[str] = set()
    queries = [
        ("SELECT DISTINCT date AS d FROM study_sessions WHERE user_id = ?", (user_id,)),
        ("SELECT DISTINCT date AS d FROM schedules WHERE user_id = ? AND completed = 1", (user_id,)),
        (
            "SELECT DISTINCT date(COALESCE(NULLIF(completed_at, ''), created_at)) AS d FROM tasks WHERE user_id = ? AND status = 'Completed'",
            (user_id,),
        ),
        ("SELECT DISTINCT date(submitted_at) AS d FROM classroom_submissions WHERE student_id = ?", (user_id,)),
        (
            "SELECT DISTINCT date(created_at) AS d FROM classroom_assignments WHERE student_id = ? AND status IN ('Completed', 'Submitted', 'Submitted Late', 'Reviewed')",
            (user_id,),
        ),
        ("SELECT DISTINCT date(created_at) AS d FROM quiz_attempts WHERE user_id = ?", (user_id,)),
        ("SELECT DISTINCT date(submitted_at) AS d FROM quiz_submissions WHERE student_id = ?", (user_id,)),
        (
            "SELECT DISTINCT date(COALESCE(ended_at, started_at, enrolled_at)) AS d FROM test_attempts WHERE student_id = ? AND status != 'Upcoming'",
            (user_id,),
        ),
        (
            "SELECT DISTINCT date(joined_at) AS d FROM vclass_attendance WHERE student_id = ? AND joined_at IS NOT NULL",
            (user_id,),
        ),
        ("SELECT DISTINCT date(created_at) AS d FROM revision_notes WHERE uploader_id = ?", (user_id,)),
        ("SELECT DISTINCT date(created_at) AS d FROM classroom_messages WHERE sender_id = ?", (user_id,)),
        ("SELECT DISTINCT activity_date AS d FROM user_activities WHERE user_id = ?", (user_id,)),
    ]

    for sql, params in queries:
        try:
            for row in conn.execute(sql, params).fetchall():
                if row["d"]:
                    activity_days.add(str(row["d"])[:10])
        except Exception:
            continue
    return activity_days


def _consecutive_run_ending(activity_days: set[str], end_day: date) -> int:
    streak = 0
    cursor = end_day
    while cursor.strftime("%Y-%m-%d") in activity_days:
        streak += 1
        cursor -= timedelta(days=1)
    return streak


def evaluate_student_streak_state(
    user_id: int,
    conn,
    commit: bool = True,
    today_override: Optional[date] = None,
) -> dict:
    """
    Evaluate and persist a student's dynamic streak state against today's date:
      - status='active':  last_activity_date == today (today's activity done)
      - status='pending': last_activity_date == yesterday (alive, waiting for 1 activity today)
      - streak_broken:    missed >= 1 full day when streak > 0 (saved to previous_streak,
                          reset to 0 or 1 if active today, alert flag set once until dismissed)
    """
    today_dt = today_override or date.today()
    yesterday_dt = today_dt - timedelta(days=1)
    today_str = today_dt.strftime("%Y-%m-%d")
    yesterday_str = yesterday_dt.strftime("%Y-%m-%d")

    row = None
    try:
        row = conn.execute(
            """SELECT current_streak, longest_streak, last_activity_date,
                      streak_broken_alert, previous_streak
               FROM users WHERE id = ?""",
            (user_id,),
        ).fetchone()
    except Exception:
        row = None

    stored_current = int(row["current_streak"] or 0) if row and "current_streak" in row.keys() else 0
    stored_longest = int(row["longest_streak"] or 0) if row and "longest_streak" in row.keys() else 0
    stored_last = str(row["last_activity_date"] or "")[:10] if row and "last_activity_date" in row.keys() else ""
    stored_broken_alert = int(row["streak_broken_alert"] or 0) if row and "streak_broken_alert" in row.keys() else 0
    stored_previous = int(row["previous_streak"] or 0) if row and "previous_streak" in row.keys() else 0

    activity_days = get_student_activity_days(user_id, conn)
    today_done = today_str in activity_days
    yesterday_done = yesterday_str in activity_days

    valid_past_or_today = [d for d in activity_days if d <= today_str]
    actual_last_date = max(valid_past_or_today) if valid_past_or_today else ""

    run_today = _consecutive_run_ending(activity_days, today_dt) if today_done else 0
    run_yesterday = _consecutive_run_ending(activity_days, yesterday_dt) if yesterday_done else 0

    # Determine effective last activity date (ignoring corrupted future dates if any)
    candidates = [d for d in (stored_last, actual_last_date) if d and d <= today_str]
    effective_last = max(candidates) if candidates else ""

    new_current = stored_current
    new_longest = stored_longest
    new_last = effective_last
    new_broken_alert = stored_broken_alert
    new_previous = stored_previous
    just_incremented = False

    if effective_last == today_str:
        # Activity recorded today -> streak is Active!
        if stored_last == yesterday_str:
            # Transitioned Pending (yesterday) -> Active (today)!
            prev_base = max(stored_current, run_yesterday)
            new_current = max(prev_base + 1, run_today, 1)
            new_previous = prev_base
            just_incremented = True
            new_broken_alert = 0
        elif stored_last and stored_last < yesterday_str and stored_current > 0:
            # Previous stored streak broke before today, and user started fresh today
            new_previous = stored_current
            new_current = max(run_today, 1)
            new_broken_alert = 1
        else:
            new_current = max(stored_current, run_today, 1)
        new_last = today_str
        status = "active"

    elif effective_last == yesterday_str:
        # Yesterday was active, today is still pending
        new_current = max(stored_current, run_yesterday, 1)
        new_last = yesterday_str
        status = "pending"

    else:
        # Neither today nor yesterday was active (gap >= 1 full day, or brand new user)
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
            # Manually seeded current_streak without last_activity_date
            new_previous = stored_current
            new_current = 0
            new_broken_alert = 1
        else:
            new_current = 0

        status = "broken" if new_broken_alert else "pending"

    if new_current > new_longest:
        new_longest = new_current

    # Persist state back to users table when present
    if row is not None and (
        new_current != stored_current
        or new_longest != stored_longest
        or new_last != stored_last
        or new_broken_alert != stored_broken_alert
        or new_previous != stored_previous
    ):
        try:
            conn.execute(
                """UPDATE users
                   SET current_streak = ?,
                       longest_streak = ?,
                       last_activity_date = ?,
                       streak_broken_alert = ?,
                       previous_streak = ?
                   WHERE id = ?""",
                (new_current, new_longest, new_last, new_broken_alert, new_previous, user_id),
            )
            if commit:
                conn.commit()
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


def dismiss_streak_broken_alert(user_id: int, conn) -> bool:
    """Acknowledge/dismiss the one-time Streak Broken alert for a student."""
    try:
        conn.execute(
            "UPDATE users SET streak_broken_alert = 0 WHERE id = ?",
            (user_id,),
        )
        conn.commit()
        return True
    except Exception:
        return False


def get_study_streak(user_id: int, conn) -> int:
    """
    Return the student's evaluated streak count (keeps pending yesterday streak visible
    until today's deadline passes, and resets when missed).
    """
    return int(evaluate_student_streak_state(user_id, conn, commit=True).get("display_streak", 0))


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


def _faculty_day_counts(faculty_id: int, conn, d_str: str) -> dict:
    """Count faculty teaching actions and student classroom activity on a single day."""
    try:
        assign_dispatched = int(
            conn.execute(
                """
                SELECT COUNT(DISTINCT classroom_id || '|' || task_name || '|' || deadline) AS cnt
                FROM classroom_assignments
                WHERE faculty_id = ? AND date(created_at) = ?
                """,
                (faculty_id, d_str),
            ).fetchone()["cnt"]
            or 0
        )
    except Exception:
        assign_dispatched = 0

    try:
        sub_cnt = int(
            conn.execute(
                """
                SELECT COUNT(DISTINCT sub.id) AS cnt
                FROM classroom_submissions sub
                JOIN classrooms c ON c.id = sub.classroom_id
                WHERE c.faculty_id = ? AND date(sub.submitted_at) = ?
                """,
                (faculty_id, d_str),
            ).fetchone()["cnt"]
            or 0
        )
    except Exception:
        sub_cnt = 0

    try:
        graded_cnt = int(
            conn.execute(
                """
                SELECT COUNT(DISTINCT sub.id) AS cnt
                FROM classroom_submissions sub
                JOIN classrooms c ON c.id = sub.classroom_id
                WHERE c.faculty_id = ? AND sub.graded_at IS NOT NULL AND date(sub.graded_at) = ?
                """,
                (faculty_id, d_str),
            ).fetchone()["cnt"]
            or 0
        )
    except Exception:
        graded_cnt = 0

    try:
        quiz_created = int(
            conn.execute(
                "SELECT COUNT(*) AS cnt FROM quizzes WHERE faculty_id = ? AND date(created_at) = ?",
                (faculty_id, d_str),
            ).fetchone()["cnt"]
            or 0
        )
    except Exception:
        quiz_created = 0

    try:
        qs_cnt = int(
            conn.execute(
                """
                SELECT COUNT(DISTINCT qs.id) AS cnt
                FROM quiz_submissions qs
                JOIN quizzes q ON q.id = qs.quiz_id
                WHERE q.faculty_id = ? AND date(qs.submitted_at) = ?
                """,
                (faculty_id, d_str),
            ).fetchone()["cnt"]
            or 0
        )
    except Exception:
        qs_cnt = 0

    try:
        enrolled_qa_cnt = int(
            conn.execute(
                """
                SELECT COUNT(DISTINCT qa.id) AS cnt
                FROM quiz_attempts qa
                JOIN classroom_members cm ON cm.student_id = qa.user_id
                JOIN classrooms c ON c.id = cm.classroom_id
                WHERE c.faculty_id = ? AND date(qa.created_at) = ?
                """,
                (faculty_id, d_str),
            ).fetchone()["cnt"]
            or 0
        )
    except Exception:
        enrolled_qa_cnt = 0

    try:
        tests_created = int(
            conn.execute(
                "SELECT COUNT(*) AS cnt FROM tests WHERE faculty_id = ? AND date(created_at) = ?",
                (faculty_id, d_str),
            ).fetchone()["cnt"]
            or 0
        )
    except Exception:
        tests_created = 0

    try:
        test_att_cnt = int(
            conn.execute(
                """
                SELECT COUNT(DISTINCT a.id) AS cnt
                FROM test_attempts a
                JOIN tests t ON t.id = a.test_id
                WHERE t.faculty_id = ?
                  AND a.status != 'Upcoming'
                  AND date(COALESCE(a.ended_at, a.started_at, a.enrolled_at)) = ?
                """,
                (faculty_id, d_str),
            ).fetchone()["cnt"]
            or 0
        )
    except Exception:
        test_att_cnt = 0

    try:
        res_cnt = int(
            conn.execute(
                """
                SELECT COUNT(*) AS cnt
                FROM classroom_resources r
                JOIN classrooms c ON c.id = r.classroom_id
                WHERE c.faculty_id = ? AND date(r.created_at) = ?
                """,
                (faculty_id, d_str),
            ).fetchone()["cnt"]
            or 0
        )
    except Exception:
        res_cnt = 0

    try:
        notes_cnt = int(
            conn.execute(
                "SELECT COUNT(*) AS cnt FROM revision_notes WHERE uploader_id = ? AND date(created_at) = ?",
                (faculty_id, d_str),
            ).fetchone()["cnt"]
            or 0
        )
    except Exception:
        notes_cnt = 0

    try:
        eval_cnt = int(
            conn.execute(
                """
                SELECT COUNT(*) AS cnt
                FROM test_attempts a
                JOIN tests t ON t.id = a.test_id
                WHERE t.faculty_id = ? AND date(a.evaluated_at) = ?
                """,
                (faculty_id, d_str),
            ).fetchone()["cnt"]
            or 0
        )
    except Exception:
        eval_cnt = 0

    # V-Class sessions hosted by faculty on d_str & student V-Class attendances
    vclass_cnt = 0
    vclass_hours = 0.0
    vclass_att_cnt = 0
    try:
        vc_rows = conn.execute(
            """
            SELECT started_at, ended_at
            FROM vclass_sessions
            WHERE faculty_id = ? AND date(started_at) = ?
            """,
            (faculty_id, d_str),
        ).fetchall()
        vclass_cnt = len(vc_rows)
        for vr in vc_rows:
            vclass_hours += _duration_hours_between(vr["started_at"], vr["ended_at"], min_hours=0.5, max_hours=4.0)

        vclass_att_cnt = int(
            conn.execute(
                """
                SELECT COUNT(DISTINCT va.id) AS cnt
                FROM vclass_attendance va
                JOIN vclass_sessions vs ON vs.id = va.session_id
                WHERE vs.faculty_id = ?
                  AND va.joined_at IS NOT NULL
                  AND date(va.joined_at) = ?
                """,
                (faculty_id, d_str),
            ).fetchone()["cnt"]
            or 0
        )
    except Exception:
        vclass_cnt = 0
        vclass_hours = 0.0
        vclass_att_cnt = 0

    try:
        msg_cnt = int(
            conn.execute(
                "SELECT COUNT(*) AS cnt FROM classroom_messages WHERE sender_id = ? AND date(created_at) = ?",
                (faculty_id, d_str),
            ).fetchone()["cnt"]
            or 0
        )
    except Exception:
        msg_cnt = 0
    msg_hours = min(0.5, msg_cnt * 0.1)

    try:
        study_hrs = float(
            conn.execute(
                "SELECT COALESCE(SUM(hours), 0) AS t FROM study_sessions WHERE user_id = ? AND date = ?",
                (faculty_id, d_str),
            ).fetchone()["t"]
            or 0
        )
    except Exception:
        study_hrs = 0.0

    # Extensible custom/upcoming feature activities for faculty
    custom_cnt = 0
    custom_hours = 0.0
    try:
        ua_row = conn.execute(
            """
            SELECT COUNT(*) AS cnt, COALESCE(SUM(duration_hours), 0) AS hrs
            FROM user_activities
            WHERE user_id = ?
              AND activity_date = ?
              AND COALESCE(reference_table, '') = ''
            """,
            (faculty_id, d_str),
        ).fetchone()
        custom_cnt = int(ua_row["cnt"] or 0)
        custom_hours = float(ua_row["hrs"] or 0.0)
    except Exception:
        custom_cnt = 0
        custom_hours = 0.0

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


def get_faculty_weekly_analytics(faculty_id: int, conn) -> dict:
    """
    Return 7-day weekly analytics for the faculty dashboard across:
    - assignments: assigned classroom tasks & student submissions
    - quizzes: created quizzes, live quiz submissions & enrolled student attempts
    - tests_resources: tests, test attempts, V-Class sessions, resources, notes & custom activities
    """
    dates = []
    labels = []
    display_dates = []
    assignments = []
    quizzes = []
    tests_resources = []
    vclass_series = []

    today = date.today()
    for i in range(6, -1, -1):
        d_obj = today - timedelta(days=i)
        d_str = d_obj.strftime("%Y-%m-%d")
        dates.append(d_str)
        labels.append(d_obj.strftime("%a"))
        display_dates.append(d_obj.strftime("%b %d"))

        day_counts = _faculty_day_counts(faculty_id, conn, d_str)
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


def get_faculty_activity_metrics(faculty_id: int, conn) -> dict:
    """Compute faculty streak, today's activity hours, and overall productivity/engagement score."""
    today_str = date.today().strftime("%Y-%m-%d")
    today_counts = _faculty_day_counts(faculty_id, conn, today_str)

    streak = 0
    for offset in range(60):
        d_str = (date.today() - timedelta(days=offset)).strftime("%Y-%m-%d")
        day_info = _faculty_day_counts(faculty_id, conn, d_str)
        if day_info["has_activity"]:
            streak += 1
        else:
            break

    weekly = get_faculty_weekly_analytics(faculty_id, conn)
    weekly_actions = (
        weekly["total_assignments"]
        + weekly["total_quizzes"]
        + weekly["total_tests_resources"]
    )
    faculty_output_score = min(1.0, weekly_actions / 5.0) if weekly_actions > 0 else 0.0

    total_students = int(
        conn.execute(
            """
            SELECT COUNT(DISTINCT cm.student_id) AS total
            FROM classrooms c
            JOIN classroom_members cm ON cm.classroom_id = c.id
            WHERE c.faculty_id = ?
            """,
            (faculty_id,),
        ).fetchone()["total"]
        or 0
    )

    total_assigned = int(
        conn.execute(
            "SELECT COUNT(*) AS total FROM classroom_assignments WHERE faculty_id = ?",
            (faculty_id,),
        ).fetchone()["total"]
        or 0
    )
    if total_assigned > 0:
        completed_cnt = int(
            conn.execute(
                """
                SELECT COUNT(*) AS total
                FROM classroom_assignments
                WHERE faculty_id = ? AND status IN ('Completed', 'Submitted')
                """,
                (faculty_id,),
            ).fetchone()["total"]
            or 0
        )
        assign_rate = completed_cnt / total_assigned
    else:
        assign_rate = 0.0

    if total_students > 0:
        submitted_students = int(
            conn.execute(
                """
                SELECT COUNT(DISTINCT cs.student_id) AS submitted
                FROM classroom_submissions cs
                JOIN classroom_assignments ca ON ca.id = cs.assignment_id
                WHERE ca.faculty_id = ?
                """,
                (faculty_id,),
            ).fetchone()["submitted"]
            or 0
        )
        quiz_participants = int(
            conn.execute(
                """
                SELECT COUNT(DISTINCT qs.student_id) AS participants
                FROM quiz_submissions qs
                JOIN quizzes q ON q.id = qs.quiz_id
                WHERE q.faculty_id = ?
                """,
                (faculty_id,),
            ).fetchone()["participants"]
            or 0
        )
        test_participants = int(
            conn.execute(
                """
                SELECT COUNT(DISTINCT a.student_id) AS participants
                FROM test_attempts a
                JOIN tests t ON t.id = a.test_id
                WHERE t.faculty_id = ? AND a.status != 'Upcoming'
                """,
                (faculty_id,),
            ).fetchone()["participants"]
            or 0
        )
        vclass_participants = int(
            conn.execute(
                """
                SELECT COUNT(DISTINCT va.student_id) AS participants
                FROM vclass_attendance va
                JOIN vclass_sessions vs ON vs.id = va.session_id
                WHERE vs.faculty_id = ? AND va.joined_at IS NOT NULL
                """,
                (faculty_id,),
            ).fetchone()["participants"]
            or 0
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
