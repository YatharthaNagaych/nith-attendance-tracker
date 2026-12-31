/* NIT Hamirpur Smart Attendance Tracker — Privacy-First PWA / APK Client */

const NITH_CENTER = [31.70785, 76.52695];
const DAYS = ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday"];

const DEFAULT_API_BASE = "https://nith-attendance-tracker.vercel.app";
const IS_FILE_APP = window.location.protocol === "file:" || window.location.origin === "null";
const IS_LOCAL_HOST = ["localhost", "127.0.0.1"].includes(window.location.hostname);

const state = {
  apiBase: (IS_FILE_APP ? DEFAULT_API_BASE : (IS_LOCAL_HOST ? "" : window.location.origin)).replace(/\/+$/, ""),
  buildings: [],
  buildingMap: {},
  schedule: [],
  summary: null,
  privacy: null,
  settings: { auto_threshold_pct: 50, max_accuracy_m: 45, window_grace_min: 5 },
  student: JSON.parse(localStorage.getItem("nith_student") || "null") || {
    roll_no: "22BCE045",
    name: "Demo Student",
    branch: "CE",
    section: "A",
    consent_granted: 0,
    auto_threshold_pct: 50,
    target_pct: 75,
    auto_stop_on_lock: 1,
  },
  autoScheduleGps: localStorage.getItem("nith_auto_sched_gps") !== "0",
  selectedDay: getTodayName(),
  activeScheduleId: null,
  activeSession: null,
  proxyTargetScheduleId: null,
  lastGeo: null,
  gpsWatchId: null,
  lastPingTs: 0,
  simPos: null,
  isSatellite: false,
  pickMode: false,
};

let map, osmLayer, satGroup, darkLayer, buildingLayers = {}, labelMarkers = [], studentMarker = null, accuracyCircle = null;
let currentLayerMode = "sat";

function getTodayName() {
  const names = ["Sunday", "Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday"];
  const d = names[new Date().getDay()];
  return DAYS.includes(d) ? d : "Monday";
}

function getTodayDate() {
  return new Date().toISOString().slice(0, 10);
}

function fmtCountdown(sec) {
  if (!sec || sec <= 0) return "0m";
  const h = Math.floor(sec / 3600);
  const m = Math.floor((sec % 3600) / 60);
  return h > 0 ? `${h}h ${m}m` : `${m}m`;
}

function toast(msg) {
  const el = document.getElementById("toast");
  el.textContent = msg;
  el.classList.add("show");
  clearTimeout(toast._t);
  toast._t = setTimeout(() => el.classList.remove("show"), 3400);
}

function fullUrl(path) {
  return state.apiBase ? `${state.apiBase}${path}` : path;
}

async function api(path, opts = {}) {
  const res = await fetch(fullUrl(path), {
    headers: { "Content-Type": "application/json", ...(opts.headers || {}) },
    ...opts,
  });
  const data = await res.json();
  if (!res.ok) {
    const err = new Error(data.error || `HTTP ${res.status}`);
    err.code = data.code || "";
    throw err;
  }
  return data;
}

/* ---------------- Map Setup (High-Res Satellite Default) ---------------- */
function initMap() {
  map = L.map("map", { zoomControl: false, maxZoom: 20 }).setView(NITH_CENTER, 17);
  L.control.zoom({ position: "bottomright" }).addTo(map);

  // High-res Esri World Imagery + crisp hybrid road/place labels (Google Earth style, free & attributed)
  const satTiles = L.tileLayer(
    "https://server.arcgisonline.com/ArcGIS/rest/services/World_Imagery/MapServer/tile/{z}/{y}/{x}",
    { maxZoom: 20, maxNativeZoom: 19, attribution: "Imagery © Esri, Maxar" }
  );
  const satLabels = L.tileLayer(
    "https://services.arcgisonline.com/ArcGIS/rest/services/Reference/World_Transportation/MapServer/tile/{z}/{y}/{x}",
    { maxZoom: 20, maxNativeZoom: 19, opacity: 0.72 }
  );
  satGroup = L.layerGroup([satTiles, satLabels]).addTo(map);

  osmLayer = L.tileLayer("https://{s}.tile.openstreetmap.org/{z}/{x}/{y}.png", {
    maxZoom: 20, attribution: "© OpenStreetMap",
  });
  darkLayer = L.tileLayer("https://{s}.basemaps.cartocdn.com/dark_all/{z}/{x}/{y}{r}.png", {
    maxZoom: 20, attribution: "© OpenStreetMap © CARTO",
  });

  map.on("zoomend", () => updateLabelVisibility());

  map.on("click", (e) => {
    const { lat, lng } = e.latlng;
    if (state.pickMode) {
      document.getElementById("bLat").value = lat.toFixed(6);
      document.getElementById("bLon").value = lng.toFixed(6);
      togglePickMode(false);
      switchTab("admin");
      toast(`Picked coordinates: ${lat.toFixed(5)}, ${lng.toFixed(5)}`);
      return;
    }
    state.simPos = [lat, lng];
    placeStudentMarker(lat, lng, 8, true);
    sendPing(lat, lng, 8, true, 0);
  });
}

function setMapLayer(mode) {
  currentLayerMode = mode;
  [satGroup, osmLayer, darkLayer].forEach((l) => { if (map.hasLayer(l)) map.removeLayer(l); });
  if (mode === "sat") satGroup.addTo(map);
  else if (mode === "street") osmLayer.addTo(map);
  else darkLayer.addTo(map);

  const satBtn = document.getElementById("layerSatBtn");
  const stBtn = document.getElementById("layerStreetBtn");
  const dkBtn = document.getElementById("layerDarkBtn");
  if (satBtn) satBtn.classList.toggle("active", mode === "sat");
  if (stBtn) stBtn.classList.toggle("active", mode === "street");
  if (dkBtn) dkBtn.classList.toggle("active", mode === "dark");
  const sub = document.getElementById("mapSubtext");
  if (sub) {
    sub.textContent = mode === "sat"
      ? "High-Res Esri Satellite • NITH Footprints"
      : mode === "street" ? "OpenStreetMap Street View" : "Dark Vector Campus View";
  }
}

