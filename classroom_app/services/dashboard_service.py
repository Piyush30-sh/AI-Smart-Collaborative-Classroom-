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
from classroom_app.utils.mongo_helpers import serialize_list, to_object_id
from utils.productivity_tracker import (
    calculate_productivity_score,
    evaluate_student_streak_state,
    get_motivational_message,
    get_student_today_hours,
    get_weekly_stats,
)


def build_dashboard_context(uid, user_type=None) -> dict:
    """Aggregate schedule, tasks, deadlines, classrooms, and productivity context."""
    user_oid = to_object_id(uid)
    today = date.today().strftime("%Y-%m-%d")
    db = get_db()

    rescheduled_count = auto_reschedule_missed_sessions(user_oid, db) if user_oid else 0

    today_schedule = (
        serialize_list(db.schedules.find({"user_id": user_oid, "date": today}).sort("subject", 1))
        if user_oid
        else []
    )

    personal_pending_docs = (
        list(
            db.tasks.find(
                {"user_id": user_oid, "status": "Pending"},
                {"task_name": 1, "subject": 1, "deadline": 1, "status": 1},
            )
            .sort("deadline", 1)
            .limit(5)
        )
        if user_oid
        else []
    )

    classroom_pending = []
    submitted_assign_ids = set()
    if user_oid and user_type != "faculty":
        try:
            submitted_assign_ids = {
                s["assignment_id"]
                for s in db.classroom_submissions.find({"student_id": user_oid}, {"assignment_id": 1})
                if s.get("assignment_id")
            }
            ca_cursor = db.classroom_assignments.find(
                {
                    "student_id": user_oid,
                    "status": {"$nin": ["Completed", "Submitted", "Submitted Late", "Reviewed"]},
                    **({"_id": {"$nin": list(submitted_assign_ids)}} if submitted_assign_ids else {}),
                }
            ).sort("deadline", 1).limit(5)
            ca_list = list(ca_cursor)
            c_ids = list({ca["classroom_id"] for ca in ca_list if ca.get("classroom_id")})
            classes_by_id = {
                c["_id"]: c.get("class_name", "")
                for c in db.classrooms.find({"_id": {"$in": c_ids}}, {"class_name": 1})
            }
            for ca in ca_list:
                classroom_pending.append({
                    "id": str(ca["_id"]),
                    "task_name": ca.get("task_name", ""),
                    "subject": ca.get("subject", ""),
                    "deadline": ca.get("deadline", ""),
                    "status": ca.get("status", ""),
                    "classroom_id": str(ca["classroom_id"]) if ca.get("classroom_id") else None,
                    "class_name": classes_by_id.get(ca.get("classroom_id"), ""),
                })
        except Exception:
            classroom_pending = []

    pending_tasks = [
        {
            "id": str(t["_id"]),
            "task_name": t.get("task_name", ""),
            "subject": t.get("subject", ""),
            "deadline": t.get("deadline", ""),
            "status": t.get("status", ""),
            "item_type": "task",
            "classroom_id": None,
            "class_name": None,
        }
        for t in personal_pending_docs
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

    personal_total = db.tasks.count_documents({"user_id": user_oid}) if user_oid else 0
    personal_completed = db.tasks.count_documents({"user_id": user_oid, "status": "Completed"}) if user_oid else 0

    if user_oid and user_type != "faculty":
        try:
            ca_total = db.classroom_assignments.count_documents({"student_id": user_oid})
            done_query = {
                "student_id": user_oid,
                "$or": [
                    {"status": {"$in": ["Completed", "Submitted", "Submitted Late", "Reviewed"]}},
                    *([{"_id": {"$in": list(submitted_assign_ids)}}] if submitted_assign_ids else []),
                ],
            }
            ca_completed = db.classroom_assignments.count_documents(done_query)
        except Exception:
            ca_total, ca_completed = 0, 0
    else:
        ca_total, ca_completed = 0, 0

    total_tasks = personal_total + ca_total
    completed_count = personal_completed + ca_completed

    today_hours = get_student_today_hours(user_oid, db) if user_oid else 0.0

    try:
        user_row = db.users.find_one({"_id": user_oid}, {"daily_hours_allowed": 1}) if user_oid else None
        daily_limit = float(user_row["daily_hours_allowed"]) if user_row and user_row.get("daily_hours_allowed") is not None else 6.0
    except Exception:
        daily_limit = 6.0

    planned_today = sum(
        float(s.get("study_hours") or 0)
        for s in db.schedules.find({"user_id": user_oid, "date": today}, {"study_hours": 1})
    ) if user_oid else 0.0

    productivity = calculate_productivity_score(user_oid, db) if user_oid else 0
    weekly_data = get_weekly_stats(user_oid, db) if user_oid else []
    streak_state = evaluate_student_streak_state(user_oid, db, commit=True) if user_oid else {"display_streak": 0}
    streak = int(streak_state.get("display_streak", 0))
    motivation = get_motivational_message(productivity)

    upcoming = []
    task_rows = (
        list(
            db.tasks.find(
                {"user_id": user_oid, "status": "Pending"},
                {"task_name": 1, "subject": 1, "deadline": 1, "status": 1},
            ).sort("deadline", 1)
        )
        if user_oid
        else []
    )
    task_id_set = {t["_id"] for t in task_rows}

    for t in task_rows:
        upcoming.append({
            "id": str(t["_id"]),
            "task_name": t.get("task_name", ""),
            "subject": t.get("subject", ""),
            "deadline": str(t.get("deadline", "")),
            "status": t.get("status", "Pending"),
            "type": "Task",
            "link": "/tasks",
        })

    if user_oid and user_type != "faculty":
        try:
            ca_rows = list(
                db.classroom_assignments.find(
                    {
                        "student_id": user_oid,
                        "status": {"$nin": ["Completed", "Submitted", "Submitted Late", "Reviewed"]},
                        **({"_id": {"$nin": list(submitted_assign_ids)}} if submitted_assign_ids else {}),
                    }
                ).sort("deadline", 1)
            )
            c_ids = list({ca["classroom_id"] for ca in ca_rows if ca.get("classroom_id")})
            classes_by_id = {
                c["_id"]: c.get("class_name", "")
                for c in db.classrooms.find({"_id": {"$in": c_ids}}, {"class_name": 1})
            }

            for ca in ca_rows:
                if ca.get("borrowed_task_id") and ca["borrowed_task_id"] in task_id_set:
                    continue
                cname = classes_by_id.get(ca.get("classroom_id"), "")
                upcoming.append({
                    "id": str(ca["_id"]),
                    "task_name": ca.get("task_name", ""),
                    "subject": f"{cname} ({ca.get('subject', '')})" if cname else ca.get("subject", ""),
                    "deadline": str(ca.get("deadline", "")),
                    "status": ca.get("status", ""),
                    "type": "Assignment",
                    "link": f"/classrooms?class_id={ca.get('classroom_id')}&tab=tab-student-tasks",
                })
        except Exception:
            pass

        try:
            today_date = date.today()
            exam_rows = list(
                db.subjects.find(
                    {"user_id": user_oid, "exam_date": {"$nin": [None, ""]}},
                    {"subject_name": 1, "exam_date": 1},
                ).sort("exam_date", 1)
            )
            for ex in exam_rows:
                try:
                    ex_date = datetime.strptime(str(ex["exam_date"]).strip()[:10], "%Y-%m-%d").date()
                    if (ex_date - today_date).days >= -1:
                        upcoming.append({
                            "id": str(ex["_id"]),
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

    classroom_summary = []
    if user_oid and user_type == "faculty":
        classes = list(db.classrooms.find({"faculty_id": user_oid}).sort("created_at", -1).limit(3))
        for c in classes:
            classroom_summary.append({
                "id": str(c["_id"]),
                "class_name": c.get("class_name", ""),
                "class_code": c.get("class_code", ""),
                "student_count": db.classroom_members.count_documents({"classroom_id": c["_id"]}),
            })
    elif user_oid:
        memberships = list(db.classroom_members.find({"student_id": user_oid}, {"classroom_id": 1}))
        m_cids = [m["classroom_id"] for m in memberships if m.get("classroom_id")]
        classes = list(db.classrooms.find({"_id": {"$in": m_cids}}).sort("created_at", -1).limit(3)) if m_cids else []
        f_ids = list({c["faculty_id"] for c in classes if c.get("faculty_id")})
        fac_map = {u["_id"]: u.get("name", "") for u in db.users.find({"_id": {"$in": f_ids}}, {"name": 1})}
        for c in classes:
            classroom_summary.append({
                "id": str(c["_id"]),
                "class_name": c.get("class_name", ""),
                "class_code": c.get("class_code", ""),
                "faculty_name": fac_map.get(c.get("faculty_id"), ""),
            })

    student_active_tests_count = 0
    live_vclass_sessions = []
    if user_oid and user_type != "faculty":
        try:
            live_vclass_sessions = fetch_student_live_vclasses(db, user_oid)
        except Exception:
            live_vclass_sessions = []
        try:
            st_tests = fetch_student_tests_for_user(db, user_oid)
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
