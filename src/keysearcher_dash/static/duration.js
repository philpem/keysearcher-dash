/*
 * Interactive full-keyspace search-time projection for the public FAQ.
 *
 * The server renders the explanatory copy and representative durations. This
 * script progressively enhances that content with a dependency-free chart and
 * slider. It uses only the candidate count and measured RTX 4060 rate embedded
 * in the page; it neither reads nor predicts live campaign progress.
 */

(() => {
  "use strict";

  const SVG_NAMESPACE = "http://www.w3.org/2000/svg";
  const CHART_GPU_COUNTS = [1, 2, 5, 10, 20, 50, 100];

  /** Format a projected duration without implying false precision. */
  function formatDuration(seconds) {
    const days = seconds / (24 * 60 * 60);
    if (days >= 365.25) {
      const years = days / 365.25;
      return `${years.toFixed(years >= 10 ? 1 : 2)} years`;
    }
    if (days >= 1) {
      return `${days.toFixed(days >= 10 ? 0 : 1)} days`;
    }

    const hours = seconds / (60 * 60);
    if (hours >= 1) {
      return `${hours.toFixed(1)} hours`;
    }
    return `${(seconds / 60).toFixed(1)} minutes`;
  }

  /** Create one SVG node with string-valued presentation attributes. */
  function createSvgElement(name, attributes = {}) {
    const element = document.createElementNS(SVG_NAMESPACE, name);
    for (const [attribute, value] of Object.entries(attributes)) {
      element.setAttribute(attribute, value);
    }
    return element;
  }

  /** Build the RTX 4060 scaling chart and connect its selection controls. */
  function initializeDurationEstimator() {
    const estimator = document.querySelector("[data-duration-estimator]");
    if (!estimator) {
      return;
    }

    const chart = estimator.querySelector("[data-duration-chart]");
    const slider = estimator.querySelector("[data-gpu-count]");
    const output = estimator.querySelector("[data-duration-output]");
    if (!chart || !slider || !output) {
      return;
    }

    const candidateCount = Number(estimator.dataset.candidateCount);
    const referenceRate = Number(estimator.dataset.referenceRate);
    if (!(candidateCount > 0) || !(referenceRate > 0)) {
      return;
    }

    const plot = { left: 76, top: 28, width: 608, height: 210 };
    const maximumDuration = candidateCount / referenceRate;
    const minimumDuration = maximumDuration / 100;
    const durationRange =
      Math.log10(maximumDuration) - Math.log10(minimumDuration);
    const points = new Map();

    function xPosition(gpuCount) {
      return plot.left + (Math.log10(gpuCount) / 2) * plot.width;
    }

    function yPosition(gpuCount) {
      const duration = maximumDuration / gpuCount;
      const offset = Math.log10(maximumDuration) - Math.log10(duration);
      return plot.top + (offset / durationRange) * plot.height;
    }

    function updateSelection(gpuCount) {
      const boundedCount = Math.max(1, Math.min(100, gpuCount));
      const gpuLabel = boundedCount === 1 ? "RTX 4060" : "RTX 4060s";
      slider.value = String(boundedCount);
      output.textContent = `${boundedCount} ${gpuLabel}: ${formatDuration(maximumDuration / boundedCount)}`;
      for (const [count, point] of points) {
        point.classList.toggle("duration-point-selected", count === boundedCount);
      }
    }

    for (const gpuCount of CHART_GPU_COUNTS) {
      const x = xPosition(gpuCount);
      const y = yPosition(gpuCount);
      chart.append(
        createSvgElement("line", {
          x1: x,
          x2: x,
          y1: plot.top,
          y2: plot.top + plot.height,
          class: "duration-grid-line",
        }),
      );
      const label = createSvgElement("text", {
        x,
        y: plot.top + plot.height + 27,
        "text-anchor": "middle",
        class: "duration-axis-label",
      });
      label.textContent = String(gpuCount);
      chart.append(label);
    }

    const oneGpuLabel = createSvgElement("text", {
      x: plot.left - 12,
      y: plot.top + 5,
      "text-anchor": "end",
      class: "duration-axis-label",
    });
    oneGpuLabel.textContent = formatDuration(maximumDuration);
    const hundredGpuLabel = createSvgElement("text", {
      x: plot.left - 12,
      y: plot.top + plot.height + 5,
      "text-anchor": "end",
      class: "duration-axis-label",
    });
    hundredGpuLabel.textContent = formatDuration(minimumDuration);
    const xAxisLabel = createSvgElement("text", {
      x: plot.left + plot.width / 2,
      y: 292,
      "text-anchor": "middle",
      class: "duration-axis-label",
    });
    xAxisLabel.textContent = "RTX 4060-equivalent GPUs (log scale)";
    chart.append(oneGpuLabel, hundredGpuLabel, xAxisLabel);

    const pathData = CHART_GPU_COUNTS.map(
      (gpuCount, index) =>
        `${index === 0 ? "M" : "L"} ${xPosition(gpuCount)} ${yPosition(gpuCount)}`,
    ).join(" ");
    chart.append(
      createSvgElement("path", { d: pathData, class: "duration-line" }),
    );

    for (const gpuCount of CHART_GPU_COUNTS) {
      const gpuLabel = gpuCount === 1 ? "RTX 4060" : "RTX 4060s";
      const point = createSvgElement("circle", {
        cx: xPosition(gpuCount),
        cy: yPosition(gpuCount),
        r: 8,
        class: "duration-point",
        tabindex: "0",
        role: "button",
        "aria-label": `${gpuCount} ${gpuLabel}, ${formatDuration(maximumDuration / gpuCount)} worst case`,
      });
      point.addEventListener("pointerenter", () => updateSelection(gpuCount));
      point.addEventListener("focus", () => updateSelection(gpuCount));
      point.addEventListener("click", () => updateSelection(gpuCount));
      points.set(gpuCount, point);
      chart.append(point);
    }

    slider.addEventListener("input", () => updateSelection(Number(slider.value)));
    updateSelection(Number(slider.value));
  }

  initializeDurationEstimator();
})();
