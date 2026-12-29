"""Real-time notifications and study reminders API routes."""

from datetime import date, datetime
from flask import jsonify, request, session, url_for

from classroom_app.auth_utils import login_required
from classroom_app.database import get_db
from classroom_app.router import Router
from classroom_app.services.test_service import (
    TEST_STATUS_ACTIVE,
    TEST_STATUS_EVALUATED,
    TEST_STATUS_SUBMITTED,
    TEST_STATUS_TERMINATED,
    fetch_student_tests_for_user,
)

router = Router("notifications")


@router.route("/api/reminders")
@login_required
def api_reminders():
    uid = session["user_id"]
    today = date.today()
    today_str = today.strftime("%Y-%m-%d")
    conn = get_db()

    tasks_due = conn.execute(
        """SELECT task_name, subject, deadline FROM tasks
           WHERE user_id=? AND status='Pending'
           AND deadline >= ? AND deadline <= date(?, '+3 days')
           ORDER BY deadline""",
        (uid, today_str, today_str),
    ).fetchall()

    sessions_today = conn.execute(
        "SELECT subject, study_hours FROM schedules WHERE user_id=? AND date=? AND completed=0",
        (uid, today_str),
    ).fetchall()

    conn.close()

    msgs = []
    for t in tasks_due:
        days_left = (datetime.strptime(t["deadline"], "%Y-%m-%d").date() - today).days
        if days_left == 0:
            msgs.append(f"⚠️ Due TODAY: {t['task_name']} ({t['subject']})")
        elif days_left == 1:
            msgs.append(f"🔴 Due tomorrow: {t['task_name']} ({t['subject']})")
        else:
            msgs.append(f"📅 Due in {days_left} days: {t['task_name']} ({t['subject']})")

    for s in sessions_today:
        msgs.append(f"📚 Study today: {s['subject']} — {s['study_hours']}h scheduled")

    return jsonify({"reminders": msgs})


