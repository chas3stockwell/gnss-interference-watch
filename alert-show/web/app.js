// Show live Spire measurements and any flagged hotspots for the selected day.
// config.js gets the API URL when scripts/publish_site.py uploads the site.
// Use ?api= to point the page at a different API during local testing.

const params = new URLSearchParams(window.location.search);
const API_BASE = (params.get("api") || window.GNSSIW_API_BASE || "").replace(/\/$/, "");
const PROVIDER = "spire";

const statusEl = document.getElementById("status");
const detailEl = document.getElementById("detail-body");
const listEl = document.getElementById("region-list");
const monthLabel = document.getElementById("month-label");
const dayInput = document.getElementById("day");
const dayLabel = document.getElementById("day-label");
const subscribeForm = document.getElementById("subscribe");
const subscribeResult = document.getElementById("subscribe-result");

const map = L.map("map", { worldCopyJump: true }).setView([48, 20], 4);
L.tileLayer("https://tile.openstreetmap.org/{z}/{x}/{y}.png", {
  maxZoom: 9,
  attribution: "&copy; OpenStreetMap",
}).addTo(map);

const layers = new globalThis.Map();
const selectedMonth = new Date("2026-11-01T00:00:00Z");
let regions = [];
let selectedId = "baltic";
let refreshNumber = 0;

function dateForDay(day) {
  const month = selectedMonth.toISOString().slice(0, 7);
  return `${month}-${String(day).padStart(2, "0")}`;
}

function changeMonth(offset) {
  selectedMonth.setUTCMonth(selectedMonth.getUTCMonth() + offset);
  monthLabel.textContent = selectedMonth.toLocaleDateString("en-US", {
    month: "long",
    year: "numeric",
    timeZone: "UTC",
  });

  const lastDay = new Date(selectedMonth);
  lastDay.setUTCMonth(lastDay.getUTCMonth() + 1, 0);
  const day = Number(dayInput.value);
  dayInput.max = lastDay.getUTCDate();
  dayInput.value = Math.min(day, lastDay.getUTCDate());
  refresh();
}

function colorFor(ratio) {
  if (!Number.isFinite(ratio)) return "#697586";
  if (ratio >= 0.8) return "#2f9e44";
  if (ratio >= 0.4) return "#f08c00";
  return "#e03131";
}

function worstByRegion(hotspots) {
  const byRegion = new globalThis.Map();
  for (const row of hotspots) {
    const current = byRegion.get(row.regionId);
    if (!current) {
      byRegion.set(row.regionId, row);
      continue;
    }
    // The map series is Spire. Prefer that flagged row when it exists.
    if (row.provider === PROVIDER) {
      byRegion.set(row.regionId, row);
      continue;
    }
    if (current.provider === PROVIDER) continue;
    if (row.ratio < current.ratio) byRegion.set(row.regionId, row);
  }
  return byRegion;
}

async function getJson(path) {
  const response = await fetch(`${API_BASE}${path}`);
  if (!response.ok) throw new Error(`GET ${path} returned ${response.status}`);
  return response.json();
}

async function liveHotspots(dateStr) {
  const payload = await getJson(`/hotspots?date=${dateStr}`);
  return worstByRegion(payload.hotspots);
}

async function livePoint(regionId, dateStr) {
  const query = new URLSearchParams({ provider: PROVIDER, from: dateStr, to: dateStr });
  const payload = await getJson(`/regions/${encodeURIComponent(regionId)}/timeseries?${query}`);
  return payload.points.find((point) => point.date === dateStr);
}

function paint(readings) {
  for (const region of regions) {
    const layer = layers.get(region.id);
    const reading = readings?.get(region.id);
    const measurement = reading?.hotspot || reading?.point;
    const color = colorFor(measurement?.ratio);
    layer.setStyle({ color, fillColor: color });
    layer.reading = reading;
  }
  showDetail(selectedId);
}

function addDetail(text) {
  const paragraph = document.createElement("p");
  paragraph.textContent = text;
  detailEl.appendChild(paragraph);
}

function showDetail(regionId) {
  selectedId = regionId;
  const region = regions.find((item) => item.id === regionId);
  const layer = layers.get(regionId);
  if (!region || !layer) return;

  const heading = document.createElement("p");
  const name = document.createElement("strong");
  name.textContent = region.name.replace(" (control)", "");
  const type = region.type === "control" ? "control region" : "study region";
  heading.append(name, ` · ${type}`);
  detailEl.replaceChildren(heading);

  const reading = layer.reading;
  if (!reading) return;

  const { point, hotspot, flagsAvailable, seriesFailed } = reading;
  if (point) {
    let counts = `${point.count} Spire profiles observed`;
    if (Number.isFinite(point.expected)) counts += ` · ${point.expected.toFixed(2)} expected`;
    addDetail(counts);
    const ratio = Number.isFinite(point.ratio) ? point.ratio.toFixed(2) : "unavailable";
    const z = Number.isFinite(point.z) ? point.z.toFixed(2) : "unavailable";
    addDetail(`Ratio ${ratio} · z ${z}`);
  } else {
    addDetail(seriesFailed ? "Spire data unavailable." : "No Spire data for this date.");
  }

  if (hotspot) {
    addDetail(
      hotspot.provider && hotspot.provider !== PROVIDER
        ? `Flagged hotspot (${hotspot.provider}).`
        : "Flagged hotspot.",
    );
    if (hotspot.risk && Number.isFinite(hotspot.gpsjamOverlap)) {
      const overlap = (hotspot.gpsjamOverlap * 100).toFixed(0);
      addDetail(`GPSJam overlap ${overlap}% · risk ${hotspot.risk}`);
    }
    if (hotspot.summary) addDetail(hotspot.summary);
  } else {
    addDetail(flagsAvailable ? "No flagged anomaly for this date." : "Hotspot status unavailable.");
  }
}

