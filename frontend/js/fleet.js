// =============================================================================
// GeoRouting Lab — fleet.js   (the "Fleet" tab: Phase 1 + Phase 4)
//
// Load AFTER scripts.js. Reuses: state.map, makeStopEl(), setStatus(), BACKEND_URL.
//
// HOW IT STAYS LIVE
//   EventSource('/api/tracking/stream') keeps one HTTP connection open. The
//   server pushes small JSON messages (positions, ETAs, events, job changes);
//   we update markers and lists as they arrive. If the connection drops, the
//   browser reconnects by itself and the server sends a fresh snapshot.
//
// Vehicles, stops and geofences are shown only while the Fleet tab is open.
// The live connection keeps running on other tabs, so the map is current on return.
// =============================================================================

const FLEET_API = `${BACKEND_URL}/tracking`;
const FLEET_TZ = 'Asia/Riyadh';
const FLEET_PREFIX = 'fleet-';
const LATE_GRACE_S = 120;

const fleet = {
    vehicles: new Map(),     // id → vehicle object (same shape as /tracking/fleet rows)
    markers:  new Map(),     // id → maplibregl.Marker
    es: null,                // EventSource
    selected: null,          // vehicle id
    detail: null,            // /tracking/vehicles/{id} response
    jobs: null,              // GeoJSON FeatureCollection
    geofences: null,
    draft: null,             // { plan_id, summary, layers }
    draftMarkers: [],
    events: [],
    dispatchKey: null,       // asked once if the server requires TRACKING_DISPATCH_KEY
    listTimer: null,
    jobsTimer: null,
    visible: false,          // true only while the Fleet tab is open
    onMap: new Set(),        // vehicle ids whose marker is currently on the map
    geoPopup: null,
};

const STATUS_LABEL = { moving: 'Moving', stopped: 'Stopped', offline: 'Offline', unknown: 'No GPS yet' };
const JOB_COLORS = { pending: '#8b95a7', assigned: '#3b9eff', arrived: '#f5a623', done: '#22d98a',
                     failed: '#f43f5e', cancelled: '#5b6577' };
const GEO_COLORS = { restricted: '#f43f5e', zone: '#3b9eff', customer: '#22d98a', depot: '#f5a623' };

const fmtTime = (epoch) => epoch ? new Date(epoch * 1000).toLocaleTimeString('en-GB',
    { hour: '2-digit', minute: '2-digit', timeZone: FLEET_TZ }) : '—';
