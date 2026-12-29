/**
 * Classroom Features: Unread Resource Auto-Dismiss & Submission Report Helpers
 */
(function () {
  "use strict";

  let featureConfig = {
    classId: 0,
    classCode: "",
    userId: 0,
    userType: "student",
    unreadResourcesCount: 0,
  };

  let allMarkedSent = false;

  function hideResourceNotificationsUI(specificResourceId) {
    if (!specificResourceId) {
      const banner = document.getElementById("unreadResourcesBanner");
      if (banner) {
        banner.classList.add("d-none");
      }
      const badgeStudent = document.getElementById("resNewBadgeStudent");
      if (badgeStudent) {
        badgeStudent.classList.add("d-none");
        badgeStudent.textContent = "0";
      }
      const badgeFaculty = document.getElementById("resNewBadgeFaculty");
      if (badgeFaculty) {
        badgeFaculty.classList.add("d-none");
        badgeFaculty.textContent = "0";
      }
      document.querySelectorAll(".js-resource-new-pill").forEach((pill) => {
        pill.classList.add("d-none");
      });
    } else {
      const pill = document.querySelector(
        `.js-resource-new-pill[data-resource-id="${specificResourceId}"]`,
      );
      if (pill) {
        pill.classList.add("d-none");
      }
      const remaining = document.querySelectorAll(
        ".js-resource-new-pill:not(.d-none)",
      ).length;
      const badgeStudent = document.getElementById("resNewBadgeStudent");
      const badgeFaculty = document.getElementById("resNewBadgeFaculty");
      const bannerCount = document.getElementById("unreadResourcesBannerCount");
      if (remaining === 0) {
        hideResourceNotificationsUI(null);
      } else {
        if (badgeStudent) badgeStudent.textContent = String(remaining);
        if (badgeFaculty) badgeFaculty.textContent = String(remaining);
        if (bannerCount) bannerCount.textContent = String(remaining);
      }
    }
  }

  async function markClassroomResourcesViewed(resourceId) {
    if (
      !featureConfig.classCode ||
      (!resourceId && allMarkedSent)
    ) {
      if (!resourceId) hideResourceNotificationsUI(null);
      return;
    }

    if (!resourceId) {
      allMarkedSent = true;
    }
    hideResourceNotificationsUI(resourceId || null);

    try {
      const url = `/api/classroom/${encodeURIComponent(featureConfig.classCode)}/resources/mark-viewed`;
      const res = await fetch(url, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(resourceId ? { resource_id: resourceId } : {}),
      });
      if (res.ok) {
        const payload = await res.json();
        if (payload && payload.unread_count === 0) {
          hideResourceNotificationsUI(null);
        }
        if (typeof window.fetchNotifications === "function") {
          window.fetchNotifications(true);
        }
      }
    } catch (err) {
      console.warn("Unable to mark classroom resources viewed:", err);
    }
  }

  window.markClassroomResourcesViewed = markClassroomResourcesViewed;

  document.addEventListener("DOMContentLoaded", function () {
    const cfgEl = document.getElementById("classroomFeatureConfig");
    if (cfgEl) {
      try {
        featureConfig = Object.assign(
          featureConfig,
          JSON.parse(cfgEl.textContent || "{}"),
        );
      } catch (e) {
        console.warn("Invalid classroomFeatureConfig JSON:", e);
      }
    }

    // Bind resource view / download / details click handlers
    document.querySelectorAll(".js-resource-view-trigger").forEach((el) => {
      el.addEventListener("click", function () {
        const rid = Number(this.dataset.resourceId || "0") || null;
        markClassroomResourcesViewed(rid);
      });
    });

    // If the active tab is already Classroom Resources (student or faculty) with unread items,
    // persist viewed state to SQLite and dismiss popup/badge automatically.
    if (featureConfig.unreadResourcesCount > 0) {
      const materialsTab = document.getElementById("tab-student-materials");
      const facultyResTab = document.getElementById("tab-resources");
      if (
        (materialsTab && !materialsTab.classList.contains("d-none")) ||
        (facultyResTab && !facultyResTab.classList.contains("d-none"))
      ) {
        markClassroomResourcesViewed(null);
      }
    }
  });
})();
