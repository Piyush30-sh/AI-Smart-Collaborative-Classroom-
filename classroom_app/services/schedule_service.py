"""AI study schedule generation and missed-session rescheduling services."""

from datetime import date, datetime, timedelta
from ai_engine.schedule_generator import generate_schedule


def auto_reschedule_missed_sessions(user_id: int, conn) -> int:
    """
    Auto-reschedule missed schedule entries (date < today and not completed).

    Rules:
    - Keep each session's original hours.
    - Move to earliest future day with remaining capacity (max 8h/day).
    - Never place on/after the subject's exam date when known.
    Returns number of sessions moved.
    """
    today = date.today()
    today_str = today.strftime("%Y-%m-%d")

    missed = conn.execute(
        """SELECT id, subject, study_hours, date
           FROM schedules
           WHERE user_id=? AND completed=0 AND date < ?
           ORDER BY date, id""",
        (user_id, today_str),
    ).fetchall()

    if not missed:
        return 0

    subject_exams = {
        row["subject_name"]: datetime.strptime(row["exam_date"], "%Y-%m-%d").date()
        for row in conn.execute(
            "SELECT subject_name, exam_date FROM subjects WHERE user_id= ?", (user_id,)
        ).fetchall()
    }

    moved = 0
    for row in missed:
        session_hours = float(row["study_hours"])
        subject_name = row["subject"]
        exam_date = subject_exams.get(subject_name, today + timedelta(days=60))

        for offset in range(0, 60):
            candidate = today + timedelta(days=offset)
            if candidate >= exam_date:
                break

            cstr = candidate.strftime("%Y-%m-%d")
            planned = conn.execute(
                """SELECT COALESCE(SUM(study_hours),0) AS t
                   FROM schedules
                   WHERE user_id=? AND date=? AND id != ?""",
                (user_id, cstr, row["id"]),
            ).fetchone()["t"]

            if float(planned) + session_hours <= 8.0:
                conn.execute(
                    "UPDATE schedules SET date=? WHERE id=? AND user_id=?",
                    (cstr, row["id"], user_id),
                )
                moved += 1
                break

    return moved


def regenerate_user_schedule(user_id: int, conn) -> int:
    """Rebuild schedules for a user from current subjects and return row count."""
    subs = conn.execute(
        "SELECT * FROM subjects WHERE user_id=? ORDER BY exam_date", (user_id,)
    ).fetchall()
    subjects_data = [dict(s) for s in subs]

    conn.execute("DELETE FROM schedules WHERE user_id=?", (user_id,))
    if not subjects_data:
        return 0

    schedule = generate_schedule(subjects_data)
    for entry in schedule:
        conn.execute(
            "INSERT INTO schedules (user_id, date, subject, study_hours) VALUES (?,?,?,?)",
            (user_id, entry["date"], entry["subject"], entry["hours"]),
        )
    return len(schedule)
