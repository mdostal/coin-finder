(function () {
  var el = document.getElementById("conn-status");
  if (!el) return;

  function render(data) {
    var status = data.network_status;
    el.className = "conn-status conn-" + status.toLowerCase();
    var label = "• " + status;
    if (el.textContent !== label) el.textContent = label;

    var lines = Object.keys(data.features).map(function (key) {
      return key + ": " + data.features[key];
    });
    el.title = lines.join("\n");
  }

  function poll() {
    fetch("/api/status")
      .then(function (r) { return r.json(); })
      .then(render)
      .catch(function () {
        el.className = "conn-status conn-unknown";
        if (el.textContent !== "• Unknown") el.textContent = "• Unknown";
        el.title = "Can’t check connectivity. Disconnect before working with secrets.";
      })
      .finally(function () {
        setTimeout(poll, 10000);
      });
  }

  poll();
})();