function cycleMapLayer() {
  const order = ["sat", "street", "dark"];
  setMapLayer(order[(order.indexOf(currentLayerMode) + 1) % order.length]);
}

function toggleMapLayer() { cycleMapLayer(); }

function centerOnCampus() {
  if (!state.buildings.length) return map.setView(NITH_CENTER, 16);
  const pts = state.buildings.filter((b) => b.id !== "VINDHYACHAL").map((b) => [b.lat, b.lon]);
  map.fitBounds(pts, { padding: [55, 55], maxZoom: 16 });
}

function focusZone(zone) {
  if (!state.buildings.length) return centerOnCampus();
  if (zone === "core") {
    map.setView([31.70805, 76.52695], 18);
  } else if (zone === "hostels") {
    const h = state.buildings.filter((b) => b.category === "hostel" && b.id !== "VINDHYACHAL").map((b) => [b.lat, b.lon]);
    if (h.length) map.fitBounds(h, { padding: [50, 50], maxZoom: 17 });
  } else if (zone === "kbh") {
    const k = ["KBH", "KBH_E", "MEW", "CE", "AR"].map((id) => state.buildingMap[id]).filter(Boolean).map((b) => [b.lat, b.lon]);
    if (k.length) map.fitBounds(k, { padding: [55, 55], maxZoom: 18 });
  }
}

function openInGoogleEarth(lat, lon, range = 260) {
  const url = `https://earth.google.com/web/@${lat.toFixed(6)},${lon.toFixed(6)},760a,${range}d,35y,0h,45t,0r`;
  window.open(url, "_blank", "noopener");
}
function openCampusInGoogleEarth() { openInGoogleEarth(31.70815, 76.52675, 950); }
function openActiveInGoogleEarth() {
  const cls = state.schedule.find((c) => c.id === state.activeScheduleId);
  const b = cls && state.buildingMap[cls.building_id];
  if (b) openInGoogleEarth(b.lat, b.lon, 210);
  else openCampusInGoogleEarth();
}

function togglePickMode(force) {
  state.pickMode = force !== undefined ? force : !state.pickMode;
  document.getElementById("pickPinBtn").style.display = state.pickMode ? "inline-flex" : "none";
  document.getElementById("mapSubtext").textContent = state.pickMode
    ? "Tap the exact Lab / LH roof on satellite"
    : "High-Res Esri Satellite • NITH Footprints";
}

function startAddBuildingFromMap() {
  switchTab("map");
  togglePickMode(true);
  toast("Tap the exact Lab/LH roof on the satellite map.");
}

function updateLabelVisibility() {
  if (!map) return;
  const z = map.getZoom();
  const activeCls = state.schedule.find((c) => c.id === state.activeScheduleId);
  const activeBid = activeCls ? activeCls.building_id : null;
  const campusLabels = new Set(["ADMIN", "LIB", "SBI", "OAT", "DISP", "GUEST"]);
  labelMarkers.forEach(({ marker, cat, id }) => {
    const show = id === activeBid
      || (cat === "academic" ? z >= 16 : cat === "hostel" ? z >= 15 : campusLabels.has(id) && z >= 17);
    if (show && !map.hasLayer(marker)) marker.addTo(map);
    else if (!show && map.hasLayer(marker)) map.removeLayer(marker);
  });
}

function renderBuildingsOnMap() {
  Object.values(buildingLayers).forEach((l) => map.removeLayer(l));
  buildingLayers = {};
  labelMarkers.forEach(({ marker }) => { if (map.hasLayer(marker)) map.removeLayer(marker); });
  labelMarkers = [];

  const activeCls = state.schedule.find((c) => c.id === state.activeScheduleId);
  const activeBid = activeCls ? activeCls.building_id : null;
  const offsets = { CMSE: [-0.00017, -0.00016], CC: [0.00005, 0.00004], KBH_E: [0, 0.00008] };

  state.buildings.forEach((b) => {
    const isKbh = b.id === "KBH" || b.id === "KBH_E";
    const isWorkshop = b.id === "MEW";
    let color = isWorkshop ? "#fb7185" : isKbh ? "#c084fc" : b.category === "academic" ? "#38bdf8" : b.category === "hostel" ? "#cbd5e1" : "#94a3b8";
    let fillOpacity = isWorkshop ? 0.16 : isKbh ? 0.16 : b.category === "academic" ? 0.1 : 0.06;
    let weight = isWorkshop || isKbh ? 2.2 : 1.8;
    let lblClass = b.category === "hostel" ? "nith-label hostel-lbl" : "nith-label";

    if (b.id === activeBid) {
      if (state.activeSession && (state.activeSession.locked_present || (state.lastGeo && state.lastGeo.inside))) {
        color = "#10b981"; fillOpacity = 0.24; weight = 3; lblClass = "nith-label present-lbl";
      } else {
        color = "#f59e0b"; fillOpacity = 0.2; weight = 3; lblClass = "nith-label active-lbl";
      }
    }

    const opts = { color, weight, fillColor: color, fillOpacity };
    const layer = (b.polygon && b.polygon.length >= 3)
      ? L.polygon(b.polygon, opts).addTo(map)
      : L.circle([b.lat, b.lon], { ...opts, radius: b.radius_m || 22 }).addTo(map);
    const aliasesText = (b.aliases || []).slice(0, 6).join(", ");
    layer.bindPopup(
      `<div style="min-width:190px;">` +
      `<strong style="font-size:13px;color:#f8fafc;">${b.name}</strong><br/>` +
      `<span style="color:#94a3b8;font-size:11px;">Code: <b style="color:#7dd3fc;">${b.id}</b> • Buffer: +${b.buffer_m}m</span><br/>` +
      (aliasesText ? `<span style="font-size:11px;color:#cbd5e1;">Rooms: ${aliasesText}</span><br/>` : "") +
      `<div style="display:flex;gap:6px;margin-top:8px;">` +
      `<button style="flex:1;padding:5px 8px;border:none;border-radius:7px;background:#2563eb;color:#fff;cursor:pointer;font-size:11px;font-weight:600;" onclick="simJumpTo('${b.id}')">Test Pin</button>` +
      `<button style="flex:1;padding:5px 8px;border:1px solid rgba(56,189,248,0.45);border-radius:7px;background:rgba(14,165,233,0.18);color:#7dd3fc;cursor:pointer;font-size:11px;font-weight:600;" onclick="openInGoogleEarth(${b.lat},${b.lon},210)">Earth 3D ↗</button>` +
      `</div></div>`
    );
    buildingLayers[b.id] = layer;

    if (b.category === "academic" || b.category === "hostel" || ["ADMIN", "LIB", "SBI", "OAT", "DISP", "GUEST"].includes(b.id) || b.id === activeBid) {
      const [dl, dg] = offsets[b.id] || [0, 0];
      const lbl = L.marker([b.lat + dl, b.lon + dg], {
        interactive: false,
        icon: L.divIcon({
          className: "",
          html: `<span class="${lblClass}">${b.id}</span>`,
          iconSize: [0, 0],
          iconAnchor: [0, 0],
        }),
      });
      labelMarkers.push({ marker: lbl, cat: b.category, id: b.id });
    }
  });
  updateLabelVisibility();
}

