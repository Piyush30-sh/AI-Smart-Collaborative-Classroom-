"""AI study schedule generation and missed-session rescheduling services."""

from datetime import date, datetime, timedelta

from ai_engine.schedule_generator import generate_schedule
from classroom_app.utils.mongo_helpers import to_object_id


def auto_reschedule_missed_sessions(user_id, db) -> int:
    """
    Auto-reschedule missed schedule entries (date < today and not completed).

    Rules:
    - Keep each session's original hours.
    - Move to earliest future day with remaining capacity (max 8h/day).
    - Never place on/after the subject's exam date when known.
    Returns number of sessions moved.
    """
    uid = to_object_id(user_id)
    if not uid:
        return 0

    today = date.today()
    today_str = today.strftime("%Y-%m-%d")

    missed = list(
        db.schedules.find(
            {"user_id": uid, "completed": {"$in": [0, False, None]}, "date": {"$lt": today_str}},
            {"_id": 1, "subject": 1, "study_hours": 1, "date": 1},
        ).sort([("date", 1), ("_id", 1)])
    )
    if not missed:
        return 0

    subject_exams = {}
    for row in db.subjects.find({"user_id": uid}, {"subject_name": 1, "exam_date": 1}):
        try:
            subject_exams[row["subject_name"]] = datetime.strptime(row["exam_date"], "%Y-%m-%d").date()
        except Exception:
            continue

    moved = 0
    for row in missed:
        session_hours = float(row.get("study_hours") or 0)
        subject_name = row.get("subject", "")
        exam_date = subject_exams.get(subject_name, today + timedelta(days=60))

        for offset in range(0, 60):
            candidate = today + timedelta(days=offset)
            if candidate >= exam_date:
                break

            cstr = candidate.strftime("%Y-%m-%d")
            planned_docs = db.schedules.find(
                {"user_id": uid, "date": cstr, "_id": {"$ne": row["_id"]}},
                {"study_hours": 1},
            )
            planned = sum(float(d.get("study_hours") or 0) for d in planned_docs)

            if planned + session_hours <= 8.0:
                db.schedules.update_one(
                    {"_id": row["_id"], "user_id": uid},
                    {"$set": {"date": cstr}},
                )
                moved += 1
                break

    return moved


def regenerate_user_schedule(user_id, db) -> int:
    """Rebuild schedules for a user from current subjects and return row count."""
    uid = to_object_id(user_id)
    if not uid:
        return 0

    subs = list(db.subjects.find({"user_id": uid}).sort("exam_date", 1))
    subjects_data = [dict(s) for s in subs]

    db.schedules.delete_many({"user_id": uid})
    if not subjects_data:
        return 0

    schedule = generate_schedule(subjects_data)
    docs = [
        {
            "user_id": uid,
            "date": entry["date"],
            "subject": entry["subject"],
            "study_hours": entry["hours"],
            "scheduled_time": None,
            "completed": 0,
        }
        for entry in schedule
    ]
    if docs:
        db.schedules.insert_many(docs)
    return len(schedule)
