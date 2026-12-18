(function () {
  // Immediate feedback when a form starts real work. The button keeps its place
  // and width; the page itself navigates away, so nothing needs undoing except
  // when the browser restores this page from its back/forward cache.
  var busyWords = { "Start scan": "Starting…", "Save folder": "Saving…", "Scan": "Starting…" };

  function release(button) {
    button.removeAttribute("aria-busy");
    if (button.dataset.idleLabel) button.textContent = button.dataset.idleLabel;
    button.disabled = false;
  }

  document.addEventListener("submit", function (event) {
    var form = event.target;
    var button = form.querySelector('button[type="submit"], button:not([type])');
    if (!button || event.defaultPrevented || button.getAttribute("aria-busy") === "true") return;
    var label = button.textContent.trim();
    var busy = busyWords[label];
    if (!busy) return;
    button.dataset.idleLabel = label;
    button.style.minWidth = button.offsetWidth + "px";
    button.setAttribute("aria-busy", "true");
    button.textContent = busy;
    // If the server never answers, give the button back.
    setTimeout(function () { release(button); }, 12000);
  });

  window.addEventListener("pageshow", function (event) {
    if (!event.persisted) return;
    document.querySelectorAll('button[aria-busy="true"]').forEach(release);
  });

  // Keep the current section visible in a scrolling tab strip on phones.
  document.querySelectorAll(".topnav, .page-tabs").forEach(function (strip) {
    var current = strip.querySelector("a.active, a[aria-current]");
    if (current && strip.scrollWidth > strip.clientWidth) {
      strip.scrollLeft = current.offsetLeft - (strip.clientWidth - current.offsetWidth) / 2;
    }
  });

  // Keyboard shortcuts for frequent moves. Typing in a field is never intercepted.
  var routes = { s: "/", f: "/findings", j: "/jobs", t: "/targets", p: "/scans", u: "/settings" };
  var armed = false;
  document.addEventListener("keydown", function (event) {
    if (event.metaKey || event.ctrlKey || event.altKey) return;
    var tag = (event.target.tagName || "").toLowerCase();
    if (tag === "input" || tag === "textarea" || tag === "select" || event.target.isContentEditable) return;
    if (armed && routes[event.key]) { armed = false; location.href = routes[event.key]; return; }
    armed = event.key === "g";
    if (armed) setTimeout(function () { armed = false; }, 1200);
    if (event.key === "/") {
      var field = document.querySelector("main input[type=text]:not([readonly])");
      if (field) { event.preventDefault(); field.focus(); }
    }
  });
})();
