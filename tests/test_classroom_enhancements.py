import importlib
import io
import os
import tempfile
import unittest
from datetime import date, timedelta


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


class ClassroomEnhancementsTestCase(unittest.TestCase):
    def test_assignment_submission_badges_late_overdue_and_faculty_post_due_report(self):
        module, client = setup_isolated_app()

        # Register faculty + 3 students
        client.post("/signup", data={"name": "Prof Linnaeus", "email": "linnaeus@cs.edu", "password": "password123", "user_type": "faculty"})
        client.post("/signup", data={"name": "OnTime Student", "email": "ontime@cs.edu", "password": "password123", "user_type": "student"})
        client.post("/signup", data={"name": "Late Student", "email": "late@cs.edu", "password": "password123", "user_type": "student"})
        client.post("/signup", data={"name": "Missed Student", "email": "missed@cs.edu", "password": "password123", "user_type": "student"})

        # Faculty creates classroom
        client.post("/login", data={"email": "linnaeus@cs.edu", "password": "password123"})
        client.post("/classrooms", data={"class_name": "Distributed Systems"})

        conn = module.get_db()
        cls = conn.execute("SELECT id, class_code, faculty_id FROM classrooms WHERE class_name='Distributed Systems'").fetchone()
        ontime_stu = conn.execute("SELECT id FROM users WHERE email='ontime@cs.edu'").fetchone()
        late_stu = conn.execute("SELECT id FROM users WHERE email='late@cs.edu'").fetchone()
        missed_stu = conn.execute("SELECT id FROM users WHERE email='missed@cs.edu'").fetchone()
        conn.close()

        # Enroll all 3 students via POST /classrooms
        for email in ("ontime@cs.edu", "late@cs.edu", "missed@cs.edu"):
            client.get("/logout")
            client.post("/login", data={"email": email, "password": "password123"})
            client.post("/classrooms", data={"class_code": cls["class_code"]})

        # Seed a past-due assignment distributed to all 3 students + an active future assignment
        past_dl = (date.today() - timedelta(days=2)).strftime("%Y-%m-%d")
        future_dl = (date.today() + timedelta(days=5)).strftime("%Y-%m-%d")

        conn = module.get_db()
        cur1 = conn.execute(
            """INSERT INTO classroom_assignments
               (classroom_id, faculty_id, student_id, task_name, subject, deadline, instructions, status)
               VALUES (?, ?, ?, 'Paxos Proof', 'DS', ?, 'Prove safety', 'Assigned')""",
            (cls["id"], cls["faculty_id"], ontime_stu["id"], past_dl),
        )
        a_ontime_id = cur1.lastrowid
        # Seed an on-time submission (3 days ago, before past_dl)
        early_ts = (date.today() - timedelta(days=3)).strftime("%Y-%m-%d 14:15:00")
        conn.execute(
            """INSERT INTO classroom_submissions
               (assignment_id, classroom_id, student_id, submission_text, submitted_at, status, is_late)
               VALUES (?, ?, ?, 'On-time proof attached', ?, 'Submitted', 0)""",
            (a_ontime_id, cls["id"], ontime_stu["id"], early_ts),
        )
        conn.execute("UPDATE classroom_assignments SET status='Submitted' WHERE id=?", (a_ontime_id,))

        cur2 = conn.execute(
            """INSERT INTO classroom_assignments
               (classroom_id, faculty_id, student_id, task_name, subject, deadline, instructions, status)
               VALUES (?, ?, ?, 'Paxos Proof', 'DS', ?, 'Prove safety', 'Assigned')""",
            (cls["id"], cls["faculty_id"], late_stu["id"], past_dl),
        )
        a_late_id = cur2.lastrowid

        cur3 = conn.execute(
            """INSERT INTO classroom_assignments
               (classroom_id, faculty_id, student_id, task_name, subject, deadline, instructions, status)
               VALUES (?, ?, ?, 'Paxos Proof', 'DS', ?, 'Prove safety', 'Assigned')""",
            (cls["id"], cls["faculty_id"], missed_stu["id"], past_dl),
        )
        _ = cur3.lastrowid

        conn.execute(
            """INSERT INTO classroom_assignments
               (classroom_id, faculty_id, student_id, task_name, subject, deadline, instructions, status)
               VALUES (?, ?, ?, 'Raft Lab', 'DS', ?, 'Implement leader election', 'Assigned')""",
            (cls["id"], cls["faculty_id"], ontime_stu["id"], future_dl),
        )
        conn.commit()
        conn.close()

        # 1. Late student submits AFTER past_dl -> automatically flagged Submitted Late
        client.get("/logout")
        client.post("/login", data={"email": "late@cs.edu", "password": "password123"})
        resp = client.post(
            f"/classrooms/assignments/{a_late_id}/submit",
            data={"submission_text": "Submitted after deadline"},
            follow_redirects=True,
        )
        self.assertEqual(resp.status_code, 200)
        late_html = resp.get_data(as_text=True)
        self.assertIn("Submitted Late", late_html)
        self.assertIn("Submitted on", late_html)
        self.assertIn("View Submission", late_html)

        # 2. OnTime student sees green Submitted badge, formatted timestamp, and View Submission
        client.get("/logout")
        client.post("/login", data={"email": "ontime@cs.edu", "password": "password123"})
        ontime_html = client.get(f"/classrooms?class_id={cls['id']}&tab=tab-student-tasks").get_data(as_text=True)
        self.assertIn("Submitted on", ontime_html)
        self.assertIn("View Submission", ontime_html)

        # 3. Missed student sees Missed / Overdue badge
        client.get("/logout")
        client.post("/login", data={"email": "missed@cs.edu", "password": "password123"})
        missed_html = client.get(f"/classrooms?class_id={cls['id']}&tab=tab-student-tasks").get_data(as_text=True)
        self.assertIn("Missed / Overdue", missed_html)

        # 4. Faculty sees auto-expanded Post-Due-Date report with accurate SQLite counts and student table
        client.get("/logout")
        client.post("/login", data={"email": "linnaeus@cs.edu", "password": "password123"})
        fac_html = client.get(f"/classrooms?class_id={cls['id']}&tab=tab-tasks").get_data(as_text=True)
        self.assertIn("View Submissions &amp; Post-Due-Date Results", fac_html)
        self.assertIn("Due Date Passed", fac_html)
        self.assertIn("collapse show", fac_html)
        self.assertIn(f"#{ontime_stu['id']}", fac_html)
        self.assertIn(f"#{late_stu['id']}", fac_html)
        self.assertIn(f"#{missed_stu['id']}", fac_html)
        self.assertIn("Not Submitted", fac_html)
        self.assertIn("Submitted Late", fac_html)

        # 5. Student & Faculty main dashboards reflect assignment submissions live
        # Fetch future Raft Lab assignment id for OnTime Student
        conn = module.get_db()
        raft_row = conn.execute(
            "SELECT id FROM classroom_assignments WHERE task_name='Raft Lab' AND student_id=?",
            (ontime_stu["id"],),
        ).fetchone()
        conn.close()

        client.get("/logout")
        client.post("/login", data={"email": "ontime@cs.edu", "password": "password123"})
        dash_before = client.get("/dashboard").get_data(as_text=True)
        self.assertIn("Raft Lab", dash_before)
        self.assertIn("1 Active", dash_before)

        # Submit Raft Lab (consume redirect/flash) -> disappears from student Upcoming Deadlines & Pending Assignments
        client.post(
            f"/classrooms/assignments/{raft_row['id']}/submit",
            data={"submission_text": "Raft leader election complete"},
            follow_redirects=True,
        )
        dash_after = client.get("/dashboard").get_data(as_text=True)
        self.assertNotIn("Raft Lab", dash_after)
        self.assertIn("0 Active", dash_after)
        self.assertIn("No pending deadlines or tasks.", dash_after)

        # Faculty dashboard "Recent Classroom Assignments" shows Submitted + timestamp (not stuck on In Progress)
        client.get("/logout")
        client.post("/login", data={"email": "linnaeus@cs.edu", "password": "password123"})
        fac_dash = client.get("/faculty-dashboard").get_data(as_text=True)
        self.assertIn("Raft Lab", fac_dash)
        self.assertIn("Submitted", fac_dash)
        self.assertIn("Submitted Late", fac_dash)
        self.assertNotIn("fa-spinner fa-spin me-1\"></i>In Progress", fac_dash)

    def test_classroom_resources_mark_viewed_persists_across_refresh_and_triggers_on_new_upload(self):
        module, client = setup_isolated_app()

        client.post("/signup", data={"name": "Prof Hopper", "email": "hopper.res@cs.edu", "password": "password123", "user_type": "faculty"})
        client.post("/signup", data={"name": "Student Ada", "email": "ada.res@cs.edu", "password": "password123", "user_type": "student"})

        client.post("/login", data={"email": "hopper.res@cs.edu", "password": "password123"})
        client.post("/classrooms", data={"class_name": "Algorithms 202"})

        conn = module.get_db()
        cls = conn.execute("SELECT id, class_code FROM classrooms WHERE class_name='Algorithms 202'").fetchone()
        conn.close()

        client.get("/logout")
        client.post("/login", data={"email": "ada.res@cs.edu", "password": "password123"})
        client.post("/classrooms", data={"class_code": cls["class_code"]})

        # Faculty uploads Resource #1
        client.get("/logout")
        client.post("/login", data={"email": "hopper.res@cs.edu", "password": "password123"})
        client.post(
            f"/classrooms/{cls['id']}/resources/upload",
            data={
                "title": "Graph Algorithms Slides",
                "description": "BFS & DFS notes",
                "resource_type": "file",
                "resource_file": (io.BytesIO(b"%PDF-1.4 graph notes"), "graphs.pdf"),
            },
            content_type="multipart/form-data",
        )

        # Student sees unread banner + 1 badge + notification before mark-viewed
        client.get("/logout")
        client.post("/login", data={"email": "ada.res@cs.edu", "password": "password123"})
        page1 = client.get(f"/classrooms?class_id={cls['id']}&tab=tab-student-tasks").get_data(as_text=True)
        self.assertIn("unreadResourcesBanner", page1)
        self.assertIn('"unreadResourcesCount": 1', page1)
        notifs1 = client.get("/api/notifications").get_json()
        self.assertTrue(any(n["type"] == "resource" for n in notifs1["notifications"]))

        # Background POST marks resources viewed in SQLite
        mark_resp = client.post(f"/api/classroom/{cls['class_code']}/resources/mark-viewed", json={})
        self.assertEqual(mark_resp.status_code, 200)
        mark_json = mark_resp.get_json()
        self.assertTrue(mark_json["ok"])
        self.assertEqual(mark_json["unread_count"], 0)

        # Refreshing the page does NOT bring back popup banner, badge count, or bell notification
        page2 = client.get(f"/classrooms?class_id={cls['id']}").get_data(as_text=True)
        self.assertNotIn("unreadResourcesBanner", page2)
        self.assertIn('"unreadResourcesCount": 0', page2)
        notifs2 = client.get("/api/notifications").get_json()
        self.assertFalse(any(n["type"] == "resource" for n in notifs2["notifications"]))

        # Faculty sees unread count on tab-resources initially, and after mark-viewed it disappears on refresh too
        client.get("/logout")
        client.post("/login", data={"email": "hopper.res@cs.edu", "password": "password123"})
        fac_page1 = client.get(f"/classrooms?class_id={cls['id']}").get_data(as_text=True)
        self.assertIn('"unreadResourcesCount": 1', fac_page1)
        fac_mark = client.post(f"/api/classroom/{cls['class_code']}/resources/mark-viewed", json={}).get_json()
        self.assertEqual(fac_mark["unread_count"], 0)
        fac_page2 = client.get(f"/classrooms?class_id={cls['id']}").get_data(as_text=True)
        self.assertIn('"unreadResourcesCount": 0', fac_page2)

        # Faculty uploads a NEW Resource #2 -> popup & notification return for ONLY the new resource
        client.post(
            f"/classrooms/{cls['id']}/resources/upload",
            data={
                "title": "Dynamic Programming Sheet",
                "description": "DP Practice",
                "resource_type": "file",
                "resource_file": (io.BytesIO(b"%PDF-1.4 dp notes"), "dp.pdf"),
            },
            content_type="multipart/form-data",
        )

        client.get("/logout")
        client.post("/login", data={"email": "ada.res@cs.edu", "password": "password123"})
        page3 = client.get(f"/classrooms?class_id={cls['id']}&tab=tab-student-tasks").get_data(as_text=True)
        self.assertIn("unreadResourcesBanner", page3)
        self.assertIn('"unreadResourcesCount": 1', page3)


if __name__ == "__main__":
    unittest.main()
