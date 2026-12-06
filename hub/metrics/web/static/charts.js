// Hover readout for the server-drawn line charts: a crosshair snaps to the nearest point and
// one tooltip lists every series there. Arrow keys do the same when the plot has focus. Names
// come from the data, so they go in with textContent, never as HTML.
(function () {
  "use strict";
  function fmt(v, places) {
    return Number(v).toLocaleString(undefined, { minimumFractionDigits: places, maximumFractionDigits: places });
  }
  function setup(fig) {
    var data;
    try { data = JSON.parse(fig.getAttribute("data-chart")); } catch (e) { return; }
    var plot = fig.querySelector(".plot");
    if (!plot || !data.labels.length) return;
    var line = document.createElement("div");
    line.className = "crosshair";
    var tip = document.createElement("div");
    tip.className = "tooltip";
    tip.setAttribute("role", "status");
    plot.appendChild(line);
    plot.appendChild(tip);
    var n = data.labels.length, current = -1;

    function show(i) {
      current = Math.max(0, Math.min(n - 1, i));
      var x = n === 1 ? 50 : current * 100 / (n - 1);
      line.style.left = x + "%";
      line.style.display = "block";
      tip.textContent = "";
      var when = document.createElement("div");
      when.className = "when";
      when.textContent = data.labels[current];
      tip.appendChild(when);
      if (data.notes && data.notes[current]) {
        var note = document.createElement("div");
        note.className = "when";
        note.textContent = data.notes[current];
        tip.appendChild(note);
      }
      data.series.forEach(function (s) {
        var row = document.createElement("div");
        row.className = "row";
        var key = document.createElement("span");
        key.className = "key line slot-" + s.slot;
        var value = document.createElement("strong");
        value.textContent = fmt(s.values[current], data.places) + (data.unit === "%" ? "%" : "");
        var name = document.createElement("span");
        name.className = "name";
        name.textContent = s.name;
        row.appendChild(key); row.appendChild(value); row.appendChild(name);
        tip.appendChild(row);
      });
      tip.style.display = "block";
      var w = plot.clientWidth, tw = tip.offsetWidth, px = x / 100 * w;
      tip.style.left = Math.max(0, Math.min(w - tw, px + (px > w / 2 ? -tw - 12 : 12))) + "px";
    }
    function hide() { line.style.display = "none"; tip.style.display = "none"; }
    function at(evt) {
      var r = plot.getBoundingClientRect();
      return Math.round((evt.clientX - r.left) / r.width * (n - 1));
    }
    plot.addEventListener("pointermove", function (e) { show(at(e)); });
    plot.addEventListener("pointerdown", function (e) { show(at(e)); });
    plot.addEventListener("pointerleave", hide);
    plot.addEventListener("focus", function () { show(current < 0 ? n - 1 : current); });
    plot.addEventListener("blur", hide);
    plot.addEventListener("keydown", function (e) {
      if (e.key === "ArrowLeft") { show(current - 1); e.preventDefault(); }
      else if (e.key === "ArrowRight") { show(current + 1); e.preventDefault(); }
      else if (e.key === "Home") { show(0); e.preventDefault(); }
      else if (e.key === "End") { show(n - 1); e.preventDefault(); }
      else if (e.key === "Escape") { hide(); }
    });
  }
  document.querySelectorAll("figure.chart[data-chart]").forEach(setup);
})();
