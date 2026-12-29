/**
 * proctoring.js — Reusable Face-Detection Proctoring Module for V-Class
 * Uses @vladmandic/face-api TinyFaceDetector via CDN to monitor student presence
 * every 1 second and enforce the 3-second absence warning & 5-warning auto-removal rule.
 */

(function (global) {
  "use strict";

  const DEFAULT_MODEL_URL = "https://cdn.jsdelivr.net/npm/@vladmandic/face-api@1.7.14/model/";

  class VClassProctor {
    constructor(options) {
      this.sessionId = options.sessionId;
      this.videoEl = options.videoEl || null;
      this.statusBadgeEl = options.statusBadgeEl || null;
      this.warningCounterEl = options.warningCounterEl || null;
      this.bannerEl = options.bannerEl || null;
      this.bannerTextEl = options.bannerTextEl || null;
      this.toastAreaEl = options.toastAreaEl || document.getElementById("toastArea");
      this.warningEndpoint = options.warningEndpoint || "/api/vclass/warning";
      this.modelUrl = options.modelUrl || DEFAULT_MODEL_URL;
      this.checkIntervalMs = options.checkIntervalMs || 1000;
      this.absenceThresholdMs = options.absenceThresholdMs || 3000;
      this.maxWarnings = options.maxWarnings || 5;
      this.initialWarnings = Number(options.initialWarnings || 0);
      this.externalStream = options.externalStream || null;
      this.ownsStream = false;
      this.onRemoved = typeof options.onRemoved === "function" ? options.onRemoved : null;

      this.stream = null;
      this.modelLoaded = false;
      this.monitorTimer = null;
      this.isChecking = false;
      this.isStopped = false;
      this.noFaceSince = null;
      this.warningCount = this.initialWarnings;
    }

    async start() {
      if (this.isStopped) return false;
      this._updateStatus("Initializing camera & AI face detector...", "warning");
      this._updateCounter(this.warningCount);

      if (!navigator.mediaDevices || !navigator.mediaDevices.getUserMedia) {
        this._updateStatus("Camera API unavailable (HTTPS or localhost required)", "danger");
        await this._sendWarning("Camera API unavailable in browser.");
        return false;
      }

      try {
        if (this.externalStream && this.externalStream.getVideoTracks && this.externalStream.getVideoTracks().length > 0) {
          this.stream = new MediaStream(this.externalStream.getVideoTracks());
          this.ownsStream = false;
        } else {
          this.stream = await navigator.mediaDevices.getUserMedia({
            video: { facingMode: "user", width: { ideal: 640 }, height: { ideal: 480 } },
            audio: false,
          });
          this.ownsStream = true;
        }

        if (this.videoEl) {
          this.videoEl.srcObject = this.stream;
          await this.videoEl.play().catch(() => {});
        }

        const videoTrack = this.stream.getVideoTracks()[0];
        if (videoTrack) {
          videoTrack.onended = () => {
            if (!this.isStopped) {
              this._updateStatus("Camera disconnected!", "danger");
              this._sendWarning("Webcam feed was disconnected during proctored V-Class.");
            }
          };
        }

        await this._ensureModelLoaded();
        if (!this.modelLoaded) {
          this._updateStatus("Face detector failed to load from CDN", "danger");
          return false;
        }

        this._updateStatus("Face Detected — Monitoring Active", "success");
        this._startMonitoringLoop();
        return true;
      } catch (err) {
        this._updateStatus("Camera permission denied", "danger");
        this._showWarningBanner("Camera access is required for proctored V-Class. Please allow webcam access.");
        await this._sendWarning("Webcam permission denied or unavailable.");
        return false;
      }
    }

    async _ensureModelLoaded() {
      if (this.modelLoaded) return true;
      if (typeof global.faceapi === "undefined" || !global.faceapi.nets || !global.faceapi.nets.tinyFaceDetector) {
        return false;
      }
      await global.faceapi.nets.tinyFaceDetector.loadFromUri(this.modelUrl);
      this.modelLoaded = true;
      return true;
    }

    _startMonitoringLoop() {
      clearInterval(this.monitorTimer);
      this.monitorTimer = setInterval(async () => {
        if (this.isStopped || this.isChecking) return;
        this.isChecking = true;

        try {
          if (!this.stream || !this.stream.getVideoTracks().some((t) => t.readyState === "live")) {
            await this._handleMissingFace("Webcam stream inactive");
            return;
          }

          if (!this.videoEl || this.videoEl.readyState < 2 || this.videoEl.videoWidth === 0) {
            return;
          }

          const options = new global.faceapi.TinyFaceDetectorOptions({
            inputSize: 224,
            scoreThreshold: 0.45,
          });
          const detections = await global.faceapi.detectAllFaces(this.videoEl, options);

          if (Array.isArray(detections) && detections.length >= 1) {
            this.noFaceSince = null;
            this._updateStatus("Face Detected — Monitoring Active", "success");
            this._hideWarningBanner();
          } else {
            await this._handleMissingFace("Face not detected for 3+ continuous seconds");
          }
        } catch (err) {
          // Ignore transient frame errors
        } finally {
          this.isChecking = false;
        }
      }, this.checkIntervalMs);
    }

    async _handleMissingFace(reason) {
      const now = Date.now();
      if (this.noFaceSince === null) {
        this.noFaceSince = now;
      }
      const elapsed = now - this.noFaceSince;
      const secs = Math.max(1, Math.floor(elapsed / 1000));
      this._updateStatus(`No face detected (${secs}s)...`, "danger");

      if (elapsed >= this.absenceThresholdMs) {
        // Reset window so the next warning fires only after another 3+ continuous seconds
        this.noFaceSince = now;
        await this._sendWarning(reason);
      }
    }

    async _sendWarning(reason) {
      if (this.isStopped) return;
      try {
        const res = await fetch(this.warningEndpoint, {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({
            session_id: this.sessionId,
            reason: reason,
          }),
        });
        const data = await res.json();
        if (!res.ok) return;

        if (typeof data.warning_count === "number") {
          this.warningCount = data.warning_count;
          this._updateCounter(this.warningCount);
        }

        const msg =
          data.message ||
          `Warning ${this.warningCount}/${this.maxWarnings}: Face not detected! Please stay in front of the camera.`;
        this._showWarningBanner(msg);
        this._showToast(msg);

        if (data.removed) {
          this.stop();
          if (this.onRemoved) {
            this.onRemoved(data);
          } else {
            window.location.href = data.redirect_url || "/dashboard?vclass_removed=1";
          }
        }
      } catch (err) {
        // Ignore transient network errors
      }
    }

    _updateStatus(text, tone) {
      if (!this.statusBadgeEl) return;
      const palette = {
        success: "bg-success text-white",
        warning: "bg-warning text-dark",
        danger: "bg-danger text-white",
      };
      this.statusBadgeEl.className = `badge rounded-pill px-3 py-2 fw-semibold ${palette[tone] || "bg-secondary text-white"}`;
      this.statusBadgeEl.innerHTML = `<i class="fas ${
        tone === "success" ? "fa-face-smile" : tone === "danger" ? "fa-triangle-exclamation" : "fa-spinner fa-spin"
      } me-1"></i>${this._escape(text)}`;
    }

    _updateCounter(count) {
      if (!this.warningCounterEl) return;
      this.warningCounterEl.textContent = `${count} / ${this.maxWarnings}`;
      const pill = this.warningCounterEl.closest(".vclass-warning-pill");
      if (pill) {
        pill.className = `vclass-warning-pill badge rounded-pill px-3 py-2 fw-bold ${
          count >= 4 ? "bg-danger text-white" : count >= 1 ? "bg-warning text-dark" : "bg-light text-dark border"
        }`;
      }
    }

    _showWarningBanner(message) {
      if (!this.bannerEl || !this.bannerTextEl) return;
      this.bannerTextEl.textContent = message;
      this.bannerEl.classList.remove("d-none");
    }

    _hideWarningBanner() {
      if (!this.bannerEl) return;
      this.bannerEl.classList.add("d-none");
    }

    _showToast(message) {
      if (!this.toastAreaEl || typeof global.bootstrap === "undefined") return;
      const id = `vclass-warn-toast-${Date.now()}`;
      this.toastAreaEl.insertAdjacentHTML(
        "beforeend",
        `<div id="${id}" class="toast align-items-center text-bg-danger border-0 shadow-lg" role="alert" data-bs-delay="5000">
          <div class="d-flex">
            <div class="toast-body fw-semibold small">
              <i class="fas fa-triangle-exclamation me-1"></i>${this._escape(message)}
            </div>
            <button type="button" class="btn-close btn-close-white me-2 m-auto" data-bs-dismiss="toast"></button>
          </div>
        </div>`
      );
      const el = document.getElementById(id);
      if (el) {
        new global.bootstrap.Toast(el).show();
      }
    }

    _escape(str) {
      return String(str ?? "")
        .replace(/&/g, "&amp;")
        .replace(/</g, "&lt;")
        .replace(/>/g, "&gt;")
        .replace(/"/g, "&quot;");
    }

    stop() {
      this.isStopped = true;
      clearInterval(this.monitorTimer);
      this.monitorTimer = null;
      if (this.stream) {
        if (this.ownsStream) {
          this.stream.getTracks().forEach((track) => track.stop());
        }
        this.stream = null;
      }
      if (this.videoEl) {
        this.videoEl.srcObject = null;
      }
    }
  }

  global.VClassProctor = VClassProctor;
})(window);
