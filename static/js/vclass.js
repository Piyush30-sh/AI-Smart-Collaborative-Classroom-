/**
 * vclass.js — Google Meet-style Live V-Class Controller
 * Handles Jitsi Meet External API embedding, student attendance beacons & heartbeat,
 * faculty 5-second live attendance & warning sidebar polling, and End Class + Excel export.
 */

(function (global) {
  "use strict";

  let jitsiApi = null;
  let proctorInstance = null;
  let pollTimer = null;
  let heartbeatTimer = null;
  let leaveSent = false;

  function escapeHtml(str) {
    return String(str ?? "")
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;");
  }

  function disposeJitsiMeeting() {
    if (jitsiApi) {
      try {
        jitsiApi.dispose();
      } catch (e) { }
      jitsiApi = null;
    }
  }

  function mountJitsiMeeting(config) {
    const container = document.getElementById(config.mountId || "jitsiContainer");
    if (!container) return null;

    if (typeof global.JitsiMeetExternalAPI === "undefined") {
      container.innerHTML = `
        <div class="d-flex flex-column align-items-center justify-content-center h-100 text-center p-4 text-light bg-dark rounded-4">
          <i class="fas fa-video-slash fa-3x text-warning mb-3"></i>
          <h5 class="fw-bold mb-2">Unable to load embedded Jitsi Meet player</h5>
          <p class="small text-secondary mb-3" style="max-width:440px;">
            Your network or browser blocked <code>meet.jit.si/external_api.js</code>. You can still open the room directly or continue testing attendance &amp; proctoring controls.
          </p>
          <a href="https://meet.jit.si/${encodeURIComponent(config.roomName)}" target="_blank" rel="noopener"
             class="btn btn-primary rounded-pill px-4 fw-semibold">
            <i class="fas fa-arrow-up-right-from-square me-2"></i>Open Jitsi Room in New Tab
          </a>
        </div>`;
      return null;
    }

    container.innerHTML = "";
    jitsiApi = new global.JitsiMeetExternalAPI("meet.jit.si", {
      roomName: config.roomName,
      width: "100%",
      height: "100%",
      parentNode: container,
      userInfo: {
        displayName: config.displayName || "AI SmartClass User",
        email: config.email || "",
      },
      configOverwrite: {
        prejoinPageEnabled: false,
        startWithAudioMuted: false,
        startWithVideoMuted: false,
        disableDeepLinking: true,
      },
      interfaceConfigOverwrite: {
        SHOW_JITSI_WATERMARK: false,
        SHOW_WATERMARK_FOR_GUESTS: false,
        TOOLBAR_BUTTONS: [
          "microphone",
          "camera",
          "desktop",
          "chat",
          "raisehand",
          "participants-pane",
          "tileview",
          "fullscreen",
          "hangup",
        ],
      },
    });

    if (typeof config.onHangup === "function") {
      jitsiApi.addEventListener("readyToClose", config.onHangup);
      jitsiApi.addEventListener("videoConferenceLeft", config.onHangup);
    }

    return jitsiApi;
  }

  function sendLeaveBeacon(sessionId) {
    if (leaveSent) return;
    leaveSent = true;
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
      }).catch(() => { });
    }
  }

  async function leaveStudentClass(sessionId, redirectUrl) {
    if (proctorInstance) {
      proctorInstance.stop();
    }
    clearInterval(heartbeatTimer);
    disposeJitsiMeeting();
    leaveSent = true;
    try {
      await fetch(`/api/vclass/${sessionId}/leave`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ session_id: sessionId }),
      });
    } catch (e) { }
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
          if (proctorInstance) proctorInstance.stop();
          disposeJitsiMeeting();
          clearInterval(heartbeatTimer);
          window.location.href = data.redirect_url || "/dashboard?vclass_removed=1";
          return;
        }
        if (data.is_live === false) {
          if (proctorInstance) proctorInstance.stop();
          disposeJitsiMeeting();
          clearInterval(heartbeatTimer);
          alert("This V-Class session has been ended by your instructor.");
          window.location.href = "/dashboard";
        }
      } catch (e) { }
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
                ? `<span class="badge rounded-pill ${r.warning_count >= 4 ? "bg-danger" : "bg-warning text-dark"
                }" style="font-size:0.7rem;"><i class="fas fa-triangle-exclamation me-1"></i>${r.warning_count}/5</span>`
                : `<span class="badge rounded-pill bg-light text-muted border" style="font-size:0.7rem;">0/5</span>`;
            const liveDot = r.is_currently_online
              ? `<span class="d-inline-block rounded-circle bg-success me-1" style="width:8px;height:8px;" title="Currently in room"></span>`
              : "";
            const joinDisplay = r.joined_at ? r.joined_at.slice(11, 16) : "—";

            return `
              <div class="p-2.5 mb-2 rounded-3 border bg-body d-flex align-items-center justify-content-between gap-2">
                <div class="overflow-hidden">
                  <div class="fw-semibold text-truncate small">${liveDot}${escapeHtml(r.student_name)}</div>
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
            </div>`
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
    } catch (e) { }
  }

  async function endFacultyClass(sessionId, btnEl) {
    if (btnEl) {
      btnEl.disabled = true;
      btnEl.innerHTML = '<span class="spinner-border spinner-border-sm me-2"></span>Ending &amp; Generating Report...';
    }
    clearInterval(pollTimer);
    disposeJitsiMeeting();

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

  function initVClassRoom(config) {
    const sessionId = Number(config.sessionId);
    const role = config.role || "student";

    mountJitsiMeeting({
      mountId: "jitsiContainer",
      roomName: config.roomName,
      displayName: config.userName,
      email: config.userEmail,
      onHangup: () => {
        if (role === "student") {
          leaveStudentClass(sessionId, config.dashboardUrl || "/dashboard");
        }
      },
    });

    if (role === "faculty") {
      pollFacultyAttendance(sessionId);
      pollTimer = setInterval(() => pollFacultyAttendance(sessionId), 5000);

      const endBtn = document.getElementById("endVClassBtn");
      if (endBtn) {
        endBtn.addEventListener("click", () => {
          if (confirm("End this live V-Class for all participants and download the Excel attendance report?")) {
            endFacultyClass(sessionId, endBtn);
          }
        });
      }
      return;
    }

    // Student side: leave button, sendBeacon on tab close, heartbeat, and optional proctoring
    const leaveBtn = document.getElementById("leaveVClassBtn");
    if (leaveBtn) {
      leaveBtn.addEventListener("click", () => leaveStudentClass(sessionId, config.dashboardUrl || "/dashboard"));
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
        initialWarnings: Number(config.initialWarnings || 0),
        maxWarnings: Number(config.maxWarnings || 5),
        onRemoved: (data) => {
          clearInterval(heartbeatTimer);
          disposeJitsiMeeting();
          leaveSent = true;
          window.location.href = (data && data.redirect_url) || "/dashboard?vclass_removed=1";
        },
      });
      proctorInstance.start();
    }
  }

  global.initVClassRoom = initVClassRoom;
  global.disposeJitsiMeeting = disposeJitsiMeeting;
})(window);
