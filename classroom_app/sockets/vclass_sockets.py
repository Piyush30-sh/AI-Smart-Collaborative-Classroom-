"""
SocketIO signaling & real-time control handlers for Native WebRTC V-Class.
Handles room join/leave, SDP/ICE relay, in-class chat, kick/proctoring removal,
and end-of-class broadcast with MongoDB attendance persistence.
"""

import threading
from datetime import datetime
from flask import request, session
from flask_socketio import emit, join_room, leave_room

from classroom_app.database import get_db
from classroom_app.services.vclass_service import (
    end_vclass_session,
    record_student_join,
    record_student_leave,
)
from classroom_app.utils.mongo_helpers import is_valid_object_id, to_object_id

_lock = threading.Lock()
# sid -> {sid, room_name, session_id, user_id, user_name, role}
_active_peers: dict[str, dict] = {}
# room_name -> set[sid]
_room_sids: dict[str, set[str]] = {}
_registered_socketios: set[int] = set()


def _remove_peer_entry(sid: str):
    """Pop and return peer metadata for `sid` if present."""
    with _lock:
        peer = _active_peers.pop(sid, None)
        if peer:
            room_name = peer.get("room_name", "")
            if room_name in _room_sids:
                _room_sids[room_name].discard(sid)
                if not _room_sids[room_name]:
                    _room_sids.pop(room_name, None)
        return peer


def _find_student_sids(session_id, student_id) -> list[str]:
    sid_str = str(session_id)
    uid_str = str(student_id)
    with _lock:
        return [
            p["sid"]
            for p in _active_peers.values()
            if str(p.get("session_id")) == sid_str and str(p.get("user_id")) == uid_str
        ]


def emit_vclass_force_remove(socketio, session_id, student_id, reason: str = ""):
    """Emit `force-remove` to active sockets of a removed student and notify peers."""
    target_sids = _find_student_sids(session_id, student_id)
    for target_sid in target_sids:
        peer = _remove_peer_entry(target_sid)
        socketio.emit(
            "force-remove",
            {
                "session_id": str(session_id),
                "reason": reason or "You were removed from this V-Class.",
                "redirect_url": "/dashboard?vclass_removed=1",
            },
            to=target_sid,
        )
        if peer and peer.get("room_name"):
            socketio.emit(
                "user-left",
                {
                    "sid": target_sid,
                    "user_id": peer["user_id"],
                    "user_name": peer["user_name"],
                    "role": peer["role"],
                },
                to=peer["room_name"],
            )


def emit_vclass_ended(socketio, room_name: str, session_id):
    """Notify all connected peers in `room_name` that the V-Class has ended."""
    if not room_name:
        return
    socketio.emit(
        "class-ended",
        {
            "session_id": str(session_id),
            "message": "This V-Class session has been ended by the instructor.",
            "redirect_url": "/dashboard",
        },
        to=room_name,
    )
    with _lock:
        sids = list(_room_sids.pop(room_name, set()))
        for sid in sids:
            _active_peers.pop(sid, None)


