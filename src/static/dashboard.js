(function () {
  "use strict";

  var snapshot = {};

  function formatTokens(n) {
    if (n >= 1000000) return (n / 1000000).toFixed(1) + "M";
    if (n >= 1000) return (n / 1000).toFixed(1) + "K";
    return String(Math.round(n));
  }

  function formatCost(n) {
    return "$" + n.toFixed(2);
  }

  function easeOutCubic(t) {
    return 1 - Math.pow(1 - t, 3);
  }

  function animateValue(el, from, to, duration) {
    if (from === to) return;
    duration = duration || 600;
    var start = null;
    var fmt = el.getAttribute("data-animate-format");

    function step(ts) {
      if (!start) start = ts;
      var progress = Math.min((ts - start) / duration, 1);
      var eased = easeOutCubic(progress);
      var current = from + (to - from) * eased;
      if (fmt === "tokens") {
        el.textContent = formatTokens(current);
      } else if (fmt === "cost") {
        el.textContent = formatCost(current);
      } else {
        el.textContent = Math.round(current);
      }
      if (progress < 1) requestAnimationFrame(step);
    }
    requestAnimationFrame(step);
  }

  function takeSnapshot() {
    var els = document.querySelectorAll("[data-animate-number]");
    for (var i = 0; i < els.length; i++) {
      var key = els[i].getAttribute("data-animate-number");
      var rawAttr = els[i].getAttribute("data-raw-value");
      var raw = rawAttr !== null ? parseFloat(rawAttr) : NaN;
      if (!isNaN(raw)) snapshot[key] = raw;
    }
  }

  function applyAnimations() {
    var els = document.querySelectorAll("[data-animate-number]");
    for (var i = 0; i < els.length; i++) {
      var key = els[i].getAttribute("data-animate-number");
      var rawAttr = els[i].getAttribute("data-raw-value");
      var raw = rawAttr !== null ? parseFloat(rawAttr) : NaN;
      if (isNaN(raw)) continue;
      var prev = snapshot[key];
      if (prev !== undefined && prev !== raw) {
        animateValue(els[i], prev, raw, 600);
      }
    }
    snapshot = {};
  }

  var live = document.getElementById("agents-live") || document.getElementById("agents-table");
  if (live) {
    live.addEventListener("htmx:beforeSwap", function () {
      takeSnapshot();
    });
    live.addEventListener("htmx:afterSwap", function () {
      applyAnimations();
    });
  }

  /* ── Custom Confirm Modal ── */
  function arcaConfirm(msg, onYes) {
    var overlay = document.getElementById("arca-confirm");
    var msgEl = document.getElementById("arca-confirm-msg");
    var yesBtn = document.getElementById("arca-confirm-yes");
    var noBtn = document.getElementById("arca-confirm-no");
    if (!overlay) { if (confirm(msg)) onYes(); return; }

    msgEl.textContent = msg;
    overlay.style.display = "flex";

    function cleanup() {
      overlay.style.display = "none";
      yesBtn.removeEventListener("click", onConfirm);
      noBtn.removeEventListener("click", onCancel);
      overlay.removeEventListener("click", onOverlayClick);
      document.removeEventListener("keydown", onKey);
    }
    function onConfirm() { cleanup(); if (onYes) onYes(); }
    function onCancel() { cleanup(); }
    function onOverlayClick(e) { if (e.target === overlay) cleanup(); }
    function onKey(e) { if (e.key === "Escape") onCancel(); }

    yesBtn.addEventListener("click", onConfirm);
    noBtn.addEventListener("click", onCancel);
    overlay.addEventListener("click", onOverlayClick);
    document.addEventListener("keydown", onKey);
    noBtn.focus();
  }

  // Expose globally for inline onclick handlers
  window.arcaConfirm = arcaConfirm;

  // Intercept htmx hx-confirm to use custom modal instead of native confirm
  document.addEventListener("htmx:confirm", function (e) {
    if (!e.detail.question) return;
    e.preventDefault();
    arcaConfirm(e.detail.question, function () {
      e.detail.issueRequest(true);
    });
  });
})();
