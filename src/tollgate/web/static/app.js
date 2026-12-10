// Tollgate dashboard: charts, toasts, copy buttons. HTMX does the rest.
(function () {
  "use strict";

  var COLORS = ["#4f46e5", "#059669", "#d97706", "#db2777", "#0891b2", "#7c3aed", "#65a30d", "#dc2626", "#2563eb", "#9333ea"];

  function isMoney(label) { return label.indexOf("USD") !== -1; }

  function money(value) {
    var n = Number(value);
    if (n === 0) return "$0";
    return "$" + n.toLocaleString(undefined, { maximumFractionDigits: n >= 1 ? 2 : 6 });
  }

  function chartConfig(spec, animate) {
    var bar = spec.type === "bar";
    var datasets = spec.datasets.map(function (d, i) {
      var color = COLORS[i % COLORS.length];
      return {
        label: d.label,
        data: d.data,
        yAxisID: d.axis || "y",
        borderColor: color,
        backgroundColor: bar ? color + "cc" : color + "1f",
        fill: !bar && i === 0,
        tension: 0.3,
        pointRadius: 2,
        borderWidth: 2,
        borderRadius: bar ? 4 : 0
      };
    });
    var scales = {
      x: { grid: { display: false } },
      y: { beginAtZero: true, ticks: bar ? { callback: money } : { precision: 0 } }
    };
    if (datasets.some(function (d) { return d.yAxisID === "y1"; })) {
      scales.y1 = { beginAtZero: true, position: "right", grid: { drawOnChartArea: false }, ticks: { callback: money } };
    }
    return {
      type: spec.type,
      data: { labels: spec.labels, datasets: datasets },
      options: {
        responsive: true,
        maintainAspectRatio: false,
        animation: animate ? {} : false,
        interaction: { mode: "index", intersect: false },
        plugins: {
          legend: { display: datasets.length > 1, labels: { boxWidth: 12 } },
          tooltip: {
            callbacks: {
              label: function (ctx) {
                var v = ctx.parsed.y;
                return ctx.dataset.label + ": " + (isMoney(ctx.dataset.label) ? money(v) : v.toLocaleString());
              }
            }
          }
        },
        scales: scales
      }
    };
  }

  function initCharts(root) {
    if (!window.Chart) return;
    var animate = root === document.body;  // no animation when a refresh swaps one in
    var canvases = root.matches && root.matches("canvas[data-chart]") ? [root] : root.querySelectorAll("canvas[data-chart]");
    Array.prototype.forEach.call(canvases, function (canvas) {
      if (window.Chart.getChart(canvas)) return;
      new window.Chart(canvas, chartConfig(JSON.parse(canvas.dataset.chart), animate));
    });
  }

  function destroyCharts(root) {
    if (!window.Chart || !root.querySelectorAll) return;
    Array.prototype.forEach.call(root.querySelectorAll("canvas"), function (canvas) {
      var chart = window.Chart.getChart(canvas);
      if (chart) chart.destroy();
    });
  }

  function toast(message, kind) {
    var box = document.getElementById("toasts");
    if (!box) return;
    var el = document.createElement("div");
    el.className = "toast " + (kind || "success");
    el.setAttribute("role", kind === "error" ? "alert" : "status");
    el.textContent = message;
    box.appendChild(el);
    setTimeout(function () {
      el.classList.add("hide");
      setTimeout(function () { el.remove(); }, 400);
    }, kind === "error" ? 6000 : 3500);
  }

  function copyText(text) {
    if (navigator.clipboard && window.isSecureContext) return navigator.clipboard.writeText(text);
    return new Promise(function (resolve, reject) {
      var area = document.createElement("textarea");
      area.value = text;
      area.style.position = "fixed";
      area.style.opacity = "0";
      document.body.appendChild(area);
      area.select();
      try { if (document.execCommand("copy")) { resolve(); } else { reject(); } } catch (e) { reject(e); }
      area.remove();
    });
  }

  htmx.onLoad(initCharts);
  document.body.addEventListener("htmx:beforeSwap", function (e) { destroyCharts(e.detail.target); });

  document.body.addEventListener("toast", function (e) { toast(e.detail.message, e.detail.kind); });

  document.body.addEventListener("htmx:responseError", function (e) {
    var xhr = e.detail.xhr;
    var message = "Something went wrong (HTTP " + xhr.status + ").";
    try {
      var body = JSON.parse(xhr.responseText);
      if (body.error && body.error.message) message = body.error.message;
    } catch (ignored) { /* not JSON */ }
    toast(message, "error");
  });
  document.body.addEventListener("htmx:sendError", function () {
    toast("Can't reach the gateway. Check that it is running.", "error");
  });

  // A model picker's summary ("all models" when none is selected), kept current.
  function summarizeModels(select) {
    var target = document.getElementById(select.dataset.modelsSummary);
    if (!target) return;
    var chosen = Array.prototype.map.call(select.selectedOptions, function (o) { return o.value; });
    target.textContent = chosen.length ? chosen.join(", ") : "all models";
  }
  document.addEventListener("change", function (e) {
    if (e.target.matches && e.target.matches("select[data-models-summary]")) summarizeModels(e.target);
  });

  document.body.addEventListener("htmx:afterRequest", function (e) {
    var form = e.detail.elt;
    if (e.detail.successful && form.matches && form.matches("form[data-reset]")) {
      form.reset();
      Array.prototype.forEach.call(form.querySelectorAll("select[data-models-summary]"), summarizeModels);
    }
  });

  document.addEventListener("click", function (e) {
    var copy = e.target.closest("[data-copy]");
    if (copy) {
      var source = document.getElementById(copy.dataset.copy);
      if (!source) return;
      copyText(source.textContent.trim()).then(
        function () { copy.textContent = "Copied!"; setTimeout(function () { copy.textContent = "Copy"; }, 1500); },
        function () { toast("Copy failed: select the text and copy it by hand.", "error"); }
      );
      return;
    }
    var dismiss = e.target.closest("[data-dismiss]");
    if (dismiss) {
      var box = dismiss.closest(dismiss.dataset.dismiss);
      if (box) box.remove();
    }
  });
})();