def register_vclass_sockets(socketio):
    """Attach Native WebRTC signaling and V-Class control events to `socketio`."""
    if id(socketio) in _registered_socketios:
        return
    _registered_socketios.add(id(socketio))

    @socketio.on("join-vclass")
    def on_join_vclass(data):
        data = data or {}
        uid = session.get("user_id")
        uid_oid = to_object_id(uid)
        if not uid_oid:
            emit("vclass-error", {"message": "Authentication required."})
            return

        role = session.get("user_type", data.get("role") or "student")
        user_name = session.get("user_name") or data.get("user_name") or "Participant"
        room_name = str(data.get("room_name") or "").strip()
        raw_sid = data.get("session_id")
        session_oid = to_object_id(raw_sid)
        if not room_name or not session_oid:
            emit("vclass-error", {"message": "Invalid V-Class room details."})
            return

        session_id = str(session_oid)
        db = get_db()
        vs = db.vclass_sessions.find_one({"_id": session_oid, "room_name": room_name})
        if not vs or int(vs.get("is_live") or 0) != 1:
            emit("class-ended", {"session_id": session_id, "redirect_url": "/dashboard"})
            return

        if role == "faculty":
            if vs.get("faculty_id") != uid_oid:
                emit("vclass-error", {"message": "Unauthorized host."})
                return
        else:
            enrolled = db.classroom_members.find_one(
                {"classroom_id": vs.get("classroom_id"), "student_id": uid_oid},
                {"_id": 1},
            )
            if not enrolled:
                emit("vclass-error", {"message": "Not enrolled in this classroom."})
                return

            att = db.vclass_attendance.find_one(
                {"session_id": session_oid, "student_id": uid_oid},
                {"removed_for_violation": 1},
            )
            if att and int(att.get("removed_for_violation") or 0) == 1:
                emit(
                    "force-remove",
                    {
                        "session_id": session_id,
                        "reason": "You were removed from this V-Class after 5 face-detection warnings.",
                        "redirect_url": "/dashboard?vclass_removed=1",
                    },
                )
                return

            record_student_join(db, session_oid, uid_oid)

        sid = request.sid
        join_room(room_name)

        peer_info = {
            "sid": sid,
            "room_name": room_name,
            "session_id": session_id,
            "user_id": str(uid_oid),
            "user_name": str(user_name),
            "role": str(role),
        }

        with _lock:
            existing_sids = list(_room_sids.get(room_name, set()))
            existing_peers = [_active_peers[s] for s in existing_sids if s in _active_peers and s != sid]
            _active_peers[sid] = peer_info
            _room_sids.setdefault(room_name, set()).add(sid)

        emit("room-peers", {"self_sid": sid, "peers": existing_peers})
        emit("user-joined", peer_info, to=room_name, include_self=False)

    @socketio.on("webrtc-signal")
    def on_webrtc_signal(data):
        data = data or {}
        target_sid = str(data.get("target_sid") or "").strip()
        if not target_sid:
            return

        with _lock:
            sender = _active_peers.get(request.sid)
            target = _active_peers.get(target_sid)

        if not sender or not target or sender.get("room_name") != target.get("room_name"):
            return

        emit(
            "webrtc-signal",
            {
                "from_sid": request.sid,
                "user_id": sender["user_id"],
                "user_name": sender["user_name"],
                "role": sender["role"],
                "type": data.get("type"),
                "sdp": data.get("sdp"),
                "candidate": data.get("candidate"),
            },
            to=target_sid,
        )

    @socketio.on("vclass-chat")
    def on_vclass_chat(data):
        data = data or {}
        msg = str(data.get("message") or "").strip()
        if not msg:
            return

        with _lock:
            sender = _active_peers.get(request.sid)
        if not sender:
            return

        emit(
            "vclass-chat",
            {
                "sid": request.sid,
                "user_id": sender["user_id"],
                "user_name": sender["user_name"],
                "role": sender["role"],
                "message": msg[:1000],
                "timestamp": datetime.now().strftime("%H:%M"),
            },
            to=sender["room_name"],
        )

    @socketio.on("kick-student")
    def on_kick_student(data):
        data = data or {}
        uid = session.get("user_id")
        uid_oid = to_object_id(uid)
        with _lock:
            actor = _active_peers.get(request.sid)
        if not uid_oid or not actor:
            return

        session_id = actor["session_id"]
        session_oid = to_object_id(session_id)
        target_user_id = data.get("target_user_id")
        reason = str(data.get("reason") or "Removed from V-Class.").strip()

        if actor["role"] == "faculty" and is_valid_object_id(target_user_id):
            student_oid = to_object_id(target_user_id)
            db = get_db()
            vs = db.vclass_sessions.find_one(
                {"_id": session_oid, "faculty_id": uid_oid},
                {"_id": 1},
            )
            if not vs:
                return
            now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            att = db.vclass_attendance.find_one({"session_id": session_oid, "student_id": student_oid})
            db.vclass_attendance.update_one(
                {"session_id": session_oid, "student_id": student_oid},
                {
                    "$set": {
                        "status": "Removed",
                        "removed_for_violation": 1,
                        "left_at": (att or {}).get("left_at") or now_str,
                        "notes": reason,
                    }
                },
            )
            emit_vclass_force_remove(socketio, session_id, str(student_oid), reason=reason)
        elif str(uid_oid) == str(actor["user_id"]):
            emit_vclass_force_remove(socketio, session_id, str(uid_oid), reason=reason)

    @socketio.on("end-vclass")
    def on_end_vclass(data):
        uid = session.get("user_id")
        user_type = session.get("user_type")
        with _lock:
            actor = _active_peers.get(request.sid)
        if not uid or user_type != "faculty" or not actor:
            return

        session_id = actor["session_id"]
        room_name = actor["room_name"]
        db = get_db()
        end_vclass_session(db, session_id, uid)

        emit_vclass_ended(socketio, room_name, session_id)

    def _handle_peer_exit(sid: str):
        peer = _remove_peer_entry(sid)
        if not peer:
            return
        room_name = peer["room_name"]
        leave_room(room_name)

        if peer["role"] != "faculty":
            db = get_db()
            record_student_leave(db, peer["session_id"], peer["user_id"])

        emit(
            "user-left",
            {
                "sid": sid,
                "user_id": peer["user_id"],
                "user_name": peer["user_name"],
                "role": peer["role"],
            },
            to=room_name,
        )

    @socketio.on("leave-vclass")
    def on_leave_vclass(data=None):
        _handle_peer_exit(request.sid)

    @socketio.on("disconnect")
    def on_disconnect():
        _handle_peer_exit(request.sid)