function placeStudentMarker(lat, lng, accuracy = 10, simulated = false) {
  const col = simulated ? "#f59e0b" : "#10b981";
  if (!studentMarker) {
    studentMarker = L.circleMarker([lat, lng], {
      radius: 8, color: "#fff", weight: 2.5, fillColor: col, fillOpacity: 1,
    }).addTo(map);
  } else {
    studentMarker.setLatLng([lat, lng]).setStyle({ fillColor: col });
  }
  if (!accuracyCircle) {
    accuracyCircle = L.circle([lat, lng], {
      radius: accuracy, color: col, weight: 1, fillColor: col, fillOpacity: 0.14,
    }).addTo(map);
  } else {
    accuracyCircle.setLatLng([lat, lng]).setRadius(accuracy).setStyle({ color: col, fillColor: col });
  }
  updateGpsPill(simulated ? "sim" : "live", simulated ? "Demo Pin" : `GPS Live (±${Math.round(accuracy)}m)`);
}

function updateGpsPill(mode, text) {
  const pill = document.getElementById("gpsPill");
  pill.className = "gps-pill" + (mode ? " " + mode : "");
  document.getElementById("gpsPillText").textContent = text;
}

/* ---------------- Privacy Shield (Class-Time-Only GPS!) ---------------- */
function savePrivacyPrefs() {
  state.autoScheduleGps = document.getElementById("autoScheduleGpsChk").checked;
  localStorage.setItem("nith_auto_sched_gps", state.autoScheduleGps ? "1" : "0");
  toast(state.autoScheduleGps ? "Auto-GPS enabled (strictly during class time)." : "Auto-GPS paused.");
  refreshPrivacyStatus();
}

async function refreshPrivacyStatus() {
  try {
    const qs = new URLSearchParams({
      branch: state.student.branch,
      roll: state.student.roll_no,
      section: state.student.section || "",
    });
    const p = await api(`/api/privacy/status?${qs}`);
    state.privacy = p;

    const banner = document.getElementById("privacyBanner");
    const ico = document.getElementById("privacyIcon");
    const title = document.getElementById("privacyTitle");
    const sub = document.getElementById("privacySub");

    if (p.gps_allowed_now && p.active_classes.length > 0) {
      const ac = p.active_classes[0];
      banner.className = "privacy-banner open";
      ico.textContent = "🟢";
      title.textContent = `Class Window Open: ${ac.subject_code} (${ac.room})`;
      sub.textContent = `GPS allowed until ${ac.window_close} (${fmtCountdown(ac.seconds_left)} left) — auto-stops immediately after.`;

      if (state.autoScheduleGps && state.student.consent_granted && state.gpsWatchId === null) {
        state.activeScheduleId = ac.schedule_id;
        document.getElementById("activeClassSelect").value = String(ac.schedule_id);
        startGps(true);
      }
    } else {
      banner.className = "privacy-banner";
      ico.textContent = "🔒";
      title.textContent = "Privacy Shield Active — GPS is Locked OFF";
      if (p.next_class) {
        const when = p.next_class.day
          ? `${p.next_class.day} ${p.next_class.window_open}`
          : `today at ${p.next_class.window_open} (in ${fmtCountdown(p.next_class.seconds_until_open)})`;
        sub.textContent = `No class active now. Next GPS window: ${p.next_class.subject_code} ${when}.`;
      } else {
        sub.textContent = "No upcoming classes loaded — location hardware stays completely OFF.";
      }
      // Guarantee GPS stops IMMEDIATELY once no class window is open!
      if (state.gpsWatchId !== null) {
        stopGps();
        toast("🔒 Class window closed — GPS shut off automatically.");
      }
    }
  } catch (e) {
    console.warn("Privacy status check:", e);
  }
}

/* ---------------- Tabs & Modals ---------------- */
function switchTab(tab) {
  document.querySelectorAll(".view").forEach((v) => v.classList.remove("active"));
  document.getElementById(`view-${tab}`).classList.add("active");
  document.querySelectorAll(".tab-btn, .bottom-nav button").forEach((b) => {
    b.classList.toggle("active", b.dataset.tab === tab);
  });
  if (tab === "map" && map) setTimeout(() => map.invalidateSize(), 120);
  if (tab === "tracker") refreshSummary();
  if (tab === "admin") {
    renderBuildingsTable();
    loadStudentsRoster();
  }
}

function openProfileModal() {
  document.getElementById("pName").value = state.student.name || "";
  document.getElementById("pBranch").value = state.student.branch || "CE";
  document.getElementById("pSection").value = state.student.section || "A";
  document.getElementById("pRoll").value = state.student.roll_no || "";
  document.getElementById("pConsent").checked = !!state.student.consent_granted;
  document.getElementById("profileModal").classList.add("open");
}
function closeProfileModal() { document.getElementById("profileModal").classList.remove("open"); }
function closeConsentModal() { document.getElementById("consentModal").classList.remove("open"); }

