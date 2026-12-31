/**
 * vclass_webrtc.js — Native WebRTC Mesh + Flask-SocketIO Virtual Classroom
 * Handles local camera/mic acquisition, RTCPeerConnection mesh signaling,
 * screen sharing via replaceTrack, Socket.IO room chat, proctoring stream
 * sharing, faculty live attendance polling, kick controls, and End Class export.
 */

(function (global) {
  "use strict";

  const DEFAULT_ICE_CONFIG = {
    iceServers: [
      { urls: "stun:stun.l.google.com:19302" },
      { urls: "stun:stun1.l.google.com:19302" },
      { urls: "stun:stun2.l.google.com:19302" },
      { urls: "stun:stun3.l.google.com:19302" },
      { urls: "stun:stun4.l.google.com:19302" },
    ],
  };

  function getIceConfig() {
    if (roomConfig && Array.isArray(roomConfig.iceServers) && roomConfig.iceServers.length) {
      return { iceServers: roomConfig.iceServers };
    }
    return DEFAULT_ICE_CONFIG;
  }

  let socket = null;
  let selfSid = null;
  let roomConfig = null;
  let localStream = null;
  let screenStream = null;
  let isMicMuted = false;
  let isCamOff = false;
  let isScreenSharing = false;
  let proctorInstance = null;
  let pollTimer = null;
  let heartbeatTimer = null;
  let leaveSent = false;

  // peerSid -> { pc, user_id, user_name, role, iceQueue }
  const peers = new Map();

  function escapeHtml(str) {
    return String(str ?? "")
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;");
  }

  function updateStageStatus(text, tone) {
    const el = document.getElementById("webrtcStatusBadge");
    if (!el) return;
    const palette = {
      success: "bg-success-subtle text-success border-success-subtle",
      warning: "bg-warning-subtle text-warning border-warning-subtle",
      danger: "bg-danger-subtle text-danger border-danger-subtle",
      info: "bg-info-subtle text-info border-info-subtle",
    };
    el.className = `badge border rounded-pill px-3 py-1 ${palette[tone] || palette.info}`;
    el.innerHTML = text;
  }

  function updateGridColumns() {
    const grid = document.getElementById("webrtcVideoGrid");
    if (!grid) return;
    const count = grid.querySelectorAll(".webrtc-tile").length;
    if (count <= 1) {
      grid.style.gridTemplateColumns = "1fr";
    } else if (count === 2) {
      grid.style.gridTemplateColumns = "repeat(auto-fit, minmax(300px, 1fr))";
    } else if (count <= 4) {
      grid.style.gridTemplateColumns = "repeat(2, minmax(0, 1fr))";
    } else {
      grid.style.gridTemplateColumns = "repeat(auto-fit, minmax(260px, 1fr))";
    }
    const countBadge = document.getElementById("webrtcParticipantCount");
    if (countBadge) {
      countBadge.textContent = String(count);
    }
  }

  function createOrUpdateTile(tileKey, opts) {
    const grid = document.getElementById("webrtcVideoGrid");
    if (!grid) return null;

    let tile = document.getElementById(`webrtc-tile-${tileKey}`);
    if (!tile) {
      tile = document.createElement("div");
      tile.id = `webrtc-tile-${tileKey}`;
      tile.className = "webrtc-tile";
      tile.innerHTML = `
        <video class="webrtc-video" autoplay playsinline ${opts.muted ? "muted" : ""}></video>
        <div class="webrtc-avatar d-none">
          <div class="webrtc-avatar-circle">${escapeHtml((opts.userName || "U").slice(0, 1).toUpperCase())}</div>
          <div class="small text-white-50 mt-2">Camera off</div>
        </div>
        <div class="webrtc-tile-label">
          <span class="fw-semibold text-truncate">${escapeHtml(opts.userName || "Participant")}${opts.isLocal ? " (You)" : ""}</span>
          ${opts.role === "faculty" ? '<span class="badge bg-primary ms-1" style="font-size:0.65rem;">Host</span>' : ""}
          <span class="badge bg-secondary ms-1 d-none js-tile-muted" style="font-size:0.65rem;"><i class="fas fa-microphone-slash"></i></span>
        </div>`;
      grid.appendChild(tile);
      updateGridColumns();
    }

    const videoEl = tile.querySelector("video");
    const avatarEl = tile.querySelector(".webrtc-avatar");
    if (opts.stream && videoEl && videoEl.srcObject !== opts.stream) {
      videoEl.srcObject = opts.stream;
      videoEl.play().catch(() => {});
    }
    if (typeof opts.cameraOff === "boolean" && videoEl && avatarEl) {
      videoEl.classList.toggle("d-none", opts.cameraOff);
      avatarEl.classList.toggle("d-none", !opts.cameraOff);
    }
    return tile;
  }

  function removeTile(tileKey) {
    const tile = document.getElementById(`webrtc-tile-${tileKey}`);
    if (tile) {
      const v = tile.querySelector("video");
      if (v) v.srcObject = null;
      tile.remove();
      updateGridColumns();
    }
  }

  function getActiveOutgoingVideoTrack() {
    if (isScreenSharing && screenStream) {
      const t = screenStream.getVideoTracks()[0];
      if (t) return t;
    }
    if (localStream) {
      return localStream.getVideoTracks()[0] || null;
    }
    return null;
  }

  function createPeerConnection(peerInfo, isInitiator) {
    if (peers.has(peerInfo.sid)) {
      return peers.get(peerInfo.sid);
    }

    // Close any stale peer connection for the same user_id (e.g. after reconnect/refresh)
    if (peerInfo.user_id !== undefined && peerInfo.user_id !== null) {
      for (const [oldSid, oldEntry] of peers.entries()) {
        if (String(oldEntry.user_id) === String(peerInfo.user_id) && oldSid !== peerInfo.sid) {
          closePeer(oldSid);
        }
      }
    }

    const pc = new global.RTCPeerConnection(getIceConfig());
    const entry = {
      pc: pc,
      sid: peerInfo.sid,
      user_id: peerInfo.user_id,
      user_name: peerInfo.user_name,
      role: peerInfo.role,
      iceQueue: [],
    };
    peers.set(peerInfo.sid, entry);

    createOrUpdateTile(peerInfo.sid, {
      userName: peerInfo.user_name,
      role: peerInfo.role,
      muted: false,
      isLocal: false,
      cameraOff: false,
    });

    let hasAudioTrack = false;
    let hasVideoTrack = false;
    if (localStream) {
      const audioTrack = localStream.getAudioTracks()[0];
      if (audioTrack) {
        pc.addTrack(audioTrack, localStream);
        hasAudioTrack = true;
      }
    }
    const outgoingVideo = getActiveOutgoingVideoTrack();
    if (outgoingVideo) {
      pc.addTrack(outgoingVideo, screenStream && isScreenSharing ? screenStream : localStream);
      hasVideoTrack = true;
    }

    if (isInitiator && typeof pc.addTransceiver === "function") {
      if (!hasAudioTrack) {
        try { pc.addTransceiver("audio", { direction: "recvonly" }); } catch (e) {}
      }
      if (!hasVideoTrack) {
        try { pc.addTransceiver("video", { direction: "recvonly" }); } catch (e) {}
      }
    }

    pc.onicecandidate = (event) => {
      if (event.candidate && socket && socket.connected) {
        socket.emit("webrtc-signal", {
          target_sid: peerInfo.sid,
          type: "ice-candidate",
          candidate: event.candidate,
        });
      }
    };

    pc.ontrack = (event) => {
      const remoteStream = (event.streams && event.streams[0]) || new MediaStream([event.track]);
      createOrUpdateTile(peerInfo.sid, {
        userName: peerInfo.user_name,
        role: peerInfo.role,
        muted: false,
        isLocal: false,
        stream: remoteStream,
        cameraOff: false,
      });
    };

    pc.oniceconnectionstatechange = () => {
      if (pc.iceConnectionState === "connected" || pc.iceConnectionState === "completed") {
        updateStageStatus('<i class="fas fa-circle-check me-1"></i>WebRTC Media Connected', "success");
      } else if (pc.iceConnectionState === "disconnected") {
        updateStageStatus('<i class="fas fa-spinner fa-spin me-1"></i>Reconnecting peer...', "warning");
        if (typeof pc.restartIce === "function") {
          try { pc.restartIce(); } catch (e) {}
        }
      } else if (pc.iceConnectionState === "failed") {
        updateStageStatus('<i class="fas fa-triangle-exclamation me-1"></i>Call blocked by NAT/Firewall (TURN server needed)', "danger");
      }
    };

    pc.onconnectionstatechange = () => {
      if (pc.connectionState === "failed" || pc.connectionState === "closed") {
        // Keep tile until user-left unless closed intentionally
      }
    };

    if (isInitiator) {
      pc.createOffer({ offerToReceiveAudio: true, offerToReceiveVideo: true })
        .then((offer) => pc.setLocalDescription(offer))
        .then(() => {
          if (socket && socket.connected) {
            socket.emit("webrtc-signal", {
              target_sid: peerInfo.sid,
              type: "offer",
              sdp: pc.localDescription,
            });
          }
        })
        .catch((err) => console.warn("Offer creation failed:", err));
    }

    return entry;
  }

  function closePeer(peerSid) {
    const entry = peers.get(peerSid);
    if (entry) {
      try {
        entry.pc.onicecandidate = null;
        entry.pc.ontrack = null;
        entry.pc.close();
      } catch (e) {}
      peers.delete(peerSid);
    }
    removeTile(peerSid);
  }

  function cleanupAllMediaAndPeers() {
    clearInterval(pollTimer);
    clearInterval(heartbeatTimer);

    if (proctorInstance) {
      proctorInstance.stop();
      proctorInstance = null;
    }

    Array.from(peers.keys()).forEach((sid) => closePeer(sid));

    if (screenStream) {
      screenStream.getTracks().forEach((t) => {
        try { t.stop(); } catch (e) {}
      });
      screenStream = null;
    }
    if (localStream) {
      localStream.getTracks().forEach((t) => {
        try { t.stop(); } catch (e) {}
      });
      localStream = null;
    }

    if (socket) {
      try {
        socket.disconnect();
      } catch (e) {}
      socket = null;
    }
  }

  async function replaceOutgoingVideoTrack(newTrack, previewStream) {
    for (const entry of peers.values()) {
      const sender = entry.pc.getSenders().find((s) => s.track && s.track.kind === "video");
      if (sender) {
        try {
          await sender.replaceTrack(newTrack);
        } catch (e) {}
      } else if (newTrack && previewStream) {
        try {
          entry.pc.addTrack(newTrack, previewStream);
        } catch (e) {}
      }
    }
    createOrUpdateTile("local", {
      userName: roomConfig.userName,
      role: roomConfig.role,
      muted: true,
      isLocal: true,
      stream: previewStream,
      cameraOff: !newTrack || isCamOff && !isScreenSharing,
    });
  }

  async function initLocalMedia() {
    try {
      if (!navigator.mediaDevices || !navigator.mediaDevices.getUserMedia) {
        throw new Error("MediaDevices unavailable");
      }
      localStream = await navigator.mediaDevices.getUserMedia({ video: true, audio: true });
      createOrUpdateTile("local", {
        userName: roomConfig.userName,
        role: roomConfig.role,
        muted: true,
        isLocal: true,
        stream: localStream,
        cameraOff: false,
      });
    } catch (err) {
      console.warn("Webcam/mic acquisition failed, joining without active camera:", err);
      createOrUpdateTile("local", {
        userName: roomConfig.userName,
        role: roomConfig.role,
        muted: true,
        isLocal: true,
        stream: null,
        cameraOff: true,
      });
      updateStageStatus('<i class="fas fa-microphone-slash me-1"></i>Camera/Mic unavailable (Audio/Chat Ready)', "warning");
    }
  }

  function setupMediaControls() {
    const micBtn = document.getElementById("vcMicBtn");
    const camBtn = document.getElementById("vcCamBtn");
    const screenBtn = document.getElementById("vcScreenBtn");

    if (micBtn) {
      micBtn.addEventListener("click", () => {
        if (!localStream) return;
        const audioTracks = localStream.getAudioTracks();
        if (!audioTracks.length) return;
        isMicMuted = !isMicMuted;
        audioTracks.forEach((t) => { t.enabled = !isMicMuted; });
        micBtn.classList.toggle("btn-danger", isMicMuted);
        micBtn.classList.toggle("btn-light", !isMicMuted);
        micBtn.innerHTML = isMicMuted
          ? '<i class="fas fa-microphone-slash me-1"></i>Unmute'
          : '<i class="fas fa-microphone me-1"></i>Mute';
        const muteBadge = document.querySelector("#webrtc-tile-local .js-tile-muted");
        if (muteBadge) muteBadge.classList.toggle("d-none", !isMicMuted);
      });
    }

    if (camBtn) {
      camBtn.addEventListener("click", () => {
        if (!localStream) return;
        const videoTracks = localStream.getVideoTracks();
        if (!videoTracks.length) return;
        isCamOff = !isCamOff;
        videoTracks.forEach((t) => { t.enabled = !isCamOff; });
        camBtn.classList.toggle("btn-danger", isCamOff);
        camBtn.classList.toggle("btn-light", !isCamOff);
        camBtn.innerHTML = isCamOff
          ? '<i class="fas fa-video-slash me-1"></i>Cam Off'
          : '<i class="fas fa-video me-1"></i>Camera';
        if (!isScreenSharing) {
          createOrUpdateTile("local", {
            userName: roomConfig.userName,
            role: roomConfig.role,
            muted: true,
            isLocal: true,
            stream: localStream,
            cameraOff: isCamOff,
          });
        }
      });
    }

    if (screenBtn) {
      screenBtn.addEventListener("click", async () => {
        if (isScreenSharing) {
          stopScreenSharing(screenBtn);
          return;
        }
        try {
          if (!navigator.mediaDevices || !navigator.mediaDevices.getDisplayMedia) {
            alert("Screen sharing is not supported in this browser.");
            return;
          }
          screenStream = await navigator.mediaDevices.getDisplayMedia({ video: true });
          const screenTrack = screenStream.getVideoTracks()[0];
          if (!screenTrack) return;
          isScreenSharing = true;
          screenBtn.classList.remove("btn-outline-info");
          screenBtn.classList.add("btn-info", "text-dark");
          screenBtn.innerHTML = '<i class="fas fa-stop-circle me-1"></i>Stop Share';

          await replaceOutgoingVideoTrack(screenTrack, screenStream);
          screenTrack.addEventListener("ended", () => stopScreenSharing(screenBtn));
        } catch (err) {
          // User cancelled screen picker
        }
      });
    }
  }

  async function stopScreenSharing(screenBtn) {
    isScreenSharing = false;
    if (screenStream) {
      screenStream.getTracks().forEach((t) => {
        try { t.stop(); } catch (e) {}
      });
      screenStream = null;
    }
    if (screenBtn) {
      screenBtn.classList.remove("btn-info", "text-dark");
      screenBtn.classList.add("btn-outline-info");
      screenBtn.innerHTML = '<i class="fas fa-display me-1"></i>Share Screen';
    }
    const camTrack = localStream ? localStream.getVideoTracks()[0] || null : null;
    await replaceOutgoingVideoTrack(camTrack, localStream);
  }

  function appendChatMessage(payload) {
    const listEl = document.getElementById("vclassChatMessages");
    if (!listEl) return;
    const emptyHint = listEl.querySelector(".js-chat-empty");
    if (emptyHint) emptyHint.remove();

    const isSelf = payload.user_id === roomConfig.userId || (selfSid && payload.sid === selfSid);
    const bubble = document.createElement("div");
    bubble.className = `p-2 rounded-3 mb-2 small ${
      isSelf ? "bg-primary text-white ms-4" : "bg-body border me-4"
    }`;
    bubble.innerHTML = `
      <div class="d-flex justify-content-between align-items-center mb-1" style="font-size:0.7rem; opacity:0.85;">
        <span class="fw-bold">${escapeHtml(payload.user_name)}${payload.role === "faculty" ? " (Host)" : ""}</span>
        <span>${escapeHtml(payload.timestamp || "")}</span>
      </div>
      <div style="word-break:break-word;">${escapeHtml(payload.message)}</div>`;
    listEl.appendChild(bubble);
    listEl.scrollTop = listEl.scrollHeight;
  }

  function setupChatControls() {
    const form = document.getElementById("vclassChatForm");
    const input = document.getElementById("vclassChatInput");
    if (!form || !input) return;

    form.addEventListener("submit", (e) => {
      e.preventDefault();
      const text = input.value.trim();
      if (!text || !socket || !socket.connected) return;
      socket.emit("vclass-chat", {
        room_name: roomConfig.roomName,
        session_id: roomConfig.sessionId,
        message: text,
      });
      input.value = "";
    });
  }

  function connectSocketIO() {
    if (typeof global.io === "undefined") {
      updateStageStatus('<i class="fas fa-triangle-exclamation me-1"></i>Socket.IO client unavailable', "danger");
      return;
    }

    socket = global.io({
      transports: ["polling", "websocket"],
      extraHeaders: { "ngrok-skip-browser-warning": "true" },
    });

    socket.on("connect_error", (err) => {
      updateStageStatus(`<i class="fas fa-triangle-exclamation me-1"></i>Signaling error: ${escapeHtml(err && err.message ? err.message : "disconnected")}`, "danger");
    });

    socket.on("vclass-error", (data) => {
      updateStageStatus(`<i class="fas fa-triangle-exclamation me-1"></i>${escapeHtml((data && data.message) || "V-Class error")}`, "danger");
    });

    socket.on("connect", () => {
      selfSid = socket.id;
      updateStageStatus('<i class="fas fa-circle-check me-1"></i>WebRTC Live Connected', "success");
      socket.emit("join-vclass", {
        room_name: roomConfig.roomName,
        session_id: roomConfig.sessionId,
        user_id: roomConfig.userId,
        user_name: roomConfig.userName,
        role: roomConfig.role,
      });
    });

    socket.on("room-peers", (data) => {
      selfSid = (data && data.self_sid) || socket.id;
      const existing = (data && data.peers) || [];
      existing.forEach((peerInfo) => {
        createPeerConnection(peerInfo, true);
      });
    });

    socket.on("user-joined", (peerInfo) => {
      if (!peerInfo || !peerInfo.sid || peerInfo.sid === selfSid) return;
      createPeerConnection(peerInfo, false);
    });

    socket.on("webrtc-signal", async (msg) => {
      if (!msg || !msg.from_sid) return;
      let entry = peers.get(msg.from_sid);
      if (!entry) {
        entry = createPeerConnection(
          {
            sid: msg.from_sid,
            user_id: msg.user_id,
            user_name: msg.user_name,
            role: msg.role,
          },
          false,
        );
      }
      const pc = entry.pc;

      try {
        if (msg.type === "offer" && msg.sdp) {
          await pc.setRemoteDescription(new global.RTCSessionDescription(msg.sdp));
          const answer = await pc.createAnswer();
          await pc.setLocalDescription(answer);
          socket.emit("webrtc-signal", {
            target_sid: msg.from_sid,
            type: "answer",
            sdp: pc.localDescription,
          });
          while (entry.iceQueue.length) {
            const c = entry.iceQueue.shift();
            await pc.addIceCandidate(new global.RTCIceCandidate(c));
          }
        } else if (msg.type === "answer" && msg.sdp) {
          await pc.setRemoteDescription(new global.RTCSessionDescription(msg.sdp));
          while (entry.iceQueue.length) {
            const c = entry.iceQueue.shift();
            await pc.addIceCandidate(new global.RTCIceCandidate(c));
          }
        } else if (msg.type === "ice-candidate" && msg.candidate) {
          if (pc.remoteDescription && pc.remoteDescription.type) {
            await pc.addIceCandidate(new global.RTCIceCandidate(msg.candidate));
          } else {
            entry.iceQueue.push(msg.candidate);
          }
        }
      } catch (err) {
        console.warn("WebRTC signal handling error:", err);
      }
    });

    socket.on("user-left", (data) => {
      if (data && data.sid) {
        closePeer(data.sid);
      }
    });

    socket.on("vclass-chat", (payload) => {
      appendChatMessage(payload);
    });

    socket.on("force-remove", (data) => {
      leaveSent = true;
      cleanupAllMediaAndPeers();
      window.location.href = (data && data.redirect_url) || "/dashboard?vclass_removed=1";
    });

    socket.on("class-ended", (data) => {
      if (roomConfig.role === "faculty") return;
      leaveSent = true;
      cleanupAllMediaAndPeers();
      alert((data && data.message) || "This V-Class session has been ended by your instructor.");
      window.location.href = (data && data.redirect_url) || "/dashboard";
    });
  }

  function sendLeaveBeacon(sessionId) {
    if (leaveSent) return;
    leaveSent = true;
    if (socket && socket.connected) {
      socket.emit("leave-vclass", { session_id: sessionId });
    }
    const url = `/api/vclass/${sessionId}/leave`;
    const payload = JSON.stringify({ session_id: sessionId });
    if (navigator.sendBeacon) {
      const blob = new Blob([payload], { type: "application/json" });
      navigator.sendBeacon(url, blob);
    } else {
      fetch(url, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: payload,
        keepalive: true,
      }).catch(() => {});
    }
  }

  async function leaveStudentClass(sessionId, redirectUrl) {
    leaveSent = true;
    if (socket && socket.connected) {
      socket.emit("leave-vclass", { session_id: sessionId });
    }
    cleanupAllMediaAndPeers();
    try {
      await fetch(`/api/vclass/${sessionId}/leave`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ session_id: sessionId }),
      });
    } catch (e) {}
    window.location.href = redirectUrl || "/dashboard";
  }

  function startStudentHeartbeat(sessionId) {
    clearInterval(heartbeatTimer);
    heartbeatTimer = setInterval(async () => {
      try {
        const res = await fetch(`/api/vclass/${sessionId}/heartbeat`, {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ session_id: sessionId }),
        });
        const data = await res.json();
        if (data.removed) {
          leaveSent = true;
          cleanupAllMediaAndPeers();
          window.location.href = data.redirect_url || "/dashboard?vclass_removed=1";
          return;
        }
        if (data.is_live === false) {
          leaveSent = true;
          cleanupAllMediaAndPeers();
          alert("This V-Class session has been ended by your instructor.");
          window.location.href = "/dashboard";
        }
      } catch (e) {}
    }, 5000);
  }

  function renderFacultySidebar(data) {
    const sum = data.summary || {};
    const setText = (id, val) => {
      const el = document.getElementById(id);
      if (el) el.textContent = String(val ?? 0);
    };
    setText("statEnrolled", sum.total_enrolled);
    setText("statPresent", sum.total_present);
    setText("statAbsent", sum.total_absent);
    setText("statRemoved", sum.total_removed);

    const listEl = document.getElementById("attendanceRosterList");
    if (listEl) {
      const roster = data.roster || [];
      if (roster.length === 0) {
        listEl.innerHTML = `<div class="text-center text-muted small py-4">No students enrolled in this class yet.</div>`;
      } else {
        listEl.innerHTML = roster
          .map((r) => {
            const badgeClass =
              r.status === "Removed"
                ? "bg-danger text-white"
                : r.status === "Present"
                ? "bg-success-subtle text-success border border-success-subtle"
                : "bg-secondary-subtle text-secondary";
            const warnBadge =
              r.warning_count > 0
                ? `<span class="badge rounded-pill ${
                    r.warning_count >= 4 ? "bg-danger" : "bg-warning text-dark"
                  }" style="font-size:0.7rem;"><i class="fas fa-triangle-exclamation me-1"></i>${r.warning_count}/5</span>`
                : `<span class="badge rounded-pill bg-light text-muted border" style="font-size:0.7rem;">0/5</span>`;
            const liveDot = r.is_currently_online
              ? `<span class="d-inline-block rounded-circle bg-success me-1" style="width:8px;height:8px;" title="Currently in room"></span>`
              : "";
            const joinDisplay = r.joined_at ? r.joined_at.slice(11, 16) : "—";
            const kickBtn =
              r.status !== "Removed" && r.is_currently_online
                ? `<button type="button" class="btn btn-link text-danger p-0 ms-1 js-kick-student" data-student-id="${r.student_id}" data-student-name="${escapeHtml(r.student_name)}" title="Remove student from V-Class" style="font-size:0.75rem;"><i class="fas fa-user-slash"></i></button>`
                : "";

            return `
              <div class="p-2.5 mb-2 rounded-3 border bg-body d-flex align-items-center justify-content-between gap-2">
                <div class="overflow-hidden">
                  <div class="fw-semibold text-truncate small">${liveDot}${escapeHtml(r.student_name)}${kickBtn}</div>
                  <div class="text-muted" style="font-size:0.72rem;">
                    Joined: ${escapeHtml(joinDisplay)} • ${r.duration_mins}m
                  </div>
                  ${r.notes ? `<div class="text-danger text-truncate" style="font-size:0.7rem;">${escapeHtml(r.notes)}</div>` : ""}
                </div>
                <div class="d-flex flex-column align-items-end gap-1 flex-shrink-0">
                  <span class="badge rounded-pill ${badgeClass}" style="font-size:0.7rem;">${escapeHtml(r.status)}</span>
                  ${warnBadge}
                </div>
              </div>`;
          })
          .join("");

        listEl.querySelectorAll(".js-kick-student").forEach((btn) => {
          btn.addEventListener("click", () => {
            const targetId = Number(btn.dataset.studentId);
            const targetName = btn.dataset.studentName || "this student";
            if (confirm(`Remove ${targetName} from this V-Class?`)) {
              if (socket && socket.connected) {
                socket.emit("kick-student", {
                  target_user_id: targetId,
                  reason: "Removed from V-Class by instructor.",
                });
              }
              setTimeout(() => pollFacultyAttendance(roomConfig.sessionId), 350);
            }
          });
        });
      }
    }

    const warnListEl = document.getElementById("recentWarningsList");
    if (warnListEl) {
      const warns = data.recent_warnings || [];
      if (warns.length === 0) {
        warnListEl.innerHTML = `<div class="text-muted small text-center py-2">No proctoring warnings logged yet.</div>`;
      } else {
        warnListEl.innerHTML = warns
          .slice(0, 8)
          .map(
            (w) => `
            <div class="p-2 mb-1.5 rounded-3 bg-danger-subtle border border-danger-subtle small">
              <div class="d-flex justify-content-between fw-semibold text-danger">
                <span>${escapeHtml(w.student_name)}</span>
                <span>Warning ${w.warning_number}/5</span>
              </div>
              <div class="text-muted" style="font-size:0.72rem;">${escapeHtml(w.reason)} • ${escapeHtml((w.created_at || "").slice(11, 19))}</div>
            </div>`,
          )
          .join("");
      }
    }
  }

  async function pollFacultyAttendance(sessionId) {
    try {
      const res = await fetch(`/api/vclass/${sessionId}/attendance`);
      if (!res.ok) return;
      const data = await res.json();
      if (data.status === "ok") {
        renderFacultySidebar(data);
      }
    } catch (e) {}
  }

  async function endFacultyClass(sessionId, btnEl) {
    if (btnEl) {
      btnEl.disabled = true;
      btnEl.innerHTML = '<span class="spinner-border spinner-border-sm me-2"></span>Ending &amp; Generating Report...';
    }
    if (socket && socket.connected) {
      socket.emit("end-vclass", { session_id: sessionId, room_name: roomConfig.roomName });
    }
    cleanupAllMediaAndPeers();

    try {
      const res = await fetch(`/vclass/${sessionId}/end`, {
        method: "POST",
        headers: { "Content-Type": "application/json", Accept: "application/json" },
        body: JSON.stringify({ session_id: sessionId }),
      });
      const data = await res.json();
      if (data.report_url) {
        const dl = document.createElement("a");
        dl.href = data.report_url;
        dl.download = "";
        document.body.appendChild(dl);
        dl.click();
        dl.remove();
      }
      setTimeout(() => {
        window.location.href = data.redirect_url || "/faculty-dashboard";
      }, 1200);
    } catch (e) {
      if (btnEl) {
        btnEl.disabled = false;
        btnEl.innerHTML = '<i class="fas fa-stop-circle me-1"></i> End Class &amp; Download Report';
      }
      alert("Could not end the V-Class cleanly. Please try again.");
    }
  }

  async function initVClassRoom(config) {
    roomConfig = config;
    const sessionId = Number(config.sessionId);
    const role = config.role || "student";

    await initLocalMedia();
    setupMediaControls();
    setupChatControls();
    connectSocketIO();

    if (role === "faculty") {
      pollFacultyAttendance(sessionId);
      pollTimer = setInterval(() => pollFacultyAttendance(sessionId), 5000);

      const handleFacultyEndClick = (btn) => {
        if (confirm("End this live V-Class for all participants and download the Excel attendance report?")) {
          endFacultyClass(sessionId, btn);
        }
      };

      const endBtn = document.getElementById("endVClassBtn");
      if (endBtn) {
        endBtn.addEventListener("click", () => handleFacultyEndClick(endBtn));
      }
      const vcEndBtn = document.getElementById("vcEndBtn");
      if (vcEndBtn) {
        vcEndBtn.addEventListener("click", () => handleFacultyEndClick(vcEndBtn));
      }
      return;
    }

    const handleStudentLeaveClick = () => leaveStudentClass(sessionId, config.dashboardUrl || "/dashboard");
    const leaveBtn = document.getElementById("leaveVClassBtn");
    if (leaveBtn) {
      leaveBtn.addEventListener("click", handleStudentLeaveClick);
    }
    const vcEndBtn = document.getElementById("vcEndBtn");
    if (vcEndBtn) {
      vcEndBtn.addEventListener("click", handleStudentLeaveClick);
    }

    global.addEventListener("pagehide", () => {
      if (proctorInstance) proctorInstance.stop();
      sendLeaveBeacon(sessionId);
    });
    global.addEventListener("beforeunload", () => {
      if (proctorInstance) proctorInstance.stop();
      sendLeaveBeacon(sessionId);
    });

    startStudentHeartbeat(sessionId);

    if (config.proctored && typeof global.VClassProctor !== "undefined") {
      proctorInstance = new global.VClassProctor({
        sessionId: sessionId,
        videoEl: document.getElementById("proctorCameraVideo"),
        statusBadgeEl: document.getElementById("proctorFaceStatus"),
        warningCounterEl: document.getElementById("proctorWarningCount"),
        bannerEl: document.getElementById("proctorWarningBanner"),
        bannerTextEl: document.getElementById("proctorWarningBannerText"),
        externalStream: localStream,
        initialWarnings: Number(config.initialWarnings || 0),
        maxWarnings: Number(config.maxWarnings || 5),
        onRemoved: (data) => {
          leaveSent = true;
          if (socket && socket.connected) {
            socket.emit("kick-student", {
              reason: (data && data.message) || "Removed after 5 face-detection warnings.",
            });
          }
          cleanupAllMediaAndPeers();
          window.location.href = (data && data.redirect_url) || "/dashboard?vclass_removed=1";
        },
      });
      proctorInstance.start();
    }
  }

  global.initVClassRoom = initVClassRoom;
})(window);
