(function () {
  var THEME_KEY = "coin-finder-theme";
  var PALETTE_KEY = "coin-finder-palette";
  var DEFAULT_THEME = matchMedia("(prefers-color-scheme: light)").matches ? "light" : "dark";
  var DEFAULT_PALETTE = "archival";

  function currentTheme() {
    return localStorage.getItem(THEME_KEY) || DEFAULT_THEME;
  }

  function currentPalette() {
    return localStorage.getItem(PALETTE_KEY) || DEFAULT_PALETTE;
  }

  // Light/dark and palette are two orthogonal axes on the same root
  // element (data-theme + data-palette) -- every palette gets a light
  // and dark variant for free from the one existing toggle mechanism.
  function applyTheme(theme) {
    document.documentElement.setAttribute("data-theme", theme);
    var toggles = document.querySelectorAll(".theme-toggle-btn");
    for (var i = 0; i < toggles.length; i++) {
      toggles[i].textContent = "Dark mode";
      toggles[i].setAttribute("aria-pressed", String(theme === "dark"));
    }
  }

  function applyPalette(palette) {
    document.documentElement.setAttribute("data-palette", palette);
    var options = document.querySelectorAll("[data-palette-option]");
    for (var i = 0; i < options.length; i++) {
      var isActive = options[i].getAttribute("data-palette-option") === palette;
      options[i].classList.toggle("active", isActive);
      options[i].setAttribute("aria-pressed", isActive ? "true" : "false");
    }
  }

  // The one place a theme change is allowed to animate: a circle spreads from
  // the toggle. Reduced motion (or no View Transitions) changes it at once.
  function switchTheme(next, origin) {
    function apply() {
      localStorage.setItem(THEME_KEY, next);
      applyTheme(next);
    }
    var reduce = matchMedia("(prefers-reduced-motion: reduce)").matches;
    if (reduce || typeof document.startViewTransition !== "function") {
      apply();
      return;
    }
    var box = origin.getBoundingClientRect();
    var x = box.left + box.width / 2;
    var y = box.top + box.height / 2;
    var radius = Math.hypot(Math.max(x, innerWidth - x), Math.max(y, innerHeight - y));
    var root = document.documentElement;
    root.classList.add("theme-wiping");
    var transition = document.startViewTransition(apply);
    transition.ready.then(function () {
      root.animate(
        { clipPath: ["circle(0px at " + x + "px " + y + "px)", "circle(" + radius + "px at " + x + "px " + y + "px)"] },
        { duration: 420, easing: "cubic-bezier(0.65, 0, 0.35, 1)", pseudoElement: "::view-transition-new(root)" }
      );
    }).catch(function () {});
    transition.finished.catch(function () {}).then(function () {
      root.classList.remove("theme-wiping");
    });
  }

  document.addEventListener("DOMContentLoaded", function () {
    applyTheme(currentTheme());
    applyPalette(currentPalette());

    // Multiple toggle buttons can exist on one page (top nav + Settings) --
    // all of them bind by class, not a single id, and all read/write the
    // same localStorage-backed state.
    var toggles = document.querySelectorAll(".theme-toggle-btn");
    for (var i = 0; i < toggles.length; i++) {
      toggles[i].addEventListener("click", function (event) {
        var next = currentTheme() === "dark" ? "light" : "dark";
        switchTheme(next, event.currentTarget);
      });
    }

    // Palette options only exist on the Settings page, but the same
    // apply-and-persist mechanism is shared with the toggle above.
    var options = document.querySelectorAll("[data-palette-option]");
    for (var i = 0; i < options.length; i++) {
      options[i].addEventListener("click", function () {
        var palette = this.getAttribute("data-palette-option");
        localStorage.setItem(PALETTE_KEY, palette);
        applyPalette(palette);
      });
    }
  });
})();