function openProxyModal(schedId) {
  if (!schedId) return toast("Select a class first.");
  state.proxyTargetScheduleId = schedId;
  document.getElementById("proxyNote").value = "";
  document.getElementById("proxyModal").classList.add("open");
}
function closeProxyModal() { document.getElementById("proxyModal").classList.remove("open"); }

async function confirmProxyLog() {
  const note = document.getElementById("proxyNote").value.trim();
  const schedId = state.proxyTargetScheduleId;
  closeProxyModal();
  await markClassStatus(schedId, "Present (Proxy)", note);
}

/* ---------------- Data Loading ---------------- */
async function loadAll() {
  const apiInput = document.getElementById("apiBaseInput");
  if (apiInput) apiInput.value = state.apiBase;
  document.getElementById("templateLink").href = fullUrl("/api/schedule/template");
  document.getElementById("autoScheduleGpsChk").checked = state.autoScheduleGps;

  const [bRes, setRes] = await Promise.all([api("/api/buildings"), api("/api/settings")]);
  state.buildings = bRes.buildings || [];
  state.buildingMap = Object.fromEntries(state.buildings.map((b) => [b.id, b]));
  state.settings = {
    auto_threshold_pct: Number(setRes.settings.auto_threshold_pct || 50),
    max_accuracy_m: Number(setRes.settings.max_accuracy_m || 45),
    window_grace_min: Number(setRes.settings.window_grace_min || 5),
  };

  document.getElementById("simBuildingSelect").innerHTML = state.buildings
    .map((b) => `<option value="${b.id}">${b.id} — ${b.name}</option>`)
    .join("");

  document.getElementById("settingThreshold").value = state.student.auto_threshold_pct || state.settings.auto_threshold_pct;
  document.getElementById("settingThrVal").textContent = `${document.getElementById("settingThreshold").value}%`;
  document.getElementById("settingGrace").value = state.settings.window_grace_min;
  document.getElementById("settingMaxAcc").value = state.settings.max_accuracy_m;
  document.getElementById("settingTargetPct").value = state.student.target_pct || 75;
  document.getElementById("settingAutoStop").checked = state.student.auto_stop_on_lock !== 0;

  await syncStudentProfileToServer();
  await loadSchedule();
  await refreshSummary();
  await refreshPrivacyStatus();
  renderBuildingsOnMap();
  renderBuildingsTable();
  updateThresholdUi();
}

async function syncStudentProfileToServer() {
  try {
    const res = await api("/api/student", { method: "POST", body: JSON.stringify(state.student) });
    state.student = res.student;
    localStorage.setItem("nith_student", JSON.stringify(state.student));
  } catch (e) {
    console.warn("Profile sync:", e);
  }
  document.getElementById("studentChipText").textContent = `${state.student.branch} • ${state.student.roll_no}`;
}

async function saveProfile() {
  const roll = document.getElementById("pRoll").value.trim().toUpperCase();
  const branch = document.getElementById("pBranch").value;
  if (!roll) return toast("Please enter your Roll Number.");
  state.student = {
    ...state.student,
    name: document.getElementById("pName").value.trim(),
    branch,
    section: document.getElementById("pSection").value.trim().toUpperCase() || "A",
    roll_no: roll,
    consent_granted: document.getElementById("pConsent").checked ? 1 : 0,
  };
  await syncStudentProfileToServer();
  closeProfileModal();
  state.activeScheduleId = null;
  state.activeSession = null;
  await loadSchedule();
  await refreshSummary();
  await refreshPrivacyStatus();
  renderBuildingsOnMap();
  toast(`Loaded timetable for ${branch} (${roll})`);
}

function syncNativeAlarms() {
  try {
    if (window.NithNative && window.NithNative.isNativeApk()) {
      window.NithNative.syncAndSchedule(
        state.apiBase || DEFAULT_API_BASE,
        state.student.roll_no || "",
        state.student.branch || "",
        state.student.section || "A",
        Number(state.settings.window_grace_min || 5),
        JSON.stringify(state.schedule || [])
      );
    }
  } catch (e) { console.warn("Native bridge sync:", e); }
}

async function loadSchedule() {
  const qs = new URLSearchParams({
    branch: state.student.branch,
    roll: state.student.roll_no,
    section: state.student.section || "",
  });
  const res = await api(`/api/schedule?${qs}`);
  state.schedule = res.schedule || [];
  document.getElementById("sampleNotice").style.display = state.schedule.some((c) => c.is_sample) ? "block" : "none";

  const sel = document.getElementById("activeClassSelect");
  if (!state.schedule.length) {
    sel.innerHTML = `<option value="">No classes found for ${state.student.branch}</option>`;
    state.activeScheduleId = null;
  } else {
    sel.innerHTML = state.schedule
      .map((c) => `<option value="${c.id}">[${c.day.slice(0, 3)} ${c.start_time}] ${c.subject_code} — ${c.room} (${c.building_id})</option>`)
      .join("");
    if (!state.activeScheduleId || !state.schedule.find((c) => c.id === state.activeScheduleId)) {
      const todayCls = state.schedule.find((c) => c.day === state.selectedDay);
      state.activeScheduleId = (todayCls || state.schedule[0]).id;
    }
    sel.value = String(state.activeScheduleId);
  }

  document.getElementById("scheduleTitle").textContent = `${state.student.branch} • Sec ${state.student.section} Timetable`;
  document.getElementById("scheduleSubtitle").textContent = `Roll: ${state.student.roll_no} • ${state.schedule.length} weekly slots`;

  renderDayPills();
  renderScheduleList();
  renderActiveClassCard();
  syncNativeAlarms();
}

function renderDayPills() {
  document.getElementById("dayPills").innerHTML = DAYS.map(
    (d) => `<button class="day-pill ${d === state.selectedDay ? "active" : ""}" onclick="selectDay('${d}')">${d}</button>`
  ).join("");
}

function selectDay(d) {
  state.selectedDay = d;
  renderDayPills();
  renderScheduleList();
}

