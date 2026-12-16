/*
 * Interactive full-keyspace search-time projection for the public FAQ.
 *
 * The server renders the explanatory copy and representative durations. This
 * script progressively enhances that content with a dependency-free chart and
 * slider. It uses only the candidate count and measured RTX 4060 rate embedded
 * in the page; it neither reads nor predicts live campaign progress. Rates for
 * the other cards are estimates derived from the manufacturers' CUDA core and
 * boost-clock specifications.
 */

(() => {
  "use strict";

  const SVG_NAMESPACE = "http://www.w3.org/2000/svg";
  const CHART_GPU_COUNTS = [1, 2, 5, 10, 20, 50, 100];
  const REFERENCE_CORE_CLOCK_PRODUCT = 3072 * 2.46;

  /*
   * The RTX 4060 rate is measured. Estimated cards scale that measurement by
   * CUDA cores multiplied by reference boost clock. This deliberately simple
   * model is easy to replace when a card has a real Keysearcher benchmark.
   * Specifications:
   *   RTX 3060:  3,584 cores at 1.78 GHz
   *   RTX 4060:  3,072 cores at 2.46 GHz
   *   RTX 4090: 16,384 cores at 2.52 GHz
   *   RTX 5090: 21,760 cores at 2.41 GHz
   * Sources: NVIDIA's RTX 3060, RTX 4060, RTX 4090 and RTX 5090 product
   * specification pages. These are engineering estimates, not gaming results.
   */
  const GPU_MODELS = [
    {
      name: "RTX 3060*",
      rateMultiplier: (3584 * 1.78) / REFERENCE_CORE_CLOCK_PRODUCT,
      className: "duration-series-3060",
      estimated: true,
    },
    {
      name: "RTX 4060",
      rateMultiplier: 1,
      className: "duration-series-4060",
      estimated: false,
    },
    {
      name: "RTX 4090*",
      rateMultiplier: (16384 * 2.52) / REFERENCE_CORE_CLOCK_PRODUCT,
      className: "duration-series-4090",
      estimated: true,
    },
    {
      name: "RTX 5090*",
      rateMultiplier: (21760 * 2.41) / REFERENCE_CORE_CLOCK_PRODUCT,
      className: "duration-series-5090",
      estimated: true,
    },
  ];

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

  /** Format a candidate rate compactly for the chart's detail readout. */
  function formatRate(rate) {
    const millions = rate / 1_000_000;
    return `${millions.toFixed(millions >= 100 ? 0 : 1)} million candidates/s`;
  }

  /** Create one SVG node with string-valued presentation attributes. */
  function createSvgElement(name, attributes = {}) {
    const element = document.createElementNS(SVG_NAMESPACE, name);
    for (const [attribute, value] of Object.entries(attributes)) {
      element.setAttribute(attribute, value);
    }
    return element;
  }

  /** Build the GPU comparison chart and connect its selection controls. */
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

    const models = GPU_MODELS.map((model) => ({
      ...model,
      rate: referenceRate * model.rateMultiplier,
    }));
    const plot = { left: 76, top: 28, width: 608, height: 210 };
    const maximumDuration = Math.max(
      ...models.map((model) => candidateCount / model.rate),
    );
    const minimumDuration = Math.min(
      ...models.map((model) => candidateCount / (model.rate * 100)),
    );
    const durationRange =
      Math.log10(maximumDuration) - Math.log10(minimumDuration);
    const points = new Map();
    let selectedModel = models.find((model) => !model.estimated);

    function xPosition(gpuCount) {
      return plot.left + (Math.log10(gpuCount) / 2) * plot.width;
    }

    function yPosition(model, gpuCount) {
      const duration = candidateCount / (model.rate * gpuCount);
      const offset = Math.log10(maximumDuration) - Math.log10(duration);
      return plot.top + (offset / durationRange) * plot.height;
    }

    function updateSelection(model, gpuCount) {
      const boundedCount = Math.max(1, Math.min(100, gpuCount));
      const duration = candidateCount / (model.rate * boundedCount);
      slider.value = String(boundedCount);
      selectedModel = model;
      output.textContent = `${boundedCount} × ${model.name}: ${formatDuration(duration)} worst case at ${formatRate(model.rate)}`;
      for (const [key, point] of points) {
        point.classList.toggle(
          "duration-point-selected",
          key === `${model.name}-${boundedCount}`,
        );
      }
    }

    for (const gpuCount of CHART_GPU_COUNTS) {
      const x = xPosition(gpuCount);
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
    xAxisLabel.textContent = "GPUs (log scale)";
    chart.append(oneGpuLabel, hundredGpuLabel, xAxisLabel);

    for (const model of models) {
      const pathData = CHART_GPU_COUNTS.map(
        (gpuCount, index) =>
          `${index === 0 ? "M" : "L"} ${xPosition(gpuCount)} ${yPosition(model, gpuCount)}`,
      ).join(" ");
      chart.append(
        createSvgElement("path", {
          d: pathData,
          class: `duration-line ${model.className}${model.estimated ? " duration-line-estimated" : ""}`,
        }),
      );

      for (const gpuCount of CHART_GPU_COUNTS) {
        const duration = candidateCount / (model.rate * gpuCount);
        const point = createSvgElement("circle", {
          cx: xPosition(gpuCount),
          cy: yPosition(model, gpuCount),
          r: 6,
          class: `duration-point ${model.className}`,
          tabindex: "0",
          role: "button",
          "aria-label": `${gpuCount} × ${model.name}, ${formatDuration(duration)} worst case at ${formatRate(model.rate)}`,
        });
        point.addEventListener("pointerenter", () =>
          updateSelection(model, gpuCount),
        );
        point.addEventListener("focus", () =>
          updateSelection(model, gpuCount),
        );
        point.addEventListener("click", () =>
          updateSelection(model, gpuCount),
        );
        points.set(`${model.name}-${gpuCount}`, point);
        chart.append(point);
      }
    }

    slider.addEventListener("input", () =>
      updateSelection(selectedModel, Number(slider.value)),
    );
    updateSelection(selectedModel, Number(slider.value));
  }

  initializeDurationEstimator();
})();
