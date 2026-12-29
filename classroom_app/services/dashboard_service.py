"""Student dashboard context aggregation service."""

from datetime import date, datetime
from flask import url_for

from classroom_app.database import get_db
from classroom_app.services.schedule_service import auto_reschedule_missed_sessions
from classroom_app.services.test_service import (
    TEST_STATUS_ACTIVE,
    TEST_STATUS_UPCOMING,
    fetch_student_tests_for_user,
)
from classroom_app.services.vclass_service import fetch_student_live_vclasses
from utils.productivity_tracker import (
    calculate_productivity_score,
    evaluate_student_streak_state,
    get_motivational_message,
    get_student_today_hours,
    get_weekly_stats,
)


def build_dashboard_context(uid: int, user_type=None) -> dict:
    """Aggregate schedule, tasks, deadlines, classrooms, and productivity context."""
    today = date.today().strftime("%Y-%m-%d")
    conn = get_db()

    rescheduled_count = auto_reschedule_missed_sessions(uid, conn)
    if rescheduled_count > 0:
        conn.commit()

    today_schedule = conn.execute(
        "SELECT * FROM schedules WHERE user_id=? AND date=? ORDER BY subject",
        (uid, today),
    ).fetchall()

    personal_pending = conn.execute(
        "SELECT id, task_name, subject, deadline, status FROM tasks WHERE user_id=? AND status='Pending' ORDER BY deadline LIMIT 5",
        (uid,),
    ).fetchall()

    classroom_pending = []
    if user_type != "faculty":
        try:
            ca_rows = conn.execute(
                """SELECT ca.id, ca.task_name, ca.subject, ca.deadline, ca.status, ca.classroom_id, c.class_name
                   FROM classroom_assignments ca
                   JOIN classrooms c ON c.id = ca.classroom_id
                   WHERE ca.student_id=?
                     AND ca.status NOT IN ('Completed','Submitted','Submitted Late','Reviewed')
                     AND NOT EXISTS (
                         SELECT 1 FROM classroom_submissions sub
                         WHERE sub.assignment_id = ca.id AND sub.student_id = ?
                     )
                   ORDER BY ca.deadline ASC LIMIT 5""",
                (uid, uid),
            ).fetchall()
            classroom_pending = [dict(r) for r in ca_rows]
        except Exception:
            classroom_pending = []

    pending_tasks = [
        {
            "id": t["id"],
            "task_name": t["task_name"],
            "subject": t["subject"],
            "deadline": t["deadline"],
            "status": t["status"],
            "item_type": "task",
            "classroom_id": None,
            "class_name": None,
        }
        for t in personal_pending
    ]
    for ca in classroom_pending:
        pending_tasks.append({
            "id": ca["id"],
            "task_name": ca["task_name"],
            "subject": f"{ca['class_name']}: {ca['subject']}" if ca.get("class_name") else ca["subject"],
            "deadline": ca["deadline"],
            "status": ca["status"],
            "item_type": "classroom_assignment",
            "classroom_id": ca["classroom_id"],
            "class_name": ca.get("class_name"),
        })

    def _dl(x):
        try:
            return date.fromisoformat(str(x.get("deadline", "")).strip()[:10])
        except Exception:
            return date.max

    pending_tasks.sort(key=_dl)
    pending_tasks = pending_tasks[:8]

    personal_total = conn.execute(
        "SELECT COUNT(*) AS c FROM tasks WHERE user_id=?", (uid,)
    ).fetchone()["c"]
    personal_completed = conn.execute(
        "SELECT COUNT(*) AS c FROM tasks WHERE user_id=? AND status='Completed'", (uid,)
    ).fetchone()["c"]

    if user_type != "faculty":
        try:
            ca_total = conn.execute(
                "SELECT COUNT(*) AS c FROM classroom_assignments WHERE student_id=?", (uid,)
            ).fetchone()["c"]
            ca_completed = conn.execute(
                """SELECT COUNT(*) AS c
                   FROM classroom_assignments ca
                   WHERE ca.student_id=?
                     AND (
                         ca.status IN ('Completed','Submitted','Submitted Late','Reviewed')
                         OR EXISTS (
                             SELECT 1 FROM classroom_submissions sub
                             WHERE sub.assignment_id = ca.id AND sub.student_id = ?
                         )
                     )""",
                (uid, uid),
            ).fetchone()["c"]
        except Exception:
            ca_total, ca_completed = 0, 0
    else:
        ca_total, ca_completed = 0, 0

    total_tasks = personal_total + ca_total
    completed_count = personal_completed + ca_completed

    today_hours = get_student_today_hours(uid, conn)

    try:
        row = conn.execute("SELECT daily_hours_allowed FROM users WHERE id=?", (uid,)).fetchone()
        daily_limit = float(row["daily_hours_allowed"]) if row and row["daily_hours_allowed"] is not None else 6.0
    except Exception:
        daily_limit = 6.0

    planned_today = conn.execute(
        "SELECT COALESCE(SUM(study_hours),0) AS t FROM schedules WHERE user_id=? AND date=?",
        (uid, today),
    ).fetchone()["t"]

    productivity = calculate_productivity_score(uid, conn)
    weekly_data = get_weekly_stats(uid, conn)
    streak_state = evaluate_student_streak_state(uid, conn, commit=True)
    streak = int(streak_state.get("display_streak", 0))
    motivation = get_motivational_message(productivity)

    upcoming = []

    task_rows = conn.execute(
        """SELECT id, task_name, subject, deadline, status
           FROM tasks
           WHERE user_id=? AND status='Pending'
           ORDER BY deadline ASC""",
        (uid,),
    ).fetchall()

    for t in task_rows:
        upcoming.append({
            "id": t["id"],
            "task_name": t["task_name"],
            "subject": t["subject"],
            "deadline": str(t["deadline"]),
            "status": t["status"],
            "type": "Task",
            "link": "/tasks",
        })

    if user_type != "faculty":
        try:
            ca_rows = conn.execute(
                """SELECT ca.id, ca.classroom_id, ca.task_name, ca.subject, ca.deadline, ca.status,
                          ca.borrowed, ca.borrowed_task_id, c.class_name
                   FROM classroom_assignments ca
                   JOIN classrooms c ON c.id = ca.classroom_id
                   WHERE ca.student_id=?
                     AND ca.status NOT IN ('Completed','Submitted','Submitted Late','Reviewed')
                     AND NOT EXISTS (
                         SELECT 1 FROM classroom_submissions sub
                         WHERE sub.assignment_id = ca.id AND sub.student_id = ?
                     )
                   ORDER BY ca.deadline ASC""",
                (uid, uid),
            ).fetchall()

            for ca in ca_rows:
                if ca["borrowed_task_id"] and any(t["id"] == ca["borrowed_task_id"] for t in task_rows):
                    continue
                upcoming.append({
                    "id": ca["id"],
                    "task_name": ca["task_name"],
                    "subject": f"{ca['class_name']} ({ca['subject']})" if ca["class_name"] else ca["subject"],
                    "deadline": str(ca["deadline"]),
                    "status": ca["status"],
                    "type": "Assignment",
                    "link": f"/classrooms?class_id={ca['classroom_id']}&tab=tab-student-tasks",
                })
        except Exception:
            pass

        try:
            today_date = date.today()
            exam_rows = conn.execute(
                """SELECT id, subject_name, exam_date
                   FROM subjects
                   WHERE user_id=? AND exam_date IS NOT NULL AND exam_date != ''
                   ORDER BY exam_date ASC""",
                (uid,),
            ).fetchall()

            for ex in exam_rows:
                try:
                    ex_date = datetime.strptime(str(ex["exam_date"]).strip()[:10], "%Y-%m-%d").date()
                    if (ex_date - today_date).days >= -1:
                        upcoming.append({
                            "id": ex["id"],
                            "task_name": f"{ex['subject_name']} Exam",
                            "subject": ex["subject_name"],
                            "deadline": str(ex["exam_date"]),
                            "status": "Scheduled",
                            "type": "Exam",
                            "link": "/subjects",
                        })
                except Exception:
                    pass
        except Exception:
            pass

    def parse_item_deadline(item):
        try:
            return datetime.strptime(str(item.get("deadline", "")).strip()[:10], "%Y-%m-%d").date()
        except Exception:
            return date.max

    upcoming.sort(key=parse_item_deadline)

    if user_type == "faculty":
        classroom_summary = conn.execute(
            """SELECT c.id, c.class_name, c.class_code, COUNT(cm.student_id) AS student_count
               FROM classrooms c
               LEFT JOIN classroom_members cm ON cm.classroom_id = c.id
               WHERE c.faculty_id=?
               GROUP BY c.id
               ORDER BY c.created_at DESC
               LIMIT 3""",
            (uid,),
        ).fetchall()
    else:
        classroom_summary = conn.execute(
            """SELECT c.id, c.class_name, c.class_code, u.name AS faculty_name
               FROM classrooms c
               JOIN classroom_members cm ON cm.classroom_id = c.id
               JOIN users u ON u.id = c.faculty_id
               WHERE cm.student_id=?
               ORDER BY c.created_at DESC
               LIMIT 3""",
            (uid,),
        ).fetchall()

    student_active_tests_count = 0
    live_vclass_sessions = []
    if user_type != "faculty":
        try:
            live_vclass_sessions = fetch_student_live_vclasses(conn, uid)
        except Exception:
            live_vclass_sessions = []
        try:
            st_tests = fetch_student_tests_for_user(conn, uid)
            student_active_tests_count = sum(1 for st in st_tests if st["resolved_status"] in (TEST_STATUS_ACTIVE, TEST_STATUS_UPCOMING))
            for st in st_tests:
                if st["resolved_status"] in (TEST_STATUS_ACTIVE, TEST_STATUS_UPCOMING) and st.get("deadline"):
                    upcoming.append({
                        "id": st["id"],
                        "task_name": f"Test: {st['title']}",
                        "subject": st["subject"] or (st["class_name"] or "Assessment"),
                        "deadline": str(st["deadline"])[:10],
                        "status": st["resolved_status"],
                        "type": "Test",
                        "link": url_for("tests_hub"),
                    })
            upcoming.sort(key=parse_item_deadline)
        except Exception:
            student_active_tests_count = 0

    conn.close()

    return {
        "today_schedule": today_schedule,
        "pending_tasks": pending_tasks,
        "completed_count": completed_count,
        "total_tasks": total_tasks,
        "productivity": productivity,
        "today_hours": round(today_hours, 1),
        "weekly_data": weekly_data,
        "streak": streak,
        "streak_state": streak_state,
        "motivation": motivation,
        "upcoming": upcoming,
        "rescheduled_count": rescheduled_count,
        "daily_limit": round(daily_limit, 1),
        "planned_today": round(planned_today, 1),
        "classroom_summary": classroom_summary,
        "student_active_tests_count": student_active_tests_count,
        "live_vclass_sessions": live_vclass_sessions,
    }
