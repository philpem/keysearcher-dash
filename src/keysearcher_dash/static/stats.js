/*
 * Progressive enhancement for the public statistics page.
 *
 * The server owns disclosure policy, values and HTML rendering. This script
 * only reorders complete contributor row groups and periodically replaces the
 * live fragment with a same-origin rendering. Server-rendered content remains
 * usable when JavaScript is unavailable or a refresh fails.
 */

(() => {
  "use strict";

  const REFRESH_INTERVAL_MS = 60_000;
  const collator = new Intl.Collator(undefined, {
    numeric: true,
    sensitivity: "base",
  });
  const sortState = {
    key: "candidates",
    direction: "descending",
    type: "number",
  };

  /** Compare exact integer attributes without losing 64-bit candidate counts. */
  function compareValues(left, right, type) {
    if (type === "integer") {
      const leftInteger = BigInt(left);
      const rightInteger = BigInt(right);
      if (leftInteger < rightInteger) {
        return -1;
      }
      if (leftInteger > rightInteger) {
        return 1;
      }
      return 0;
    }
    return collator.compare(left, right);
  }

  /** Reorder whole tbody groups so processor rows remain with their node. */
  function sortContributorGroups(table) {
    const groups = Array.from(
      table.querySelectorAll(":scope > tbody[data-contributor-group]"),
    );
    const indexedGroups = groups.map((group, index) => ({ group, index }));
    const directionFactor = sortState.direction === "ascending" ? 1 : -1;

    indexedGroups.sort((left, right) => {
      const attribute = `data-sort-${sortState.key}`;
      const comparison = compareValues(
        left.group.getAttribute(attribute) || "",
        right.group.getAttribute(attribute) || "",
        sortState.type,
      );
      return comparison === 0
        ? left.index - right.index
        : comparison * directionFactor;
    });
    for (const { group } of indexedGroups) {
      table.append(group);
    }

    for (const header of table.querySelectorAll("thead th[aria-sort]")) {
      const button = header.querySelector("[data-sort-key]");
      const selected = button && button.dataset.sortKey === sortState.key;
      header.setAttribute("aria-sort", selected ? sortState.direction : "none");
    }
  }

  function initializeContributorSorting(root) {
    const table = root.querySelector("[data-contributor-table]");
    if (!table) {
      return;
    }

    for (const button of table.querySelectorAll("[data-sort-key]")) {
      button.addEventListener("click", () => {
        if (sortState.key === button.dataset.sortKey) {
          sortState.direction =
            sortState.direction === "ascending" ? "descending" : "ascending";
        } else {
          sortState.key = button.dataset.sortKey;
          sortState.direction = button.dataset.sortFirst;
          sortState.type = button.dataset.sortType;
        }
        sortContributorGroups(table);
      });
    }
    sortContributorGroups(table);
  }

  function scheduleRefresh() {
    window.setTimeout(refreshStats, REFRESH_INTERVAL_MS);
  }

  /** Replace only live statistics, retaining the current client-side sort. */
  async function refreshStats() {
    const liveStats = document.querySelector("#live-stats");
    if (!liveStats) {
      return;
    }

    // Do not replace controls while the user is interacting with them. Hidden
    // pages can wait as well; visibility changes do not require catch-up polls.
    if (document.hidden || liveStats.contains(document.activeElement)) {
      scheduleRefresh();
      return;
    }

    try {
      const response = await fetch(liveStats.dataset.refreshUrl, {
        cache: "no-store",
        credentials: "same-origin",
        headers: { "X-Requested-With": "fetch" },
      });
      if (!response.ok) {
        throw new Error(`stats refresh returned HTTP ${response.status}`);
      }

      const documentFragment = new DOMParser().parseFromString(
        await response.text(),
        "text/html",
      );
      const replacement = documentFragment.querySelector("#live-stats");
      if (!replacement) {
        throw new Error("stats refresh response did not contain a live fragment");
      }
      liveStats.replaceChildren(...replacement.childNodes);
      initializeContributorSorting(liveStats);
    } catch (error) {
      console.warn("Unable to refresh dashboard statistics", error);
    } finally {
      scheduleRefresh();
    }
  }

  const liveStats = document.querySelector("#live-stats");
  if (liveStats) {
    initializeContributorSorting(liveStats);
    scheduleRefresh();
  }
})();