function renderScheduleList() {
  const list = state.schedule.filter((c) => c.day === state.selectedDay);
  const el = document.getElementById("scheduleList");
  if (!list.length) {
    el.innerHTML = `<p class="muted" style="padding:16px 0;">No classes scheduled on ${state.selectedDay} for ${state.student.branch}.</p>`;
    return;
  }
  const todayStr = getTodayDate();
  const histBySched = {};
  (state.summary?.history || []).forEach((h) => {
    if (h.session_date === todayStr) histBySched[h.schedule_id] = h;
  });

  el.innerHTML = list.map((c) => {
    const h = histBySched[c.id];
    let itemCls = c.type === "Lab" ? "lab" : "";
    let badge = `<span class="badge badge-blue">${c.type} • ${c.duration_min}m</span>`;
    if (h) {
      if (h.status === "Cancelled") {
        itemCls = "cancelled";
        badge = `<span class="badge badge-gray">Cancelled (Excluded)</span>`;
      } else if (h.status === "Present (Proxy)") {
        itemCls = "proxy";
        badge = `<span class="badge badge-purple">Present (Proxy)</span>`;
      } else if (h.status.startsWith("Present")) {
        itemCls = "present";
        badge = `<span class="badge badge-green">${h.status} (${h.pct_in_zone}%)</span>`;
      } else {
        badge = `<span class="badge badge-amber">${h.status} (${h.pct_in_zone}%)</span>`;
      }
    }
    return `
      <div class="class-item ${itemCls}">
        <div>
          <div class="class-time">${c.start_time} – ${c.end_time} • ${c.subject_code}</div>
          <div class="class-title">${c.subject_name}</div>
          <div class="class-meta">📍 ${c.room} → <b>${c.building_name}</b> ${c.professor ? "• " + c.professor : ""}</div>
        </div>
        <div style="display:flex; align-items:center; gap:5px; flex-wrap:wrap;">
          ${badge}
          <button class="btn btn-sm" onclick="trackThisClass(${c.id})">Track</button>
          <button class="btn btn-sm btn-purple" onclick="openProxyModal(${c.id})">🤝 Proxy</button>
          <button class="btn btn-sm btn-slate" onclick="markClassStatus(${c.id}, 'Cancelled')">🚫 Cancel</button>
          ${h ? `<button class="btn btn-sm" onclick="markClassStatus(${c.id}, 'Undo')">↩️</button>` : ""}
        </div>
      </div>`;
  }).join("");
}

function trackThisClass(schedId) {
  state.activeScheduleId = schedId;
  document.getElementById("activeClassSelect").value = String(schedId);
  onSelectActiveClass();
  switchTab("map");
}

function onSelectActiveClass() {
  state.activeScheduleId = Number(document.getElementById("activeClassSelect").value) || null;
  state.lastGeo = null;
  const todayStr = getTodayDate();
  state.activeSession = (state.summary?.history || []).find(
    (h) => h.schedule_id === state.activeScheduleId && h.session_date === todayStr
  ) || null;
  renderActiveClassCard();
  renderBuildingsOnMap();
  const cls = state.schedule.find((c) => c.id === state.activeScheduleId);
  if (cls && state.buildingMap[cls.building_id]) {
    const b = state.buildingMap[cls.building_id];
    map.setView([b.lat, b.lon], 18);
  }
}

function updateThresholdUi() {
  const thr = Number(state.student.auto_threshold_pct || state.settings.auto_threshold_pct || 50);
  const pin = document.getElementById("thresholdPin");
  pin.style.left = `${thr}%`;
  pin.setAttribute("data-label", `${thr}% Auto`);
  document.getElementById("thrNote").textContent = `${thr}%`;
}

function renderActiveClassCard() {
  updateThresholdUi();
  const cls = state.schedule.find((c) => c.id === state.activeScheduleId);
  const info = document.getElementById("activeClassInfo");
  const badge = document.getElementById("sessionStatusBadge");
  const bar = document.getElementById("dwellBar");

  if (!cls) {
    info.innerHTML = `<span class="muted">No class selected.</span>`;
    badge.className = "badge badge-gray";
    badge.textContent = "Idle";
    bar.style.width = "0%";
    return;
  }
  info.innerHTML =
    `<strong>${cls.subject_code}: ${cls.subject_name}</strong><br/>` +
    `<span class="muted">📍 ${cls.room} (${cls.building_name}) • ${cls.day} ${cls.start_time}–${cls.end_time} (${cls.duration_min} min)</span>`;

  const s = state.activeSession;
  if (!s) {
    badge.className = "badge badge-gray";
    badge.textContent = "Not Logged";
    bar.style.width = "0%";
    bar.classList.remove("present");
    document.getElementById("dwellText").textContent = `0.0 / ${cls.duration_min} min (0%)`;
  } else {
    const pct = Math.min(100, s.pct_in_zone || 0);
    bar.style.width = `${pct}%`;
    bar.classList.toggle("present", !!s.locked_present || s.status.startsWith("Present"));
    document.getElementById("dwellText").textContent = `${s.dwell_min} / ${s.duration_min} min (${pct}%)`;
    if (s.status === "Cancelled") {
      badge.className = "badge badge-gray"; badge.textContent = "🚫 Cancelled";
    } else if (s.status === "Present (Proxy)") {
      badge.className = "badge badge-purple"; badge.textContent = "🤝 Proxy Logged";
    } else if (s.status.startsWith("Present")) {
      badge.className = "badge badge-green";
      badge.textContent = s.early_leave_ok ? "Present ✓ (Early OK)" : "Present ✓";
    } else if (s.status === "Absent" || s.status === "Partial") {
      badge.className = "badge badge-red"; badge.textContent = s.status;
    } else {
      badge.className = "badge badge-amber"; badge.textContent = "In Progress";
    }
  }
  document.getElementById("distText").textContent = state.lastGeo
    ? (state.lastGeo.inside ? "Inside Zone ✓" : `${state.lastGeo.distance_m}m away`)
    : "Distance: —";
}