@router.route("/api/notifications")
@login_required
def api_notifications():
    uid = session["user_id"]
    user_type = session.get("user_type", "student")
    conn = get_db()
    notifications = []

    today = date.today()
    today_str = today.strftime("%Y-%m-%d")

    try:
        pref_row = conn.execute(
            "SELECT COALESCE(notif_vclass, 1) AS nv, COALESCE(notif_assignments_tests, 1) AS na, COALESCE(notif_streak, 1) AS ns FROM users WHERE id = ?",
            (uid,),
        ).fetchone()
        notif_vclass_on = bool(int(pref_row["nv"])) if pref_row else True
        notif_assign_test_on = bool(int(pref_row["na"])) if pref_row else True
    except Exception:
        notif_vclass_on = True
        notif_assign_test_on = True

    try:
        if user_type == "faculty":
            recent_subs = conn.execute(
                """SELECT sub.id, sub.submitted_at, sub.file_name, u.name as student_name,
                          ca.task_name, c.class_name, c.id as class_id
                   FROM classroom_submissions sub
                   JOIN users u ON sub.student_id = u.id
                   JOIN classroom_assignments ca ON sub.assignment_id = ca.id
                   JOIN classrooms c ON sub.classroom_id = c.id
                   WHERE c.faculty_id = ?
                   ORDER BY sub.id DESC LIMIT 6""",
                (uid,),
            ).fetchall()
            for s in recent_subs:
                notifications.append({
                    "id": f"sub-{s['id']}",
                    "type": "submission",
                    "icon": "fas fa-file-circle-check text-success",
                    "title": f"Task Submitted • {s['class_name']}",
                    "text": f"{s['student_name']} submitted work for \"{s['task_name']}\"",
                    "time": s["submitted_at"] if s["submitted_at"] else "Recently",
                    "url": url_for("classrooms", class_id=s["class_id"], tab="tab-tasks"),
                })

            recent_joins = conn.execute(
                """SELECT cm.id as member_id, u.name as student_name, c.class_name, c.id as class_id, cm.joined_at
                   FROM classroom_members cm
                   JOIN users u ON cm.student_id = u.id
                   JOIN classrooms c ON cm.classroom_id = c.id
                   WHERE c.faculty_id = ?
                   ORDER BY cm.id DESC LIMIT 5""",
                (uid,),
            ).fetchall()
            for j in recent_joins:
                notifications.append({
                    "id": f"join-{j['member_id']}",
                    "type": "enrollment",
                    "icon": "fas fa-user-plus text-success",
                    "title": f"New Student Joined • {j['class_name']}",
                    "text": f"{j['student_name']} joined {j['class_name']}",
                    "time": j["joined_at"] if j["joined_at"] else "Recently",
                    "url": url_for("classrooms", class_id=j["class_id"], tab="tab-students"),
                })

            recent_msgs = conn.execute(
                """SELECT m.id, m.message, m.created_at, m.sender_id, u.name as sender_name, c.class_name, c.id as class_id
                   FROM classroom_messages m
                   JOIN users u ON m.sender_id = u.id
                   JOIN classrooms c ON m.classroom_id = c.id
                   WHERE c.faculty_id = ? AND m.sender_id != ? AND COALESCE(m.is_announcement, 0) = 0
                   ORDER BY m.id DESC LIMIT 6""",
                (uid, uid),
            ).fetchall()
            for m in recent_msgs:
                notifications.append({
                    "id": f"msg-{m['id']}",
                    "type": "message",
                    "icon": "fas fa-comment-dots text-primary",
                    "title": f"Message from {m['sender_name']} • {m['class_name']}",
                    "text": m["message"][:80] + ("..." if len(m["message"]) > 80 else ""),
                    "time": m["created_at"],
                    "url": url_for(
                        "students",
                        student_id=m["sender_id"],
                        classroom_id=m["class_id"],
                        student_name=m["sender_name"],
                        class_name=m["class_name"],
                    ),
                })

            recent_quiz_subs = conn.execute(
                """SELECT qs.id, qs.quiz_id, qs.student_name, qs.score, qs.correct_answers, qs.total_questions,
                          qs.submitted_at, q.title as quiz_title, c.class_name
                   FROM quiz_submissions qs
                   JOIN quizzes q ON qs.quiz_id = q.id
                   LEFT JOIN classrooms c ON q.classroom_id = c.id
                   WHERE q.faculty_id = ?
                   ORDER BY qs.id DESC LIMIT 6""",
                (uid,),
            ).fetchall()
            for qsub in recent_quiz_subs:
                target_class = f" • {qsub['class_name']}" if qsub["class_name"] else ""
                notifications.append({
                    "id": f"quizsub-{qsub['id']}",
                    "type": "quiz_result",
                    "icon": "fas fa-square-poll-vertical text-purple",
                    "title": f"Quiz Completed: {qsub['quiz_title']}{target_class}",
                    "text": f"{qsub['student_name']} scored {qsub['score']}% ({qsub['correct_answers']}/{qsub['total_questions']})",
                    "time": qsub["submitted_at"] if qsub["submitted_at"] else "Recently",
                    "url": url_for("quiz") + f"?view_quiz={qsub['quiz_id']}",
                })

            recent_test_events = conn.execute(
                """SELECT a.id, a.test_id, a.status, a.warning_count, a.max_warnings,
                          a.termination_reason, a.ended_at, a.total_score, a.max_marks,
                          u.name AS student_name, t.title AS test_title
                   FROM test_attempts a
                   JOIN tests t ON t.id = a.test_id
                   JOIN users u ON u.id = a.student_id
                   WHERE t.faculty_id = ?
                     AND a.status IN (?, ?, ?)
                   ORDER BY a.id DESC LIMIT 6""",
                (uid, TEST_STATUS_TERMINATED, TEST_STATUS_SUBMITTED, TEST_STATUS_EVALUATED),
            ).fetchall()
            for te in recent_test_events:
                is_term = te["status"] == TEST_STATUS_TERMINATED
                notifications.append({
                    "id": f"testatt-{te['id']}-{1 if is_term else 0}",
                    "type": "proctoring_alert" if is_term else "test_submission",
                    "icon": "fas fa-triangle-exclamation text-danger" if is_term else "fas fa-file-signature text-primary",
                    "title": f"{'Exam Terminated' if is_term else 'Test Submitted'}: {te['test_title']}",
                    "text": (
                        f"{te['student_name']} reached {te['warning_count']}/{te['max_warnings']} warnings ({te['termination_reason'] or 'Max warnings'})."
                        if is_term
                        else f"{te['student_name']} submitted ({te['total_score']}/{te['max_marks']} auto-scored, warnings: {te['warning_count']}/{te['max_warnings']})."
                    ),
                    "time": te["ended_at"] or "Recently",
                    "url": url_for("faculty_test_manage", test_id=te["test_id"], tab="proctoring" if is_term else "submissions"),
                })

        else:
            # -2. Live V-Class notifications from notifications table
            if notif_vclass_on:
                try:
                    vclass_notifs = conn.execute(
                        """SELECT n.id, n.title, n.message, n.link_url, n.created_at, vs.is_live
                           FROM notifications n
                           JOIN vclass_sessions vs ON vs.id = n.reference_id
                           WHERE n.user_id = ? AND n.notif_type = 'vclass' AND n.is_read = 0
                             AND vs.is_live = 1
                           ORDER BY n.id DESC LIMIT 5""",
                        (uid,),
                    ).fetchall()
                    for vn in vclass_notifs:
                        notifications.append({
                            "id": f"vclassnotif-{vn['id']}",
                            "type": "vclass",
                            "icon": "fas fa-video text-danger",
                            "title": vn["title"],
                            "text": vn["message"],
                            "time": vn["created_at"] or "Live Now",
                            "url": vn["link_url"] or url_for("vclass_hub"),
                        })
                except Exception:
                    pass

            if notif_assign_test_on:
                try:
                    st_tests = fetch_student_tests_for_user(conn, uid)
                    for st in st_tests[:4]:
                        if st["resolved_status"] == TEST_STATUS_ACTIVE:
                            notifications.append({
                                "id": f"testactive-{st['id']}",
                                "type": "test",
                                "icon": "fas fa-laptop-code text-primary",
                                "title": f"Proctored Test Active: {st['title']}",
                                "text": f"{st['faculty_name']} • {st['duration_minutes']} mins • {st['total_marks']} marks. Click to open Tests.",
                                "time": st["start_display"] or "Active Now",
                                "url": url_for("tests_hub"),
                            })
                        elif st["results_available"] and st.get("attempt"):
                            att = st["attempt"]
                            notifications.append({
                                "id": f"testres-{st['id']}-{att['id']}",
                                "type": "test_result",
                                "icon": "fas fa-award text-success",
                                "title": f"Test Results Published: {st['title']}",
                                "text": f"Score: {att['total_score']}/{att['max_marks']}. Click to view feedback.",
                                "time": att.get("evaluated_at") or "Published",
                                "url": url_for("student_test_result", test_id=st["id"]),
                            })
                except Exception:
                    pass

            active_quizzes = conn.execute(
                """SELECT q.id, q.title, q.subject, q.duration_minutes, q.started_at, q.created_at,
                          c.class_name, u.name as faculty_name,
                          (SELECT COUNT(*) FROM json_each(q.quiz_data)) as question_count
                   FROM quizzes q
                   JOIN users u ON q.faculty_id = u.id
                   LEFT JOIN classrooms c ON q.classroom_id = c.id
                   WHERE q.status = 'active'
                     AND (
                         q.classroom_id IS NULL OR q.classroom_id IN (
                             SELECT classroom_id FROM classroom_members WHERE student_id = ?
                         )
                     )
                     AND NOT EXISTS (
                         SELECT 1 FROM quiz_submissions qs WHERE qs.quiz_id = q.id AND qs.student_id = ?
                     )
                   ORDER BY q.id DESC LIMIT 4""",
                (uid, uid),
            ).fetchall() if notif_assign_test_on else []
            for aq in active_quizzes:
                target_title = f"Live Quiz: {aq['title']}"
                dur_txt = f"{aq['duration_minutes']}m • " if aq["duration_minutes"] else ""
                class_txt = f" • {aq['class_name']}" if aq["class_name"] else ""
                notifications.append({
                    "id": f"livequiz-{aq['id']}",
                    "type": "quiz",
                    "icon": "fas fa-bolt text-warning",
                    "title": f"{target_title}{class_txt}",
                    "text": f"Professor {aq['faculty_name']} started a live quiz ({dur_txt}{aq['question_count']} questions). Click to attempt now!",
                    "time": aq["started_at"] if aq["started_at"] else (aq["created_at"] or "Now Active"),
                    "url": url_for("quiz_take", quiz_id=aq["id"]),
                })

            announcements = conn.execute(
                """SELECT m.id, m.message, m.created_at, COALESCE(m.is_announcement, 0) AS is_announcement,
                          u.name as faculty_name, c.class_name, c.id as class_id
                   FROM classroom_messages m
                   JOIN users u ON m.sender_id = u.id
                   JOIN classrooms c ON m.classroom_id = c.id
                   WHERE m.student_id = ? AND m.sender_id != ?
                   ORDER BY m.id DESC LIMIT 6""",
                (uid, uid),
            ).fetchall()
            for a in announcements:
                is_ann = int(a["is_announcement"] or 0) == 1
                notifications.append({
                    "id": f"{'ann' if is_ann else 'msg'}-{a['id']}",
                    "type": "announcement" if is_ann else "message",
                    "icon": "fas fa-bullhorn text-warning" if is_ann else "fas fa-comment-dots text-primary",
                    "title": f"{'Announcement' if is_ann else 'Message'} from {a['faculty_name']} • {a['class_name']}",
                    "text": a["message"][:80] + ("..." if len(a["message"]) > 80 else ""),
                    "time": a["created_at"],
                    "url": url_for("classrooms", class_id=a["class_id"], tab="tab-student-comms"),
                })

            recent_tasks = conn.execute(
                """SELECT ca.id, ca.task_name, ca.subject, ca.deadline, ca.created_at,
                          c.class_name, c.id as class_id, u.name as faculty_name
                   FROM classroom_assignments ca
                   JOIN classrooms c ON ca.classroom_id = c.id
                   JOIN users u ON c.faculty_id = u.id
                   WHERE ca.student_id = ?
                   ORDER BY ca.id DESC LIMIT 6""",
                (uid,),
            ).fetchall() if notif_assign_test_on else []
            for t in recent_tasks:
                notifications.append({
                    "id": f"cassign-{t['id']}",
                    "type": "assignment",
                    "icon": "fas fa-clipboard-list text-primary",
                    "title": f"New Task Assigned • {t['class_name']}",
                    "text": f"\"{t['task_name']}\" ({t['subject']}) assigned by {t['faculty_name']}. Due: {t['deadline']}",
                    "time": t["created_at"] if t["created_at"] else "Recently",
                    "url": url_for("classrooms", class_id=t["class_id"], tab="tab-student-tasks"),
                })

            recent_res = conn.execute(
                """SELECT r.id, r.title, r.resource_type, r.created_at, c.class_name, c.id as class_id, u.name as uploader_name
                   FROM classroom_resources r
                   JOIN classrooms c ON r.classroom_id = c.id
                   JOIN classroom_members cm ON cm.classroom_id = c.id
                   JOIN users u ON u.id = r.uploader_id
                   WHERE cm.student_id = ?
                     AND NOT EXISTS (
                         SELECT 1 FROM resource_views rv
                         WHERE rv.resource_id = r.id AND rv.student_id = ?
                     )
                   ORDER BY r.id DESC LIMIT 6""",
                (uid, uid),
            ).fetchall()
            for res_item in recent_res:
                notifications.append({
                    "id": f"res-{res_item['id']}",
                    "type": "resource",
                    "icon": "fas fa-folder-open text-info",
                    "title": f"New Study Material • {res_item['class_name']}",
                    "text": f"{res_item['title']} ({res_item['resource_type'].upper()}) shared by {res_item['uploader_name']}",
                    "time": res_item["created_at"],
                    "url": url_for("classrooms", class_id=res_item["class_id"], tab="tab-student-materials"),
                })

            recent_graded = conn.execute(
                """SELECT sub.id, sub.grade, sub.feedback, sub.graded_at, ca.task_name, c.class_name, c.id as class_id, u.name as faculty_name
                   FROM classroom_submissions sub
                   JOIN classroom_assignments ca ON sub.assignment_id = ca.id
                   JOIN classrooms c ON sub.classroom_id = c.id
                   JOIN users u ON c.faculty_id = u.id
                   WHERE sub.student_id = ? AND (sub.grade IS NOT NULL OR sub.feedback IS NOT NULL)
                   ORDER BY sub.id DESC LIMIT 4""",
                (uid,),
            ).fetchall()
            for g in recent_graded:
                grade_txt = f"Grade: {g['grade']}" if g["grade"] else "Reviewed"
                notifications.append({
                    "id": f"grade-{g['id']}",
                    "type": "grade",
                    "icon": "fas fa-award text-warning",
                    "title": f"Assignment Graded • {g['class_name']}",
                    "text": f"\"{g['task_name']}\" evaluated by {g['faculty_name']}. {grade_txt}",
                    "time": g["graded_at"] if g["graded_at"] else "Recently",
                    "url": url_for("classrooms", class_id=g["class_id"], tab="tab-student-tasks"),
                })

            tasks_due = conn.execute(
                """SELECT id, task_name, subject, deadline FROM tasks
                   WHERE user_id=? AND status='Pending'
                   AND deadline >= ? AND deadline <= date(?, '+3 days')
                   ORDER BY deadline LIMIT 3""",
                (uid, today_str, today_str),
            ).fetchall()
            for t in tasks_due:
                notifications.append({
                    "id": f"task-{t['id']}",
                    "type": "task",
                    "icon": "fas fa-clock text-danger",
                    "title": f"Task Due: {t['task_name']}",
                    "text": f"{t['subject']} • Deadline: {t['deadline']}",
                    "time": "Due Soon",
                    "url": url_for("tasks"),
                })
    except Exception:
        pass

    db_read_ids = set()
    try:
        rows = conn.execute("SELECT notif_id FROM notification_reads WHERE user_id=?", (uid,)).fetchall()
        db_read_ids = {r["notif_id"] for r in rows}
    except Exception:
        pass
    finally:
        conn.close()

    session_read_ids = set(session.get("read_notifications", []))
    all_read_ids = db_read_ids | session_read_ids
    unread_notifications = [n for n in notifications if n["id"] not in all_read_ids]

    return jsonify({
        "count": len(unread_notifications),
        "notifications": unread_notifications[:10],
    })


