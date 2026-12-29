"""
SocketIO signaling & real-time control handlers for Native WebRTC V-Class.
Handles room join/leave, SDP/ICE relay, in-class chat, kick/proctoring removal,
and end-of-class broadcast with SQLite attendance persistence.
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


def _find_student_sids(session_id: int, student_id: int) -> list[str]:
    with _lock:
        return [
            p["sid"]
            for p in _active_peers.values()
            if p.get("session_id") == session_id and p.get("user_id") == student_id
        ]


def emit_vclass_force_remove(socketio, session_id: int, student_id: int, reason: str = ""):
    """Emit `force-remove` to active sockets of a removed student and notify peers."""
    target_sids = _find_student_sids(session_id, student_id)
    for target_sid in target_sids:
        peer = _remove_peer_entry(target_sid)
        socketio.emit(
            "force-remove",
            {
                "session_id": session_id,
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


def emit_vclass_ended(socketio, room_name: str, session_id: int):
    """Notify all connected peers in `room_name` that the V-Class has ended."""
    if not room_name:
        return
    socketio.emit(
        "class-ended",
        {
            "session_id": session_id,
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
        if not uid:
            emit("vclass-error", {"message": "Authentication required."})
            return

        role = session.get("user_type", data.get("role") or "student")
        user_name = session.get("user_name") or data.get("user_name") or "Participant"
        room_name = str(data.get("room_name") or "").strip()
        raw_sid = data.get("session_id")
        if not room_name or not str(raw_sid or "").isdigit():
            emit("vclass-error", {"message": "Invalid V-Class room details."})
            return

        session_id = int(raw_sid)
        conn = get_db()
        try:
            vs = conn.execute(
                "SELECT * FROM vclass_sessions WHERE id=? AND room_name=?",
                (session_id, room_name),
            ).fetchone()
            if not vs or int(vs["is_live"] or 0) != 1:
                emit("class-ended", {"session_id": session_id, "redirect_url": "/dashboard"})
                return

            if role == "faculty":
                if vs["faculty_id"] != uid:
                    emit("vclass-error", {"message": "Unauthorized host."})
                    return
            else:
                enrolled = conn.execute(
                    "SELECT 1 FROM classroom_members WHERE classroom_id=? AND student_id=?",
                    (vs["classroom_id"], uid),
                ).fetchone()
                if not enrolled:
                    emit("vclass-error", {"message": "Not enrolled in this classroom."})
                    return

                att = conn.execute(
                    "SELECT removed_for_violation FROM vclass_attendance WHERE session_id=? AND student_id=?",
                    (session_id, uid),
                ).fetchone()
                if att and int(att["removed_for_violation"] or 0) == 1:
                    emit(
                        "force-remove",
                        {
                            "session_id": session_id,
                            "reason": "You were removed from this V-Class after 5 face-detection warnings.",
                            "redirect_url": "/dashboard?vclass_removed=1",
                        },
                    )
                    return

                record_student_join(conn, session_id, uid)
        finally:
            conn.close()

        sid = request.sid
        join_room(room_name)

        peer_info = {
            "sid": sid,
            "room_name": room_name,
            "session_id": session_id,
            "user_id": int(uid),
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
        with _lock:
            actor = _active_peers.get(request.sid)
        if not uid or not actor:
            return

        session_id = actor["session_id"]
        target_user_id = data.get("target_user_id")
        reason = str(data.get("reason") or "Removed from V-Class.").strip()

        if actor["role"] == "faculty" and str(target_user_id or "").isdigit():
            student_id = int(target_user_id)
            conn = get_db()
            try:
                vs = conn.execute(
                    "SELECT id FROM vclass_sessions WHERE id=? AND faculty_id=?",
                    (session_id, uid),
                ).fetchone()
                if not vs:
                    return
                now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
                conn.execute(
                    """UPDATE vclass_attendance
                       SET status='Removed',
                           removed_for_violation=1,
                           left_at=COALESCE(left_at, ?),
                           notes=?
                       WHERE session_id=? AND student_id=?""",
                    (now_str, reason, session_id, student_id),
                )
                conn.commit()
            finally:
                conn.close()
            emit_vclass_force_remove(socketio, session_id, student_id, reason=reason)
        elif int(uid) == int(actor["user_id"]):
            emit_vclass_force_remove(socketio, session_id, int(uid), reason=reason)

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
        conn = get_db()
        try:
            end_vclass_session(conn, session_id, uid)
        finally:
            conn.close()

        emit_vclass_ended(socketio, room_name, session_id)

    def _handle_peer_exit(sid: str):
        peer = _remove_peer_entry(sid)
        if not peer:
            return
        room_name = peer["room_name"]
        leave_room(room_name)

        if peer["role"] != "faculty":
            conn = get_db()
            try:
                record_student_leave(conn, peer["session_id"], peer["user_id"])
            finally:
                conn.close()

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
