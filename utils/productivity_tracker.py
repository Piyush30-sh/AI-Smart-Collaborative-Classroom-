"""
Utils — Productivity & Activity Tracker
=======================================
Helper functions for computing student and faculty graphs, streaks,
productivity/engagement scores, and daily activity hours across tasks,
study sessions, quizzes, proctored tests, assignments, and resources.
"""

from datetime import date, datetime, timedelta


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

    # Proctored test attempts on day_str (use actual duration when available, min 0.25h per attempt)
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
            dur_h = 0.25
            if tr["started_at"] and tr["ended_at"]:
                try:
                    s_dt = datetime.fromisoformat(str(tr["started_at"]).strip()[:19].replace(" ", "T"))
                    e_dt = datetime.fromisoformat(str(tr["ended_at"]).strip()[:19].replace(" ", "T"))
                    elapsed_h = max(0.0, (e_dt - s_dt).total_seconds() / 3600.0)
                    dur_h = max(0.25, min(elapsed_h, 4.0))
                except Exception:
                    dur_h = 0.25
            test_hours += dur_h
    except Exception:
        test_hours = 0.0
        test_cnt = 0

    activity_hours = (
        (int(task_cnt or 0) * 0.5)
        + (int(sub_cnt or 0) * 0.5)
        + ((int(qa_cnt or 0) + int(qs_cnt or 0)) * 0.25)
        + test_hours
    )

    total_hours = round(direct_study + activity_hours, 2)
    return {
        "direct_study": round(direct_study, 2),
        "activity_hours": round(activity_hours, 2),
        "total_hours": total_hours,
        "task_cnt": int(task_cnt or 0),
        "sub_cnt": int(sub_cnt or 0),
        "quiz_cnt": int(qa_cnt or 0) + int(qs_cnt or 0),
        "test_cnt": test_cnt,
    }


def get_student_today_hours(user_id: int, conn) -> float:
    """Return total study + learning activity hours for the student today."""
    today_str = date.today().strftime("%Y-%m-%d")
    return _get_student_daily_activity_breakdown(user_id, conn, today_str)["total_hours"]


def calculate_productivity_score(user_id: int, conn) -> float:
    """
    Return a blended productivity score (0-100) reflecting study hours,
    personal tasks, classroom assignments, quizzes, and proctored tests.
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

    # Personal tasks + classroom assignments completion rate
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

    # Quiz & test participation today / overall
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

    assessment_progress = min(100.0, (quiz_count * 25.0) + (test_done_count * 35.0))

    has_tasks = all_tasks_total > 0
    has_assessments = (quiz_count + test_done_count) > 0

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
    combining study sessions, schedules, completed tasks, assignments, quizzes, and tests.
    """
    dates, hours = [], []
    for i in range(6, -1, -1):
        d = (date.today() - timedelta(days=i)).strftime("%Y-%m-%d")
        day_info = _get_student_daily_activity_breakdown(user_id, conn, d)
        dates.append(d)
        hours.append(round(day_info["total_hours"], 2))

    return {"dates": dates, "hours": hours}


def get_study_streak(user_id: int, conn) -> int:
    """
    Count consecutive days (ending today) that have at least one learning activity:
    study session, completed schedule, completed task, classroom submission,
    quiz attempt/submission, or test attempt.
    """
    activity_days = set()

    queries = [
        ("SELECT DISTINCT date AS d FROM study_sessions WHERE user_id = ?", (user_id,)),
        ("SELECT DISTINCT date AS d FROM schedules WHERE user_id = ? AND completed = 1", (user_id,)),
        (
            "SELECT DISTINCT date(COALESCE(NULLIF(completed_at, ''), created_at)) AS d FROM tasks WHERE user_id = ? AND status = 'Completed'",
            (user_id,),
        ),
        ("SELECT DISTINCT date(submitted_at) AS d FROM classroom_submissions WHERE student_id = ?", (user_id,)),
        ("SELECT DISTINCT date(created_at) AS d FROM quiz_attempts WHERE user_id = ?", (user_id,)),
        ("SELECT DISTINCT date(submitted_at) AS d FROM quiz_submissions WHERE student_id = ?", (user_id,)),
        (
            "SELECT DISTINCT date(COALESCE(ended_at, started_at, enrolled_at)) AS d FROM test_attempts WHERE student_id = ? AND status != 'Upcoming'",
            (user_id,),
        ),
    ]

    for sql, params in queries:
        try:
            for row in conn.execute(sql, params).fetchall():
                if row["d"]:
                    activity_days.add(str(row["d"])[:10])
        except Exception:
            continue

    streak = 0
    current = date.today()
    while True:
        d_str = current.strftime("%Y-%m-%d")
        if d_str in activity_days:
            streak += 1
            current -= timedelta(days=1)
        else:
            break

    return streak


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

    assignments_total = assign_dispatched + sub_cnt
    quizzes_total = quiz_created + qs_cnt
    tests_resources_total = tests_created + test_att_cnt + res_cnt + notes_cnt

    faculty_hours = round(
        study_hrs
        + (assign_dispatched * 0.5)
        + (quiz_created * 0.5)
        + (tests_created * 0.75)
        + ((res_cnt + notes_cnt) * 0.25)
        + (eval_cnt * 0.25),
        2,
    )

    has_activity = (
        assignments_total > 0
        or quizzes_total > 0
        or tests_resources_total > 0
        or eval_cnt > 0
        or study_hrs > 0
    )

    return {
        "assignments": assignments_total,
        "quizzes": quizzes_total,
        "tests_resources": tests_resources_total,
        "faculty_hours": faculty_hours,
        "has_activity": has_activity,
    }


def get_faculty_weekly_analytics(faculty_id: int, conn) -> dict:
    """
    Return 7-day weekly analytics for the faculty dashboard across:
    - assignments: assigned classroom tasks & student submissions
    - quizzes: created quizzes & student quiz attempts
    - tests_resources: created proctored tests, test attempts, classroom resources & notes
    """
    dates = []
    labels = []
    display_dates = []
    assignments = []
    quizzes = []
    tests_resources = []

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

    return {
        "dates": dates,
        "labels": labels,
        "display_dates": display_dates,
        "assignments": assignments,
        "quizzes": quizzes,
        "tests_resources": tests_resources,
        "total_assignments": sum(assignments),
        "total_quizzes": sum(quizzes),
        "total_tests_resources": sum(tests_resources),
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
        participation_rate = min(
            1.0,
            max(submitted_students, quiz_participants, test_participants) / total_students,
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
