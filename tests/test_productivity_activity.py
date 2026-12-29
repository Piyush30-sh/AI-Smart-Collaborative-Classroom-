import importlib
import os
import tempfile
import unittest
from datetime import date, timedelta

from utils.productivity_tracker import (
    calculate_productivity_score,
    get_faculty_activity_metrics,
    get_faculty_weekly_analytics,
    get_student_today_hours,
    get_study_streak,
    get_weekly_stats,
    log_user_activity,
)


def setup_isolated_app():
    db_fd, db_path = tempfile.mkstemp(suffix=".db")
    os.close(db_fd)
    upload_dir = tempfile.mkdtemp()
    os.environ["DATABASE_PATH"] = db_path
    os.environ["UPLOAD_FOLDER"] = upload_dir
    module = importlib.import_module("app")
    module.app.config.update(TESTING=True, SECRET_KEY="test-secret")
    module.DATABASE = db_path
    module.UPLOAD_FOLDER = upload_dir
    module.init_db()
    return module, module.app.test_client()


class ProductivityActivityTrackingTestCase(unittest.TestCase):
    def test_student_all_activities_update_streaks_hours_and_graphs(self):
        module, client = setup_isolated_app()

        client.post(
            "/signup",
            data={
                "name": "Prof Ada",
                "email": "ada.analytics@cs.edu",
                "password": "password123",
                "user_type": "faculty",
            },
        )
        client.post(
            "/signup",
            data={
                "name": "Student Alan",
                "email": "alan.analytics@cs.edu",
                "password": "password123",
                "user_type": "student",
            },
        )

        client.post("/login", data={"email": "ada.analytics@cs.edu", "password": "password123"})
        client.post("/classrooms", data={"class_name": "Systems Lab"})

        conn = module.get_db()
        faculty = conn.execute("SELECT id FROM users WHERE email='ada.analytics@cs.edu'").fetchone()
        student = conn.execute("SELECT id FROM users WHERE email='alan.analytics@cs.edu'").fetchone()
        classroom = conn.execute("SELECT id FROM classrooms WHERE class_name='Systems Lab'").fetchone()
        conn.close()

        # Switch to student session properly via /logout first
        client.get("/logout")
        client.post("/login", data={"email": "alan.analytics@cs.edu", "password": "password123"})
        # Enroll student into classroom
        conn = module.get_db()
        c_row = conn.execute("SELECT class_code FROM classrooms WHERE id=?", (classroom["id"],)).fetchone()
        conn.close()
        client.post("/classrooms/join", data={"class_code": c_row["class_code"]})

        # Baseline must be 0
        summary0 = client.get("/api/analytics/summary").get_json()
        self.assertTrue(summary0["ok"])
        self.assertEqual(summary0["role"], "student")
        self.assertEqual(summary0["streak"], 0)
        self.assertEqual(summary0["today_hours"], 0.0)
        self.assertEqual(summary0["weekly_data"]["hours"][-1], 0.0)

        today_str = date.today().strftime("%Y-%m-%d")
        yesterday_str = (date.today() - timedelta(days=1)).strftime("%Y-%m-%d")

        # 1. V-Class attendance yesterday + today drives streak=2 and today_hours >= 0.5
        conn = module.get_db()
        cur = conn.execute(
            """INSERT INTO vclass_sessions
               (classroom_id, faculty_id, class_code, title, room_name, proctored, is_live, started_at)
               VALUES (?, ?, ?, 'Lecture 1', 'room-lec-1', 0, 0, ?)""",
            (classroom["id"], faculty["id"], c_row["class_code"], f"{yesterday_str} 10:00:00"),
        )
        vs1_id = cur.lastrowid
        conn.execute(
            """INSERT INTO vclass_attendance
               (session_id, student_id, status, joined_at, left_at)
               VALUES (?, ?, 'Present', ?, ?)""",
            (vs1_id, student["id"], f"{yesterday_str} 10:05:00", f"{yesterday_str} 10:35:00"),
        )

        cur = conn.execute(
            """INSERT INTO vclass_sessions
               (classroom_id, faculty_id, class_code, title, room_name, proctored, is_live, started_at)
               VALUES (?, ?, ?, 'Lecture 2', 'room-lec-2', 1, 1, ?)""",
            (classroom["id"], faculty["id"], c_row["class_code"], f"{today_str} 09:00:00"),
        )
        vs2_id = cur.lastrowid
        conn.execute(
            """INSERT INTO vclass_attendance
               (session_id, student_id, status, joined_at, left_at)
               VALUES (?, ?, 'Present', ?, ?)""",
            (vs2_id, student["id"], f"{today_str} 09:00:00", f"{today_str} 09:30:00"),
        )
        conn.commit()

        streak_after_vc = get_study_streak(student["id"], conn)
        hours_after_vc = get_student_today_hours(student["id"], conn)
        weekly_after_vc = get_weekly_stats(student["id"], conn)
        self.assertEqual(streak_after_vc, 2)
        self.assertGreaterEqual(hours_after_vc, 0.5)
        self.assertGreaterEqual(weekly_after_vc["hours"][-2], 0.5)
        self.assertEqual(weekly_after_vc["hours"][-1], hours_after_vc)

        # 2. Recent/existing features: revision note, completed classroom assignment, classroom message, quiz, test
        conn.execute(
            """INSERT INTO revision_notes
               (classroom_id, uploader_id, subject_name, title, description, file_path, file_name, created_at)
               VALUES (?, ?, 'OS', 'OS Cheatsheet', 'Notes', 'os.pdf', 'os.pdf', ?)""",
            (classroom["id"], student["id"], f"{today_str} 10:00:00"),
        )
        conn.execute(
            """INSERT INTO classroom_assignments
               (classroom_id, faculty_id, student_id, task_name, subject, deadline, status, created_at)
               VALUES (?, ?, ?, 'Lab Exercise 1', 'OS', ?, 'Completed', ?)""",
            (classroom["id"], faculty["id"], student["id"], today_str, f"{today_str} 08:00:00"),
        )
        conn.execute(
            """INSERT INTO classroom_messages
               (classroom_id, faculty_id, student_id, sender_id, message, created_at)
               VALUES (?, ?, ?, ?, 'Question about Lab 1', ?)""",
            (classroom["id"], faculty["id"], student["id"], student["id"], f"{today_str} 10:45:00"),
        )
        conn.execute(
            """INSERT INTO quiz_attempts
               (user_id, source_name, total_questions, correct_answers, score, quiz_data, quiz_results, created_at)
               VALUES (?, 'Kernel Scheduling', 5, 4, 80, '[]', '[]', ?)""",
            (student["id"], f"{today_str} 11:00:00"),
        )
        conn.commit()

        hours_after_core = get_student_today_hours(student["id"], conn)
        score_after_core = calculate_productivity_score(student["id"], conn)
        self.assertGreater(hours_after_core, hours_after_vc)
        self.assertGreater(score_after_core, 0)
        conn.close()

        # 3. Upcoming custom feature logged via POST /api/activity/log
        log_resp = client.post(
            "/api/activity/log",
            json={
                "activity_type": "ai_flashcard_review",
                "category": "revision",
                "title": "Reviewed 25 Virtual Memory flashcards",
                "duration_hours": 1.25,
            },
        )
        self.assertEqual(log_resp.status_code, 201)
        log_json = log_resp.get_json()
        self.assertTrue(log_json["ok"])
        self.assertTrue(log_json["recorded"])
        self.assertGreaterEqual(log_json["today_hours"], round(hours_after_core + 1.25, 2))
        self.assertEqual(log_json["weekly_data"]["hours"][-1], log_json["today_hours"])
        self.assertGreaterEqual(log_json["streak"], 2)

        # Deduplication test for log_user_activity
        conn = module.get_db()
        first = log_user_activity(
            student["id"],
            "peer_review",
            conn=conn,
            reference_table="future_reviews",
            reference_id=42,
        )
        second = log_user_activity(
            student["id"],
            "peer_review",
            conn=conn,
            reference_table="future_reviews",
            reference_id=42,
        )
        self.assertTrue(first)
        self.assertFalse(second)
        conn.close()

        # Dashboard HTML renders updated metrics and weekly chart payload cleanly
        dash_html = client.get("/dashboard").get_data(as_text=True)
        self.assertIn("weeklyChart", dash_html)
        self.assertIn(str(log_json["today_hours"]), dash_html)

    def test_faculty_vclass_and_custom_activities_update_metrics_and_graph(self):
        module, client = setup_isolated_app()

        client.post(
            "/signup",
            data={
                "name": "Prof Turing",
                "email": "turing.analytics@cs.edu",
                "password": "password123",
                "user_type": "faculty",
            },
        )
        client.post(
            "/signup",
            data={
                "name": "Student Grace",
                "email": "grace.analytics@cs.edu",
                "password": "password123",
                "user_type": "student",
            },
        )

        client.post("/login", data={"email": "turing.analytics@cs.edu", "password": "password123"})
        client.post("/classrooms", data={"class_name": "Theory of Computation"})

        conn = module.get_db()
        faculty = conn.execute("SELECT id FROM users WHERE email='turing.analytics@cs.edu'").fetchone()
        student = conn.execute("SELECT id FROM users WHERE email='grace.analytics@cs.edu'").fetchone()
        classroom = conn.execute("SELECT id, class_code FROM classrooms WHERE class_name='Theory of Computation'").fetchone()
        today_str = date.today().strftime("%Y-%m-%d")

        # Enroll student and record V-Class session + attendance + graded submission
        conn.execute(
            "INSERT INTO classroom_members (classroom_id, student_id) VALUES (?, ?)",
            (classroom["id"], student["id"]),
        )
        cur = conn.execute(
            """INSERT INTO vclass_sessions
               (classroom_id, faculty_id, class_code, title, room_name, proctored, is_live, started_at, ended_at)
               VALUES (?, ?, ?, 'Automata Live', 'room-auto-1', 0, 0, ?, ?)""",
            (classroom["id"], faculty["id"], classroom["class_code"], f"{today_str} 09:00:00", f"{today_str} 10:00:00"),
        )
        sess_id = cur.lastrowid
        conn.execute(
            """INSERT INTO vclass_attendance
               (session_id, student_id, status, joined_at, left_at)
               VALUES (?, ?, 'Present', ?, ?)""",
            (sess_id, student["id"], f"{today_str} 09:02:00", f"{today_str} 10:00:00"),
        )
        conn.commit()

        metrics_vc = get_faculty_activity_metrics(faculty["id"], conn)
        analytics_vc = get_faculty_weekly_analytics(faculty["id"], conn)
        self.assertGreaterEqual(metrics_vc["faculty_streak"], 1)
        self.assertGreaterEqual(metrics_vc["faculty_today_hours"], 1.0)
        self.assertGreater(metrics_vc["engagement_score"], 0)
        self.assertEqual(analytics_vc["total_vclass"], 2)
        self.assertGreaterEqual(analytics_vc["total_tests_resources"], 2)
        conn.close()

        # Upcoming faculty custom feature logged via API increments metrics and chart series
        api_res = client.post(
            "/api/activity/log",
            json={
                "activity_type": "ai_rubric_generation",
                "category": "teaching",
                "title": "Generated Automata Rubric",
                "duration_hours": 0.75,
            },
        )
        self.assertEqual(api_res.status_code, 201)
        data = api_res.get_json()
        self.assertEqual(data["role"], "faculty")
        self.assertGreaterEqual(data["faculty_today_hours"], round(metrics_vc["faculty_today_hours"] + 0.75, 2))
        self.assertGreater(data["analytics"]["total_tests_resources"], analytics_vc["total_tests_resources"])

        # Summary endpoint and faculty dashboard HTML match
        summary = client.get("/api/analytics/summary").get_json()
        self.assertEqual(summary["faculty_today_hours"], data["faculty_today_hours"])
        fdash_html = client.get("/faculty-dashboard").get_data(as_text=True)
        self.assertIn("Tests, V-Class &amp; Docs", fdash_html)

    def test_dynamic_streak_pending_active_and_broken_states(self):
        module, client = setup_isolated_app()

        client.post(
            "/signup",
            data={
                "name": "Streak Tester",
                "email": "streak.tester@cs.edu",
                "password": "password123",
                "user_type": "student",
            },
        )
        client.post("/login", data={"email": "streak.tester@cs.edu", "password": "password123"})

        yesterday_str = (date.today() - timedelta(days=1)).strftime("%Y-%m-%d")
        two_days_ago_str = (date.today() - timedelta(days=2)).strftime("%Y-%m-%d")
        four_days_ago_str = (date.today() - timedelta(days=4)).strftime("%Y-%m-%d")

        conn = module.get_db()
        stu = conn.execute("SELECT id FROM users WHERE email='streak.tester@cs.edu'").fetchone()

        # Case 1: Pending state (active 2 days ago + yesterday, nothing today yet)
        conn.execute(
            "INSERT INTO study_sessions (user_id, subject, hours, date) VALUES (?, 'OS', 1.0, ?)",
            (stu["id"], two_days_ago_str),
        )
        conn.execute(
            "INSERT INTO study_sessions (user_id, subject, hours, date) VALUES (?, 'OS', 1.0, ?)",
            (stu["id"], yesterday_str),
        )
        conn.execute(
            "UPDATE users SET current_streak=2, longest_streak=2, last_activity_date=? WHERE id=?",
            (yesterday_str, stu["id"]),
        )
        conn.commit()
        conn.close()

        pending_summary = client.get("/api/analytics/summary").get_json()
        self.assertEqual(pending_summary["streak"], 2)
        self.assertEqual(pending_summary["streak_state"]["status"], "pending")
        self.assertEqual(pending_summary["streak_state"]["next_streak"], 3)
        self.assertFalse(pending_summary["streak_state"]["streak_broken"])

        pending_html = client.get("/dashboard").get_data(as_text=True)
        self.assertIn("streak-card--pending", pending_html)
        self.assertIn("Complete 1 activity to reach 3 days!", pending_html)

        # Case 2: Complete 1 qualifying activity today -> Pending (2) increments to Active (3)
        log_resp = client.post(
            "/api/activity/log",
            json={
                "activity_type": "practice_study",
                "title": "Solved OS practice sheet",
                "duration_hours": 0.5,
            },
        )
        self.assertEqual(log_resp.status_code, 201)
        active_json = log_resp.get_json()
        self.assertEqual(active_json["streak"], 3)
        self.assertEqual(active_json["streak_state"]["status"], "active")
        self.assertTrue(active_json["streak_state"]["just_incremented"])
        self.assertEqual(active_json["streak_state"]["longest_streak"], 3)

        active_html = client.get("/dashboard").get_data(as_text=True)
        self.assertIn("streak-card--active", active_html)
        self.assertIn("Streak active for today!", active_html)

        # Case 3: Broken streak (last_activity_date < yesterday, current_streak = 5)
        conn = module.get_db()
        conn.execute(
            "DELETE FROM study_sessions WHERE user_id=?",
            (stu["id"],),
        )
        conn.execute(
            "DELETE FROM user_activities WHERE user_id=?",
            (stu["id"],),
        )
        conn.execute(
            """UPDATE users
               SET current_streak=5, longest_streak=5, last_activity_date=?,
                   streak_broken_alert=0, previous_streak=0
               WHERE id=?""",
            (four_days_ago_str, stu["id"]),
        )
        conn.commit()
        conn.close()

        broken_html = client.get("/dashboard").get_data(as_text=True)
        self.assertIn("Your 5-day streak broke!", broken_html)
        self.assertIn("Start Fresh Today", broken_html)
        self.assertIn("streakBrokenOverlay", broken_html)

        conn = module.get_db()
        u_after = conn.execute(
            "SELECT current_streak, previous_streak, streak_broken_alert FROM users WHERE id=?",
            (stu["id"],),
        ).fetchone()
        conn.close()
        self.assertEqual(u_after["current_streak"], 0)
        self.assertEqual(u_after["previous_streak"], 5)
        self.assertEqual(u_after["streak_broken_alert"], 1)

        # Dismiss broken alert -> persistent clear in SQLite, not repeated on refresh
        dismiss_res = client.post("/api/streak/dismiss-broken", json={})
        self.assertEqual(dismiss_res.status_code, 200)
        self.assertTrue(dismiss_res.get_json()["ok"])

        refreshed_html = client.get("/dashboard").get_data(as_text=True)
        self.assertNotIn("Your 5-day streak broke!", refreshed_html)
        self.assertNotIn("streakBrokenOverlay", refreshed_html)


if __name__ == "__main__":
    unittest.main()
