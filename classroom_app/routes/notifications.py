"""Real-time notifications and study reminders API routes."""

import json
from datetime import date, datetime, timedelta
from flask import jsonify, request, session, url_for

from classroom_app.auth_utils import login_required
from classroom_app.database import get_db, now_str
from classroom_app.router import Router
from classroom_app.services.test_service import (
    TEST_STATUS_ACTIVE,
    TEST_STATUS_EVALUATED,
    TEST_STATUS_SUBMITTED,
    TEST_STATUS_TERMINATED,
    fetch_student_tests_for_user,
)
from classroom_app.utils.mongo_helpers import to_object_id

router = Router("notifications")


@router.route("/api/reminders")
@login_required
def api_reminders():
    uid = to_object_id(session["user_id"])
    today = date.today()
    today_str = today.strftime("%Y-%m-%d")
    limit_str = (today + timedelta(days=3)).strftime("%Y-%m-%d")
    db = get_db()

    tasks_due = list(
        db.tasks.find(
            {
                "user_id": uid,
                "status": "Pending",
                "deadline": {"$gte": today_str, "$lte": limit_str},
            },
            {"task_name": 1, "subject": 1, "deadline": 1},
        ).sort("deadline", 1)
    )

    sessions_today = list(
        db.schedules.find(
            {"user_id": uid, "date": today_str, "completed": {"$in": [0, False, None]}},
            {"subject": 1, "study_hours": 1},
        )
    )

    msgs = []
    for t in tasks_due:
        try:
            days_left = (datetime.strptime(str(t["deadline"])[:10], "%Y-%m-%d").date() - today).days
        except Exception:
            continue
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
    uid = to_object_id(session["user_id"])
    user_type = session.get("user_type", "student")
    db = get_db()
    notifications = []

    today = date.today()
    today_str = today.strftime("%Y-%m-%d")
    limit_str = (today + timedelta(days=3)).strftime("%Y-%m-%d")

    try:
        pref_row = db.users.find_one(
            {"_id": uid},
            {"notif_vclass": 1, "notif_assignments_tests": 1, "notif_streak": 1},
        )
        notif_vclass_on = bool(int(pref_row.get("notif_vclass", 1))) if pref_row else True
        notif_assign_test_on = bool(int(pref_row.get("notif_assignments_tests", 1))) if pref_row else True
    except Exception:
        notif_vclass_on = True
        notif_assign_test_on = True

    try:
        if user_type == "faculty":
            fac_classes = list(db.classrooms.find({"faculty_id": uid}, {"class_name": 1}))
            c_map = {c["_id"]: c.get("class_name", "") for c in fac_classes}
            c_ids = list(c_map.keys())

            if c_ids:
                recent_subs = list(
                    db.classroom_submissions.find({"classroom_id": {"$in": c_ids}}).sort("_id", -1).limit(6)
                )
                s_uids = list({s["student_id"] for s in recent_subs if s.get("student_id")})
                a_ids = list({s["assignment_id"] for s in recent_subs if s.get("assignment_id")})
                u_map = {u["_id"]: u.get("name", "") for u in db.users.find({"_id": {"$in": s_uids}}, {"name": 1})} if s_uids else {}
                a_map = {a["_id"]: a.get("task_name", "") for a in db.classroom_assignments.find({"_id": {"$in": a_ids}}, {"task_name": 1})} if a_ids else {}
                for s in recent_subs:
                    cname = c_map.get(s.get("classroom_id"), "")
                    sname = u_map.get(s.get("student_id"), "")
                    tname = a_map.get(s.get("assignment_id"), "")
                    notifications.append({
                        "id": f"sub-{s['_id']}",
                        "type": "submission",
                        "icon": "fas fa-file-circle-check text-success",
                        "title": f"Task Submitted • {cname}",
                        "text": f'{sname} submitted work for "{tname}"',
                        "time": s.get("submitted_at") or "Recently",
                        "url": url_for("classrooms", class_id=str(s["classroom_id"]), tab="tab-tasks"),
                    })

                recent_joins = list(
                    db.classroom_members.find({"classroom_id": {"$in": c_ids}}).sort("_id", -1).limit(5)
                )
                j_uids = list({j["student_id"] for j in recent_joins if j.get("student_id")})
                ju_map = {u["_id"]: u.get("name", "") for u in db.users.find({"_id": {"$in": j_uids}}, {"name": 1})} if j_uids else {}
                for j in recent_joins:
                    cname = c_map.get(j.get("classroom_id"), "")
                    sname = ju_map.get(j.get("student_id"), "")
                    notifications.append({
                        "id": f"join-{j['_id']}",
                        "type": "enrollment",
                        "icon": "fas fa-user-plus text-success",
                        "title": f"New Student Joined • {cname}",
                        "text": f"{sname} joined {cname}",
                        "time": j.get("joined_at") or "Recently",
                        "url": url_for("classrooms", class_id=str(j["classroom_id"]), tab="tab-students"),
                    })

                recent_msgs = list(
                    db.classroom_messages.find({
                        "classroom_id": {"$in": c_ids},
                        "sender_id": {"$ne": uid},
                        "is_announcement": {"$in": [0, None, False]},
                    }).sort("_id", -1).limit(6)
                )
                m_uids = list({m["sender_id"] for m in recent_msgs if m.get("sender_id")})
                mu_map = {u["_id"]: u.get("name", "") for u in db.users.find({"_id": {"$in": m_uids}}, {"name": 1})} if m_uids else {}
                for m in recent_msgs:
                    cname = c_map.get(m.get("classroom_id"), "")
                    sname = mu_map.get(m.get("sender_id"), "")
                    msg_txt = m.get("message", "")
                    notifications.append({
                        "id": f"msg-{m['_id']}",
                        "type": "message",
                        "icon": "fas fa-comment-dots text-primary",
                        "title": f"Message from {sname} • {cname}",
                        "text": msg_txt[:80] + ("..." if len(msg_txt) > 80 else ""),
                        "time": m.get("created_at", ""),
                        "url": url_for(
                            "students",
                            student_id=str(m["sender_id"]),
                            classroom_id=str(m["classroom_id"]),
                            student_name=sname,
                            class_name=cname,
                        ),
                    })

            fac_quizzes = {q["_id"]: q for q in db.quizzes.find({"faculty_id": uid}, {"title": 1, "classroom_id": 1})}
            if fac_quizzes:
                recent_qsubs = list(
                    db.quiz_submissions.find({"quiz_id": {"$in": list(fac_quizzes.keys())}}).sort("_id", -1).limit(6)
                )
                for qsub in recent_qsubs:
                    q = fac_quizzes.get(qsub.get("quiz_id"), {})
                    cname = c_map.get(q.get("classroom_id"), "")
                    target_class = f" • {cname}" if cname else ""
                    notifications.append({
                        "id": f"quizsub-{qsub['_id']}",
                        "type": "quiz_result",
                        "icon": "fas fa-square-poll-vertical text-purple",
                        "title": f"Quiz Completed: {q.get('title', '')}{target_class}",
                        "text": f"{qsub.get('student_name', '')} scored {qsub.get('score', 0)}% ({qsub.get('correct_answers', 0)}/{qsub.get('total_questions', 0)})",
                        "time": qsub.get("submitted_at") or "Recently",
                        "url": url_for("quiz") + f"?view_quiz={qsub.get('quiz_id')}",
                    })

            fac_tests = {t["_id"]: t for t in db.tests.find({"faculty_id": uid}, {"title": 1})}
            if fac_tests:
                recent_test_events = list(
                    db.test_attempts.find({
                        "test_id": {"$in": list(fac_tests.keys())},
                        "status": {"$in": [TEST_STATUS_TERMINATED, TEST_STATUS_SUBMITTED, TEST_STATUS_EVALUATED]},
                    }).sort("_id", -1).limit(6)
                )
                te_uids = list({te["student_id"] for te in recent_test_events if te.get("student_id")})
                te_umap = {u["_id"]: u.get("name", "") for u in db.users.find({"_id": {"$in": te_uids}}, {"name": 1})} if te_uids else {}
                for te in recent_test_events:
                    is_term = te.get("status") == TEST_STATUS_TERMINATED
                    t_title = fac_tests.get(te.get("test_id"), {}).get("title", "")
                    sname = te_umap.get(te.get("student_id"), "")
                    notifications.append({
                        "id": f"testatt-{te['_id']}-{1 if is_term else 0}",
                        "type": "proctoring_alert" if is_term else "test_submission",
                        "icon": "fas fa-triangle-exclamation text-danger" if is_term else "fas fa-file-signature text-primary",
                        "title": f"{'Exam Terminated' if is_term else 'Test Submitted'}: {t_title}",
                        "text": (
                            f"{sname} reached {te.get('warning_count', 0)}/{te.get('max_warnings', 5)} warnings ({te.get('termination_reason') or 'Max warnings'})."
                            if is_term
                            else f"{sname} submitted ({te.get('total_score', 0)}/{te.get('max_marks', 0)} auto-scored, warnings: {te.get('warning_count', 0)}/{te.get('max_warnings', 5)})."
                        ),
                        "time": te.get("ended_at") or "Recently",
                        "url": url_for("faculty_test_manage", test_id=str(te["test_id"]), tab="proctoring" if is_term else "submissions"),
                    })

        else:
            if notif_vclass_on:
                try:
                    vclass_notifs = list(
                        db.notifications.find({"user_id": uid, "notif_type": "vclass", "is_read": 0}).sort("_id", -1).limit(5)
                    )
                    ref_ids = [vn["reference_id"] for vn in vclass_notifs if vn.get("reference_id")]
                    live_vs = {
                        vs["_id"]
                        for vs in db.vclass_sessions.find({"_id": {"$in": ref_ids}, "is_live": 1}, {"_id": 1})
                    } if ref_ids else set()
                    for vn in vclass_notifs:
                        if vn.get("reference_id") in live_vs:
                            notifications.append({
                                "id": f"vclassnotif-{vn['_id']}",
                                "type": "vclass",
                                "icon": "fas fa-video text-danger",
                                "title": vn.get("title", ""),
                                "text": vn.get("message", ""),
                                "time": vn.get("created_at") or "Live Now",
                                "url": vn.get("link_url") or url_for("vclass_hub"),
                            })
                except Exception:
                    pass

            if notif_assign_test_on:
                try:
                    st_tests = fetch_student_tests_for_user(db, uid)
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

            my_cids = [m["classroom_id"] for m in db.classroom_members.find({"student_id": uid}, {"classroom_id": 1})]
            my_classes = {c["_id"]: c for c in db.classrooms.find({"_id": {"$in": my_cids}})} if my_cids else {}

            if notif_assign_test_on:
                submitted_qids = {
                    qs["quiz_id"]
                    for qs in db.quiz_submissions.find({"student_id": uid}, {"quiz_id": 1})
                    if qs.get("quiz_id")
                }
                q_query = {
                    "status": "active",
                    "$or": [{"classroom_id": None}, *([{"classroom_id": {"$in": my_cids}}] if my_cids else [])],
                    **({"_id": {"$nin": list(submitted_qids)}} if submitted_qids else {}),
                }
                active_quizzes = list(db.quizzes.find(q_query).sort("_id", -1).limit(4))
                qf_ids = list({aq["faculty_id"] for aq in active_quizzes if aq.get("faculty_id")})
                qf_map = {u["_id"]: u.get("name", "") for u in db.users.find({"_id": {"$in": qf_ids}}, {"name": 1})} if qf_ids else {}
                for aq in active_quizzes:
                    try:
                        q_count = len(json.loads(aq.get("quiz_data") or "[]"))
                    except Exception:
                        q_count = 0
                    cname = my_classes.get(aq.get("classroom_id"), {}).get("class_name", "")
                    dur_txt = f"{aq['duration_minutes']}m • " if aq.get("duration_minutes") else ""
                    class_txt = f" • {cname}" if cname else ""
                    notifications.append({
                        "id": f"livequiz-{aq['_id']}",
                        "type": "quiz",
                        "icon": "fas fa-bolt text-warning",
                        "title": f"Live Quiz: {aq.get('title', '')}{class_txt}",
                        "text": f"Professor {qf_map.get(aq.get('faculty_id'), '')} started a live quiz ({dur_txt}{q_count} questions). Click to attempt now!",
                        "time": aq.get("started_at") or aq.get("created_at") or "Now Active",
                        "url": url_for("quiz_take", quiz_id=str(aq["_id"])),
                    })

            announcements = list(
                db.classroom_messages.find({"student_id": uid, "sender_id": {"$ne": uid}}).sort("_id", -1).limit(6)
            )
            ann_uids = list({a["sender_id"] for a in announcements if a.get("sender_id")})
            ann_umap = {u["_id"]: u.get("name", "") for u in db.users.find({"_id": {"$in": ann_uids}}, {"name": 1})} if ann_uids else {}
            for a in announcements:
                is_ann = int(a.get("is_announcement") or 0) == 1
                cname = my_classes.get(a.get("classroom_id"), {}).get("class_name", "")
                fname = ann_umap.get(a.get("sender_id"), "")
                msg_txt = a.get("message", "")
                notifications.append({
                    "id": f"{'ann' if is_ann else 'msg'}-{a['_id']}",
                    "type": "announcement" if is_ann else "message",
                    "icon": "fas fa-bullhorn text-warning" if is_ann else "fas fa-comment-dots text-primary",
                    "title": f"{'Announcement' if is_ann else 'Message'} from {fname} • {cname}",
                    "text": msg_txt[:80] + ("..." if len(msg_txt) > 80 else ""),
                    "time": a.get("created_at", ""),
                    "url": url_for("classrooms", class_id=str(a["classroom_id"]), tab="tab-student-comms"),
                })

            if notif_assign_test_on:
                recent_tasks = list(
                    db.classroom_assignments.find({"student_id": uid}).sort("_id", -1).limit(6)
                )
                rt_fids = list({t["faculty_id"] for t in recent_tasks if t.get("faculty_id")})
                rt_fmap = {u["_id"]: u.get("name", "") for u in db.users.find({"_id": {"$in": rt_fids}}, {"name": 1})} if rt_fids else {}
                for t in recent_tasks:
                    cname = my_classes.get(t.get("classroom_id"), {}).get("class_name", "")
                    fname = rt_fmap.get(t.get("faculty_id"), "")
                    notifications.append({
                        "id": f"cassign-{t['_id']}",
                        "type": "assignment",
                        "icon": "fas fa-clipboard-list text-primary",
                        "title": f"New Task Assigned • {cname}",
                        "text": f'"{t.get("task_name", "")}" ({t.get("subject", "")}) assigned by {fname}. Due: {t.get("deadline", "")}',
                        "time": t.get("created_at") or "Recently",
                        "url": url_for("classrooms", class_id=str(t["classroom_id"]), tab="tab-student-tasks"),
                    })

            if my_cids:
                viewed_rids = {
                    rv["resource_id"]
                    for rv in db.resource_views.find({"student_id": uid}, {"resource_id": 1})
                    if rv.get("resource_id")
                }
                res_query = {
                    "classroom_id": {"$in": my_cids},
                    **({"_id": {"$nin": list(viewed_rids)}} if viewed_rids else {}),
                }
                recent_res = list(db.classroom_resources.find(res_query).sort("_id", -1).limit(6))
                up_ids = list({r["uploader_id"] for r in recent_res if r.get("uploader_id")})
                up_map = {u["_id"]: u.get("name", "") for u in db.users.find({"_id": {"$in": up_ids}}, {"name": 1})} if up_ids else {}
                for res_item in recent_res:
                    cname = my_classes.get(res_item.get("classroom_id"), {}).get("class_name", "")
                    notifications.append({
                        "id": f"res-{res_item['_id']}",
                        "type": "resource",
                        "icon": "fas fa-folder-open text-info",
                        "title": f"New Study Material • {cname}",
                        "text": f"{res_item.get('title', '')} ({str(res_item.get('resource_type', 'file')).upper()}) shared by {up_map.get(res_item.get('uploader_id'), '')}",
                        "time": res_item.get("created_at", ""),
                        "url": url_for("classrooms", class_id=str(res_item["classroom_id"]), tab="tab-student-materials"),
                    })

            recent_graded = list(
                db.classroom_submissions.find({
                    "student_id": uid,
                    "$or": [{"grade": {"$nin": ["", None]}}, {"feedback": {"$nin": ["", None]}}],
                }).sort("_id", -1).limit(4)
            )
            if recent_graded:
                ga_ids = [g["assignment_id"] for g in recent_graded if g.get("assignment_id")]
                ga_map = {a["_id"]: a for a in db.classroom_assignments.find({"_id": {"$in": ga_ids}}, {"task_name": 1, "faculty_id": 1})}
                gf_ids = list({a["faculty_id"] for a in ga_map.values() if a.get("faculty_id")})
                gf_map = {u["_id"]: u.get("name", "") for u in db.users.find({"_id": {"$in": gf_ids}}, {"name": 1})} if gf_ids else {}
                for g in recent_graded:
                    ca = ga_map.get(g.get("assignment_id"), {})
                    cname = my_classes.get(g.get("classroom_id"), {}).get("class_name", "")
                    fname = gf_map.get(ca.get("faculty_id"), "")
                    grade_txt = f"Grade: {g['grade']}" if g.get("grade") else "Reviewed"
                    notifications.append({
                        "id": f"grade-{g['_id']}",
                        "type": "grade",
                        "icon": "fas fa-award text-warning",
                        "title": f"Assignment Graded • {cname}",
                        "text": f'"{ca.get("task_name", "")}" evaluated by {fname}. {grade_txt}',
                        "time": g.get("graded_at") or "Recently",
                        "url": url_for("classrooms", class_id=str(g["classroom_id"]), tab="tab-student-tasks"),
                    })

            tasks_due = list(
                db.tasks.find({
                    "user_id": uid,
                    "status": "Pending",
                    "deadline": {"$gte": today_str, "$lte": limit_str},
                }).sort("deadline", 1).limit(3)
            )
            for t in tasks_due:
                notifications.append({
                    "id": f"task-{t['_id']}",
                    "type": "task",
                    "icon": "fas fa-clock text-danger",
                    "title": f"Task Due: {t.get('task_name', '')}",
                    "text": f"{t.get('subject', '')} • Deadline: {t.get('deadline', '')}",
                    "time": "Due Soon",
                    "url": url_for("tasks"),
                })
    except Exception:
        pass

    db_read_ids = set()
    try:
        db_read_ids = {
            r["notif_id"]
            for r in db.notification_reads.find({"user_id": uid}, {"notif_id": 1})
            if r.get("notif_id")
        }
    except Exception:
        pass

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
    uid = to_object_id(session["user_id"])
    data = request.get_json(silent=True) or {}
    ids_to_mark = []

    if data.get("all"):
        ids_to_mark = data.get("ids", [])
    elif data.get("id"):
        ids_to_mark = [data.get("id")]

    db = get_db()
    ts = now_str()
    try:
        for item_id in ids_to_mark:
            item_id_str = str(item_id).strip()
            if not item_id_str:
                continue
            db.notification_reads.update_one(
                {"user_id": uid, "notif_id": item_id_str},
                {"$setOnInsert": {"user_id": uid, "notif_id": item_id_str, "read_at": ts}},
                upsert=True,
            )
            if item_id_str.startswith("vclassnotif-"):
                nid = to_object_id(item_id_str.split("-", 1)[1])
                if nid:
                    db.notifications.update_one({"_id": nid, "user_id": uid}, {"$set": {"is_read": 1}})
            if item_id_str.startswith("msg-") or item_id_str.startswith("dm-") or item_id_str.startswith("ann-"):
                mid = to_object_id(item_id_str.split("-", 1)[1])
                if mid:
                    field = "read_by_faculty" if session.get("user_type") == "faculty" else "read_by_student"
                    db.classroom_messages.update_one({"_id": mid}, {"$set": {field: 1}})
    except Exception:
        pass

    all_reads = [
        row["notif_id"]
        for row in db.notification_reads.find({"user_id": uid}, {"notif_id": 1})
        if row.get("notif_id")
    ]
    session["read_notifications"] = all_reads
    return jsonify({"success": True, "read_count": len(all_reads)})
