import importlib
import io
import json
import os
import tempfile
import unittest

from openpyxl import load_workbook


def setup_app_module():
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
    return module, db_path, upload_dir


class SettingsAndManageDataTestCase(unittest.TestCase):
    def test_faculty_settings_cleanup_auth_cascades_and_file_removal(self):
        module, _, upload_dir = setup_app_module()
        client = module.app.test_client()

        fac1_email = "fac.owner@univ.edu"
        fac2_email = "fac.other@univ.edu"
        stu_email = "stu.cleanup@univ.edu"

        for name, email, utype in (
            ("Prof Owner", fac1_email, "faculty"),
            ("Prof Other", fac2_email, "faculty"),
            ("Student Cleanup", stu_email, "student"),
        ):
            client.post(
                "/signup",
                data={"name": name, "email": email, "password": "password123", "user_type": utype},
                follow_redirects=True,
            )

        # Faculty 1 creates classroom
        client.post("/login", data={"email": fac1_email, "password": "password123"}, follow_redirects=True)
        client.post("/classrooms", data={"class_name": "Distributed Systems"}, follow_redirects=True)

        conn = module.get_db()
        cls_row = conn.execute("SELECT * FROM classrooms WHERE class_name='Distributed Systems'").fetchone()
        class_id = cls_row["id"]
        class_code = cls_row["class_code"]
        fac1_id = cls_row["faculty_id"]
        stu_id = conn.execute("SELECT id FROM users WHERE email=?", (stu_email,)).fetchone()["id"]
        conn.close()

        # Student joins
        client.get("/logout")
        client.post("/login", data={"email": stu_email, "password": "password123"}, follow_redirects=True)
        client.post("/classrooms", data={"action": "join", "class_code": class_code}, follow_redirects=True)

        # Faculty 1 seeds V-Class, Test, Quiz, Assignment, and Resource (with file on disk)
        client.get("/logout")
        client.post("/login", data={"email": fac1_email, "password": "password123"}, follow_redirects=True)

        client.post("/vclass/start", data={"classroom_id": str(class_id), "title": "Consensus Lecture", "proctored": "1"})

        res_file_rel = "test_resource_cleanup.pdf"
        res_disk_path = os.path.join(upload_dir, res_file_rel)
        with open(res_disk_path, "wb") as f:
            f.write(b"%PDF-1.4 dummy")

        sub_file_rel = "test_submission_cleanup.txt"
        sub_disk_path = os.path.join(upload_dir, sub_file_rel)
        with open(sub_disk_path, "wb") as f:
            f.write(b"student submission content")

        conn = module.get_db()
        vs_id = conn.execute("SELECT id FROM vclass_sessions WHERE classroom_id=?", (class_id,)).fetchone()["id"]
        conn.execute(
            "UPDATE vclass_attendance SET status = 'Present', warning_count = 2 WHERE session_id = ? AND student_id = ?",
            (vs_id, stu_id),
        )
        conn.execute(
            "INSERT INTO vclass_warnings (session_id, student_id, warning_number, reason) VALUES (?, ?, 1, 'No face')",
            (vs_id, stu_id),
        )

        cur = conn.execute(
            "INSERT INTO tests (faculty_id, classroom_id, title, total_marks) VALUES (?, ?, 'Midterm Test', 10)",
            (fac1_id, class_id),
        )
        test_id = cur.lastrowid
        conn.execute(
            "INSERT INTO test_questions (test_id, question_type, question_text, marks) VALUES (?, 'qa', 'Explain Raft', 10)",
            (test_id,),
        )
        conn.execute(
            "INSERT INTO test_attempts (test_id, student_id, status, total_score, max_marks) VALUES (?, ?, 'Submitted', 8, 10)",
            (test_id, stu_id),
        )

        cur = conn.execute(
            "INSERT INTO quizzes (faculty_id, classroom_id, title, status, quiz_data) VALUES (?, ?, 'Paxos Quiz', 'active', '[]')",
            (fac1_id, class_id),
        )
        quiz_id = cur.lastrowid
        conn.execute(
            """INSERT INTO quiz_submissions
               (quiz_id, student_id, student_name, classroom_id, score, correct_answers, total_questions, answers_json, results_json)
               VALUES (?, ?, 'Student Cleanup', ?, 100, 1, 1, '{}', '[]')""",
            (quiz_id, stu_id, class_id),
        )

        cur = conn.execute(
            """INSERT INTO classroom_assignments
               (classroom_id, faculty_id, student_id, task_name, subject, deadline)
               VALUES (?, ?, ?, 'Lab 1', 'DS', '2026-12-30')""",
            (class_id, fac1_id, stu_id),
        )
        assign_id = cur.lastrowid
        conn.execute(
            """INSERT INTO classroom_submissions
               (assignment_id, classroom_id, student_id, submission_text, file_path, file_name)
               VALUES (?, ?, ?, 'Done', ?, 'sub.txt')""",
            (assign_id, class_id, stu_id, sub_file_rel),
        )

        cur = conn.execute(
            """INSERT INTO classroom_resources
               (classroom_id, uploader_id, title, resource_type, file_path, file_name)
               VALUES (?, ?, 'Lecture 1 PDF', 'pdf', ?, 'lec1.pdf')""",
            (class_id, fac1_id, res_file_rel),
        )
        resource_id = cur.lastrowid
        conn.execute(
            "INSERT INTO resource_views (classroom_id, resource_id, student_id) VALUES (?, ?, ?)",
            (class_id, resource_id, stu_id),
        )
        conn.commit()
        conn.close()

        # Faculty settings renders cleanup section
        settings_page = client.get("/settings")
        self.assertEqual(settings_page.status_code, 200)
        self.assertIn(b"Delete Sessions / Cleanup", settings_page.data)
        self.assertIn(b"Consensus Lecture", settings_page.data)
        self.assertIn(b"Midterm Test", settings_page.data)
        self.assertIn(b"Paxos Quiz", settings_page.data)

        # Student cannot call faculty cleanup endpoints (403)
        client.get("/logout")
        client.post("/login", data={"email": stu_email, "password": "password123"}, follow_redirects=True)
        for ep, item_id in (
            ("/api/faculty/cleanup/vclass", vs_id),
            ("/api/faculty/cleanup/tests", test_id),
            ("/api/faculty/cleanup/quizzes", quiz_id),
            ("/api/faculty/cleanup/assignments", assign_id),
            ("/api/faculty/cleanup/resources", resource_id),
        ):
            r = client.post(ep, json={"ids": [item_id]})
            self.assertEqual(r.status_code, 403)

        # Other faculty cannot delete Faculty 1's items (404)
        client.get("/logout")
        client.post("/login", data={"email": fac2_email, "password": "password123"}, follow_redirects=True)
        self.assertEqual(client.post("/api/faculty/cleanup/vclass", json={"ids": [vs_id]}).status_code, 404)
        self.assertEqual(client.post("/api/faculty/cleanup/tests", json={"ids": [test_id]}).status_code, 404)

        # Owner faculty deletes all 5 categories cleanly
        client.get("/logout")
        client.post("/login", data={"email": fac1_email, "password": "password123"}, follow_redirects=True)
        for ep, item_id in (
            ("/api/faculty/cleanup/vclass", vs_id),
            ("/api/faculty/cleanup/tests", test_id),
            ("/api/faculty/cleanup/quizzes", quiz_id),
            ("/api/faculty/cleanup/assignments", assign_id),
            ("/api/faculty/cleanup/resources", resource_id),
        ):
            resp = client.post(ep, json={"ids": [item_id]})
            self.assertEqual(resp.status_code, 200)
            self.assertEqual(resp.get_json()["deleted_count"], 1)

        # Verify cascading DB cleanup and file removal on disk
        self.assertFalse(os.path.exists(res_disk_path))
        self.assertFalse(os.path.exists(sub_disk_path))
        conn = module.get_db()
        self.assertEqual(conn.execute("SELECT COUNT(*) FROM vclass_sessions WHERE id=?", (vs_id,)).fetchone()[0], 0)
        self.assertEqual(conn.execute("SELECT COUNT(*) FROM vclass_attendance WHERE session_id=?", (vs_id,)).fetchone()[0], 0)
        self.assertEqual(conn.execute("SELECT COUNT(*) FROM vclass_warnings WHERE session_id=?", (vs_id,)).fetchone()[0], 0)
        self.assertEqual(conn.execute("SELECT COUNT(*) FROM tests WHERE id=?", (test_id,)).fetchone()[0], 0)
        self.assertEqual(conn.execute("SELECT COUNT(*) FROM test_attempts WHERE test_id=?", (test_id,)).fetchone()[0], 0)
        self.assertEqual(conn.execute("SELECT COUNT(*) FROM quizzes WHERE id=?", (quiz_id,)).fetchone()[0], 0)
        self.assertEqual(conn.execute("SELECT COUNT(*) FROM quiz_submissions WHERE quiz_id=?", (quiz_id,)).fetchone()[0], 0)
        self.assertEqual(conn.execute("SELECT COUNT(*) FROM classroom_assignments WHERE id=?", (assign_id,)).fetchone()[0], 0)
        self.assertEqual(conn.execute("SELECT COUNT(*) FROM classroom_submissions WHERE assignment_id=?", (assign_id,)).fetchone()[0], 0)
        self.assertEqual(conn.execute("SELECT COUNT(*) FROM classroom_resources WHERE id=?", (resource_id,)).fetchone()[0], 0)
        self.assertEqual(conn.execute("SELECT COUNT(*) FROM resource_views WHERE resource_id=?", (resource_id,)).fetchone()[0], 0)
        conn.close()

        # Student dashboard & manage-data load cleanly after faculty deletion
        client.get("/logout")
        client.post("/login", data={"email": stu_email, "password": "password123"}, follow_redirects=True)
        self.assertEqual(client.get("/dashboard").status_code, 200)
        self.assertEqual(client.get("/manage-data").status_code, 200)
        notifs = client.get("/api/notifications").get_json()["notifications"]
        self.assertFalse(any(n["type"] == "vclass" for n in notifs))

    def test_faculty_manage_data_export_bulk_clear_and_danger_zone_delete(self):
        module, _, upload_dir = setup_app_module()
        client = module.app.test_client()

        fac_email = "fac.data@univ.edu"
        stu_email = "stu.data@univ.edu"
        client.post("/signup", data={"name": "Prof Data", "email": fac_email, "password": "password123", "user_type": "faculty"})
        client.post("/signup", data={"name": "Stu Data", "email": stu_email, "password": "password123", "user_type": "student"})

        client.post("/login", data={"email": fac_email, "password": "password123"})
        client.post("/classrooms", data={"class_name": "Computer Networks"})
        conn = module.get_db()
        cls = conn.execute("SELECT * FROM classrooms WHERE class_name='Computer Networks'").fetchone()
        class_id, class_code, fac_id = cls["id"], cls["class_code"], cls["faculty_id"]
        stu_id = conn.execute("SELECT id FROM users WHERE email=?", (stu_email,)).fetchone()["id"]
        conn.close()

        client.get("/logout")
        client.post("/login", data={"email": stu_email, "password": "password123"})
        client.post("/classrooms", data={"action": "join", "class_code": class_code})

        client.get("/logout")
        client.post("/login", data={"email": fac_email, "password": "password123"})
        client.post("/vclass/start", data={"classroom_id": str(class_id), "title": "TCP Congestion", "proctored": "0"})

        mat_rel = "cn_notes.pdf"
        mat_path = os.path.join(upload_dir, mat_rel)
        with open(mat_path, "wb") as f:
            f.write(b"%PDF-1.4 cn")

        conn = module.get_db()
        cur = conn.execute(
            "INSERT INTO tests (faculty_id, classroom_id, title, total_marks) VALUES (?, ?, 'CN Test', 20)",
            (fac_id, class_id),
        )
        tid = cur.lastrowid
        conn.execute(
            "INSERT INTO test_attempts (test_id, student_id, status, total_score, max_marks) VALUES (?, ?, 'Evaluated', 18, 20)",
            (tid, stu_id),
        )
        cur = conn.execute(
            "INSERT INTO quizzes (faculty_id, classroom_id, title, status, quiz_data) VALUES (?, ?, 'CN Quiz', 'active', '[]')",
            (fac_id, class_id),
        )
        qid = cur.lastrowid
        conn.execute(
            """INSERT INTO quiz_submissions
               (quiz_id, student_id, student_name, classroom_id, score, correct_answers, total_questions, answers_json, results_json)
               VALUES (?, ?, 'Stu Data', ?, 90, 9, 10, '{}', '[]')""",
            (qid, stu_id, class_id),
        )
        conn.execute(
            "INSERT INTO classroom_resources (classroom_id, uploader_id, title, resource_type, file_path, file_name) VALUES (?, ?, 'CN Slides', 'pdf', ?, 'cn.pdf')",
            (class_id, fac_id, mat_rel),
        )
        conn.commit()
        conn.close()

        # Overview page loads
        md = client.get(f"/manage-data?classroom_id={class_id}")
        self.assertEqual(md.status_code, 200)
        self.assertIn(b"Classroom Data Control", md.data)
        self.assertIn(class_code.encode("utf-8"), md.data)

        # Export XLSX & CSV
        xlsx_resp = client.get(f"/faculty/manage-data/{class_id}/export?format=xlsx")
        self.assertEqual(xlsx_resp.status_code, 200)
        wb = load_workbook(io.BytesIO(xlsx_resp.data))
        self.assertIn("Students", wb.sheetnames)
        self.assertIn("V-Class Attendance", wb.sheetnames)
        self.assertIn("Test Scores", wb.sheetnames)
        self.assertIn("Quiz Scores", wb.sheetnames)
        self.assertIn("Assignments", wb.sheetnames)

        csv_resp = client.get(f"/faculty/manage-data/{class_id}/export?format=csv")
        self.assertEqual(csv_resp.status_code, 200)
        self.assertIn(b"Stu Data", csv_resp.data)
        self.assertIn(b"CN Test", csv_resp.data)

        # Bulk clear selected categories (vclass + test_submissions)
        clr = client.post(
            f"/faculty/manage-data/{class_id}/clear",
            json={"categories": ["vclass", "test_submissions"]},
        )
        self.assertEqual(clr.status_code, 200)
        conn = module.get_db()
        self.assertEqual(conn.execute("SELECT COUNT(*) FROM vclass_sessions WHERE classroom_id=?", (class_id,)).fetchone()[0], 0)
        self.assertEqual(conn.execute("SELECT COUNT(*) FROM test_attempts WHERE test_id=?", (tid,)).fetchone()[0], 0)
        self.assertEqual(conn.execute("SELECT COUNT(*) FROM tests WHERE id=?", (tid,)).fetchone()[0], 1)
        conn.close()

        # Danger zone delete rejects wrong code, accepts exact class_code, removes disk file
        bad_del = client.post(f"/faculty/manage-data/{class_id}/delete-classroom", json={"confirm_code": "WRONG"})
        self.assertEqual(bad_del.status_code, 400)
        ok_del = client.post(f"/faculty/manage-data/{class_id}/delete-classroom", json={"confirm_code": class_code})
        self.assertEqual(ok_del.status_code, 200)
        self.assertFalse(os.path.exists(mat_path))
        conn = module.get_db()
        self.assertIsNone(conn.execute("SELECT id FROM classrooms WHERE id=?", (class_id,)).fetchone())
        conn.close()

    def test_student_settings_notifications_leave_and_manage_data_exports_cleanup(self):
        module, _, _ = setup_app_module()
        client = module.app.test_client()

        fac_email = "fac.sync@univ.edu"
        stu_email = "stu.sync@univ.edu"
        client.post("/signup", data={"name": "Prof Sync", "email": fac_email, "password": "password123", "user_type": "faculty"})
        client.post("/signup", data={"name": "Stu Sync", "email": stu_email, "password": "password123", "user_type": "student"})

        client.post("/login", data={"email": fac_email, "password": "password123"})
        client.post("/classrooms", data={"class_name": "Linear Algebra"})
        conn = module.get_db()
        cls = conn.execute("SELECT * FROM classrooms WHERE class_name='Linear Algebra'").fetchone()
        class_id, class_code, fac_id = cls["id"], cls["class_code"], cls["faculty_id"]
        stu_id = conn.execute("SELECT id FROM users WHERE email=?", (stu_email,)).fetchone()["id"]
        conn.close()

        client.get("/logout")
        client.post("/login", data={"email": stu_email, "password": "password123"})
        client.post("/classrooms", data={"action": "join", "class_code": class_code})

        # Seed faculty quiz submission (official) + student personal practice quiz + task + notification
        client.get("/logout")
        client.post("/login", data={"email": fac_email, "password": "password123"})
        client.post("/vclass/start", data={"classroom_id": str(class_id), "title": "Eigenvalues", "proctored": "0"})

        conn = module.get_db()
        cur = conn.execute(
            "INSERT INTO quizzes (faculty_id, classroom_id, title, status, quiz_data) VALUES (?, ?, 'Official LA Quiz', 'active', '[]')",
            (fac_id, class_id),
        )
        official_qid = cur.lastrowid
        conn.execute(
            """INSERT INTO quiz_submissions
               (quiz_id, student_id, student_name, classroom_id, score, correct_answers, total_questions, answers_json, results_json)
               VALUES (?, ?, 'Stu Sync', ?, 85, 17, 20, '{}', '[]')""",
            (official_qid, stu_id, class_id),
        )
        conn.execute(
            """INSERT INTO quiz_attempts
               (user_id, source_name, total_questions, correct_answers, score, quiz_data, quiz_results)
               VALUES (?, 'Personal PDF', 5, 4, 80, '[]', '[]')""",
            (stu_id,),
        )
        conn.execute(
            "INSERT INTO tasks (user_id, task_name, subject, deadline, status) VALUES (?, 'Revise Vectors', 'Math', '2026-12-30', 'Pending')",
            (stu_id,),
        )
        conn.commit()
        conn.close()

        # Student updates profile, password, notification preferences, and leaves classroom
        client.get("/logout")
        client.post("/login", data={"email": stu_email, "password": "password123"})

        client.post("/settings", data={"action": "update_profile", "name": "Stu Updated", "email": "stu.updated@univ.edu"})
        client.post(
            "/settings",
            data={
                "action": "change_password",
                "current_password": "password123",
                "new_password": "newpassword123",
                "confirm_password": "newpassword123",
            },
        )
        # Turn off V-Class live alerts & New assignment/test alerts
        client.post("/settings", data={"action": "notifications"})

        notifs = client.get("/api/notifications").get_json()["notifications"]
        self.assertFalse(any(n["type"] in ("vclass", "quiz", "test", "assignment") for n in notifs))

        # Turn V-Class alerts back ON -> live V-Class alert reappears
        client.post("/settings", data={"action": "notifications", "notif_vclass": "1"})
        notifs_on = client.get("/api/notifications").get_json()["notifications"]
        self.assertTrue(any(n["type"] == "vclass" for n in notifs_on))

        # Leave classroom
        leave_res = client.post(f"/student/classrooms/{class_id}/leave", json={"class_id": class_id})
        self.assertEqual(leave_res.status_code, 200)
        conn = module.get_db()
        self.assertIsNone(
            conn.execute("SELECT id FROM classroom_members WHERE classroom_id=? AND student_id=?", (class_id, stu_id)).fetchone()
        )
        conn.close()

        # Student manage-data export JSON & CSV
        exp_json = client.get("/student/manage-data/export?format=json")
        self.assertEqual(exp_json.status_code, 200)
        parsed = json.loads(exp_json.data.decode("utf-8"))
        self.assertEqual(len(parsed["official_quiz_scores"]), 1)
        self.assertEqual(len(parsed["personal_practice_quizzes"]), 1)

        exp_csv = client.get("/student/manage-data/export?format=csv")
        self.assertEqual(exp_csv.status_code, 200)
        self.assertIn(b"Official LA Quiz", exp_csv.data)

        # Clear personal practice quizzes & tasks -> official quiz submission remains intact!
        client.post("/manage-data/action", data={"action": "clear_practice_quizzes"})
        client.post("/manage-data/action", data={"action": "clear_tasks"})
        client.post("/manage-data/action", data={"action": "clear_notifications"})

        conn = module.get_db()
        self.assertEqual(conn.execute("SELECT COUNT(*) FROM quiz_attempts WHERE user_id=?", (stu_id,)).fetchone()[0], 0)
        self.assertEqual(conn.execute("SELECT COUNT(*) FROM tasks WHERE user_id=?", (stu_id,)).fetchone()[0], 0)
        self.assertEqual(conn.execute("SELECT COUNT(*) FROM quiz_submissions WHERE student_id=?", (stu_id,)).fetchone()[0], 1)
        conn.close()

        # Verify updated credentials work
        client.get("/logout")
        relogin = client.post(
            "/login",
            data={"email": "stu.updated@univ.edu", "password": "newpassword123"},
            follow_redirects=False,
        )
        self.assertEqual(relogin.status_code, 302)
        self.assertIn("/dashboard", relogin.headers["Location"])


if __name__ == "__main__":
    unittest.main()