/* ---------------- Class Status Actions: Proxy / Cancelled / Undo ---------------- */
async function markClassStatus(schedId, status, note = "") {
  if (!schedId) return toast("Select a class first.");
  try {
    const res = await api("/api/attendance/status", {
      method: "POST",
      body: JSON.stringify({
        roll_no: state.student.roll_no,
        schedule_id: schedId,
        session_date: getTodayDate(),
        status,
        note,
      }),
    });
    if (res.stop_gps && state.gpsWatchId !== null) stopGps();
    if (window.NithNative && window.NithNative.isNativeApk()) {
      if (res.stop_gps) window.NithNative.markClassSkippedToday(schedId);
      if (status === "Undo") window.NithNative.clearClassSkipToday(schedId);
    }
    await refreshSummary();
    await refreshPrivacyStatus();
    if (schedId === state.activeScheduleId) {
      const todayStr = getTodayDate();
      state.activeSession = (state.summary?.history || []).find(
        (h) => h.schedule_id === schedId && h.session_date === todayStr
      ) || null;
      renderActiveClassCard();
      renderBuildingsOnMap();
    }
    if (status === "Cancelled") toast("🚫 Class marked Cancelled — excluded from 75% & GPS stopped.");
    else if (status === "Present (Proxy)") toast("🤝 Proxy logged in personal tracker & GPS stopped.");
    else if (status === "Undo") toast("↩️ Entry cleared.");
    else toast(`Updated: ${status}`);
  } catch (e) {
    toast(e.message);
  }
}

/* ---------------- GPS Tracking (Strict Class-Window Only!) ---------------- */
function requestStartGps() {
  if (!state.student.consent_granted) {
    document.getElementById("consentModal").classList.add("open");
    return;
  }
  if (!state.privacy || !state.privacy.gps_allowed_now) {
    toast("🔒 Privacy Shield: GPS only turns ON during your scheduled class time. Use Demo Simulator to test now.");
    return;
  }
  startGps(false);
}

async function confirmConsentAndStartGps() {
  state.student.consent_granted = 1;
  await syncStudentProfileToServer();
  closeConsentModal();
  if (window.NithNative && window.NithNative.isNativeApk()) {
    window.NithNative.requestOneTimePermissions();
    syncNativeAlarms();
    toast("✅ One-time setup complete! Classes will now auto-track even when the app is closed.");
    return;
  }
  await refreshPrivacyStatus();
  if (state.privacy && state.privacy.gps_allowed_now) {
    startGps(false);
  } else {
    toast("Permission saved! GPS will stay OFF until your next scheduled class starts.");
  }
}

function startGps(silent = false) {
  if (!navigator.geolocation) return toast("Geolocation not supported.");
  if (!state.activeScheduleId) return;
  document.getElementById("gpsStartBtn").style.display = "none";
  document.getElementById("gpsStopBtn").style.display = "inline-flex";
  updateGpsPill("live", "GPS Active (Class)");

  state.gpsWatchId = navigator.geolocation.watchPosition(
    (pos) => {
      const { latitude, longitude, accuracy } = pos.coords;
      placeStudentMarker(latitude, longitude, accuracy, false);
      const now = Date.now();
      if (now - state.lastPingTs >= 8000) {
        const elapsed = state.lastPingTs ? Math.min(30, Math.round((now - state.lastPingTs) / 1000)) : 5;
        state.lastPingTs = now;
        sendPing(latitude, longitude, accuracy, false, elapsed);
      }
    },
    (err) => {
      updateGpsPill("", "GPS Denied/Err");
      toast(`GPS Error: ${err.message}`);
      stopGps();
    },
    { enableHighAccuracy: true, maximumAge: 5000, timeout: 15000 }
  );
  if (!silent) toast("🟢 Class-time GPS started (auto-stops when class ends or locks 50%).");
}

function stopGps() {
  if (state.gpsWatchId !== null) {
    navigator.geolocation.clearWatch(state.gpsWatchId);
    state.gpsWatchId = null;
  }
  state.lastPingTs = 0;
  document.getElementById("gpsStartBtn").style.display = "inline-flex";
  document.getElementById("gpsStopBtn").style.display = "none";
  updateGpsPill("", "GPS Locked Off");
}

/* ---------------- Ping & Simulator ---------------- */
async function sendPing(lat, lon, accuracy_m, simulated, dwell_add_s, finalize = false) {
  if (!state.activeScheduleId) return;
  try {
    const res = await api("/api/attendance/ping", {
      method: "POST",
      body: JSON.stringify({
        roll_no: state.student.roll_no,
        schedule_id: state.activeScheduleId,
        session_date: getTodayDate(),
        lat, lon, accuracy_m, simulated, dwell_add_s, finalize,
      }),
    });
    state.lastGeo = res.geofence;
    state.activeSession = res.session;
    renderActiveClassCard();
    renderBuildingsOnMap();

    if (res.session.auto_triggered) {
      toast(`🎉 AUTO-PRESENT LOCKED! (${res.session.subject_code} — ${res.session.pct_in_zone}%)`);
    }
    if (!simulated && res.stop_gps_recommended) {
      stopGps();
      toast("🔒 Attendance locked Present — GPS shut off to save battery & privacy.");
    }
    const fb = document.getElementById("simFeedback");
    if (simulated) {
      fb.innerHTML = res.geofence.inside
        ? `✅ <b>Inside ${res.building.name}</b> • Dwell: <b>${res.session.dwell_min}/${res.session.duration_min} min</b> (${res.session.pct_in_zone}%) → <b>${res.session.status}</b>`
        : `🚶 <b>Outside ${res.building.name}</b> (${res.geofence.distance_m}m away) • Status stays: <b>${res.session.status}</b>`;
    }
    await refreshSummary();
  } catch (e) {
    if (!simulated && ["OUTSIDE_CLASS_WINDOW", "CLASS_CANCELLED", "ALREADY_LOCKED"].includes(e.code)) {
      stopGps();
    }
    toast(e.message);
  }
}

