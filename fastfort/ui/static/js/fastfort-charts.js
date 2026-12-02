/* The glue between Chart.js, when a project loads it, and the dashboard's
 * charts.
 *
 * Every chart is drawn by the server first, as SVG -- that is what a page
 * without script shows and what sits there while the library loads. A card
 * whose data can be handed to Chart.js carries it as JSON in
 * `data-ff-chart-config`; this reads it, draws the same numbers on a canvas,
 * and only then hides the server's drawing, so a CDN that never answers
 * leaves the chart that was already there.
 *
 * Colours are read from the theme at the moment of drawing, never sent by the
 * server: the accent hue, the text and the grid all come from the page's own
 * custom properties, so the chart follows dark mode and a changed accent like
 * every other part of the admin. Chart.js parses colours itself and does not
 * read `oklch()`, so each one is resolved to RGB through a one-pixel canvas.
 */
(() => {
  "use strict";

  // The series colours are the stylesheet's own tokens, read at drawing time,
  // so there is one definition of them: a copy here drifted from the CSS the
  // first time either was retuned. One hue, four lightness steps -- a chart
  // that needed six colours would not honour the palette, so none does.
  const SERIES = ["--ff-accent", "--ff-series-1", "--ff-series-2", "--ff-series-3"];
  const DASHES = [[], [6, 4], [2, 3], [10, 3, 2, 3]];

  const probe = document.createElement("canvas").getContext("2d", { willReadFrequently: true });

  // Any CSS colour, as `rgba()` Chart.js can parse and fade for hover.
  const rgb = (color, alpha = 1) => {
    if (!probe) return color;
    probe.clearRect(0, 0, 1, 1);
    probe.fillStyle = "#000";
    probe.fillStyle = color;
    probe.fillRect(0, 0, 1, 1);
    const [r, g, b] = probe.getImageData(0, 0, 1, 1).data;
    return `rgba(${r}, ${g}, ${b}, ${alpha})`;
  };

  const theme = () => {
    const style = getComputedStyle(document.documentElement);
    const token = (name, fallback) => style.getPropertyValue(name).trim() || fallback;
    return {
      series: SERIES.map((name) => token(name, "#888")),
      text: rgb(token("--ff-text-muted", "#666")),
      grid: rgb(token("--ff-border", "#ddd")),
      surface: rgb(token("--ff-surface-raised", "#fff")),
      // The body's, not the root's: the root keeps the browser default (a
      // serif), and the admin's typeface is set one level down.
      font: getComputedStyle(document.body).fontFamily,
    };
  };

  const build = (config) => {
    const colors = theme();
    const kind = config.kind;
    const doughnut = kind === "doughnut";
    const datasets = config.datasets.map((set, index) => {
      const color = colors.series[index % colors.series.length];
      if (doughnut) {
        return {
          label: set.label,
          data: set.data,
          backgroundColor: set.data.map((_, i) => rgb(colors.series[i % 4])),
          borderColor: colors.surface,
          borderWidth: 2,
        };
      }
      return {
        label: set.label,
        data: set.data,
        borderColor: rgb(color),
        backgroundColor: kind === "bar" ? rgb(color) : rgb(color, kind === "area" ? 0.12 : 0),
        borderDash: kind === "bar" ? [] : DASHES[index % DASHES.length],
        borderWidth: 2,
        borderRadius: kind === "bar" ? 4 : 0,
        fill: kind === "area",
        // Monotone, so a curve between two counts never dips below zero or
        // above the peak -- a smoothed line that invents a negative day is a lie.
        cubicInterpolationMode: "monotone",
        pointRadius: 0,
        pointHoverRadius: 4,
      };
    });

    return {
      type: doughnut ? "doughnut" : kind === "bar" ? "bar" : "line",
      data: { labels: config.labels, datasets: doughnut ? datasets.slice(0, 1) : datasets },
      options: {
        responsive: true,
        maintainAspectRatio: false,
        animation: window.matchMedia("(prefers-reduced-motion: reduce)").matches ? false : undefined,
        interaction: { mode: doughnut ? "nearest" : "index", intersect: false },
        plugins: {
          legend: {
            display: doughnut || datasets.length > 1,
            position: doughnut ? "right" : "bottom",
            labels: { color: colors.text, boxWidth: 12, font: { family: colors.font } },
          },
        },
        scales: doughnut
          ? {}
          : {
              x: {
                grid: { display: false },
                ticks: {
                  color: colors.text,
                  maxTicksLimit: 8,
                  maxRotation: 0,
                  font: { family: colors.font },
                },
                border: { color: colors.grid },
              },
              y: {
                beginAtZero: true,
                grid: { color: colors.grid },
                ticks: { color: colors.text, maxTicksLimit: 5, font: { family: colors.font } },
                border: { display: false },
              },
            },
      },
    };
  };

  const charts = [];

  const draw = () => {
    if (typeof window.Chart !== "function") return;
    document.querySelectorAll("[data-ff-chart]").forEach((holder) => {
      const canvas = holder.querySelector("canvas[data-ff-chart-config]");
      if (!canvas || canvas.dataset.ffDrawn) return;
      let config;
      try {
        config = JSON.parse(canvas.dataset.ffChartConfig);
      } catch {
        return;
      }
      canvas.dataset.ffDrawn = "1";
      holder.hidden = false;
      const chart = new window.Chart(canvas, build(config));
      charts.push([chart, config]);
      // Hidden only once the canvas is up: until then the server's drawing is
      // the chart, and a failure above leaves it exactly where it was.
      const fallback = holder.parentElement.querySelector("[data-ff-chart-fallback]");
      if (fallback) fallback.hidden = true;
    });
  };

  // A theme switch redraws in the new colours rather than leaving a light
  // chart on a dark page. The admin's switcher changes `data-ff-theme` on the
  // root; the system's own change arrives as a media-query event.
  const recolour = () => {
    charts.forEach(([chart, config]) => {
      const fresh = build(config);
      chart.data.datasets = fresh.data.datasets;
      chart.options = fresh.options;
      chart.update("none");
    });
  };
  new MutationObserver(recolour).observe(document.documentElement, {
    attributes: true,
    attributeFilter: ["data-ff-theme", "style"],
  });
  window.matchMedia("(prefers-color-scheme: dark)").addEventListener("change", recolour);

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", draw);
  } else {
    draw();
  }
})();
