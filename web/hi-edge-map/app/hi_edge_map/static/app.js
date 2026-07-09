(function () {
  const params = new URLSearchParams(window.location.search);
  const token = params.get("token") || window.localStorage.getItem("edgeMapToken") || "";
  if (token) {
    window.localStorage.setItem("edgeMapToken", token);
  }

  const colorSchemeQuery = window.matchMedia ? window.matchMedia("(prefers-color-scheme: dark)") : null;
  const tileThemes = {
    light: {
      name: "CARTO Voyager",
      url: "https://{s}.basemaps.cartocdn.com/rastertiles/voyager/{z}/{x}/{y}{r}.png",
      subdomains: "abcd",
      className: "tile-theme-light",
      attribution: '&copy; <a href="https://www.openstreetmap.org/copyright">OpenStreetMap</a> contributors &copy; <a href="https://carto.com/attributions">CARTO</a>',
    },
    dark: {
      name: "CARTO Dark Matter",
      url: "https://{s}.basemaps.cartocdn.com/dark_all/{z}/{x}/{y}{r}.png",
      subdomains: "abcd",
      className: "tile-theme-dark",
      attribution: '&copy; <a href="https://www.openstreetmap.org/copyright">OpenStreetMap</a> contributors &copy; <a href="https://carto.com/attributions">CARTO</a>',
    },
  };
  const LIVE_TRACK_LIMIT = 5000;
  const REPLAY_OVERVIEW_LIMIT = 5000;
  const ANALYSIS_OVERVIEW_LIMIT = 3000;
  const ANALYSIS_ANOMALY_LIMIT = 250;

  const state = {
    mode: "live",
    latestLive: null,
    latestMotion: null,
    liveTrack: [],
    liveTrackLastSeq: 0,
    liveTrackSessionId: null,
    replayTrack: [],
    replaySessionId: null,
    replayReloadTimer: null,
    replayRequestSeq: 0,
    sessions: [],
    map: null,
    tileLayer: null,
    tileTheme: null,
    marker: null,
    polyline: null,
    livePolyline: null,
    analysisPolyline: null,
    analysisAnomalyLayer: null,
    leafletReady: false,
    recording: null,
    analysis: null,
    analysisSessionId: null,
    analysisReloadTimer: null,
    analysisRequestSeq: 0,
    recordings: [],
    liveSocket: null,
    liveSocketReconnectTimer: null,
  };

  function text(id, value) {
    const el = document.getElementById(id);
    if (el) el.textContent = value == null || value === "" ? "unknown" : String(value);
  }

  function clsFor(value) {
    if (["connected", "valid", "normal"].includes(value)) return "ok";
    if (["warning", "stale", "raw_paused", "reconnecting", "no_fix", "recording"].includes(value)) return "warn";
    if (["error", "write_paused", "disconnected"].includes(value)) return "bad";
    return "";
  }

  function cssVar(name, fallback) {
    const value = getComputedStyle(document.documentElement).getPropertyValue(name).trim();
    return value || fallback;
  }

  function isBlankValue(value) {
    return value == null || value === "";
  }

  function numericValue(value) {
    if (isBlankValue(value)) return null;
    const number = Number(value);
    return Number.isFinite(number) ? number : null;
  }

  function fmtNumber(value, digits = 1) {
    const number = numericValue(value);
    if (number == null) return "unknown";
    return number.toLocaleString(undefined, { maximumFractionDigits: digits, minimumFractionDigits: digits });
  }

  function fmtKm(value) {
    const number = numericValue(value);
    if (number == null) return "unknown";
    return `${fmtNumber(number, 2)} km`;
  }

  function fmtSpeed(value, unit = "km/h", digits = 1) {
    const number = numericValue(value);
    if (number == null) return "unknown";
    return `${fmtNumber(number, digits)} ${unit}`;
  }

  function fmtDegrees(value, digits = 1) {
    const number = numericValue(value);
    if (number == null) return "unknown";
    return `${fmtNumber(number, digits)} deg`;
  }

  function fmtCount(value) {
    const number = numericValue(value);
    if (number == null) return "0";
    return number.toLocaleString();
  }

  function fmtKst(value) {
    if (!value) return "unknown";
    const date = new Date(value);
    if (Number.isNaN(date.getTime())) return value;
    const parts = new Intl.DateTimeFormat("en-CA", {
      timeZone: "Asia/Seoul",
      year: "numeric",
      month: "2-digit",
      day: "2-digit",
      hour: "2-digit",
      minute: "2-digit",
      second: "2-digit",
      hour12: false,
    }).formatToParts(date);
    const byType = Object.fromEntries(parts.map((part) => [part.type, part.value]));
    return `${byType.year}-${byType.month}-${byType.day} ${byType.hour}:${byType.minute}:${byType.second} KST`;
  }

  function fmtDurationSeconds(seconds) {
    const total = Math.max(0, Math.round(Number(seconds) || 0));
    const hours = Math.floor(total / 3600);
    const minutes = Math.floor((total % 3600) / 60);
    const remaining = total % 60;
    if (hours > 0) return `${hours}:${String(minutes).padStart(2, "0")}:${String(remaining).padStart(2, "0")}`;
    return `${minutes}:${String(remaining).padStart(2, "0")}`;
  }

  function recordingDuration(recording) {
    if (!recording || !recording.started_at || !recording.ended_at) return null;
    const started = new Date(recording.started_at);
    const ended = new Date(recording.ended_at);
    if (Number.isNaN(started.getTime()) || Number.isNaN(ended.getTime())) return null;
    return Math.max(0, (ended.getTime() - started.getTime()) / 1000);
  }

  function setStrong(id, value, semantic) {
    const el = document.getElementById(id);
    if (!el) return;
    el.textContent = value;
    el.className = clsFor(semantic || value);
  }

  function fmtAge(iso) {
    if (!iso) return "Never";
    const age = Math.max(0, (Date.now() - Date.parse(iso)) / 1000);
    if (age < 1) return "<1s ago";
    if (age < 60) return `${age.toFixed(0)}s ago`;
    return `${(age / 60).toFixed(1)}m ago`;
  }

  function renderList(id, rows) {
    const dl = document.getElementById(id);
    if (!dl) return;
    dl.replaceChildren();
    rows.forEach(([key, value, semantic]) => {
      const wrap = document.createElement("div");
      const dt = document.createElement("dt");
      const dd = document.createElement("dd");
      dt.textContent = key;
      dd.textContent = value == null || value === "" ? "unknown" : String(value);
      dd.className = clsFor(semantic || "");
      wrap.appendChild(dt);
      wrap.appendChild(dd);
      dl.appendChild(wrap);
    });
  }

  function preferredTileTheme() {
    return colorSchemeQuery && colorSchemeQuery.matches ? "dark" : "light";
  }

  function applyTileTheme() {
    if (!state.leafletReady || !state.map) return;
    const themeName = preferredTileTheme();
    if (state.tileLayer && state.tileTheme === themeName) return;
    const theme = tileThemes[themeName];
    if (state.tileLayer) {
      state.map.removeLayer(state.tileLayer);
    }
    state.tileLayer = L.tileLayer(theme.url, {
      maxZoom: 19,
      subdomains: theme.subdomains,
      attribution: theme.attribution,
      detectRetina: true,
    });
    state.tileLayer.on("tileerror", () => text("map-status", `${theme.name} tiles offline: grid fallback still available`));
    state.tileLayer.addTo(state.map);
    state.tileTheme = themeName;
    const mapEl = document.getElementById("map");
    if (mapEl) {
      Object.values(tileThemes).forEach((tileTheme) => mapEl.classList.remove(tileTheme.className));
      mapEl.classList.add(theme.className);
    }
    text("map-status", `${theme.name} tiles active`);
  }

  function viewportTrackLimitForZoom(defaultLimit = ANALYSIS_OVERVIEW_LIMIT) {
    if (!state.map) return defaultLimit;
    const zoom = state.map.getZoom();
    if (zoom >= 17) return 50000;
    if (zoom >= 16) return 35000;
    if (zoom >= 15) return 24000;
    if (zoom >= 14) return 14000;
    if (zoom >= 13) return 8000;
    if (zoom >= 12) return 5000;
    return defaultLimit;
  }

  function mapBoundsQuery() {
    if (!state.leafletReady || !state.map) return "";
    const bounds = state.map.getBounds().pad(0.15);
    return [
      ["min_lat", bounds.getSouth()],
      ["max_lat", bounds.getNorth()],
      ["min_lon", bounds.getWest()],
      ["max_lon", bounds.getEast()],
    ].map(([key, value]) => `${key}=${encodeURIComponent(value.toFixed(8))}`).join("&");
  }

  function scheduleReplayViewportReload(delay = 220) {
    if (state.mode !== "replay" || !state.replaySessionId) return;
    if (state.replayReloadTimer) {
      window.clearTimeout(state.replayReloadTimer);
    }
    state.replayReloadTimer = window.setTimeout(() => {
      state.replayReloadTimer = null;
      if (state.mode !== "replay" || !state.replaySessionId) return;
      loadReplayTrack(state.replaySessionId, { draw: true, fit: false, viewport: true, quiet: true, loadAnalysis: false }).catch((err) => {
        text("map-status", `Replay failed: ${err}`);
        console.error(err);
      });
    }, delay);
  }

  function scheduleAnalysisViewportReload(delay = 220) {
    if (state.mode !== "analysis" || !state.analysisSessionId) return;
    if (state.analysisReloadTimer) {
      window.clearTimeout(state.analysisReloadTimer);
    }
    state.analysisReloadTimer = window.setTimeout(() => {
      state.analysisReloadTimer = null;
      if (state.mode !== "analysis" || !state.analysisSessionId) return;
      loadAnalysis(state.analysisSessionId, { draw: true, fit: false, viewport: true, quiet: true }).catch((err) => {
        setAnalysisMessage(`Analysis failed: ${err}`, "error");
        console.error(err);
      });
    }, delay);
  }

  function initMap() {
    if (!window.L) {
      text("map-status", "Grid fallback active: Leaflet unavailable or offline");
      return;
    }
    state.leafletReady = true;
    state.map = L.map("map", { zoomControl: true }).setView([37.5665, 126.978], 12);
    applyTileTheme();
    state.map.on("zoomend moveend", () => {
      scheduleReplayViewportReload();
      scheduleAnalysisViewportReload();
    });
    if (colorSchemeQuery) {
      const onSchemeChange = () => applyTileTheme();
      if (colorSchemeQuery.addEventListener) {
        colorSchemeQuery.addEventListener("change", onSchemeChange);
      } else if (colorSchemeQuery.addListener) {
        colorSchemeQuery.addListener(onSchemeChange);
      }
    }
  }

  function clearTrack() {
    if (state.polyline && state.map) {
      state.map.removeLayer(state.polyline);
    }
    state.polyline = null;
  }

  function clearLiveTrack(resetData = false) {
    if (state.livePolyline && state.map) {
      state.map.removeLayer(state.livePolyline);
    }
    state.livePolyline = null;
    if (resetData) {
      state.liveTrack = [];
      state.liveTrackLastSeq = 0;
      state.liveTrackSessionId = null;
    }
  }

  function clearAnalysisLayers() {
    if (state.analysisPolyline && state.map) {
      state.map.removeLayer(state.analysisPolyline);
    }
    if (state.analysisAnomalyLayer && state.map) {
      state.map.removeLayer(state.analysisAnomalyLayer);
    }
    state.analysisPolyline = null;
    state.analysisAnomalyLayer = null;
  }

  function drawLiveTrack() {
    if (!state.leafletReady || !state.map || state.liveTrack.length < 2) {
      return;
    }
    const latlngs = state.liveTrack.map((row) => [row.latitude, row.longitude]);
    if (!state.livePolyline) {
      state.livePolyline = L.polyline(latlngs, { color: cssVar("--track-live", "#d97706"), weight: 3, opacity: 0.85, smoothFactor: 0 }).addTo(state.map);
    } else {
      state.livePolyline.setLatLngs(latlngs);
      state.livePolyline.setStyle({ color: cssVar("--track-live", "#d97706"), smoothFactor: 0 });
    }
    text("map-status", `Live trail: ${state.liveTrack.length} positions`);
  }

  function appendLiveTrack(rows) {
    const nextRows = (rows || []).filter((row) => row.latitude != null && row.longitude != null && row.seq > state.liveTrackLastSeq);
    if (nextRows.length === 0) return;
    state.liveTrack.push(...nextRows);
    if (state.liveTrack.length > LIVE_TRACK_LIMIT) {
      state.liveTrack.splice(0, state.liveTrack.length - LIVE_TRACK_LIMIT);
    }
    state.liveTrackLastSeq = state.liveTrack[state.liveTrack.length - 1].seq;
    drawLiveTrack();
  }

  async function syncLiveTrack(sessionId) {
    if (!sessionId) return;
    if (state.liveTrackSessionId !== sessionId) {
      clearLiveTrack(true);
      state.liveTrackSessionId = sessionId;
    }
    const query = state.liveTrackLastSeq > 0
      ? `since_seq=${encodeURIComponent(state.liveTrackLastSeq)}&limit=${LIVE_TRACK_LIMIT}`
      : `tail=true&limit=${LIVE_TRACK_LIMIT}`;
    const payload = await fetch(`/api/track?session_id=${encodeURIComponent(sessionId)}&${query}`).then((r) => r.json());
    appendLiveTrack(payload.track || []);
  }

  function updateMap(position, status) {
    const noFix = document.getElementById("no-fix");
    if (!position || position.latitude == null || position.longitude == null) {
      if (noFix) noFix.style.display = "block";
      text("empty-fix-quality", status.fix && status.fix.fix_quality);
      text("empty-sats", status.fix && status.fix.satellites_used);
      text("empty-hdop", status.fix && status.fix.hdop);
      return;
    }
    if (noFix) noFix.style.display = "none";
    const latlng = [position.latitude, position.longitude];
    if (!state.leafletReady || !state.map) {
      text("map-status", `Position ${position.latitude.toFixed(6)}, ${position.longitude.toFixed(6)}`);
      return;
    }
    if (!state.marker) {
      state.marker = L.marker(latlng).addTo(state.map);
    } else {
      state.marker.setLatLng(latlng);
    }
    state.marker.bindPopup(`Seq ${position.seq}<br>${position.receive_time_utc}`);
    state.map.setView(latlng, Math.max(state.map.getZoom(), 15));
  }

  function drawTrack(payloadOrTrack, label, options = {}) {
    clearLiveTrack(false);
    clearTrack();
    clearAnalysisLayers();
    const track = Array.isArray(payloadOrTrack) ? payloadOrTrack : (payloadOrTrack && payloadOrTrack.track) || [];
    const view = Array.isArray(payloadOrTrack) ? null : payloadOrTrack && payloadOrTrack.view;
    const points = (track || []).filter((row) => row.latitude != null && row.longitude != null);
    const noFix = document.getElementById("no-fix");
    if (points.length === 0) {
      if (noFix) noFix.style.display = "block";
      text("map-status", `Session ${label}: no positions`);
      return;
    }
    if (noFix) noFix.style.display = "none";
    const latlngs = points.map((row) => [row.latitude, row.longitude]);
    const last = points[points.length - 1];
    if (!state.leafletReady || !state.map) {
      text("map-status", `Session ${label}: ${points.length} positions`);
      return;
    }
    state.polyline = L.polyline(latlngs, { color: cssVar("--track-replay", "#0f5e9c"), weight: 4, opacity: 0.9, smoothFactor: 0 }).addTo(state.map);
    if (!state.marker) {
      state.marker = L.marker(latlngs[latlngs.length - 1]).addTo(state.map);
    } else {
      state.marker.setLatLng(latlngs[latlngs.length - 1]);
    }
    state.marker.bindPopup(`Session ${label}<br>Seq ${last.seq}<br>${last.receive_time_utc}`);
    if (options.fit !== false) {
      state.map.fitBounds(state.polyline.getBounds(), { padding: [24, 24] });
    }
    const available = view && view.available_track_count;
    const visibleText = available == null ? `${points.length}` : `${points.length}/${available}`;
    text("map-status", `Session ${label}: ${visibleText} positions at zoom ${state.map.getZoom()}`);
  }

  function renderMotion(motion) {
    const current = motion || state.latestMotion || {};
    state.latestMotion = current;
    const speed = current.speed_kmh;
    setStrong("rail-speed", fmtSpeed(speed), speed == null ? "" : "normal");
    renderList("motion-list", [
      ["Speed", fmtSpeed(current.speed_kmh)],
      ["Speed 3D", fmtSpeed(current.speed_3d_kmh)],
      ["Vertical", fmtSpeed(current.vertical_speed_mps, "m/s", 2)],
      ["Valid", current.valid == null ? null : String(Boolean(current.valid))],
      ["Course", fmtDegrees(current.course_deg)],
      ["Heading", fmtDegrees(current.heading_deg)],
      ["INS", current.ins_status],
      ["Type", current.position_type],
      ["Undulation", current.undulation_m == null ? null : `${Number(current.undulation_m).toFixed(4)} m`],
      ["Source", current.source],
      ["Updated", fmtAge(current.receive_time_utc)],
    ]);
  }

  function renderStatus(status) {
    const serial = status.serial || {};
    const quality = serial.quality_counters || {};
    const fix = status.fix || {};
    const motion = status.motion || state.latestMotion || {};
    const storage = status.storage || {};
    state.recording = status.recording || null;
    state.latestMotion = motion;
    const source = String(serial.source || "");
    const networkSources = new Set(["tcp", "tcp_client", "ethernet", "network", "tcp_server", "tcp_listen", "udp", "udp_server", "udp_listen"]);
    const sourceKey = source.toLowerCase().replace("-", "_");
    const endpoint = networkSources.has(sourceKey) ? serial.network_endpoint : serial.port;
    text("rail-port-label", networkSources.has(sourceKey) ? "Endpoint" : "Port");
    text("rail-link-label", sourceKey === "serial" ? "Serial" : "Link");
    setStrong("rail-port", sourceKey === "file" ? "Fixture" : endpoint || "COM14");
    setStrong("rail-serial", serial.state || "unknown", serial.state);
    setStrong("rail-fix", fix.fix_state || "waiting", fix.fix_state);
    setStrong("rail-last", fmtAge(serial.last_sentence_at));
    setStrong("rail-storage", `${storage.mode || "unknown"} / ${storage.free_mb || "?"} MB`, storage.mode);

    const connectionRows = [
      ["Source", serial.source],
      [networkSources.has(sourceKey) ? "Endpoint" : "Port", endpoint],
      ["State", serial.state, serial.state],
      ["Last sentence", fmtAge(serial.last_sentence_at)],
      ["Sentence rate", `${serial.sentence_rate || 0}/s`],
      ["NMEA checksum invalid", quality.nmea_checksum_invalid || 0, quality.nmea_checksum_invalid ? "warning" : "normal"],
      ["Line fragments", quality.framer_fragments || 0, quality.framer_fragments ? "warning" : "normal"],
      ["Vendor CRC unverified", quality.vendor_crc_unverified || 0, "normal"],
      ["Parser errors", serial.parser_errors || 0, serial.parser_errors ? "warning" : "normal"],
    ];
    if (sourceKey === "serial") connectionRows.splice(2, 0, ["Baud", serial.baud_rate]);
    if (sourceKey === "file") connectionRows.splice(2, 0, ["Fixture", serial.fixture_path]);
    renderList("connection-list", connectionRows);
    renderList("fix-list", [
      ["State", fix.fix_state, fix.fix_state],
      ["Quality", fix.fix_quality],
      ["Satellites", fix.satellites_used],
      ["Last valid", fmtAge(status.last_valid_position_at)],
    ]);
    renderMotion(motion);
    const hasMotionSource = motion.source != null && motion.source !== "";
    const displaySpeedKmh = hasMotionSource ? motion.speed_kmh : fix.speed_kmh;
    const displayCourseDeg = hasMotionSource ? motion.course_deg : fix.course_deg;
    renderList("accuracy-list", [
      ["HDOP", fix.hdop],
      ["Altitude", fix.altitude_m == null ? null : `${fix.altitude_m} m`],
      ["Speed", displaySpeedKmh == null ? null : fmtSpeed(displaySpeedKmh, "km/h", 2)],
      ["Course", displayCourseDeg == null ? null : fmtDegrees(displayCourseDeg, 1)],
    ]);
    renderList("storage-list", [
      ["Root", storage.root],
      ["Mode", storage.mode, storage.mode],
      ["Free", storage.free_mb == null ? null : `${storage.free_mb} MB`],
      ["Session", status.session_id],
    ]);
    renderRecording(status.recording);
  }

  function renderRecording(recording) {
    const stateEl = document.getElementById("recording-state");
    const button = document.getElementById("recording-toggle");
    if (!stateEl || !button) return;
    const active = recording && recording.active;
    button.classList.toggle("active", !!active);
    button.textContent = active ? "Stop recording" : "Start recording";
    stateEl.classList.toggle("active", !!active);
    if (active) {
      stateEl.textContent = `Recording ${recording.line_count || 0} lines`;
    } else if (recording && recording.path) {
      stateEl.textContent = `Saved ${recording.line_count || 0} lines`;
    } else {
      stateEl.textContent = "Not recording";
    }
  }

  function renderRecordings(recordings) {
    const container = document.getElementById("recording-list");
    if (!container) return;
    container.replaceChildren();
    if (!recordings || recordings.length === 0) {
      const empty = document.createElement("div");
      empty.className = "recording-empty";
      empty.textContent = "No recordings";
      container.appendChild(empty);
      return;
    }
    recordings.forEach((recording) => {
      const item = document.createElement("div");
      item.className = "recording-item";
      const title = document.createElement("strong");
      const meta = document.createElement("span");
      const detail = document.createElement("span");
      const duration = recordingDuration(recording);
      title.textContent = fmtKst(recording.started_at);
      meta.textContent = `${recording.status || "unknown"} / ${duration == null ? "active" : fmtDurationSeconds(duration)} / ${fmtCount(recording.line_count)} lines`;
      detail.textContent = recording.recording_id || recording.path || "";
      item.title = recording.path || "";
      item.appendChild(title);
      item.appendChild(meta);
      item.appendChild(detail);
      container.appendChild(item);
    });
  }

  function setAnalysisMessage(message, semantic = "") {
    const content = document.getElementById("analysis-content");
    if (!content) return;
    content.replaceChildren();
    const status = document.createElement("div");
    status.className = `analysis-status ${clsFor(semantic)}`;
    status.textContent = message;
    content.appendChild(status);
  }

  function appendMetric(container, label, value, semantic) {
    const metric = document.createElement("div");
    metric.className = "analysis-metric";
    const title = document.createElement("span");
    const number = document.createElement("strong");
    title.textContent = label;
    number.textContent = value;
    number.className = clsFor(semantic || "");
    metric.appendChild(title);
    metric.appendChild(number);
    container.appendChild(metric);
  }

  function appendBars(container, title, counts) {
    if (!counts || Object.keys(counts).length === 0) return;
    const wrap = document.createElement("div");
    wrap.className = "analysis-bars";
    const heading = document.createElement("h2");
    heading.textContent = title;
    wrap.appendChild(heading);
    const total = Object.values(counts).reduce((sum, value) => sum + Number(value || 0), 0) || 1;
    Object.entries(counts).forEach(([label, value]) => {
      const row = document.createElement("div");
      row.className = "analysis-bar-row";
      const name = document.createElement("span");
      const track = document.createElement("span");
      const fill = document.createElement("span");
      const count = document.createElement("strong");
      name.textContent = label;
      track.className = "analysis-bar-track";
      fill.className = "analysis-bar-fill";
      fill.style.width = `${Math.max(2, (Number(value || 0) / total) * 100)}%`;
      count.textContent = fmtCount(value);
      track.appendChild(fill);
      row.appendChild(name);
      row.appendChild(track);
      row.appendChild(count);
      wrap.appendChild(row);
    });
    container.appendChild(wrap);
  }

  function appendSparkline(container, title, rows, key, maxValue) {
    const values = (rows || []).map((row) => Number(row[key])).filter((value) => Number.isFinite(value));
    if (values.length < 2) return;
    const width = 220;
    const height = 58;
    const pad = 4;
    const max = maxValue || Math.max(...values);
    const min = Math.min(...values);
    const span = Math.max(0.0001, max - min);
    const wrap = document.createElement("div");
    wrap.className = "sparkline";
    const label = document.createElement("span");
    label.textContent = title;
    const svg = document.createElementNS("http://www.w3.org/2000/svg", "svg");
    svg.setAttribute("viewBox", `0 0 ${width} ${height}`);
    const polyline = document.createElementNS("http://www.w3.org/2000/svg", "polyline");
    const points = values.map((value, index) => {
      const x = values.length === 1 ? 0 : (index / (values.length - 1)) * width;
      const y = height - pad - ((value - min) / span) * (height - pad * 2);
      return `${x.toFixed(1)},${y.toFixed(1)}`;
    });
    polyline.setAttribute("points", points.join(" "));
    svg.appendChild(polyline);
    wrap.appendChild(label);
    wrap.appendChild(svg);
    container.appendChild(wrap);
  }

  function renderAnalysisPanel(payload) {
    const content = document.getElementById("analysis-content");
    if (!content) return;
    if (!payload || !payload.summary) {
      setAnalysisMessage("No analysis loaded");
      return;
    }
    const summary = payload.summary;
    const metrics = document.createElement("div");
    metrics.className = "analysis-metrics";
    appendMetric(metrics, "Clean distance", fmtKm(summary.track && summary.track.clean_distance_km), "normal");
    appendMetric(metrics, "INS distance", fmtKm(summary.inspvaxa_clean_velocity_integral && summary.inspvaxa_clean_velocity_integral.distance_km), "normal");
    appendMetric(metrics, "Shown points", fmtCount(payload.view && payload.view.track_count), "normal");
    appendMetric(metrics, "Anomalies", fmtCount((payload.anomalies && payload.anomalies.position_segments && payload.anomalies.position_segments.length) || 0), "warning");
    appendMetric(metrics, "Queue drops", fmtCount(summary.collection_health && summary.collection_health.queue_full_count), summary.collection_health && summary.collection_health.queue_full_count ? "warning" : "normal");
    appendMetric(metrics, "GGA malformed", fmtCount(Object.values((summary.raw && summary.raw.gga_quality_invalid_counts) || {}).reduce((sum, value) => sum + Number(value || 0), 0)), "warning");

    content.replaceChildren(metrics);
    appendSparkline(content, "Derived speed", payload.clean_track, "derived_speed_kmh", 200);
    appendSparkline(content, "HDOP", payload.clean_track, "hdop", 2);
    appendBars(content, "INS status", summary.inspvaxa_clean && summary.inspvaxa_clean.status_counts);

    const anomalies = (payload.anomalies && payload.anomalies.position_segments) || [];
    if (anomalies.length > 0) {
      const list = document.createElement("div");
      list.className = "analysis-anomalies";
      const heading = document.createElement("h2");
      heading.textContent = "Top anomalies";
      list.appendChild(heading);
      anomalies.slice(0, 5).forEach((row) => {
        const item = document.createElement("div");
        item.className = "analysis-anomaly";
        const title = document.createElement("strong");
        const detail = document.createElement("span");
        title.textContent = `seq ${row.from_seq} -> ${row.to_seq}`;
        detail.textContent = `${row.reason || "anomaly"} / ${fmtNumber(row.speed_kmh, 1)} km/h`;
        item.appendChild(title);
        item.appendChild(detail);
        list.appendChild(item);
      });
      content.appendChild(list);
    }
  }

  function drawAnalysis(payload, sessionId, options = {}) {
    clearLiveTrack(false);
    clearTrack();
    clearAnalysisLayers();
    const points = (payload.clean_track || []).filter((row) => row.latitude != null && row.longitude != null);
    const noFix = document.getElementById("no-fix");
    if (points.length === 0) {
      if (noFix) noFix.style.display = "block";
      text("map-status", `Analysis ${sessionId}: no clean points`);
      return;
    }
    if (noFix) noFix.style.display = "none";
    if (!state.leafletReady || !state.map) {
      text("map-status", `Analysis ${sessionId}: ${points.length} clean points`);
      return;
    }
    const latlngs = points.map((row) => [row.latitude, row.longitude]);
    state.analysisPolyline = L.polyline(latlngs, { color: cssVar("--track-analysis", "#13795b"), weight: 4, opacity: 0.9, smoothFactor: 0 }).addTo(state.map);
    state.analysisAnomalyLayer = L.layerGroup().addTo(state.map);
    const anomalyColor = cssVar("--anomaly", "#b42318");
    ((payload.anomalies && payload.anomalies.position_segments) || []).forEach((row) => {
      if (row.latitude == null || row.longitude == null) return;
      const marker = L.circleMarker([row.latitude, row.longitude], {
        radius: 5,
        color: anomalyColor,
        fillColor: anomalyColor,
        fillOpacity: 0.76,
        weight: 1,
      });
      marker.bindPopup(`seq ${row.from_seq} -> ${row.to_seq}<br>${row.reason || "anomaly"}<br>${fmtNumber(row.speed_kmh, 1)} km/h`);
      marker.addTo(state.analysisAnomalyLayer);
    });
    const last = points[points.length - 1];
    if (!state.marker) {
      state.marker = L.marker(latlngs[latlngs.length - 1]).addTo(state.map);
    } else {
      state.marker.setLatLng(latlngs[latlngs.length - 1]);
    }
    state.marker.bindPopup(`Analysis ${sessionId}<br>Seq ${last.seq}<br>${last.receive_time_utc}`);
    if (options.fit !== false) {
      state.map.fitBounds(state.analysisPolyline.getBounds(), { padding: [24, 24] });
    }
    const available = payload.view && payload.view.available_track_count;
    const visibleText = available == null ? `${points.length}` : `${points.length}/${available}`;
    text("map-status", `Analysis ${sessionId}: ${visibleText} clean points at zoom ${state.map.getZoom()}, ${((payload.anomalies && payload.anomalies.position_segments) || []).length} anomalies`);
  }

  async function loadAnalysis(sessionId, options = {}) {
    if (!sessionId) return null;
    const requestSeq = ++state.analysisRequestSeq;
    if (!options.quiet) setAnalysisMessage("Loading analysis");
    const trackLimit = options.viewport ? viewportTrackLimitForZoom(ANALYSIS_OVERVIEW_LIMIT) : ANALYSIS_OVERVIEW_LIMIT;
    const boundsQuery = options.viewport ? mapBoundsQuery() : "";
    const query = [`track_limit=${trackLimit}`, `anomaly_limit=${ANALYSIS_ANOMALY_LIMIT}`];
    if (boundsQuery) query.push(boundsQuery);
    const url = `/api/analysis/${encodeURIComponent(sessionId)}?${query.join("&")}`;
    const response = await fetch(url);
    if (requestSeq !== state.analysisRequestSeq) return null;
    if (response.status === 404) {
      state.analysis = null;
      state.analysisSessionId = sessionId;
      setAnalysisMessage("No analysis output for this session", "warning");
      if (options.draw) clearAnalysisLayers();
      return null;
    }
    const payload = await response.json();
    if (!response.ok) {
      setAnalysisMessage(`Analysis failed: ${JSON.stringify(payload.detail || payload)}`, "error");
      return null;
    }
    state.analysis = payload;
    state.analysisSessionId = sessionId;
    renderAnalysisPanel(payload);
    if (options.draw) {
      drawAnalysis(payload, sessionId, options);
    }
    return payload;
  }

  async function refresh() {
    const response = await fetch("/api/status");
    const status = await response.json();
    state.latestLive = status;
    renderStatus(status);
    if (state.mode === "live") {
      await syncLiveTrack(status.session_id);
      updateMap(status.latest_position, status);
    }
    const raw = await fetch("/api/raw-tail?limit=80").then((r) => r.json());
    if (state.mode !== "replay") {
      renderRaw(raw.tail || [], "Live");
    }
  }

  function liveSocketUrl() {
    const protocol = window.location.protocol === "https:" ? "wss" : "ws";
    return `${protocol}://${window.location.host}/ws/live?token=${encodeURIComponent(token)}`;
  }

  function scheduleLiveSocketReconnect() {
    if (!token || state.liveSocketReconnectTimer) return;
    state.liveSocketReconnectTimer = window.setTimeout(() => {
      state.liveSocketReconnectTimer = null;
      connectLiveSocket();
    }, 2000);
  }

  function connectLiveSocket() {
    if (!token) return;
    if (state.liveSocket && [WebSocket.CONNECTING, WebSocket.OPEN].includes(state.liveSocket.readyState)) return;
    const socket = new WebSocket(liveSocketUrl());
    state.liveSocket = socket;
    socket.addEventListener("message", (event) => {
      let message;
      try {
        message = JSON.parse(event.data);
      } catch (err) {
        console.error(err);
        return;
      }
      if (message.type === "motion") {
        renderMotion(message.payload || {});
        if (state.latestLive) state.latestLive.motion = message.payload || {};
        return;
      }
      if (message.type === "state") {
        state.latestLive = message.payload;
        renderStatus(message.payload);
        if (state.mode === "live") {
          updateMap(message.payload && message.payload.latest_position, message.payload || {});
        }
      }
    });
    socket.addEventListener("close", () => {
      if (state.liveSocket === socket) state.liveSocket = null;
      scheduleLiveSocketReconnect();
    });
    socket.addEventListener("error", () => {
      try {
        socket.close();
      } catch (err) {
        console.error(err);
      }
    });
  }

  function renderRaw(rows, source) {
    text("raw-source", source);
    const el = document.getElementById("raw-tail");
    if (!el) return;
    el.textContent = rows.map((row) => `${row.seq} ${row.receive_time_utc} ${row.raw_text}`).join("\n");
    el.scrollTop = el.scrollHeight;
  }

  async function enterReplay() {
    await loadSessions();
    const select = document.getElementById("session-select");
    const sessionId = (select && select.value) || (state.sessions[0] && state.sessions[0].session_id);
    if (!sessionId) return;
    if (select) select.value = sessionId;
    await selectSession(sessionId);
  }

  async function enterAnalysis(sessionId) {
    await loadSessions();
    const select = document.getElementById("session-select");
    const selectedSessionId = sessionId || (select && select.value) || (state.sessions[0] && state.sessions[0].session_id);
    if (!selectedSessionId) return;
    if (select) select.value = selectedSessionId;
    const payload = await loadAnalysis(selectedSessionId, { draw: true });
    if (!payload) {
      await selectSession(selectedSessionId, { loadAnalysis: false });
    }
  }

  async function loadReplayTrack(sessionId, options = {}) {
    if (!sessionId) return null;
    const requestSeq = ++state.replayRequestSeq;
    const limit = options.viewport ? viewportTrackLimitForZoom(REPLAY_OVERVIEW_LIMIT) : REPLAY_OVERVIEW_LIMIT;
    const query = [`session_id=${encodeURIComponent(sessionId)}`, `limit=${limit}`, "overview=true"];
    const boundsQuery = options.viewport ? mapBoundsQuery() : "";
    if (boundsQuery) query.push(boundsQuery);
    const response = await fetch(`/api/track?${query.join("&")}`);
    if (requestSeq !== state.replayRequestSeq) return null;
    const payload = await response.json();
    if (!response.ok) {
      throw new Error(JSON.stringify(payload.detail || payload));
    }
    state.replaySessionId = sessionId;
    state.replayTrack = payload.track || [];
    if (!options.quiet) {
      const available = payload.view && payload.view.available_track_count;
      const visibleText = available == null ? `${state.replayTrack.length}` : `${state.replayTrack.length}/${available}`;
      renderRaw([{ seq: 0, receive_time_utc: "", raw_text: `Session ${sessionId}: ${visibleText} track points` }], "Session");
    }
    if (options.draw !== false) {
      drawTrack(payload, sessionId, options);
    }
    return payload;
  }

  async function selectSession(sessionId, options = {}) {
    await loadReplayTrack(sessionId, { ...options, draw: true, fit: options.fit, viewport: options.viewport });
    if (options.loadAnalysis !== false) {
      loadAnalysis(sessionId, { draw: false }).catch((err) => {
        setAnalysisMessage(`Analysis failed: ${err}`, "error");
        console.error(err);
      });
    }
  }

  function sessionOptionLabel(session) {
    const started = session.started_at ? fmtKst(session.started_at) : session.session_id;
    const recordingCount = Number(session.recording_count || 0);
    const recordingText = recordingCount > 0 ? ` / ${fmtCount(recordingCount)} rec` : "";
    return `${started} ${session.port || ""}${recordingText}`.trim();
  }

  function renderSessionSelect() {
    let select = document.getElementById("session-select");
    if (!select) {
      const controls = document.querySelector(".mode-control");
      if (!controls) return;
      select = document.createElement("select");
      select.id = "session-select";
      select.setAttribute("aria-label", "Session");
      select.addEventListener("change", () => {
        if (select.value) {
          const targetMode = state.mode === "analysis" ? "analysis" : "replay";
          setMode(targetMode, { skipLoad: true });
          if (targetMode === "analysis") {
            enterAnalysis(select.value).catch((err) => console.error(err));
          } else {
            selectSession(select.value).catch((err) => console.error(err));
          }
        } else {
          setMode("live");
        }
      });
      controls.appendChild(select);
    }
    const currentValue = select.value;
    select.replaceChildren();
    const live = document.createElement("option");
    live.value = "";
    live.textContent = "Live session";
    select.appendChild(live);
    state.sessions.forEach((session) => {
      const option = document.createElement("option");
      option.value = session.session_id;
      option.textContent = sessionOptionLabel(session);
      select.appendChild(option);
    });
    if ([...select.options].some((option) => option.value === currentValue)) {
      select.value = currentValue;
    }
  }

  async function loadSessions() {
    const payload = await fetch("/api/sessions").then((r) => r.json());
    state.sessions = payload.sessions || [];
    renderSessionSelect();
  }

  async function loadRecordings() {
    const payload = await fetch("/api/recordings?limit=50").then((r) => r.json());
    state.recordings = payload.recordings || [];
    renderRecordings(state.recordings);
  }

  function setMode(mode, options = {}) {
    state.mode = mode;
    document.querySelectorAll(".mode").forEach((button) => button.classList.toggle("active", button.dataset.mode === mode));
    if (mode === "paused") {
      text("raw-source", "Paused live view");
    }
    if (mode === "replay" && !options.skipLoad) {
      enterReplay();
    }
    if (mode === "analysis" && !options.skipLoad) {
      enterAnalysis();
    }
    if (mode === "live" && state.latestLive) {
      clearTrack();
      clearAnalysisLayers();
      const select = document.getElementById("session-select");
      if (select) select.value = "";
      drawLiveTrack();
      updateMap(state.latestLive.latest_position, state.latestLive);
    }
  }

  async function exportSupport() {
    const el = document.getElementById("export-result");
    if (!token) {
      el.textContent = "Missing token. Reopen the URL printed by start.ps1.";
      return;
    }
    const response = await fetch(`/api/export?kind=support&token=${encodeURIComponent(token)}`, { method: "POST" });
    const payload = await response.json();
    el.textContent = response.ok ? `Support bundle: ${payload.path}` : `Export failed: ${JSON.stringify(payload.detail)}`;
  }

  async function toggleRecording() {
    const el = document.getElementById("export-result");
    if (!token) {
      el.textContent = "Missing token. Reopen the URL printed by start.ps1.";
      return;
    }
    const active = state.recording && state.recording.active;
    const action = active ? "stop" : "start";
    const response = await fetch(`/api/recording/${action}?token=${encodeURIComponent(token)}`, { method: "POST" });
    const payload = await response.json();
    if (!response.ok) {
      el.textContent = `Recording ${action} failed: ${JSON.stringify(payload.detail)}`;
      return;
    }
    state.recording = payload.recording;
    renderRecording(payload.recording);
    loadSessions().catch((err) => console.error(err));
    loadRecordings().catch((err) => console.error(err));
    el.textContent = payload.recording.path ? `Recording file: ${payload.recording.path}` : "Recording stopped";
  }

  document.querySelectorAll(".mode").forEach((button) => {
    button.addEventListener("click", () => setMode(button.dataset.mode));
  });
  document.getElementById("export-support").addEventListener("click", exportSupport);
  document.getElementById("recording-toggle").addEventListener("click", () => {
    toggleRecording().catch((err) => {
      document.getElementById("export-result").textContent = `Recording failed: ${err}`;
      console.error(err);
    });
  });

  initMap();
  connectLiveSocket();
  loadSessions().catch((err) => console.error(err));
  loadRecordings().catch((err) => console.error(err));
  refresh().catch((err) => {
    setStrong("rail-serial", "API error", "error");
    console.error(err);
  });
  setInterval(() => {
    refresh().catch((err) => console.error(err));
  }, 1000);
})();