function simJumpSelected() { simJumpTo(document.getElementById("simBuildingSelect").value); }
function simJumpTo(bid) {
  const b = state.buildingMap[bid];
  if (!b) return;
  state.simPos = [b.lat, b.lon];
  placeStudentMarker(b.lat, b.lon, 6, true);
  map.setView([b.lat, b.lon], 18);
  sendPing(b.lat, b.lon, 6, true, 0);
}
function simAdvance(minutes) {
  if (!state.activeScheduleId) return toast("Select a class first.");
  if (!state.simPos) {
    const cls = state.schedule.find((c) => c.id === state.activeScheduleId);
    if (cls && state.buildingMap[cls.building_id]) {
      const b = state.buildingMap[cls.building_id];
      state.simPos = [b.lat, b.lon];
      placeStudentMarker(b.lat, b.lon, 6, true);
      map.setView([b.lat, b.lon], 18);
    }
  }
  sendPing(state.simPos[0], state.simPos[1], 6, true, minutes * 60);
}

/* ---------------- Summary & Attendance Tracker ---------------- */
async function refreshSummary() {
  const qs = new URLSearchParams({ roll: state.student.roll_no, branch: state.student.branch });
  const sum = await api(`/api/attendance/summary?${qs}`);
  state.summary = sum;

  document.getElementById("statOverallPct").textContent = `${sum.overall_pct}%`;
  document.getElementById("statOverallPct").className =
    "stat-val " + (sum.total_classes === 0 ? "blue" : sum.overall_pct >= sum.target_pct ? "green" : "red");
  const ring = document.getElementById("overallRing");
  if (ring) {
    const circ = 314.16;
    const pctClamped = Math.max(0, Math.min(100, sum.overall_pct || 0));
    ring.style.strokeDashoffset = String(circ * (1 - pctClamped / 100));
    ring.style.stroke = sum.total_classes === 0 ? "#38bdf8" : sum.overall_pct >= sum.target_pct ? "#10b981" : "#f43f5e";
  }
  document.getElementById("statPresentTotal").textContent = `${sum.total_present} / ${sum.total_classes}`;
  document.getElementById("statProxyCount").textContent = `${sum.proxy_count}`;
  document.getElementById("statCancelledCount").textContent = `${sum.cancelled_count}`;

  const ab = document.getElementById("adviceBanner");
  if (sum.total_classes === 0) {
    ab.style.display = "none";
  } else {
    ab.style.display = "block";
    if (sum.overall_pct >= sum.target_pct) {
      ab.className = "notice ok";
      ab.innerHTML = `✅ Above ${sum.target_pct}% target! Safe to skip <strong>${sum.safe_to_skip}</strong> more class(es). (${sum.gps_verified_count} GPS verified • ${sum.proxy_count} proxy • ${sum.cancelled_count} cancelled excluded)`;
    } else {
      ab.className = "notice warn";
      ab.innerHTML = `⚠️ Below ${sum.target_pct}% target! Attend the next <strong>${sum.must_attend}</strong> consecutive class(es) to recover. (${sum.cancelled_count} cancelled classes already excluded)`;
    }
  }

  const sb = document.getElementById("subjectBreakdown");
  sb.innerHTML = !sum.subjects.length
    ? `<p class="muted">No classes logged yet. Use <b>Demo Walk Simulator</b>, <b>Proxy</b>, or <b>Class Cancelled</b> to test!</p>`
    : sum.subjects.map((s) => `
      <div style="margin-bottom:12px;">
        <div style="display:flex; justify-content:space-between; font-size:0.86rem; font-weight:600; flex-wrap:wrap; gap:6px;">
          <span>${s.subject_code} — ${s.subject_name}</span>
          <span style="color:${s.total === 0 ? "var(--muted)" : s.pct >= sum.target_pct ? "var(--emerald)" : "var(--rose)"};">
            ${s.present}/${s.total} (${s.pct}%) ${s.proxy ? `• 🤝 ${s.proxy}` : ""} ${s.cancelled ? `• 🚫 ${s.cancelled} canc.` : ""}
          </span>
        </div>
        <div class="progress-track" style="height:9px; margin:5px 0 2px;">
          <div class="progress-fill ${s.pct >= sum.target_pct ? "present" : ""}" style="width:${s.pct}%; ${s.total > 0 && s.pct < sum.target_pct ? "background:var(--rose);" : ""}"></div>
        </div>
        <div class="muted" style="font-size:0.74rem;">
          ${s.total === 0 ? "Only cancelled classes so far." : s.pct >= sum.target_pct ? `Safe to skip ${s.safe_to_skip} more` : `Attend next ${s.must_attend} to hit ${sum.target_pct}%`}
        </div>
      </div>`).join("");

  const hb = document.getElementById("historyBody");
  hb.innerHTML = !sum.history.length
    ? `<tr><td colspan="8" class="muted" style="text-align:center; padding:14px;">No attendance sessions logged yet.</td></tr>`
    : sum.history.map((h) => {
        const bCls = h.status === "Cancelled" ? "badge-gray"
          : h.status === "Present (Proxy)" ? "badge-purple"
          : h.status.startsWith("Present") ? "badge-green"
          : h.status === "In Progress" ? "badge-amber" : "badge-red";
        return `<tr>
          <td>${h.session_date}</td>
          <td><b>${h.subject_code}</b> ${h.subject_name}</td>
          <td>${h.room} (${h.building_id})</td>
          <td>${h.status === "Cancelled" ? "—" : `${h.dwell_min} / ${h.duration_min}m`}</td>
          <td>${h.status === "Cancelled" ? "Excl." : `${h.pct_in_zone}%`}</td>
          <td><span class="badge ${bCls}">${h.status}</span></td>
          <td style="font-size:0.76rem;">${h.source}${h.note ? `<br/><span class="muted">${h.note}</span>` : ""}</td>
          <td><button class="btn btn-sm" onclick="markClassStatus(${h.schedule_id}, 'Undo')">↩️</button></td>
        </tr>`;
      }).join("");
  renderScheduleList();
}

function exportCsv() {
  window.location.href = fullUrl(`/api/attendance/export?roll=${encodeURIComponent(state.student.roll_no)}`);
}