@router.route("/api/notifications/read", methods=["POST"])
@login_required
def api_notifications_mark_read():
    uid = session["user_id"]
    data = request.get_json(silent=True) or {}
    ids_to_mark = []

    if data.get("all"):
        ids_to_mark = data.get("ids", [])
    elif data.get("id"):
        ids_to_mark = [data.get("id")]

    conn = get_db()
    try:
        for item_id in ids_to_mark:
            item_id_str = str(item_id).strip()
            if not item_id_str:
                continue
            conn.execute(
                "INSERT OR IGNORE INTO notification_reads (user_id, notif_id) VALUES (?, ?)",
                (uid, item_id_str),
            )
            if item_id_str.startswith("vclassnotif-"):
                try:
                    raw_nid = int(item_id_str.split("-", 1)[1])
                    conn.execute("UPDATE notifications SET is_read=1 WHERE id=? AND user_id=?", (raw_nid, uid))
                except Exception:
                    pass
            if item_id_str.startswith("msg-") or item_id_str.startswith("dm-") or item_id_str.startswith("ann-"):
                try:
                    raw_msg_id = int(item_id_str.split("-", 1)[1])
                    if session.get("user_type") == "faculty":
                        conn.execute("UPDATE classroom_messages SET read_by_faculty=1 WHERE id=?", (raw_msg_id,))
                    else:
                        conn.execute("UPDATE classroom_messages SET read_by_student=1 WHERE id=?", (raw_msg_id,))
                except Exception:
                    pass
        conn.commit()
    except Exception:
        pass

    db_read_rows = []
    try:
        db_read_rows = conn.execute("SELECT notif_id FROM notification_reads WHERE user_id=?", (uid,)).fetchall()
    except Exception:
        pass
    finally:
        conn.close()

    all_reads = [row["notif_id"] for row in db_read_rows]
    session["read_notifications"] = all_reads
    return jsonify({"success": True, "read_count": len(all_reads)})