const ago = (s) => s == null ? '—' : s < 60 ? `${Math.round(s)} s ago` : s < 3600 ? `${Math.round(s / 60)} min ago` : `${Math.round(s / 3600)} h ago`;
const esc = (t) => String(t ?? '').replace(/[&<>"']/g, c => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));


// -----------------------------------------------------------------------------
// 1. API helper (asks for the dispatcher key once, if the server wants one)
// -----------------------------------------------------------------------------

async function fleetApi(path, opts = {}) {
    const send = () => fetch(`${FLEET_API}${path}`, {
        ...opts,
        headers: { 'Content-Type': 'application/json',
                   ...(fleet.dispatchKey ? { 'X-Dispatch-Key': fleet.dispatchKey } : {}), ...(opts.headers || {}) },
    });
    let res = await send();
    if (res.status === 401) {
        const key = prompt('Dispatcher key (TRACKING_DISPATCH_KEY):');
        if (!key) throw new Error('Dispatcher key required.');
        fleet.dispatchKey = key;
        res = await send();
    }
    const data = await res.json().catch(() => ({}));
    if (!res.ok) throw new Error(typeof data.detail === 'string' ? data.detail : `HTTP ${res.status}`);
    return data;
}


// -----------------------------------------------------------------------------
// 2. LIVE CONNECTION
// -----------------------------------------------------------------------------

function fleetConnect() {
    const conn = document.getElementById('fleet-conn');
    fleet.es = new EventSource(`${FLEET_API}/stream`); // ① open ONE long-lasting request
    fleet.es.onopen = () => { conn.textContent = '● Live'; conn.className = 'fleet-conn live'; }; // ② connected → show "● Live"
    fleet.es.onerror = () => { conn.textContent = 'Reconnecting…'; conn.className = 'fleet-conn down'; };
    fleet.es.onmessage = (e) => {                       // ③ runs for every message
        let msg;
        try { msg = JSON.parse(e.data); } catch { return; } //    text → JavaScript object
        switch (msg.type) {                                 // ④ what kind of news is it?
            case 'snapshot':  fleetOnSnapshot(msg); break;  //    full list of vans (first message)
            case 'positions': fleetOnPositions(msg.vehicles); break;    // vans moved
            case 'eta':       fleetOnEta(msg); break;       //    new arrival times
            case 'event':     fleetOnEvent(msg.event); break;   //    alert: geofence, late, offline…
            case 'job':
            case 'jobs_changed': fleetScheduleJobs(); break;
            case 'plan':      fleetOnPlan(msg.plan_id); break;  //    a new plan was approved
            case 'vehicles_changed':
                fetch(`${FLEET_API}/fleet`).then(r => r.json()).then(fleetOnSnapshot).catch(() => {});
                break;
            case 'availability': {
                const v = fleet.vehicles.get(msg.vehicle_id);
                if (v) { v.available = msg.available; fleetScheduleList(); }
                if (fleet.selected === msg.vehicle_id) fleetLoadDetail(msg.vehicle_id, false);
                break;
            }
        }
    };
}

function fleetOnSnapshot(msg) {
    fleet.vehicles.clear();
    msg.vehicles.forEach(v => fleet.vehicles.set(v.id, v));
    fleet.vehicles.forEach(fleetUpdateMarker);
    fleetRenderList();
}

function fleetOnPositions(list) {
    list.forEach(p => {
        const v = fleet.vehicles.get(p.id) || { id: p.id, color: '#3b9eff', open_stops: 0, late_stops: 0 }; // the van we know, or a new one
        Object.assign(v, p, { age_s: Math.max(0, Date.now() / 1000 - p.ts) });  // copy the new position into it
        fleet.vehicles.set(p.id, v);
        fleetUpdateMarker(v);       // move the marker
        // Keep the open vehicle panel's "Last GPS" and status current between ETA updates
        if (fleet.detail && fleet.selected === p.id) {
            fleet.detail.last = { ...fleet.detail.last, lon: p.lon, lat: p.lat, ts: p.ts, speed_kmh: p.speed_kmh };
            fleet.detail.status = p.status;
        }
    });
    fleetScheduleList();    // refresh the sidebar list (max once per second)
}

function fleetOnEta(msg) {
    const v = fleet.vehicles.get(msg.vehicle_id);
    if (!v) return;
    const next = msg.stops[0];
    v.late_stops = msg.stops.filter(s => (s.late_s || 0) > LATE_GRACE_S).length;
    v.open_stops = msg.stops.length;
    v.next_stop = next ? { ...next, eta_local: fmtTime(next.eta) } : null;
    fleetUpdateMarker(v);
    fleetScheduleList();
    if (fleet.selected === msg.vehicle_id) fleetLoadDetail(msg.vehicle_id, false);
}

function fleetOnEvent(ev) {
    fleet.events.unshift(ev);
    fleet.events = fleet.events.slice(0, 40);
    fleetRenderEvents();
    if (ev.severity === 'alert') setStatus(`⚠ ${ev.message}`, 'error');
    else if (ev.severity === 'warn') setStatus(ev.message, 'warn');
    const badge = document.getElementById('fleet-tab-badge');
    if (ev.severity !== 'info' && !document.getElementById('tab-fleet').classList.contains('active')) {
        badge.textContent = String((+badge.textContent || 0) + 1);
        badge.classList.remove('hidden');
    }
}

function fleetOnPlan(planId) {
    if (fleet.draft?.plan_id === planId) fleetCloseDraft();
    fleetScheduleJobs();
    if (fleet.selected) fleetLoadDetail(fleet.selected, false);
}


// -----------------------------------------------------------------------------
// 3. VEHICLE MARKERS
// -----------------------------------------------------------------------------

function fleetUpdateMarker(v) {
    if (v.lon == null) return;
    let m = fleet.markers.get(v.id);
    if (!m) {
        const el = makeStopEl(v.id.slice(-3), v.color);
        el.classList.add('fleet-veh');
        el.title = v.id;
        el.addEventListener('click', (e) => { e.stopPropagation(); fleetSelect(v.id); });
        m = new maplibregl.Marker({ element: el });
        fleet.markers.set(v.id, m);
    }
    m.setLngLat([v.lon, v.lat]);                  // kept current even while hidden
    if (fleetVehiclesShown() && !fleet.onMap.has(v.id)) {
        m.addTo(state.map);         // only drawn if the Fleet tab is open
        fleet.onMap.add(v.id);
    }
    const el = m.getElement();
    el.classList.toggle('moving', v.status === 'moving');        // green ring
    el.classList.toggle('offline', v.status === 'offline');      // grey
    el.classList.toggle('late', (v.late_stops || 0) > 0);        // pulsing red ring
    el.classList.toggle('selected', fleet.selected === v.id);
}

// Vehicles are drawn only while the Fleet tab is open AND "Vehicles on map" is ticked
function fleetVehiclesShown() {
    return fleet.visible && document.getElementById('fleet-show').checked;
}

function fleetSyncMarkers() {
    const show = fleetVehiclesShown();
    fleet.markers.forEach((m, id) => {
        const v = fleet.vehicles.get(id);
        if (show && v?.lon != null) {
            if (!fleet.onMap.has(id)) { m.setLngLat([v.lon, v.lat]).addTo(state.map); fleet.onMap.add(id); }
        } else if (fleet.onMap.has(id)) {
            m.remove();
            fleet.onMap.delete(id);
        }
    });
}

window.fleetToggleVehicles = fleetSyncMarkers;


// -----------------------------------------------------------------------------
// 4. SIDEBAR: summary, vehicle list, events
// -----------------------------------------------------------------------------

function fleetScheduleList() {
    if (fleet.listTimer) return;
    fleet.listTimer = setTimeout(() => {
        fleet.listTimer = null;
        fleetRenderList();
        if (fleet.detail) fleetRenderDetail();
    }, 1000);
}

function fleetRenderList() {
    const vs = [...fleet.vehicles.values()];
    const count = (s) => vs.filter(v => v.status === s).length;
    const late = vs.reduce((n, v) => n + (v.late_stops || 0), 0);
    document.getElementById('fleet-summary').innerHTML = `
        <div class="fleet-kpi"><b>${count('moving')}</b><span>moving</span></div>
        <div class="fleet-kpi"><b>${count('stopped')}</b><span>stopped</span></div>
        <div class="fleet-kpi ${count('offline') ? 'warn' : ''}"><b>${count('offline')}</b><span>offline</span></div>
        <div class="fleet-kpi ${late ? 'bad' : ''}"><b>${late}</b><span>late stops</span></div>`;

    vs.sort((a, b) => (b.late_stops || 0) - (a.late_stops || 0) || a.id.localeCompare(b.id));
    const list = document.getElementById('fleet-list');
    list.innerHTML = vs.length ? '' : `<p class="ana-help">No vehicles yet. To try it, run the simulator
        (<code>python scripts/simulate_fleet.py</code>) or send GPS from a phone with the Traccar Client app
        to <code>/api/tracking/osmand</code>.</p>`;
    vs.forEach(v => {
        const row = document.createElement('div');
        row.className = `fleet-row${fleet.selected === v.id ? ' selected' : ''}`;
        const nxt = v.next_stop;
        const lateTxt = nxt && nxt.late_s > LATE_GRACE_S ? ` <span class="fleet-late">+${Math.round(nxt.late_s / 60)} min</span>` : '';
        row.innerHTML = `
            <span class="fleet-dot" style="background:${v.color}"></span>
            <div class="fleet-row-main">
                <div class="fleet-row-top"><b>${esc(v.id)}</b>${v.available === false ? ' <span class="fleet-tag">unavailable</span>' : ''}
                    <span class="fleet-st ${v.status}">${STATUS_LABEL[v.status] || v.status}${v.status === 'moving' && v.speed_kmh != null ? ` · ${Math.round(v.speed_kmh)} km/h` : ''}</span></div>
                <div class="fleet-row-sub">${nxt ? `Next: ${esc(nxt.name || nxt.job_id)} · ${nxt.eta_local || fmtTime(nxt.eta)}${lateTxt}` : 'No open stops'}
                    ${v.late_stops > 1 ? ` · ${v.late_stops} late` : ''}</div>
            </div>`;
        row.onclick = () => fleetSelect(v.id);
        list.appendChild(row);
    });
}

function fleetRenderEvents() {
    const box = document.getElementById('fleet-events');
    box.innerHTML = fleet.events.length ? '' : '<p class="ana-help">No events yet.</p>';
    fleet.events.slice(0, 25).forEach(ev => {
        const row = document.createElement('div');
        row.className = `fleet-ev ${ev.severity}`;
        row.innerHTML = `<span class="fleet-ev-time">${new Date(ev.ts).toLocaleTimeString('en-GB', { hour: '2-digit', minute: '2-digit', timeZone: FLEET_TZ })}</span>
                         <span class="fleet-ev-msg">${esc(ev.message)}</span>`;
        if (ev.vehicle_id) row.onclick = () => fleetSelect(ev.vehicle_id);
        box.appendChild(row);
    });
}


// -----------------------------------------------------------------------------
// 5. SELECTED VEHICLE: stops with ETAs, trail, remaining route
// -----------------------------------------------------------------------------

function fleetSelect(id) {
    if (!document.getElementById('tab-fleet').classList.contains('active')) switchTab('fleet');
    fleet.selected = id;
    fleet.markers.forEach((m, mid) => m.getElement().classList.toggle('selected', mid === id));
    fleetRenderList();
    fleetLoadDetail(id, true);
}

async function fleetLoadDetail(id, fly) {
    try {
        const d = await fetch(`${FLEET_API}/vehicles/${encodeURIComponent(id)}`).then(r => r.json());
        if (fleet.selected !== id) return;
        fleet.detail = d;
        fleetRenderDetail();
        fleetAddMapLayers();
        if (fly && d.last) state.map.flyTo({ center: [d.last.lon, d.last.lat], zoom: Math.max(state.map.getZoom(), 13) });
    } catch (e) {
        setStatus(`Could not load ${id}: ${e.message}`, 'error');
    }
}

function fleetRenderDetail() {
    const d = fleet.detail, box = document.getElementById('fleet-detail');
    if (!d) { box.classList.add('hidden'); return; }
    const stops = d.stops.map(s => {
        const late = (s.late_s || 0) > LATE_GRACE_S;
        return `<tr class="${late ? 'late' : ''}"><td>${s.status === 'arrived' ? '📍' : ''}${esc(s.name || s.job_id)}</td>
                <td>${s.eta_local || fmtTime(s.eta)}</td><td>${late ? `+${Math.round(s.late_s / 60)}m` : s.tw_end ? 'on time' : ''}</td></tr>`;
    }).join('');
    const age = d.last ? Date.now() / 1000 - d.last.ts : null;
    box.innerHTML = `
        <div class="fleet-detail-head">
            <span class="fleet-dot" style="background:${d.color}"></span><b>${esc(d.id)}</b>
            <span class="fleet-st ${d.status}">${STATUS_LABEL[d.status] || d.status}</span>
            <button class="agent-icon-btn" onclick="fleetDeselect()" aria-label="Close">✕</button>
        </div>
        <div class="fleet-detail-meta">Last GPS ${ago(age)}${d.last?.battery != null ? ` · battery ${Math.round(d.last.battery)}%` : ''}
            ${d.eta_source === 'estimate' ? ' · <span class="fleet-late">ETA estimated (routing unavailable)</span>' : ''}</div>
        ${stops ? `<table class="fleet-stops"><tr><th>Stop</th><th>ETA</th><th></th></tr>${stops}</table>`
                : '<p class="ana-help">No open stops.</p>'}
        ${d.available === false
            ? `<p class="ana-help">Left out of planning (excluded from the active plan).</p>
               <button class="btn-ghost fleet-wide" onclick="fleetSetAvailable('${esc(d.id)}', true)">Make available again</button>`
            : `<button class="btn-ghost fleet-wide" onclick="fleetReplan(['${esc(d.id)}'])">Re-plan without ${esc(d.id)}</button>`}`;
    box.classList.remove('hidden');
}

window.fleetSetAvailable = async function (id, available) {
    try {
        await fleetApi(`/vehicles/${encodeURIComponent(id)}/availability`, { method: 'POST', body: JSON.stringify({ available }) });
        setStatus(`${id} is ${available ? 'available' : 'unavailable'} for planning. Re-plan to use it.`, 'success');
    } catch (e) { setStatus(e.message, 'error'); }
};

window.fleetDeselect = function () {
    fleet.selected = null;
    fleet.detail = null;
    fleet.markers.forEach(m => m.getElement().classList.remove('selected'));
    document.getElementById('fleet-detail').classList.add('hidden');
    fleetAddMapLayers();
    fleetRenderList();
};


// -----------------------------------------------------------------------------
// 6. RE-PLANNING: draft → review → approve or discard
// -----------------------------------------------------------------------------

window.fleetReplan = async function (exclude) {
    const btn = document.getElementById('fleet-replan-btn');
    btn.disabled = true;
    btn.textContent = 'Planning…';
    try {
        const d = await fleetApi('/replan', { method: 'POST', body: JSON.stringify({ exclude_vehicles: exclude }) });
        fleet.draft = d;
        fleetRenderDraft();
        fleetAddMapLayers();
    } catch (e) {
        setStatus(`Re-plan failed: ${e.message}`, 'error');
    } finally {
        btn.disabled = false;
        btn.textContent = 'Re-plan open stops';
    }
};

function fleetRenderDraft() {
    const box = document.getElementById('fleet-draft');
    if (!fleet.draft) { box.classList.add('hidden'); return; }
    const s = fleet.draft.summary;
    const better = s.late_after < s.late_before;
    box.innerHTML = `
        <div class="fleet-draft-title">Draft plan #${fleet.draft.plan_id}${s.excluded.length ? ` without ${esc(s.excluded.join(', '))}` : ''}</div>
        <div class="ana-stat"><span class="ana-stat-label">Late stops</span>
            <span class="ana-stat-value ${better ? 'good' : s.late_after > s.late_before ? 'bad' : ''}">${s.late_before} → ${s.late_after}</span></div>
        <div class="ana-stat"><span class="ana-stat-label">Stops moved between vehicles</span><span class="ana-stat-value">${s.jobs_moved_between_vehicles}</span></div>
        <div class="ana-stat"><span class="ana-stat-label">New stops added</span><span class="ana-stat-value">${s.new_jobs_added}</span></div>
        <div class="ana-stat"><span class="ana-stat-label">Could not fit</span><span class="ana-stat-value ${s.unassigned.length ? 'bad' : ''}">${s.unassigned.length}</span></div>
        <div class="ana-stat"><span class="ana-stat-label">Total driving</span><span class="ana-stat-value">${s.total_drive_min} min</span></div>
        ${(s.left_out_far_away || []).length ? `<div class="ana-stat"><span class="ana-stat-label">Left out (far away)</span>
            <span class="ana-stat-value" title="More than the planning distance from every open stop">${
                s.left_out_far_away.map(f => `${esc(f.vehicle_id)} ${f.km.toLocaleString()} km`).join(', ')}</span></div>` : ''}
        <p class="ana-help">Dashed lines show the draft. Drivers are not affected until you approve.</p>
        <div class="btn-row">
            <button class="btn-action" onclick="fleetApprove()">Approve plan</button>
            <button class="btn-ghost" onclick="fleetDiscard()">Discard</button>
        </div>`;
    box.classList.remove('hidden');
}

window.fleetApprove = async function () {
    if (!fleet.draft) return;
    try {
        const r = await fleetApi(`/plans/${fleet.draft.plan_id}/approve`, { method: 'POST', body: '{}' });
        setStatus(r.warning ? `Plan active. ${r.warning}` : `✅ Plan #${r.plan_id} is active (${r.stops} stops)`,
                  r.warning ? 'warn' : 'success');
        fleetCloseDraft();
    } catch (e) {
        setStatus(`Approve failed: ${e.message}`, 'error');
    }
};

window.fleetDiscard = async function () {
    if (!fleet.draft) return;
    await fleetApi(`/plans/${fleet.draft.plan_id}/discard`, { method: 'POST', body: '{}' }).catch(() => {});
    fleetCloseDraft();
};

function fleetCloseDraft() {
    fleet.draft = null;
    fleet.draftMarkers.forEach(m => m.remove());
    fleet.draftMarkers = [];
    fleetRenderDraft();
    fleetAddMapLayers();
}


// -----------------------------------------------------------------------------
// 7. GEOFENCES + STOPS
// -----------------------------------------------------------------------------

async function fleetLoadStatic() {
    try {
        [fleet.geofences, fleet.jobs] = await Promise.all([
            fetch(`${FLEET_API}/geofences`).then(r => r.json()),
            fetch(`${FLEET_API}/jobs?scope=today`).then(r => r.json()),
        ]);
        const ev = await fetch(`${FLEET_API}/events?limit=25`).then(r => r.json());
        fleet.events = ev.events || [];
        fleetRenderEvents();
        fleetAddMapLayers();
    } catch (e) {
        console.warn('Fleet data not available', e);
    }
}

function fleetScheduleJobs() {
    clearTimeout(fleet.jobsTimer);
    fleet.jobsTimer = setTimeout(async () => {
        fleet.jobs = await fetch(`${FLEET_API}/jobs?scope=today`).then(r => r.json()).catch(() => fleet.jobs);
        fleetAddMapLayers();
    }, 800);
}

window.fleetRenderJobs = () => fleetAddMapLayers();
window.fleetRenderGeofences = () => fleetAddMapLayers();

window.fleetPickGeofence = function () {
    const name = document.getElementById('fleet-geo-name').value.trim();
    if (!name) { document.getElementById('fleet-geo-name').focus(); setStatus('Give the geofence a name first.', 'warn'); return; }
    exitMode();
    const btn = document.getElementById('fleet-geo-btn');
    btn.textContent = 'Click the map…';
    btn.classList.add('picking');
    state.map.getCanvas().style.cursor = 'crosshair';
    state.map.once('click', async (e) => {
        btn.textContent = '📍 Click map to place';
        btn.classList.remove('picking');
        state.map.getCanvas().style.cursor = '';
        try {
            await fleetApi('/geofences', { method: 'POST', body: JSON.stringify({
                name, kind: document.getElementById('fleet-geo-kind').value,
                center: { lon: e.lngLat.lng, lat: e.lngLat.lat },
                radius_m: +document.getElementById('fleet-geo-r').value }) });
            document.getElementById('fleet-geo-name').value = '';
            fleet.geofences = await fetch(`${FLEET_API}/geofences`).then(r => r.json());
            fleetAddMapLayers();
            setStatus(`Geofence "${name}" added`, 'success');
        } catch (err) {
            setStatus(`Could not add geofence: ${err.message}`, 'error');
        }
    });
};

async function fleetGeofencePopup(e) {
    if (state.activeMode !== 'none') return;
    const p = e.features?.[0]?.properties;
    if (!p) return;
    const html = document.createElement('div');
    html.className = 'fleet-geo-pop';
    html.innerHTML = `<b>${esc(p.name)}</b><div>${esc(p.kind)} · alerts on ${esc(p.alert_on)}</div>
                      <button class="btn-ghost">Delete geofence</button>`;
    fleet.geoPopup?.remove();
    const popup = new maplibregl.Popup({ className: 'ana-popup' }).setLngLat(e.lngLat).setDOMContent(html).addTo(state.map);
    fleet.geoPopup = popup;
    html.querySelector('button').onclick = async () => {
        if (!confirm(`Delete geofence "${p.name}"?`)) return;
        try {
            await fleetApi(`/geofences/${p.id}`, { method: 'DELETE' });
            popup.remove();
            fleet.geofences = await fetch(`${FLEET_API}/geofences`).then(r => r.json());
            fleetAddMapLayers();
        } catch (err) { setStatus(err.message, 'error'); }
    };
}


// -----------------------------------------------------------------------------
// 8. MAP LAYERS (geofences, stops, trail, remaining route, draft)
// -----------------------------------------------------------------------------

function fleetSetSource(id, data) {
    const src = state.map.getSource(id);
    if (src) src.setData(data); else state.map.addSource(id, { type: 'geojson', data });
}

const FC = (features) => ({ type: 'FeatureCollection', features: features || [] });

function fleetAddMapLayers() {
    const map = state.map;
    if (!map) return;
    // Wait for the style only when the fleet layers do not exist yet. isStyleLoaded() is
    // briefly false while any source updates (e.g. clearing the trail), and skipping then
    // would leave geofences/stops visible on other tabs.
    if (!map.getLayer(`${FLEET_PREFIX}jobs`) && !map.isStyleLoaded()) return;
    const showGeo = document.getElementById('fleet-show-geo')?.checked;
    const showJobs = document.getElementById('fleet-show-jobs')?.checked;

    // Geofences
    fleetSetSource(`${FLEET_PREFIX}geo`, showGeo && fleet.geofences ? fleet.geofences : FC());
    const geoColor = ['match', ['get', 'kind'], ...Object.entries(GEO_COLORS).flat(), '#3b9eff'];
    if (!map.getLayer(`${FLEET_PREFIX}geo-fill`)) {
        map.addLayer({ id: `${FLEET_PREFIX}geo-fill`, type: 'fill', source: `${FLEET_PREFIX}geo`,
                       paint: { 'fill-color': geoColor, 'fill-opacity': 0.12 } });
        map.addLayer({ id: `${FLEET_PREFIX}geo-line`, type: 'line', source: `${FLEET_PREFIX}geo`,
                       paint: { 'line-color': geoColor, 'line-width': 2, 'line-dasharray': [3, 2] } });
        map.off('click', `${FLEET_PREFIX}geo-fill`, fleetGeofencePopup);
        map.on('click', `${FLEET_PREFIX}geo-fill`, fleetGeofencePopup);
    }

    // Trail (where the selected vehicle has been) and remaining route (where it goes next)
    const d = fleet.detail;
    fleetSetSource(`${FLEET_PREFIX}trail`, FC(d && d.trail.length > 1 ? [{ type: 'Feature',
        geometry: { type: 'LineString', coordinates: d.trail }, properties: {} }] : []));
    fleetSetSource(`${FLEET_PREFIX}ahead`, FC(d && d.remaining_route.length > 1 ? [{ type: 'Feature',
        geometry: { type: 'LineString', coordinates: d.remaining_route }, properties: {} }] : []));
    if (!map.getLayer(`${FLEET_PREFIX}trail`)) {
        map.addLayer({ id: `${FLEET_PREFIX}trail`, type: 'line', source: `${FLEET_PREFIX}trail`,
                       layout: { 'line-cap': 'round' }, paint: { 'line-color': '#8b95a7', 'line-width': 3, 'line-opacity': 0.7 } });
        map.addLayer({ id: `${FLEET_PREFIX}ahead`, type: 'line', source: `${FLEET_PREFIX}ahead`,
                       layout: { 'line-cap': 'round' }, paint: { 'line-color': '#3b9eff', 'line-width': 4 } });
    }
    if (d) map.setPaintProperty(`${FLEET_PREFIX}ahead`, 'line-color', d.color);

    // Draft plan routes (dashed, one colour per vehicle)
    const draftLines = fleet.draft?.layers.find(l => l.kind === 'line')?.geojson;
    fleetSetSource(`${FLEET_PREFIX}draft`, draftLines || FC());
    if (!map.getLayer(`${FLEET_PREFIX}draft`)) {
        map.addLayer({ id: `${FLEET_PREFIX}draft`, type: 'line', source: `${FLEET_PREFIX}draft`,
                       paint: { 'line-color': ['coalesce', ['get', 'color'], '#a855f7'], 'line-width': 3,
                                'line-dasharray': [2, 1.5] } });
    }
    fleet.draftMarkers.forEach(m => m.remove());
    fleet.draftMarkers = [];
    (fleet.visible ? fleet.draft?.layers.find(l => l.kind === 'points')?.geojson.features || [] : []).forEach(f => {
        const el = makeStopEl(f.properties.label, f.properties.color);
        el.classList.add('fleet-draft-stop');
        fleet.draftMarkers.push(new maplibregl.Marker({ element: el }).setLngLat(f.geometry.coordinates)
            .setPopup(new maplibregl.Popup({ offset: 12, closeButton: false }).setText(f.properties.title))
            .addTo(map));
    });

    // Stops, coloured by status (hidden while a draft is shown, to keep the map readable)
    fleetSetSource(`${FLEET_PREFIX}jobs`, showJobs && fleet.jobs && !fleet.draft ? fleet.jobs : FC());
    if (!map.getLayer(`${FLEET_PREFIX}jobs`)) {
        map.addLayer({ id: `${FLEET_PREFIX}jobs`, type: 'circle', source: `${FLEET_PREFIX}jobs`,
                       paint: { 'circle-radius': 5, 'circle-stroke-width': 1.5, 'circle-stroke-color': '#0e1626',
                                'circle-color': ['match', ['get', 'status'], ...Object.entries(JOB_COLORS).flat(), '#8b95a7'] } });
    }

    // Geofences, stops, trail, route and draft are visible only on the Fleet tab.
    // Hidden (not removed), so switching back is instant.
    const vis = fleet.visible ? 'visible' : 'none';
    ['geo-fill', 'geo-line', 'trail', 'ahead', 'draft', 'jobs'].forEach(id => {
        if (map.getLayer(FLEET_PREFIX + id)) map.setLayoutProperty(FLEET_PREFIX + id, 'visibility', vis);
    });
}

// Called by switchTab() when leaving the tab: keep live vehicles and any draft
// waiting for a decision; drop the selection (trail + route ahead)
window.fleetClear = function () {
    if (fleet.selected) fleetDeselect();
    fleet.visible = false;
    fleet.geoPopup?.remove();
    fleetSyncMarkers();
    fleetAddMapLayers();          // sets the fleet layers to hidden, removes draft markers
};

// Called by switchTab('fleet'): show everything again (the data stayed live meanwhile)
window.fleetShow = function () {
    fleet.visible = true;       // from now on, things may be drawn
    fleetSyncMarkers();         // put the van markers on the map
    fleetAddMapLayers();        // switch geofence, stop and route layers to "visible"
    const b = document.getElementById('fleet-tab-badge');
    b.textContent = '';  b.classList.add('hidden');   // clear the red unread-alert counter
};

// Called from restoreActiveLayers() in scripts.js after a style switch
window.fleetRestoreLayers = fleetAddMapLayers;


// -----------------------------------------------------------------------------
// 9. BOOT
// -----------------------------------------------------------------------------

window.addEventListener('load', () => {
    fleet.visible = document.getElementById('tab-fleet').classList.contains('active');
    const start = () => { fleetConnect(); fleetLoadStatic(); };
    if (state.map?.isStyleLoaded()) start(); else state.map.once('load', start);
    // Refresh "x s ago" style ages every 15 s even when no GPS arrives
    setInterval(() => {
        const now = Date.now() / 1000;
        fleet.vehicles.forEach(v => {
            if (v.ts && now - v.ts > 300 && v.status !== 'offline') { v.status = 'offline'; fleetUpdateMarker(v); }
        });
        fleetScheduleList();
        // Extend the selected vehicle's trail on the map
        if (fleet.selected) fleetLoadDetail(fleet.selected, false);
    }, 15000);
});