import io
import os
import tempfile
import importlib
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
    return module, module.app.test_client()


class VClassTestCase(unittest.TestCase):
    def test_vclass_lifecycle_proctoring_removal_and_excel_report(self):
        module, client = setup_app_module()

        faculty_email = "prof.hopper@cs.edu"
        stu1_email = "alice@cs.edu"
        stu2_email = "bob@cs.edu"
        stu3_email = "charlie@cs.edu"

        # 1. Register faculty and 3 students
        client.post("/signup", data={"name": "Prof Grace Hopper", "email": faculty_email, "password": "password123", "user_type": "faculty"})
        client.post("/signup", data={"name": "Alice Student", "email": stu1_email, "password": "password123", "user_type": "student"})
        client.post("/signup", data={"name": "Bob Student", "email": stu2_email, "password": "password123", "user_type": "student"})
        client.post("/signup", data={"name": "Charlie Absent", "email": stu3_email, "password": "password123", "user_type": "student"})

        # 2. Faculty creates a classroom
        client.post("/login", data={"email": faculty_email, "password": "password123"})
        client.post("/classrooms", data={"class_name": "Compilers 301"})

        conn = module.get_db()
        cls = conn.execute("SELECT * FROM classrooms WHERE class_name='Compilers 301'").fetchone()
        self.assertIsNotNone(cls)
        class_id = cls["id"]
        class_code = cls["class_code"]
        conn.close()

        # 3. All 3 students join the classroom
        for email in (stu1_email, stu2_email, stu3_email):
            client.get("/logout")
            client.post("/login", data={"email": email, "password": "password123"})
            client.post("/classrooms", data={"class_code": class_code})

        # 4. Faculty views faculty dashboard (contains V-Class form) and starts a proctored V-Class
        client.get("/logout")
        client.post("/login", data={"email": faculty_email, "password": "password123"})
        fac_dash = client.get("/faculty-dashboard")
        self.assertEqual(fac_dash.status_code, 200)
        self.assertIn(b"Start Live V-Class", fac_dash.data)
        self.assertIn(b"Enable Face-Detection Proctoring", fac_dash.data)

        start_resp = client.post(
            "/vclass/start",
            data={
                "classroom_id": str(class_id),
                "title": "Lexical Analysis Live",
                "proctored": "1",
            },
            follow_redirects=False,
        )
        self.assertEqual(start_resp.status_code, 302)
        self.assertIn("/vclass/", start_resp.headers["Location"])

        conn = module.get_db()
        vs = conn.execute("SELECT * FROM vclass_sessions WHERE title='Lexical Analysis Live'").fetchone()
        self.assertIsNotNone(vs)
        self.assertEqual(vs["is_live"], 1)
        self.assertEqual(vs["proctored"], 1)
        self.assertTrue(vs["room_name"].startswith(f"AISmartClass_{class_code}_"))
        session_id = vs["id"]

        # Verify notifications created for all 3 enrolled students
        notifs = conn.execute("SELECT * FROM notifications WHERE notif_type='vclass' AND reference_id=?", (session_id,)).fetchall()
        self.assertEqual(len(notifs), 3)
        self.assertIn("Live V-Class started: Lexical Analysis Live", notifs[0]["message"])
        conn.close()

        # Faculty opens host V-Class room (Native WebRTC + Socket.IO, zero Jitsi)
        fac_room = client.get(f"/vclass/{session_id}")
        self.assertEqual(fac_room.status_code, 200)
        self.assertNotIn(b"meet.jit.si", fac_room.data)
        self.assertIn(b"socket.io", fac_room.data)
        self.assertIn(b"vclass_webrtc.js", fac_room.data)
        self.assertIn(b"webrtcVideoGrid", fac_room.data)
        self.assertIn(b"vcEndBtn", fac_room.data)
        self.assertIn(b"End Class &amp; Download Report", fac_room.data)

        # 5. Student 1 (Alice) sees LIVE – Join Now on dashboard & notifications, joins and leaves cleanly
        client.get("/logout")
        client.post("/login", data={"email": stu1_email, "password": "password123"})

        stu1_notifs = client.get("/api/vclass/notifications").get_json()
        self.assertEqual(len(stu1_notifs["live_sessions"]), 1)
        self.assertGreaterEqual(len(stu1_notifs["notifications"]), 1)

        stu1_dash = client.get("/dashboard")
        self.assertEqual(stu1_dash.status_code, 200)
        self.assertIn("LIVE – Join Now".encode("utf-8"), stu1_dash.data)

        stu1_room = client.get(f"/vclass/{session_id}")
        self.assertEqual(stu1_room.status_code, 200)
        self.assertNotIn(b"meet.jit.si", stu1_room.data)
        self.assertIn(b"socket.io", stu1_room.data)
        self.assertIn(b"proctoring.js", stu1_room.data)
        self.assertIn(b"vclass_webrtc.js", stu1_room.data)
        self.assertIn(b"webrtcVideoGrid", stu1_room.data)
        self.assertIn(b"vcEndBtn", stu1_room.data)

        leave_resp = client.post(f"/api/vclass/{session_id}/leave", json={"session_id": session_id})
        self.assertEqual(leave_resp.status_code, 200)

        # 6. Student 2 (Bob) joins and triggers 5 face-detection warnings -> auto-removed
        client.get("/logout")
        client.post("/login", data={"email": stu2_email, "password": "password123"})
        stu2_room = client.get(f"/vclass/{session_id}")
        self.assertEqual(stu2_room.status_code, 200)

        for expected_w in range(1, 5):
            w_resp = client.post("/api/vclass/warning", json={"session_id": session_id, "reason": "No face detected"})
            self.assertEqual(w_resp.status_code, 200)
            w_data = w_resp.get_json()
            self.assertEqual(w_data["warning_count"], expected_w)
            self.assertFalse(w_data["removed"])

        w5_resp = client.post("/api/vclass/warning", json={"session_id": session_id, "reason": "No face detected"})
        self.assertEqual(w5_resp.status_code, 200)
        w5_data = w5_resp.get_json()
        self.assertEqual(w5_data["warning_count"], 5)
        self.assertTrue(w5_data["removed"])
        self.assertIn("vclass_removed=1", w5_data["redirect_url"])

        # Attempting to rejoin after removal redirects with violation message
        rejoin = client.get(f"/vclass/{session_id}", follow_redirects=True)
        self.assertIn(b"You were removed from the V-Class after 5 face-detection warnings.", rejoin.data)

        # 7. Faculty polls live attendance & ends class, then downloads Excel report
        client.get("/logout")
        client.post("/login", data={"email": faculty_email, "password": "password123"})

        att_resp = client.get(f"/api/vclass/{session_id}/attendance")
        self.assertEqual(att_resp.status_code, 200)
        att_data = att_resp.get_json()
        self.assertEqual(att_data["summary"]["total_enrolled"], 3)
        self.assertEqual(att_data["summary"]["total_present"], 1)   # Alice
        self.assertEqual(att_data["summary"]["total_removed"], 1)   # Bob
        self.assertEqual(att_data["summary"]["total_absent"], 1)    # Charlie

        end_resp = client.post(f"/vclass/{session_id}/end", json={"session_id": session_id})
        self.assertEqual(end_resp.status_code, 200)
        end_data = end_resp.get_json()
        self.assertFalse(end_data["is_live"])

        report_resp = client.get(f"/vclass/{session_id}/report")
        self.assertEqual(report_resp.status_code, 200)
        self.assertIn("spreadsheetml.sheet", report_resp.headers["Content-Type"])

        wb = load_workbook(io.BytesIO(report_resp.data))
        self.assertIn("Attendance Report", wb.sheetnames)
        ws = wb["Attendance Report"]
        sheet_values = [cell for row in ws.iter_rows(values_only=True) for cell in row if cell is not None]
        self.assertIn("Lexical Analysis Live", sheet_values)
        self.assertIn("Prof Grace Hopper", sheet_values)
        self.assertIn("Yes", sheet_values)  # Proctored = Yes
        self.assertIn("Alice Student", sheet_values)
        self.assertIn("Bob Student", sheet_values)
        self.assertIn("Charlie Absent", sheet_values)
        self.assertIn("Present", sheet_values)
        self.assertIn("Removed", sheet_values)
        self.assertIn("Absent", sheet_values)

    def test_vclass_socketio_signaling_relay_chat_kick_and_end(self):
        module, fac_http = setup_app_module()
        stu_http = module.app.test_client()

        fac_http.post("/signup", data={"name": "Host Prof", "email": "host.rtc@cs.edu", "password": "password123", "user_type": "faculty"})
        stu_http.post("/signup", data={"name": "Peer Student", "email": "peer.rtc@cs.edu", "password": "password123", "user_type": "student"})

        fac_http.post("/login", data={"email": "host.rtc@cs.edu", "password": "password123"})
        fac_http.post("/classrooms", data={"class_name": "WebRTC Networks"})

        conn = module.get_db()
        cls = conn.execute("SELECT id, class_code FROM classrooms WHERE class_name='WebRTC Networks'").fetchone()
        stu_row = conn.execute("SELECT id FROM users WHERE email='peer.rtc@cs.edu'").fetchone()
        conn.close()

        stu_http.post("/login", data={"email": "peer.rtc@cs.edu", "password": "password123"})
        stu_http.post("/classrooms", data={"class_code": cls["class_code"]})

        fac_http.post("/vclass/start", data={"classroom_id": str(cls["id"]), "title": "SocketIO Mesh Test"})
        conn = module.get_db()
        vs = conn.execute("SELECT * FROM vclass_sessions WHERE title='SocketIO Mesh Test'").fetchone()
        conn.close()

        fac_sock = module.socketio.test_client(module.app, flask_test_client=fac_http)
        stu_sock = module.socketio.test_client(module.app, flask_test_client=stu_http)

        fac_sock.emit("join-vclass", {"room_name": vs["room_name"], "session_id": vs["id"], "role": "faculty", "user_name": "Host Prof"})
        fac_joined_evts = fac_sock.get_received()
        fac_peers_evt = next(e for e in fac_joined_evts if e["name"] == "room-peers")
        fac_sid = fac_peers_evt["args"][0]["self_sid"]

        stu_sock.emit("join-vclass", {"room_name": vs["room_name"], "session_id": vs["id"], "role": "student", "user_name": "Peer Student"})
        stu_evts = stu_sock.get_received()
        stu_peers_evt = next(e for e in stu_evts if e["name"] == "room-peers")
        stu_sid = stu_peers_evt["args"][0]["self_sid"]
        self.assertEqual(len(stu_peers_evt["args"][0]["peers"]), 1)
        self.assertEqual(stu_peers_evt["args"][0]["peers"][0]["sid"], fac_sid)

        # Faculty received user-joined for student
        fac_after_stu = fac_sock.get_received()
        self.assertTrue(any(e["name"] == "user-joined" and e["args"][0]["sid"] == stu_sid for e in fac_after_stu))

        # Relay WebRTC SDP offer -> target peer receives offer cleanly
        stu_sock.emit("webrtc-signal", {"target_sid": fac_sid, "type": "offer", "sdp": {"type": "offer", "sdp": "v=0-dummy"}})
        fac_sig = fac_sock.get_received()
        offer_evt = next(e for e in fac_sig if e["name"] == "webrtc-signal")
        self.assertEqual(offer_evt["args"][0]["from_sid"], stu_sid)
        self.assertEqual(offer_evt["args"][0]["type"], "offer")

        # Broadcast live room chat
        fac_sock.emit("vclass-chat", {"room_name": vs["room_name"], "session_id": vs["id"], "message": "Hello WebRTC class!"})
        stu_chat = stu_sock.get_received()
        self.assertTrue(any(e["name"] == "vclass-chat" and e["args"][0]["message"] == "Hello WebRTC class!" for e in stu_chat))

        # Faculty kicks student -> student receives force-remove & faculty gets user-left
        fac_sock.emit("kick-student", {"target_user_id": stu_row["id"], "reason": "Kicked during test"})
        stu_kicked = stu_sock.get_received()
        self.assertTrue(any(e["name"] == "force-remove" for e in stu_kicked))
        fac_left = fac_sock.get_received()
        self.assertTrue(any(e["name"] == "user-left" and e["args"][0]["user_id"] == stu_row["id"] for e in fac_left))

        # Faculty ends session -> DB updated & sockets cleaned cleanly
        fac_sock.emit("end-vclass", {"room_name": vs["room_name"], "session_id": vs["id"]})
        conn = module.get_db()
        ended_row = conn.execute("SELECT is_live FROM vclass_sessions WHERE id=?", (vs["id"],)).fetchone()
        conn.close()
        self.assertEqual(ended_row["is_live"], 0)

        # Delete button appears on both faculty dashboard & /vclass hub
        fdash_html = fac_http.get("/faculty-dashboard").get_data(as_text=True)
        hub_html = fac_http.get("/vclass").get_data(as_text=True)
        self.assertIn(f"/vclass/{vs['id']}/delete", fdash_html)
        self.assertIn(f"/vclass/{vs['id']}/delete", hub_html)

        # Student cannot delete V-Class session
        stu_del = stu_http.post(f"/vclass/{vs['id']}/delete", json={})
        self.assertEqual(stu_del.status_code, 403)

        # Faculty deletes V-Class session -> session, attendance, warnings & notifications removed
        del_resp = fac_http.post(f"/vclass/{vs['id']}/delete", data={"next": "vclass_hub"}, follow_redirects=True)
        self.assertEqual(del_resp.status_code, 200)
        self.assertIn("removed.", del_resp.get_data(as_text=True))
        hub_after = fac_http.get("/vclass").get_data(as_text=True)
        self.assertNotIn("SocketIO Mesh Test", hub_after)
        self.assertIn("No V-Class sessions started yet.", hub_after)

        conn = module.get_db()
        self.assertIsNone(conn.execute("SELECT 1 FROM vclass_sessions WHERE id=?", (vs["id"],)).fetchone())
        self.assertEqual(conn.execute("SELECT COUNT(*) AS c FROM vclass_attendance WHERE session_id=?", (vs["id"],)).fetchone()["c"], 0)
        self.assertEqual(conn.execute("SELECT COUNT(*) AS c FROM notifications WHERE notif_type='vclass' AND reference_id=?", (vs["id"],)).fetchone()["c"], 0)
        conn.close()


if __name__ == "__main__":
    unittest.main()