function addRegions(loaded) {
  regions = loaded;
  const bounds = [];
  for (const region of regions) {
    const corners = [
      [region.minLat, region.minLon],
      [region.maxLat, region.maxLon],
    ];
    const layer = L.rectangle(corners, { weight: 2, fillOpacity: 0.45 });
    layer.on("click", () => {
      showDetail(region.id);
      map.fitBounds(layer.getBounds(), { maxZoom: 5 });
    });
    layer.addTo(map);
    layers.set(region.id, layer);
    bounds.push(corners[0], corners[1]);

    const button = document.createElement("button");
    button.type = "button";
    button.textContent = region.name.replace(" (control)", "");
    button.addEventListener("click", () => {
      showDetail(region.id);
      map.fitBounds(layer.getBounds(), { maxZoom: 5 });
    });
    listEl.appendChild(button);
  }
  // Open on the two study regions. Buttons fly to the control regions.
  const story = regions.filter((region) => region.type === "hotspot");
  const storyBounds = [];
  for (const region of story) {
    storyBounds.push([region.minLat, region.minLon], [region.maxLat, region.maxLon]);
  }
  map.fitBounds(storyBounds.length ? storyBounds : bounds, { padding: [24, 24] });
}

function showLoadingDate() {
  const dateStr = dateForDay(Number(dayInput.value));
  dayLabel.textContent = dateStr;
  statusEl.textContent = `Loading ${dateStr}…`;
  paint();
  return dateStr;
}

async function refresh() {
  const request = ++refreshNumber;
  const dateStr = showLoadingDate();
  if (!API_BASE) {
    statusEl.textContent = "Set the API URL in config.js or use ?api= to load live readings.";
    return;
  }

  const [flags, ...series] = await Promise.allSettled([
    liveHotspots(dateStr),
    ...regions.map((region) => livePoint(region.id, dateStr)),
  ]);
  if (request !== refreshNumber) return;

  const hotspots = flags.status === "fulfilled" ? flags.value : null;
  const readings = new globalThis.Map();
  for (const [index, region] of regions.entries()) {
    const result = series[index];
    readings.set(region.id, {
      point: result.value,
      hotspot: hotspots?.get(region.id),
      flagsAvailable: hotspots !== null,
      seriesFailed: result.status === "rejected",
    });
  }

  const failed = [flags, ...series].filter((result) => result.status === "rejected").length;
  if (failed === series.length + 1) {
    statusEl.textContent = "The live API is unavailable.";
  } else if (failed > 0) {
    statusEl.textContent = `Some live data is unavailable for ${dateStr}.`;
  } else if (hotspots.size || series.some((result) => result.value)) {
    statusEl.textContent = `Live readings for ${dateStr}.`;
  } else {
    statusEl.textContent = `No Spire data or flagged hotspots for ${dateStr}.`;
  }
  paint(readings);
}

document.getElementById("previous-month")?.addEventListener("click", () => changeMonth(-1));
document.getElementById("next-month")?.addEventListener("click", () => changeMonth(1));
dayInput.addEventListener("input", () => {
  refreshNumber += 1;
  showLoadingDate();
});
dayInput.addEventListener("change", refresh);

subscribeForm.addEventListener("submit", async (event) => {
  event.preventDefault();
  const email = document.getElementById("email").value.trim();
  if (!API_BASE) {
    subscribeResult.textContent =
      "Subscription API is not configured. Set GNSSIW_API_BASE, then submit again.";
    return;
  }
  subscribeResult.textContent = "Sending…";
  try {
    const response = await fetch(`${API_BASE}/subscriptions`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ email, minRisk: "High" }),
    });
    const payload = await response.json();
    if (!response.ok) {
      subscribeResult.textContent = payload.message || `Request failed (${response.status}).`;
      return;
    }
    subscribeResult.textContent = `Subscribed ${payload.email}. Confirm the SNS email before alerts arrive.`;
  } catch (error) {
    subscribeResult.textContent = `Could not reach the API (${error.message}).`;
  }
});

fetch("regions.json")
  .then((response) => {
    if (!response.ok) throw new Error(`regions.json returned ${response.status}`);
    return response.json();
  })
  .then((loaded) => {
    addRegions(loaded);
    return refresh();
  })
  .catch((error) => {
    statusEl.textContent = `Could not load regions.json (${error.message}). Serve this folder with python3 -m http.server.`;
  });