async function resetDemoData() {
  await api("/api/reset-demo", { method: "POST", body: JSON.stringify({ roll_no: state.student.roll_no }) });
  state.activeSession = null;
  await refreshSummary();
  renderActiveClassCard();
  renderBuildingsOnMap();
  toast("Cleared simulated demo sessions.");
}

/* ---------------- Admin: Cloud Status, Settings, Roster & Buildings ---------------- */
async function saveServerUrl() {
  const apiInput = document.getElementById("apiBaseInput");
  if (!apiInput) return testServerHealth();
  state.apiBase = (apiInput.value.trim() || DEFAULT_API_BASE).replace(/\/+$/, "");
  document.getElementById("templateLink").href = fullUrl("/api/schedule/template");
  await testServerHealth();
  await loadAll();
}

async function testServerHealth() {
  const out = document.getElementById("serverHealthOut");
  try {
    const res = await api("/api/health");
    const dbLabel = res.db ? ` • DB: ${res.db}` : "";
    out.innerHTML = `<span style="color:var(--emerald); font-weight:600;">✅ Connected to backend (${res.service}${dbLabel})</span>`;
  } catch (e) {
    out.innerHTML = `<span style="color:var(--rose); font-weight:600;">❌ Cannot reach server: ${e.message}</span>`;
  }
}

async function loadStudentsRoster() {
  try {
    const res = await api("/api/students");
    const rows = res.students || [];
    document.getElementById("rosterBody").innerHTML = !rows.length
      ? `<tr><td colspan="7" class="muted">No students yet.</td></tr>`
      : rows.map((st) => `<tr>
          <td><b>${st.roll_no}</b></td>
          <td>${st.branch}-${st.section}</td>
          <td>${st.consent_granted ? "✅" : "🔒 Off"}</td>
          <td>${st.total_present}/${st.total_classes}</td>
          <td>${st.proxy_count}</td>
          <td>${st.cancelled_count}</td>
          <td><b>${st.overall_pct}%</b></td>
        </tr>`).join("");
  } catch (e) {
    console.warn("Roster:", e);
  }
}

async function uploadScheduleFile() {
  const input = document.getElementById("scheduleFile");
  const out = document.getElementById("uploadResult");
  if (!input.files || !input.files[0]) return toast("Choose a CSV or JSON schedule file first.");
  const file = input.files[0];
  const text = await file.text();
  const fmt = file.name.toLowerCase().endsWith(".json") ? "json" : "csv";
  const replace = document.getElementById("replaceScheduleChk").checked;
  try {
    const res = await api("/api/schedule/upload", {
      method: "POST",
      body: JSON.stringify({ format: fmt, replace, content: text }),
    });
    out.innerHTML = `<div class="notice ok">Imported <strong>${res.imported}</strong> classes (${res.branches.join(", ")})</div>`;
    await loadSchedule();
    await refreshPrivacyStatus();
    renderBuildingsOnMap();
    toast(`Uploaded ${res.imported} timetable rows!`);
  } catch (e) {
    out.innerHTML = `<div class="notice warn">Upload failed: ${e.message}</div>`;
  }
}

async function saveSettings() {
  const thr = Number(document.getElementById("settingThreshold").value);
  const grace = Number(document.getElementById("settingGrace").value);
  const maxAcc = Number(document.getElementById("settingMaxAcc").value);
  const targetPct = Number(document.getElementById("settingTargetPct").value);
  const autoStop = document.getElementById("settingAutoStop").checked ? 1 : 0;

  await api("/api/settings", {
    method: "POST",
    body: JSON.stringify({ auto_threshold_pct: thr, max_accuracy_m: maxAcc, window_grace_min: grace }),
  });
  state.settings = { auto_threshold_pct: thr, max_accuracy_m: maxAcc, window_grace_min: grace };
  state.student.auto_threshold_pct = thr;
  state.student.target_pct = targetPct;
  state.student.auto_stop_on_lock = autoStop;
  await syncStudentProfileToServer();
  updateThresholdUi();
  await refreshSummary();
  await refreshPrivacyStatus();
  toast(`Saved! Auto-present: ${thr}% • GPS window: ±${grace} min`);
}

function renderBuildingsTable() {
  document.getElementById("buildingsTableBody").innerHTML = state.buildings.map((b) => `<tr>
    <td><b>${b.id}</b></td>
    <td>${b.name}</td>
    <td>${b.category}</td>
    <td><code>${b.lat.toFixed(5)}, ${b.lon.toFixed(5)}</code></td>
    <td>+${b.buffer_m}m</td>
    <td style="font-size:0.74rem; color:var(--muted);">${(b.aliases || []).join(", ")}</td>
  </tr>`).join("");
}

async function saveBuilding() {
  const id = document.getElementById("bId").value.trim().toUpperCase();
  const name = document.getElementById("bName").value.trim();
  const lat = parseFloat(document.getElementById("bLat").value);
  const lon = parseFloat(document.getElementById("bLon").value);
  const buffer_m = parseFloat(document.getElementById("bBuffer").value) || 20;
  const aliases = document.getElementById("bAliases").value;
  if (!id || !name || isNaN(lat) || isNaN(lon)) return toast("Fill in ID, Name, Latitude, and Longitude.");
  await api("/api/buildings", {
    method: "POST",
    body: JSON.stringify({ id, name, lat, lon, buffer_m, category: "academic", aliases }),
  });
  const bRes = await api("/api/buildings");
  state.buildings = bRes.buildings || [];
  state.buildingMap = Object.fromEntries(state.buildings.map((b) => [b.id, b]));
  renderBuildingsOnMap();
  renderBuildingsTable();
  await loadSchedule();
  toast(`Saved building pin: ${id}`);
}

/* ---------------- Boot ---------------- */
window.addEventListener("DOMContentLoaded", async () => {
  initMap();
  await loadAll();
  setInterval(refreshPrivacyStatus, 15000);
  if ("serviceWorker" in navigator) {
    navigator.serviceWorker.register("/sw.js").catch(() => {});
  }
  if (!localStorage.getItem("nith_onboarded")) {
    localStorage.setItem("nith_onboarded", "1");
    openProfileModal();
  }
});
