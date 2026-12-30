// ==========================================
// WARSZAWA MULTIMODAL GIS - JEDNOLITY KONTROLER MAPY
// ==========================================

const FILTER_RULES = {
    ddr: ['==', ['get', 'infra_type'], 'ddr'],
    lane: ['==', ['get', 'infra_type'], 'lane'],
    woonerf: ['==', ['get', 'infra_type'], 'woonerf'],
    tempo30: ['==', ['get', 'infra_type'], 'tempo30'],
};

const ICON_FIT_SVG = `
    <svg width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round">
        <polyline points="15 3 21 3 21 9"></polyline>
        <polyline points="9 21 3 21 3 15"></polyline>
        <line x1="21" y1="3" x2="14" y2="10"></line>
        <line x1="3" y1="21" x2="10" y2="14"></line>
    </svg>
`;

const ICON_CLEAR_SVG = `
    <svg width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.3" stroke-linecap="round" stroke-linejoin="round">
        <line x1="18" y1="6" x2="6" y2="18"></line>
        <line x1="6" y1="6" x2="18" y2="18"></line>
    </svg>
`;

let selectedWayId = null;
let selectedStopTag = null;
let selectedStopLabel = '';
let activeRouteKey = null;
let activeRouteData = null;
let activeRouteBounds = null;
let activeSheetRequestId = 0;
let activeDeparturesCache = [];
let activeCalendarStatus = true;
const selectedLineFilters = new Set();

// Stan trybu „Dojazd bezpośredni na Dolny Mokotów”
let mokotowRadarActive = false;
let mokotowUserCoords = null; // { lat, lon }
let mokotowLastPayload = null;
let mokotowSelectedRouteKey = null;
let mokotowSelectedTargetFilter = null;
let mokotowRequestId = 0;

// Stan śledzenia bieżącej lokalizacji użytkownika (MapLibre GeolocateControl)
let isTrackingUserLocation = false;
let trackedUserCoords = null; // { lat, lon }
let mokotowUsingManualPin = false;
let mokotowLastLiveSyncAt = 0;
let mokotowLastLiveCoords = null;
let geolocateControlRef = null;

function distanceMetersApprox(a, b) {
    if (!a || !b) return Infinity;
    const rad = Math.PI / 180;
    const dLat = (b.lat - a.lat) * 111320;
    const dLon = (b.lon - a.lon) * 111320 * Math.cos(((a.lat + b.lat) / 2) * rad);
    return Math.hypot(dLat, dLon);
}

function transportBadgeClass(transportType) {
    if (transportType === 'tram') return 'tram';
    if (transportType === 'night') return 'night';
    return 'bus';
}

function transportLineColor(transportType) {
    if (transportType === 'tram') return '#dc2626';
    if (transportType === 'night') return '#1e3a8a';
    return '#2563eb';
}

function escapeHtml(value) {
    return String(value ?? '')
        .replace(/&/g, '&amp;')
        .replace(/</g, '&lt;')
        .replace(/>/g, '&gt;')
        .replace(/"/g, '&quot;')
        .replace(/'/g, '&#39;');
}

function parsePropArray(raw) {
    if (Array.isArray(raw)) return raw;
    if (typeof raw === 'string') {
        try {
            const parsed = JSON.parse(raw);
            return Array.isArray(parsed) ? parsed : [];
        } catch {
            return [];
        }
    }
    return [];
}

function pickNearestFeature(features, lngLat) {
    if (!features || features.length === 0) return null;
    if (features.length === 1 || !lngLat) return features[0];

    let best = features[0];
    let bestDistSq = Infinity;
    for (const feat of features) {
        const coords = feat.geometry?.coordinates;
        if (!Array.isArray(coords) || coords.length < 2) continue;
        const dx = coords[0] - lngLat.lng;
        const dy = coords[1] - lngLat.lat;
        const distSq = dx * dx + dy * dy;
        if (distSq < bestDistSq) {
            bestDistSq = distSq;
            best = feat;
        }
    }
    return best;
}

function setSelectedTrack(map, wayId) {
    selectedWayId = wayId;
    if (map.getLayer('tram-tracks-selected')) {
        map.setFilter('tram-tracks-selected', [
            '==',
            ['get', 'way_id'],
            wayId ?? -1
        ]);
    }
}

function setSelectedStop(map, stopTag) {
    selectedStopTag = stopTag;
    if (map.getLayer('gtfs-stops-selected-halo')) {
        map.setFilter('gtfs-stops-selected-halo', [
            '==',
            ['get', 'stop_tag'],
            stopTag ?? '__none__'
        ]);
    }
}

function formatRouteMeta(shapeData) {
    const stopsCnt = Array.isArray(shapeData.stops) ? shapeData.stops.length : 0;
    const lenKm = shapeData.length_m ? `${(shapeData.length_m / 1000).toFixed(1)} km` : '';
    const lastOffsetMin = stopsCnt > 0
        ? Math.round((shapeData.stops[stopsCnt - 1].sched_offset_sec || 0) / 60)
        : 0;
    return [
        `${stopsCnt} przyst.`,
        lenKm,
        lastOffsetMin > 0 ? `~${lastOffsetMin} min` : ''
    ].filter(Boolean).join(' • ');
}

function fitToActiveRoute(map) {
    if (!activeRouteBounds) return;
    const sheet = document.getElementById('gtfs-stop-sheet');
    const isExpanded = sheet?.classList.contains('open') && !sheet?.classList.contains('collapsed');
    const bottomPad = isExpanded ? 280 : 100;
    map.fitBounds(activeRouteBounds, {
        padding: { top: 72, right: 48, bottom: bottomPad, left: 48 },
        maxZoom: 15,
        duration: 700,
    });
}

function updateCollapsedBarContent() {
    const badgeEl = document.getElementById('gtfs-collapsed-badge');
    const titleEl = document.getElementById('gtfs-collapsed-title');
    const subEl = document.getElementById('gtfs-collapsed-subtitle');
    if (!badgeEl || !titleEl || !subEl) return;

    if (activeRouteData) {
        const tCls = transportBadgeClass(activeRouteData.transport_type);
        badgeEl.textContent = activeRouteData.line;
        badgeEl.className = `gtfs-line-badge ${tCls}`;
        titleEl.textContent = `→ ${activeRouteData.headsign}`;
        const parts = [selectedStopLabel, formatRouteMeta(activeRouteData)].filter(Boolean);
        subEl.textContent = parts.join(' • ');
    } else {
        badgeEl.className = 'gtfs-line-badge hidden';
        badgeEl.textContent = '';
        titleEl.textContent = selectedStopLabel || 'Przystanek GTFS';
        subEl.textContent = 'Kliknij, aby rozwinąć tablicę odjazdów';
    }
}

function syncRouteBarInSheet(map) {
    const body = document.getElementById('gtfs-stop-sheet-body');
    const inlineBar = body?.querySelector('.gtfs-inline-route-bar') ?? null;

    updateCollapsedBarContent();

    if (!inlineBar) return;

    if (!activeRouteData) {
        inlineBar.classList.add('hidden');
        inlineBar.innerHTML = '';
        return;
    }

    const tCls = transportBadgeClass(activeRouteData.transport_type);
    const metaText = formatRouteMeta(activeRouteData);

    inlineBar.innerHTML = `
        <div class="gtfs-inline-route-info">
            <span class="gtfs-line-badge ${tCls}">${escapeHtml(activeRouteData.line)}</span>
            <div class="gtfs-inline-route-text">
                <div class="gtfs-inline-route-title">→ ${escapeHtml(activeRouteData.headsign)}</div>
                <div class="gtfs-inline-route-meta">${escapeHtml(metaText)}</div>
            </div>
        </div>
        <div class="gtfs-inline-route-actions">
            <button type="button" class="gtfs-icon-btn js-gtfs-inline-fit" title="Dopasuj widok do trasy" aria-label="Dopasuj widok do trasy">${ICON_FIT_SVG}</button>
            <button type="button" class="gtfs-icon-btn gtfs-icon-btn-close js-gtfs-inline-clear" title="Usuń podświetlony wariant trasy" aria-label="Usuń podświetlony wariant trasy">${ICON_CLEAR_SVG}</button>
        </div>
    `;
    inlineBar.classList.remove('hidden');

    inlineBar.querySelector('.js-gtfs-inline-fit')?.addEventListener('click', () => {
        collapseStopSheet();
        fitToActiveRoute(map);
    });
    inlineBar.querySelector('.js-gtfs-inline-clear')?.addEventListener('click', () => {
        clearHighlightedRoute(map);
    });
}

function collapseStopSheet() {
    const sheet = document.getElementById('gtfs-stop-sheet');
    if (!sheet || !sheet.classList.contains('open')) return;
    updateCollapsedBarContent();
    sheet.classList.add('collapsed');
    document.body.classList.remove('gtfs-sheet-expanded');
    document.body.classList.add('gtfs-sheet-collapsed');
}

function expandStopSheet() {
    const sheet = document.getElementById('gtfs-stop-sheet');
    if (!sheet || !sheet.classList.contains('open')) return;
    sheet.classList.remove('collapsed');
    document.body.classList.remove('gtfs-sheet-collapsed');
    document.body.classList.add('gtfs-sheet-expanded');
}

function closeStopSheet(map, clearRoute = true) {
    const sheet = document.getElementById('gtfs-stop-sheet');
    if (sheet) {
        sheet.classList.remove('open', 'collapsed');
        sheet.setAttribute('aria-hidden', 'true');
    }
    if (!mokotowRadarActive) {
        document.body.classList.remove('gtfs-sheet-open', 'gtfs-sheet-expanded', 'gtfs-sheet-collapsed');
    }
    selectedStopLabel = '';
    if (map) {
        setSelectedStop(map, null);
        if (clearRoute) {
            clearHighlightedRoute(map);
        }
    }
}

function clearHighlightedRoute(map) {
    activeRouteKey = null;
    activeRouteData = null;
    activeRouteBounds = null;

    const emptyFc = { type: 'FeatureCollection', features: [] };
    map.getSource('gtfs-selected-route')?.setData(emptyFc);
    map.getSource('gtfs-selected-route-stops')?.setData(emptyFc);

    document.querySelectorAll('.gtfs-departure-row.active').forEach(el => {
        el.classList.remove('active');
    });
    syncRouteBarInSheet(map);
}

async function highlightGtfsVariant(map, line, shapeId, clickedStopTag) {
    const routeKey = `${line}|${shapeId}`;
    if (activeRouteKey === routeKey) {
        clearHighlightedRoute(map);
        return false;
    }

    const url = `/gtfs/shapes/${encodeURIComponent(line)}/${encodeURIComponent(shapeId)}`;
    const res = await fetch(url);
    if (!res.ok) {
        throw new Error(`HTTP ${res.status}`);
    }
    const data = await res.json();

    const routeColor = transportLineColor(data.transport_type);
    const lineFc = {
        type: 'FeatureCollection',
        features: [
            {
                type: 'Feature',
                properties: {
                    line: data.line,
                    shape_id: data.shape_id,
                    transport_type: data.transport_type,
                    headsign: data.headsign,
                    color: routeColor,
                },
                geometry: data.geometry,
            },
        ],
    };

    const stopsFeatures = (data.stops || []).map((s, idx) => ({
        type: 'Feature',
        properties: {
            stop_tag: s.stop_tag,
            label: `${s.zespol_nazwa} ${s.nr_slupka}`,
            stop_sequence: s.stop_sequence,
            sched_offset_sec: s.sched_offset_sec,
            is_current: s.stop_tag === clickedStopTag,
            is_terminal: idx === 0 || idx === data.stops.length - 1,
            color: routeColor,
        },
        geometry: {
            type: 'Point',
            coordinates: [s.lon, s.lat],
        },
    }));

    map.getSource('gtfs-selected-route')?.setData(lineFc);
    map.getSource('gtfs-selected-route-stops')?.setData({
        type: 'FeatureCollection',
        features: stopsFeatures,
    });

    const bounds = new maplibregl.LngLatBounds();
    const coords = data.geometry?.coordinates || [];
    coords.forEach(c => bounds.extend(c));
    activeRouteBounds = coords.length > 0 ? bounds : null;
    activeRouteKey = routeKey;
    activeRouteData = data;

    syncRouteBarInSheet(map);
    return true;
}

function formatStopTypeLabel(transportType) {
    if (transportType === 'tram') return 'Przystanek tramwajowy';
    if (transportType === 'bus') return 'Przystanek autobusowy';
    if (transportType === 'night') return 'Przystanek linii nocnych';
    return 'Przystanek tramwajowo-autobusowy';
}

function buildStopCardHtml(props) {
    const label = escapeHtml(props.label || `${props.zespol_nazwa || ''} ${props.nr_slupka || ''}`.trim());
    const ttype = props.transport_type || 'tram';
    const tramSet = new Set(parsePropArray(props.tram_lines));
    const nightSet = new Set(parsePropArray(props.night_lines));
    const lines = parsePropArray(props.lines);

    const badgesHtml = lines.map(line => {
        let cls = 'bus';
        if (tramSet.has(line)) cls = 'tram';
        else if (nightSet.has(line) || /^N/i.test(line)) cls = 'night';
        else if (ttype === 'tram') cls = 'tram';
        return `<button type="button" class="gtfs-line-badge gtfs-line-filter-btn ${cls}" data-filter-line="${escapeHtml(line)}" aria-pressed="false" title="Filtruj odjazdy linii ${escapeHtml(line)}">${escapeHtml(line)}</button>`;
    }).join('');

    return `
        <div class="gtfs-popup-card" data-stop-tag="${escapeHtml(props.stop_tag)}">
            <div class="gtfs-popup-header">
                <div class="gtfs-popup-title-row">
                    <span class="gtfs-stop-type-dot ${escapeHtml(ttype)}"></span>
                    <h3 class="gtfs-popup-title">${label}</h3>
                </div>
                <div class="gtfs-popup-subtitle">${formatStopTypeLabel(ttype)} • kod ${escapeHtml(props.stop_tag)}</div>
                <div class="gtfs-lines-strip" role="group" aria-label="Filtruj linie">${badgesHtml}</div>
            </div>
            <div class="gtfs-inline-route-bar hidden" role="status" aria-live="polite"></div>
            <div class="gtfs-popup-section-bar">
                <span class="gtfs-section-label">Najbliższe odjazdy</span>
                <span class="gtfs-popup-clock-now">Europe/Warsaw</span>
            </div>
            <div class="gtfs-departures-list">
                <div class="gtfs-popup-state">Ładowanie planowanych odjazdów…</div>
            </div>
            <div class="gtfs-popup-footer-hint">Kliknij linię, aby filtrować • kliknij odjazd, aby zobaczyć trasę</div>
        </div>
    `;
}

function updateLineFilterButtonsUI(containerEl) {
    if (!containerEl) return;
    const hasFilter = selectedLineFilters.size > 0;
    containerEl.querySelectorAll('.gtfs-line-filter-btn').forEach(btn => {
        const line = btn.dataset.filterLine;
        const isSelected = selectedLineFilters.has(line);
        btn.classList.toggle('selected', isSelected);
        btn.classList.toggle('dimmed', hasFilter && !isSelected);
        btn.setAttribute('aria-pressed', isSelected ? 'true' : 'false');
    });

    const sectionLabel = containerEl.querySelector('.gtfs-section-label');
    if (sectionLabel) {
        sectionLabel.textContent = hasFilter
            ? `Odjazdy (${Array.from(selectedLineFilters).join(', ')})`
            : 'Najbliższe odjazdy';
    }
}

function renderDeparturesList(map, containerEl, stopTag, departures) {
    const listEl = containerEl?.querySelector('.gtfs-departures-list');
    if (!listEl) return;

    const filtered = selectedLineFilters.size > 0
        ? departures.filter(d => selectedLineFilters.has(d.line))
        : departures;

    if (filtered.length === 0) {
        let msg = 'Brak planowanych odjazdów w najbliższych 3 godzinach.';
        if (!activeCalendarStatus) {
            msg = 'Brak aktywnego rozkładu dla dzisiejszej daty (zaktualizuj paczkę GTFS).';
        } else if (selectedLineFilters.size > 0) {
            msg = `Brak odjazdów wybranych linii (${Array.from(selectedLineFilters).join(', ')}) w najbliższych 3 godzinach.`;
        }
        listEl.innerHTML = `<div class="gtfs-popup-state">${escapeHtml(msg)}</div>`;
        return;
    }

    listEl.innerHTML = filtered.map(dep => {
        const tCls = transportBadgeClass(dep.transport_type);
        const isImminent = dep.in_minutes <= 2;
        const etaText = dep.in_minutes <= 0 ? 'Teraz' : `za ${dep.in_minutes} min`;
        const isActive = activeRouteKey === `${dep.line}|${dep.shape_id}`;

        return `
            <button
                type="button"
                class="gtfs-departure-row ${tCls}${isActive ? ' active' : ''}"
                data-line="${escapeHtml(dep.line)}"
                data-shape-id="${escapeHtml(dep.shape_id)}"
            >
                <div class="gtfs-dep-left">
                    <span class="gtfs-line-badge ${tCls}">${escapeHtml(dep.line)}</span>
                    <div style="min-width: 0;">
                        <div class="gtfs-dep-headsign">${escapeHtml(dep.headsign)}</div>
                    </div>
                </div>
                <div class="gtfs-dep-right">
                    <div class="gtfs-dep-eta${isImminent ? ' imminent' : ''}">${etaText}</div>
                    <div class="gtfs-dep-clock">(${escapeHtml(dep.planned_time)})</div>
                </div>
            </button>
        `;
    }).join('');

    listEl.querySelectorAll('.gtfs-departure-row').forEach(btn => {
        btn.addEventListener('click', async () => {
            const line = btn.dataset.line;
            const shapeId = btn.dataset.shapeId;
            try {
                const isShown = await highlightGtfsVariant(map, line, shapeId, stopTag);
                listEl.querySelectorAll('.gtfs-departure-row.active').forEach(el => {
                    el.classList.remove('active');
                });
                if (isShown) {
                    btn.classList.add('active');
                    collapseStopSheet();
                }
            } catch (err) {
                console.error('[GTFS] Błąd pobierania trasy wariantu:', err);
            }
        });
    });
}

async function fetchStopDepartures(map, containerEl, stopTag, requestId) {
    try {
        const params = new URLSearchParams({ limit: '12' });
        if (selectedLineFilters.size > 0) {
            params.set('lines', Array.from(selectedLineFilters).join(','));
        }
        const res = await fetch(`/gtfs/stops/${encodeURIComponent(stopTag)}/departures?${params.toString()}`);
        if (!res.ok) throw new Error(`HTTP ${res.status}`);
        const data = await res.json();

        if (requestId !== activeSheetRequestId || !containerEl || !containerEl.isConnected) return;

        const clockEl = containerEl.querySelector('.gtfs-popup-clock-now');
        if (clockEl && data.current_time) {
            clockEl.textContent = `Stan na ${data.current_time.slice(0, 5)}`;
        }

        activeCalendarStatus = data.calendar_active !== false;
        const departures = data.departures || [];
        if (selectedLineFilters.size === 0) {
            activeDeparturesCache = departures;
        }
        renderDeparturesList(map, containerEl, stopTag, departures);
    } catch (err) {
        if (requestId !== activeSheetRequestId) return;
        const listEl = containerEl?.querySelector('.gtfs-departures-list');
        if (listEl) {
            listEl.innerHTML = '<div class="gtfs-popup-state">Nie udało się pobrać odjazdów.</div>';
        }
        console.error('[GTFS] Błąd pobierania odjazdów:', err);
    }
}

function bindLineFilterHandlers(map, containerEl, stopTag) {
    if (!containerEl) return;
    containerEl.querySelectorAll('.gtfs-line-filter-btn').forEach(btn => {
        btn.addEventListener('click', () => {
            const line = btn.dataset.filterLine;
            if (!line) return;
            if (selectedLineFilters.has(line)) {
                selectedLineFilters.delete(line);
            } else {
                selectedLineFilters.add(line);
            }
            updateLineFilterButtonsUI(containerEl);

            renderDeparturesList(map, containerEl, stopTag, activeDeparturesCache);
            const nextReqId = ++activeSheetRequestId;
            fetchStopDepartures(map, containerEl, stopTag, nextReqId);
        });
    });
}

async function openGtfsStopCard(map, feature) {
    const props = feature.properties;
    const stopTag = props.stop_tag;
    const requestId = ++activeSheetRequestId;

    selectedLineFilters.clear();
    activeDeparturesCache = [];
    activeCalendarStatus = true;
    selectedStopLabel = props.label || `${props.zespol_nazwa || ''} ${props.nr_slupka || ''}`.trim();

    setSelectedTrack(map, null);
    setSelectedStop(map, stopTag);
    document.getElementById('legend')?.classList.remove('active');

    const sheet = document.getElementById('gtfs-stop-sheet');
    const body = document.getElementById('gtfs-stop-sheet-body');
    if (!sheet || !body) return;

    body.innerHTML = buildStopCardHtml(props);
    sheet.classList.add('open');
    sheet.classList.remove('collapsed');
    sheet.setAttribute('aria-hidden', 'false');
    document.body.classList.add('gtfs-sheet-open', 'gtfs-sheet-expanded');
    document.body.classList.remove('gtfs-sheet-collapsed');

    bindLineFilterHandlers(map, body, stopTag);
    syncRouteBarInSheet(map);
    await fetchStopDepartures(map, body, stopTag, requestId);
}

// ==========================================
// RADAR DOJAZDU: DOLNY MOKOTÓW (WARNEŃSKA / TOR STEGNY / MANGALIA)
// ==========================================

function setBackgroundLayersDimmed(map, dimmed) {
    if (!map) return;
    if (map.getLayer('cycleways-lines')) {
        map.setPaintProperty('cycleways-lines', 'line-opacity', dimmed ? 0.22 : 0.75);
    }
    if (map.getLayer('tram-tracks')) {
        map.setPaintProperty('tram-tracks', 'line-opacity', dimmed ? 0.24 : 0.95);
    }
    if (map.getLayer('tram-tracks-selected')) {
        map.setPaintProperty('tram-tracks-selected', 'line-opacity', dimmed ? 0.24 : 0.95);
    }
    if (map.getLayer('gtfs-stops-circle')) {
        map.setPaintProperty('gtfs-stops-circle', 'circle-opacity', dimmed ? 0.25 : 0.95);
        map.setPaintProperty('gtfs-stops-circle', 'circle-stroke-opacity', dimmed ? 0.25 : 1);
    }
    if (map.getLayer('gtfs-stops-label')) {
        map.setPaintProperty('gtfs-stops-label', 'text-opacity', dimmed ? 0.25 : 1);
    }
}

function clearMokotowMapLayers(map) {
    const emptyFc = { type: 'FeatureCollection', features: [] };
    map.getSource('mokotow-user-to-stop')?.setData(emptyFc);
    map.getSource('mokotow-user-point')?.setData(emptyFc);
    map.getSource('mokotow-routes')?.setData(emptyFc);
    map.getSource('mokotow-entry-stops')?.setData(emptyFc);
    map.getSource('mokotow-target-hubs')?.setData(emptyFc);
    if (map.getLayer('mokotow-routes-selected-casing')) {
        map.setFilter('mokotow-routes-selected-casing', ['==', ['get', 'route_key'], '__none__']);
    }
    if (map.getLayer('mokotow-routes-selected-line')) {
        map.setFilter('mokotow-routes-selected-line', ['==', ['get', 'route_key'], '__none__']);
    }
}

function updateMokotowCollapsedBar() {
    const badge = document.getElementById('mokotow-collapsed-badge');
    const title = document.getElementById('mokotow-collapsed-title');
    const sub = document.getElementById('mokotow-collapsed-subtitle');
    if (!badge || !title || !sub) return;

    const activeConn = mokotowSelectedRouteKey && mokotowLastPayload
        ? (mokotowLastPayload.connections || []).find(c => c.route_key === mokotowSelectedRouteKey)
        : null;

    if (mokotowLastPayload?.at_destination && mokotowLastPayload?.destination_info) {
        badge.className = 'gtfs-line-badge hidden';
        badge.textContent = '';
        title.textContent = `Jesteś już w domu (${mokotowLastPayload.destination_info.nearest_zespol})`;
        sub.textContent = `Tylko ${mokotowLastPayload.destination_info.distance_m} m do przystanku`;
        return;
    }

    if (activeConn) {
        const tCls = transportBadgeClass(activeConn.transport_type);
        badge.textContent = activeConn.line;
        badge.className = `gtfs-line-badge ${tCls}`;
        title.textContent = `${activeConn.start_label} → ${activeConn.target_zespol}`;
        const eta = activeConn.in_minutes <= 0 ? 'Teraz' : `za ${activeConn.in_minutes} min`;
        sub.textContent = `Odjazd ${eta} (${activeConn.planned_time}) • jazda ${Math.round(activeConn.travel_time_min)} min`;
    } else if (mokotowLastPayload) {
        badge.className = 'gtfs-line-badge hidden';
        badge.textContent = '';
        const s = mokotowLastPayload.summary || {};
        const selStops = s.selected_stops || [];
        if (selStops.length >= 2) {
            title.textContent = `${selStops[0].stop_label} + ${selStops[1].stop_label} (${s.departures_per_hour || 0}/h)`;
        } else {
            title.textContent = s.nearest_stop_label
                ? `${s.nearest_stop_label} (${s.nearest_stop_dist_m} m • ${s.departures_per_hour || 0}/h)`
                : 'Brak odjazdów w ciągu godziny';
        }
        sub.textContent = 'Kliknij, aby rozwinąć lub wskaż inny punkt na mapie';
    } else {
        badge.className = 'gtfs-line-badge hidden';
        badge.textContent = '';
        title.textContent = 'Dojazd na Dolny Mokotów';
        sub.textContent = 'Kliknij, aby rozwinąć panel radaru';
    }
}

function collapseMokotowSheet() {
    const sheet = document.getElementById('mokotow-radar-sheet');
    if (!sheet || !sheet.classList.contains('open')) return;
    updateMokotowCollapsedBar();
    sheet.classList.add('collapsed');
}

function expandMokotowSheet() {
    const sheet = document.getElementById('mokotow-radar-sheet');
    if (!sheet || !sheet.classList.contains('open')) return;
    sheet.classList.remove('collapsed');
}

function setMokotowSelectedRoute(map, routeKey) {
    mokotowSelectedRouteKey = routeKey;
    const filterKey = routeKey ?? '__none__';
    if (map.getLayer('mokotow-routes-selected-casing')) {
        map.setFilter('mokotow-routes-selected-casing', ['==', ['get', 'route_key'], filterKey]);
    }
    if (map.getLayer('mokotow-routes-selected-line')) {
        map.setFilter('mokotow-routes-selected-line', ['==', ['get', 'route_key'], filterKey]);
    }

    const activeBar = document.getElementById('mokotow-active-bar');
    const conn = routeKey && mokotowLastPayload
        ? (mokotowLastPayload.connections || []).find(c => c.route_key === routeKey)
        : null;

    if (!activeBar) return;
    if (!conn) {
        activeBar.classList.add('hidden');
        activeBar.innerHTML = '';
        document.querySelectorAll('.mokotow-conn-row.active').forEach(el => el.classList.remove('active'));
        updateMokotowCollapsedBar();
        return;
    }

    const tCls = transportBadgeClass(conn.transport_type);
    activeBar.innerHTML = `
        <div class="gtfs-inline-route-info">
            <span class="gtfs-line-badge ${tCls}">${escapeHtml(conn.line)}</span>
            <div class="gtfs-inline-route-text">
                <div class="gtfs-inline-route-title">${escapeHtml(conn.start_label)} → ${escapeHtml(conn.target_zespol)}</div>
                <div class="gtfs-inline-route-meta">Czas jazdy ${Math.round(conn.travel_time_min)} min • ${conn.intermediate_stops_count} przyst. pośrednich</div>
            </div>
        </div>
        <div class="gtfs-inline-route-actions">
            <button type="button" class="gtfs-icon-btn js-mokotow-fit-selected" title="Dopasuj do wybranej trasy" aria-label="Dopasuj do wybranej trasy">${ICON_FIT_SVG}</button>
            <button type="button" class="gtfs-icon-btn gtfs-icon-btn-close js-mokotow-clear-selected" title="Wyczyść podświetlenie tej trasy" aria-label="Wyczyść podświetlenie tej trasy">${ICON_CLEAR_SVG}</button>
        </div>
    `;
    activeBar.classList.remove('hidden');

    activeBar.querySelector('.js-mokotow-fit-selected')?.addEventListener('click', () => {
        fitMokotowRouteFeature(map, routeKey);
        collapseMokotowSheet();
    });
    activeBar.querySelector('.js-mokotow-clear-selected')?.addEventListener('click', () => {
        setMokotowSelectedRoute(map, null);
    });
    updateMokotowCollapsedBar();
}

function fitMokotowRouteFeature(map, routeKey) {
    if (!mokotowLastPayload?.routes?.features) return;
    const feat = mokotowLastPayload.routes.features.find(f => f.properties?.route_key === routeKey);
    const coords = feat?.geometry?.coordinates || [];
    if (coords.length === 0) return;

    const bounds = new maplibregl.LngLatBounds();
    coords.forEach(c => bounds.extend(c));
    map.fitBounds(bounds, {
        padding: { top: 72, right: 48, bottom: 110, left: 48 },
        maxZoom: 15,
        duration: 700,
    });
}

function renderMokotowConnections(map) {
    const listEl = document.getElementById('mokotow-connections-list');
    const secLabel = document.getElementById('mokotow-section-label');
    if (!listEl || !mokotowLastPayload) return;

    if (mokotowLastPayload.at_destination && mokotowLastPayload.destination_info) {
        const info = mokotowLastPayload.destination_info;
        if (secLabel) {
            secLabel.textContent = `Strefa docelowa • ${info.nearest_zespol}`;
        }
        listEl.innerHTML = `
            <div class="mokotow-home-card" role="status">
                <span class="mokotow-home-icon" aria-hidden="true">
                    <svg width="20" height="20" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round">
                        <path d="M3 10.5L12 3l9 7.5"></path>
                        <path d="M5 9.5V20a1 1 0 0 0 1 1h12a1 1 0 0 0 1-1V9.5"></path>
                        <path d="M9 21V13h6v8"></path>
                    </svg>
                </span>
                <div>
                    <div class="mokotow-home-title">${escapeHtml(info.message)}</div>
                    <div class="mokotow-home-sub">
                        Najbliższy słupek: <b>${escapeHtml(info.nearest_stop_label)}</b> (${info.distance_m} m).
                        Kliknij inny punkt Warszawy, aby sprawdzić powrót na Dolny Mokotów.
                    </div>
                </div>
            </div>
        `;
        return;
    }

    const allConns = mokotowLastPayload.connections || [];
    const filtered = mokotowSelectedTargetFilter
        ? allConns.filter(c => (c.targets || [c.target_zespol]).includes(mokotowSelectedTargetFilter))
        : allConns;

    if (secLabel) {
        secLabel.textContent = mokotowSelectedTargetFilter
            ? `Połączenia → ${mokotowSelectedTargetFilter} (${filtered.length})`
            : `Bezpośrednie połączenia (${filtered.length})`;
    }

    if (filtered.length === 0) {
        const msg = allConns.length === 0
            ? 'Brak bezpośrednich odjazdów na Dolny Mokotów w promieniu 1,5 km w najbliższej godzinie.'
            : `Brak połączeń do węzła ${mokotowSelectedTargetFilter} w najbliższej godzinie.`;
        listEl.innerHTML = `<div class="gtfs-popup-state">${escapeHtml(msg)}</div>`;
        return;
    }

    listEl.innerHTML = filtered.map((c, idx) => {
        const tCls = transportBadgeClass(c.transport_type);
        const isImminent = c.in_minutes <= 2;
        const etaText = c.in_minutes <= 0 ? 'Teraz' : `za ${c.in_minutes} min`;
        const isActive = mokotowSelectedRouteKey === c.route_key;
        const isBest = idx === 0 && !mokotowSelectedTargetFilter && c.is_recommended;
        const rideMin = Math.round(c.travel_time_min);

        return `
            <button
                type="button"
                class="mokotow-conn-row${isActive ? ' active' : ''}${isBest ? ' recommended' : ''}"
                data-route-key="${escapeHtml(c.route_key)}"
            >
                <div class="mokotow-conn-left">
                    <span class="gtfs-line-badge ${tCls}">${escapeHtml(c.line)}</span>
                    <div class="mokotow-conn-main">
                        <div class="mokotow-conn-route">
                            ${escapeHtml(c.start_label)}
                            <span class="mokotow-conn-arrow">→</span>
                            ${escapeHtml(c.target_zespol)}
                        </div>
                        <div class="mokotow-conn-meta-row">
                            <span class="mokotow-meta-dist">${c.walk_dist_m} m</span>
                            <span class="mokotow-meta-sep">•</span>
                            <span class="mokotow-meta-eta${isImminent ? ' imminent' : ''}">${etaText}</span>
                            <span class="mokotow-meta-clock">(${escapeHtml(c.planned_time)})</span>
                            <span class="mokotow-meta-sep">•</span>
                            <span>${c.intermediate_stops_count} przyst.</span>
                        </div>
                    </div>
                </div>
                <div class="mokotow-conn-right">
                    <div class="mokotow-conn-duration">${rideMin} min</div>
                    <div class="mokotow-conn-arrival">→ ${escapeHtml(c.estimated_arrival_time)}</div>
                </div>
            </button>
        `;
    }).join('');

    listEl.querySelectorAll('.mokotow-conn-row').forEach(btn => {
        btn.addEventListener('click', () => {
            const rkey = btn.dataset.routeKey;
            if (mokotowSelectedRouteKey === rkey) {
                setMokotowSelectedRoute(map, null);
                return;
            }
            listEl.querySelectorAll('.mokotow-conn-row.active').forEach(el => el.classList.remove('active'));
            btn.classList.add('active');
            setMokotowSelectedRoute(map, rkey);
            fitMokotowRouteFeature(map, rkey);
            collapseMokotowSheet();
        });
    });
}

function updateMokotowTargetChips(reachableTargets) {
    const reachableSet = new Set(reachableTargets || []);
    document.querySelectorAll('.mokotow-target-chip').forEach(btn => {
        const target = btn.dataset.target;
        const isReachable = reachableSet.has(target);
        const isSelected = mokotowSelectedTargetFilter === target;
        btn.classList.toggle('reachable', isReachable);
        btn.classList.toggle('selected', isSelected);
        btn.setAttribute('aria-pressed', isSelected ? 'true' : 'false');
    });
}

async function queryMokotowRadar(map, lat, lon, fitOverview = true) {
    mokotowUserCoords = { lat, lon };
    const reqId = ++mokotowRequestId;
    setMokotowSelectedRoute(map, null);

    const statusEl = document.getElementById('mokotow-status-text');
    const listEl = document.getElementById('mokotow-connections-list');
    if (statusEl) {
        statusEl.textContent = `Szukam najbliższego przystanku (${lat.toFixed(4)}, ${lon.toFixed(4)})…`;
    }
    if (listEl) {
        listEl.innerHTML = '<div class="gtfs-popup-state">Wyszukiwanie najbliższego bezpośredniego połączenia…</div>';
    }

    map.getSource('mokotow-user-point')?.setData({
        type: 'FeatureCollection',
        features: [{
            type: 'Feature',
            geometry: { type: 'Point', coordinates: [lon, lat] },
            properties: { label: 'Twoja pozycja' },
        }],
    });

    try {
        const params = new URLSearchParams({
            lat: lat.toFixed(6),
            lon: lon.toFixed(6),
            limit: '30',
        });
        const res = await fetch(`/gtfs/direct-to-mokotow?${params.toString()}`);
        if (!res.ok) throw new Error(`HTTP ${res.status}`);
        const data = await res.json();
        if (reqId !== mokotowRequestId || !mokotowRadarActive) return;

        mokotowLastPayload = data;

        // Zasilenie warstw mapy (przerywane linie od pozycji do najbliższego słupka każdego wybranego zespołu)
        const entryFeatures = data.entry_stops?.features || [];
        const connectorFeatures = [];
        if (!data.at_destination && entryFeatures.length > 0) {
            const seenZespoly = new Set();
            for (const f of entryFeatures) {
                const zid = f.properties?.zespol_id || f.properties?.stop_tag;
                if (seenZespoly.has(zid)) continue;
                seenZespoly.add(zid);
                connectorFeatures.push({
                    type: 'Feature',
                    geometry: {
                        type: 'LineString',
                        coordinates: [[lon, lat], f.geometry.coordinates],
                    },
                    properties: { zespol_id: zid },
                });
            }
        }
        map.getSource('mokotow-user-to-stop')?.setData({ type: 'FeatureCollection', features: connectorFeatures });
        map.getSource('mokotow-routes')?.setData(data.routes || { type: 'FeatureCollection', features: [] });
        map.getSource('mokotow-entry-stops')?.setData(data.entry_stops || { type: 'FeatureCollection', features: [] });
        map.getSource('mokotow-target-hubs')?.setData(data.target_hubs || { type: 'FeatureCollection', features: [] });

        const clockEl = document.getElementById('mokotow-clock-label');
        if (clockEl && data.query?.current_time) {
            clockEl.textContent = `Stan na ${data.query.current_time.slice(0, 5)}`;
        }
        if (statusEl) {
            if (data.at_destination && data.destination_info) {
                statusEl.textContent = `Strefa domu (${data.destination_info.nearest_zespol}: ${data.destination_info.distance_m} m)`;
            } else {
                const s = data.summary || {};
                const selStops = s.selected_stops || [];
                if (selStops.length >= 2) {
                    const parts = selStops.map(st => `${st.stop_label} (${st.dist_m} m • ${st.departures_per_hour}/h)`);
                    statusEl.textContent = `2 korytarze: ${parts.join(' + ')}`;
                } else if (s.nearest_stop_label) {
                    const freq = s.departures_per_hour || 0;
                    const freqTxt = freq === 1 ? '1 kurs/h' : (freq >= 2 && freq <= 4 ? `${freq} kursy/h` : `${freq} kursów/h`);
                    const skipped = s.closer_stop_skipped;
                    statusEl.textContent = skipped
                        ? `${s.nearest_stop_label} (${s.nearest_stop_dist_m} m • ${freqTxt}) — częstsze kursy niż ${skipped.zespol_nazwa} (${skipped.dist_m} m • ${skipped.departures_per_hour}/h)`
                        : `Przystanek: ${s.nearest_stop_label} (${s.nearest_stop_dist_m} m • ${freqTxt})`;
                } else {
                    statusEl.textContent = 'Brak aktywnych połączeń w promieniu 1,5 km';
                }
            }
        }

        updateMokotowTargetChips(data.summary?.reachable_targets || []);
        if (!data.at_destination && data.connections && data.connections.length > 0) {
            setMokotowSelectedRoute(map, data.connections[0].route_key);
        }
        renderMokotowConnections(map);
        updateMokotowCollapsedBar();
        expandMokotowSheet();

        if (fitOverview) {
            const bounds = new maplibregl.LngLatBounds();
            bounds.extend([lon, lat]);
            if (data.at_destination) {
                (data.target_hubs?.features || [])
                    .filter(f => f.properties?.is_home)
                    .forEach(f => {
                        if (f.geometry?.coordinates) bounds.extend(f.geometry.coordinates);
                    });
            } else {
                (data.target_hubs?.features || []).forEach(f => {
                    if (f.geometry?.coordinates) bounds.extend(f.geometry.coordinates);
                });
                entryFeatures.forEach(f => {
                    if (f.geometry?.coordinates) bounds.extend(f.geometry.coordinates);
                });
            }
            if (!bounds.isEmpty()) {
                map.fitBounds(bounds, {
                    padding: { top: 80, right: 60, bottom: 260, left: 60 },
                    maxZoom: data.at_destination ? 16 : 14.5,
                    duration: 750,
                });
            }
        }
    } catch (err) {
        if (reqId !== mokotowRequestId) return;
        console.error('[MOKOTOW] Błąd zapytania /gtfs/direct-to-mokotow:', err);
        if (statusEl) statusEl.textContent = 'Błąd połączenia z API GTFS.';
        if (listEl) listEl.innerHTML = '<div class="gtfs-popup-state">Nie udało się pobrać połączeń.</div>';
    }
}

function openMokotowRadarMode(map) {
    mokotowRadarActive = true;
    closeStopSheet(map, true);
    document.getElementById('legend')?.classList.remove('active');

    const btn = document.getElementById('btn-mokotow-radar');
    btn?.classList.add('active');
    btn?.setAttribute('aria-pressed', 'true');

    const sheet = document.getElementById('mokotow-radar-sheet');
    if (sheet) {
        sheet.classList.add('open');
        sheet.classList.remove('collapsed');
        sheet.setAttribute('aria-hidden', 'false');
    }
    document.body.classList.add('gtfs-sheet-open');
    setBackgroundLayersDimmed(map, true);
    map.getCanvas().style.cursor = 'crosshair';

    // Jeśli śledzenie lokalizacji jest włączone, od razu ustaw promień od bieżącej pozycji i szukaj tras
    if (isTrackingUserLocation && trackedUserCoords) {
        mokotowUsingManualPin = false;
        mokotowLastLiveCoords = { ...trackedUserCoords };
        mokotowLastLiveSyncAt = Date.now();
        queryMokotowRadar(map, trackedUserCoords.lat, trackedUserCoords.lon, true);
    } else if (isTrackingUserLocation) {
        mokotowUsingManualPin = false;
        const statusEl = document.getElementById('mokotow-status-text');
        if (statusEl) statusEl.textContent = 'Oczekiwanie na bieżącą pozycję GPS…';
    } else if (mokotowUserCoords) {
        queryMokotowRadar(map, mokotowUserCoords.lat, mokotowUserCoords.lon, false);
    }
}

function closeMokotowRadarMode(map) {
    mokotowRadarActive = false;
    mokotowUsingManualPin = false;
    mokotowSelectedRouteKey = null;
    mokotowSelectedTargetFilter = null;
    mokotowLastPayload = null;
    mokotowLastLiveCoords = null;
    mokotowLastLiveSyncAt = 0;
    mokotowRequestId++;

    const btn = document.getElementById('btn-mokotow-radar');
    btn?.classList.remove('active');
    btn?.setAttribute('aria-pressed', 'false');

    const sheet = document.getElementById('mokotow-radar-sheet');
    if (sheet) {
        sheet.classList.remove('open', 'collapsed');
        sheet.setAttribute('aria-hidden', 'true');
    }
    document.body.classList.remove('gtfs-sheet-open');
    setBackgroundLayersDimmed(map, false);
    map.getCanvas().style.cursor = '';

    clearMokotowMapLayers(map);
    updateMokotowTargetChips([]);
    const activeBar = document.getElementById('mokotow-active-bar');
    if (activeBar) {
        activeBar.classList.add('hidden');
        activeBar.innerHTML = '';
    }
}

function setupMokotowRadarLayers(map) {
    const emptyFc = { type: 'FeatureCollection', features: [] };
    map.addSource('mokotow-user-to-stop', { type: 'geojson', data: emptyFc });
    map.addSource('mokotow-user-point', { type: 'geojson', data: emptyFc });
    map.addSource('mokotow-routes', { type: 'geojson', data: emptyFc });
    map.addSource('mokotow-entry-stops', { type: 'geojson', data: emptyFc });
    map.addSource('mokotow-target-hubs', { type: 'geojson', data: emptyFc });

    // Przerywana linia wskazująca kierunek do najbliższego przystanku
    map.addLayer({
        id: 'mokotow-user-to-stop-line',
        type: 'line',
        source: 'mokotow-user-to-stop',
        layout: { 'line-join': 'round', 'line-cap': 'round' },
        paint: {
            'line-color': '#0284c7',
            'line-width': 2.5,
            'line-dasharray': [2, 2.5],
            'line-opacity': 0.85,
        },
    });

    // Graf przyciętych bezpośrednich tras na Dolny Mokotów (delikatniejsze tło dla podświetlonej nitki #1)
    map.addLayer({
        id: 'mokotow-routes-casing',
        type: 'line',
        source: 'mokotow-routes',
        layout: { 'line-join': 'round', 'line-cap': 'round' },
        paint: {
            'line-color': '#ffffff',
            'line-width': 5.5,
            'line-opacity': 0.5,
        },
    });
    map.addLayer({
        id: 'mokotow-routes-line',
        type: 'line',
        source: 'mokotow-routes',
        layout: { 'line-join': 'round', 'line-cap': 'round' },
        paint: {
            'line-color': [
                'match', ['get', 'transport_type'],
                'tram', '#dc2626',
                'bus', '#2563eb',
                'night', '#1e3a8a',
                '#059669'
            ],
            'line-width': 3.0,
            'line-opacity': 0.42,
        },
    });

    // Podświetlenie konkretnego klikniętego połączenia z listy
    map.addLayer({
        id: 'mokotow-routes-selected-casing',
        type: 'line',
        source: 'mokotow-routes',
        filter: ['==', ['get', 'route_key'], '__none__'],
        layout: { 'line-join': 'round', 'line-cap': 'round' },
        paint: {
            'line-color': '#fef08a',
            'line-width': 11,
            'line-opacity': 0.95,
        },
    });
    map.addLayer({
        id: 'mokotow-routes-selected-line',
        type: 'line',
        source: 'mokotow-routes',
        filter: ['==', ['get', 'route_key'], '__none__'],
        layout: { 'line-join': 'round', 'line-cap': 'round' },
        paint: {
            'line-color': [
                'match', ['get', 'transport_type'],
                'tram', '#b91c1c',
                'bus', '#1d4ed8',
                'night', '#1e3a8a',
                '#059669'
            ],
            'line-width': 5.5,
            'line-opacity': 1,
        },
    });

    // Pasujące przystanki wejściowe w promieniu
    map.addLayer({
        id: 'mokotow-entry-stops-circle',
        type: 'circle',
        source: 'mokotow-entry-stops',
        paint: {
            'circle-radius': 6.5,
            'circle-color': '#ffffff',
            'circle-stroke-width': 3,
            'circle-stroke-color': [
                'match', ['get', 'transport_type'],
                'tram', '#dc2626',
                'bus', '#2563eb',
                'night', '#1e3a8a',
                'mixed', '#7c3aed',
                '#0284c7'
            ],
        },
    });
    map.addLayer({
        id: 'mokotow-entry-stops-label',
        type: 'symbol',
        source: 'mokotow-entry-stops',
        minzoom: 12.5,
        layout: {
            'text-field': ['get', 'label'],
            'text-size': 11,
            'text-offset': [0, 1.25],
            'text-anchor': 'top',
            'text-allow-overlap': false,
        },
        paint: {
            'text-color': '#0f172a',
            'text-halo-color': '#ffffff',
            'text-halo-width': 1.8,
        },
    });

    // 5 docelowych węzłów: Warneńska, Tor Stegny, Mangalia, Czarnomorska, Stegny
    map.addLayer({
        id: 'mokotow-target-hubs-halo',
        type: 'circle',
        source: 'mokotow-target-hubs',
        paint: {
            'circle-radius': [
                'case',
                ['==', ['get', 'is_home'], true], 22,
                ['==', ['get', 'reachable'], true], 16,
                11
            ],
            'circle-color': [
                'case',
                ['==', ['get', 'is_home'], true], '#10b981',
                ['==', ['get', 'reachable'], true], '#10b981',
                '#94a3b8'
            ],
            'circle-opacity': [
                'case', ['==', ['get', 'is_home'], true], 0.4, 0.28
            ],
        },
    });
    map.addLayer({
        id: 'mokotow-target-hubs-circle',
        type: 'circle',
        source: 'mokotow-target-hubs',
        paint: {
            'circle-radius': [
                'case', ['==', ['get', 'is_home'], true], 10.5, 8.5
            ],
            'circle-color': [
                'case',
                ['==', ['get', 'is_home'], true], '#10b981',
                ['==', ['get', 'reachable'], true], '#059669',
                '#64748b'
            ],
            'circle-stroke-width': 2.5,
            'circle-stroke-color': '#ffffff',
        },
    });
    map.addLayer({
        id: 'mokotow-target-hubs-label',
        type: 'symbol',
        source: 'mokotow-target-hubs',
        layout: {
            'text-field': ['get', 'nazwa'],
            'text-size': 12.5,
            'text-offset': [0, -1.4],
            'text-anchor': 'bottom',
            'text-allow-overlap': true,
        },
        paint: {
            'text-color': '#064e3b',
            'text-halo-color': '#ffffff',
            'text-halo-width': 2.2,
        },
    });

    // Punkt pozycji użytkownika (GPS lub kliknięty na mapie)
    map.addLayer({
        id: 'mokotow-user-point-halo',
        type: 'circle',
        source: 'mokotow-user-point',
        paint: {
            'circle-radius': 14,
            'circle-color': '#0284c7',
            'circle-opacity': 0.24,
        },
    });
    map.addLayer({
        id: 'mokotow-user-point-dot',
        type: 'circle',
        source: 'mokotow-user-point',
        paint: {
            'circle-radius': 6.5,
            'circle-color': '#0284c7',
            'circle-stroke-width': 2.5,
            'circle-stroke-color': '#ffffff',
        },
    });
}

function setupLayers(map) {
    // A. Ścieżki rowerowe
    map.addSource('safe-cycleways', { type: 'geojson', data: '/network/safe-cycleways' });
    map.addLayer({
        id: 'cycleways-lines',
        type: 'line',
        source: 'safe-cycleways',
        layout: { 'line-join': 'round', 'line-cap': 'round' },
        paint: {
            'line-color': [
                'match', ['get', 'infra_type'],
                'ddr', '#27ae60',
                'lane', '#f39c12',
                'woonerf', '#2980b9',
                'tempo30', '#3498db',
                '#3498db'
            ],
            'line-width': 2.5,
            'line-opacity': 0.75,
        },
    });

    // B. Torowiska tramwajowe
    map.addSource('tram-network', { type: 'geojson', data: '/network/tram' });

    map.addLayer({
        id: 'tram-tracks-selected',
        type: 'line',
        source: 'tram-network',
        filter: ['==', ['get', 'way_id'], -1],
        layout: { 'line-join': 'round', 'line-cap': 'round' },
        paint: {
            'line-color': '#00e5ff',
            'line-width': 7.5,
            'line-opacity': 0.95,
        },
    });

    map.addLayer({
        id: 'tram-tracks',
        type: 'line',
        source: 'tram-network',
        layout: { 'line-join': 'round', 'line-cap': 'round' },
        paint: {
            'line-color': [
                'case',
                ['==', ['get', 'maxspeed_kmh'], null],
                '#000000',
                [
                    'step',
                    ['to-number', ['get', 'maxspeed_kmh']],
                    '#720404',
                    25, '#b6520b',
                    40, '#9a9503',
                    50, '#1f6037',
                    60, '#611268'
                ]
            ],
            'line-width': 3.2,
            'line-opacity': 0.95,
        },
    });

    // C. Podświetlenie wybranego wariantu trasy GTFS (widoczne niezależnie od zoomu)
    const emptyFc = { type: 'FeatureCollection', features: [] };
    map.addSource('gtfs-selected-route', { type: 'geojson', data: emptyFc });
    map.addSource('gtfs-selected-route-stops', { type: 'geojson', data: emptyFc });

    map.addLayer({
        id: 'gtfs-route-casing',
        type: 'line',
        source: 'gtfs-selected-route',
        layout: { 'line-join': 'round', 'line-cap': 'round' },
        paint: {
            'line-color': '#ffffff',
            'line-width': 9,
            'line-opacity': 0.92,
        },
    });

    map.addLayer({
        id: 'gtfs-route-line',
        type: 'line',
        source: 'gtfs-selected-route',
        layout: { 'line-join': 'round', 'line-cap': 'round' },
        paint: {
            'line-color': ['coalesce', ['get', 'color'], '#2563eb'],
            'line-width': 4.8,
            'line-opacity': 0.95,
        },
    });

    map.addLayer({
        id: 'gtfs-active-route-stops',
        type: 'circle',
        source: 'gtfs-selected-route-stops',
        paint: {
            'circle-radius': [
                'case',
                ['==', ['get', 'is_current'], true], 7,
                ['==', ['get', 'is_terminal'], true], 5.5,
                4
            ],
            'circle-color': '#ffffff',
            'circle-stroke-width': [
                'case',
                ['==', ['get', 'is_current'], true], 3,
                2.2
            ],
            'circle-stroke-color': ['coalesce', ['get', 'color'], '#2563eb'],
        },
    });

    // D. Słupki przystankowe GTFS (minzoom 13.5 / 14.5 + niewidoczna strefa dotykowa 18 px)
    map.addSource('gtfs-stops', { type: 'geojson', data: '/gtfs/stops' });

    map.addLayer({
        id: 'gtfs-stops-selected-halo',
        type: 'circle',
        source: 'gtfs-stops',
        filter: ['==', ['get', 'stop_tag'], '__none__'],
        paint: {
            'circle-radius': 14,
            'circle-color': [
                'match', ['get', 'transport_type'],
                'tram', '#dc2626',
                'bus', '#2563eb',
                'night', '#1e3a8a',
                'mixed', '#7c3aed',
                '#2563eb'
            ],
            'circle-opacity': 0.28,
            'circle-stroke-width': 2,
            'circle-stroke-color': '#ffffff',
        },
    });

    map.addLayer({
        id: 'gtfs-stops-circle',
        type: 'circle',
        source: 'gtfs-stops',
        minzoom: 13.5,
        paint: {
            'circle-radius': [
                'interpolate', ['linear'], ['zoom'],
                13.5, 4.8,
                15, 6.5,
                17, 8.2
            ],
            'circle-color': [
                'match', ['get', 'transport_type'],
                'tram', '#dc2626',
                'bus', '#2563eb',
                'night', '#1e3a8a',
                'mixed', '#7c3aed',
                '#2563eb'
            ],
            'circle-stroke-width': [
                'interpolate', ['linear'], ['zoom'],
                13.5, 1.6,
                16, 2.2
            ],
            'circle-stroke-color': '#ffffff',
            'circle-opacity': 0.95,
        },
    });

    map.addLayer({
        id: 'gtfs-stops-label',
        type: 'symbol',
        source: 'gtfs-stops',
        minzoom: 14.5,
        layout: {
            'text-field': ['get', 'label'],
            'text-size': [
                'interpolate', ['linear'], ['zoom'],
                14.5, 10.5,
                16.5, 12.5
            ],
            'text-offset': [0, 1.15],
            'text-anchor': 'top',
            'text-max-width': 11,
            'text-allow-overlap': false,
        },
        paint: {
            'text-color': '#0f172a',
            'text-halo-color': '#ffffff',
            'text-halo-width': 1.8,
        },
    });

    map.addLayer({
        id: 'gtfs-stops-hit',
        type: 'circle',
        source: 'gtfs-stops',
        minzoom: 13.5,
        paint: {
            'circle-radius': 18,
            'circle-opacity': 0,
            'circle-stroke-opacity': 0,
        },
    });

    // E. Warstwy radaru dojazdu na Dolny Mokotów
    setupMokotowRadarLayers(map);

    // Kliknięcie dowolnego punktu mapy w trybie radaru -> ręczna symulacja pozycji użytkownika
    map.on('click', (e) => {
        if (!mokotowRadarActive) return;
        mokotowUsingManualPin = true;
        queryMokotowRadar(map, e.lngLat.lat, e.lngLat.lng, true);
    });

    map.on('click', 'gtfs-stops-hit', (e) => {
        if (mokotowRadarActive) return;
        const feat = pickNearestFeature(e.features, e.lngLat);
        if (!feat) return;
        openGtfsStopCard(map, feat);
    });

    map.on('mouseenter', 'gtfs-stops-hit', () => {
        if (!mokotowRadarActive) map.getCanvas().style.cursor = 'pointer';
    });
    map.on('mouseleave', 'gtfs-stops-hit', () => {
        map.getCanvas().style.cursor = mokotowRadarActive ? 'crosshair' : '';
    });

    // Kliknięcie w odcinek torowiska -> podświetlenie + popup (poza trybem radaru i z priorytetem słupków GTFS)
    map.on('click', 'tram-tracks', (e) => {
        if (mokotowRadarActive) return;
        if (map.getLayer('gtfs-stops-hit')) {
            const gtfsHits = map.queryRenderedFeatures(e.point, { layers: ['gtfs-stops-hit'] });
            if (gtfsHits.length > 0) return;
        }

        const p = e.features[0].properties;
        const wayId = Number(p.way_id);
        setSelectedTrack(map, wayId);

        const hasSpeed = p.maxspeed_kmh !== null && p.maxspeed_kmh !== undefined && p.maxspeed_kmh !== 'null';
        const speedText = hasSpeed
            ? `<b>${p.maxspeed_kmh} km/h</b>`
            : '<span style="color: #000000; font-weight: 600;">Brak danych (NULL)</span>';
        const lenText = p.dlugosc_m ? `${p.dlugosc_m} m` : '–';

        const popup = new maplibregl.Popup({ offset: 6 })
            .setLngLat(e.lngLat)
            .setHTML(`
                <div class="popup-title">Odcinek toru#${wayId}</div>
                <div style="font-size: 13px; margin: 4px 0;">Prędkość OSM: ${speedText}</div>
                <div style="font-size: 12px; color: #64748b;">Długość: <b>${lenText}</b></div>
            `)
            .addTo(map);

        popup.on('close', () => {
            if (selectedWayId === wayId) {
                setSelectedTrack(map, null);
            }
        });
    });

    map.on('mouseenter', 'tram-tracks', () => {
        if (!mokotowRadarActive) map.getCanvas().style.cursor = 'pointer';
    });
    map.on('mouseleave', 'tram-tracks', () => {
        map.getCanvas().style.cursor = mokotowRadarActive ? 'crosshair' : '';
    });
}

// --- FILTRY I INTERAKCJA UI ---

function updateCyclewaysFilter(map) {
    if (!map || !map.getLayer('cycleways-lines')) return;

    const activeRules = [];
    if (document.getElementById('filter-ddr')?.checked) activeRules.push(FILTER_RULES.ddr);
    if (document.getElementById('filter-lane')?.checked) activeRules.push(FILTER_RULES.lane);
    if (document.getElementById('filter-woonerf')?.checked) activeRules.push(FILTER_RULES.woonerf);
    if (document.getElementById('filter-tempo30')?.checked) activeRules.push(FILTER_RULES.tempo30);

    if (activeRules.length === 0) {
        map.setFilter('cycleways-lines', ['==', ['get', 'highway'], '__none__']);
    } else {
        map.setFilter('cycleways-lines', ['any', ...activeRules]);
    }
}

function toggleTramTracks(map) {
    if (!map) return;
    const isVisible = document.getElementById('filter-trams')?.checked ?? true;
    const state = isVisible ? 'visible' : 'none';

    const tramLayers = [
        'tram-tracks-selected',
        'tram-tracks',
    ];

    tramLayers.forEach(id => {
        if (map.getLayer(id)) map.setLayoutProperty(id, 'visibility', state);
    });
}

function toggleGtfsStops(map) {
    if (!map) return;
    const isVisible = document.getElementById('filter-gtfs-stops')?.checked ?? true;
    const state = isVisible ? 'visible' : 'none';

    const gtfsLayers = [
        'gtfs-stops-selected-halo',
        'gtfs-stops-circle',
        'gtfs-stops-label',
        'gtfs-stops-hit',
    ];

    gtfsLayers.forEach(id => {
        if (map.getLayer(id)) map.setLayoutProperty(id, 'visibility', state);
    });

    if (!isVisible) {
        closeStopSheet(map, true);
    }
}

function setupSheetInteractions(map) {
    const sheet = document.getElementById('gtfs-stop-sheet');
    const handleBar = document.getElementById('gtfs-sheet-handle-bar');
    const collapsedBar = document.getElementById('gtfs-sheet-collapsed-bar');
    const closeBtn = document.getElementById('btn-gtfs-close-sheet');

    collapsedBar?.addEventListener('click', () => expandStopSheet());

    handleBar?.addEventListener('click', () => {
        if (!sheet?.classList.contains('open')) return;
        if (sheet.classList.contains('collapsed')) {
            expandStopSheet();
        } else {
            collapseStopSheet();
        }
    });

    closeBtn?.addEventListener('click', () => closeStopSheet(map, true));

    let startY = null;
    handleBar?.addEventListener('touchstart', (e) => {
        if (e.touches.length === 1) startY = e.touches[0].clientY;
    }, { passive: true });

    handleBar?.addEventListener('touchend', (e) => {
        if (startY === null || e.changedTouches.length === 0) return;
        const deltaY = e.changedTouches[0].clientY - startY;
        startY = null;
        if (!sheet?.classList.contains('open')) return;

        if (deltaY < -32 && sheet.classList.contains('collapsed')) {
            expandStopSheet();
        } else if (deltaY > 40) {
            if (!sheet.classList.contains('collapsed') && activeRouteData) {
                collapseStopSheet();
            } else {
                closeStopSheet(map, true);
            }
        }
    }, { passive: true });
}

function setupMokotowRadarInteractions(map) {
    const toggleBtn = document.getElementById('btn-mokotow-radar');
    const closeBtn = document.getElementById('btn-mokotow-close');
    const geoBtn = document.getElementById('btn-mokotow-geolocate');
    const handleBar = document.getElementById('mokotow-sheet-handle-bar');
    const collapsedBar = document.getElementById('mokotow-collapsed-bar');
    const sheet = document.getElementById('mokotow-radar-sheet');

    toggleBtn?.addEventListener('click', () => {
        if (mokotowRadarActive) {
            closeMokotowRadarMode(map);
        } else {
            openMokotowRadarMode(map);
        }
    });

    closeBtn?.addEventListener('click', () => closeMokotowRadarMode(map));
    collapsedBar?.addEventListener('click', () => expandMokotowSheet());

    handleBar?.addEventListener('click', () => {
        if (!sheet?.classList.contains('open')) return;
        if (sheet.classList.contains('collapsed')) {
            expandMokotowSheet();
        } else {
            collapseMokotowSheet();
        }
    });

    let startY = null;
    handleBar?.addEventListener('touchstart', (e) => {
        if (e.touches.length === 1) startY = e.touches[0].clientY;
    }, { passive: true });
    handleBar?.addEventListener('touchend', (e) => {
        if (startY === null || e.changedTouches.length === 0) return;
        const deltaY = e.changedTouches[0].clientY - startY;
        startY = null;
        if (!sheet?.classList.contains('open')) return;
        if (deltaY < -32 && sheet.classList.contains('collapsed')) {
            expandMokotowSheet();
        } else if (deltaY > 40) {
            if (!sheet.classList.contains('collapsed')) {
                collapseMokotowSheet();
            } else {
                closeMokotowRadarMode(map);
            }
        }
    }, { passive: true });

    // Geolokalizacja przeglądarki / powrót do bieżącej pozycji GPS
    geoBtn?.addEventListener('click', () => {
        const statusEl = document.getElementById('mokotow-status-text');
        mokotowUsingManualPin = false;

        if (isTrackingUserLocation && trackedUserCoords) {
            mokotowLastLiveCoords = { ...trackedUserCoords };
            mokotowLastLiveSyncAt = Date.now();
            queryMokotowRadar(map, trackedUserCoords.lat, trackedUserCoords.lon, true);
            return;
        }

        if (!navigator.geolocation) {
            if (statusEl) statusEl.textContent = 'Przeglądarka nie obsługuje geolokalizacji — kliknij punkt na mapie.';
            return;
        }
        if (statusEl) statusEl.textContent = 'Pobieranie Twojej lokalizacji GPS…';

        // Jeśli kontrolka śledzenia MapLibre nie jest aktywna, włącz ją równolegle
        if (geolocateControlRef && !isTrackingUserLocation) {
            try {
                geolocateControlRef.trigger();
            } catch {
                // fallback poniżej przez navigator.geolocation
            }
        }

        navigator.geolocation.getCurrentPosition(
            (pos) => {
                const coords = { lat: pos.coords.latitude, lon: pos.coords.longitude };
                trackedUserCoords = coords;
                mokotowLastLiveCoords = { ...coords };
                mokotowLastLiveSyncAt = Date.now();
                queryMokotowRadar(map, coords.lat, coords.lon, true);
            },
            (err) => {
                console.warn('[MOKOTOW] Błąd geolokalizacji:', err);
                if (statusEl) statusEl.textContent = 'Brak zgody lub sygnału GPS — kliknij dowolny punkt na mapie.';
            },
            { enableHighAccuracy: true, timeout: 10000, maximumAge: 30000 }
        );
    });

    // Filtrowanie listy po jednym z 4 węzłów docelowych
    document.querySelectorAll('#mokotow-targets-strip .mokotow-target-chip').forEach(btn => {
        btn.addEventListener('click', () => {
            const target = btn.dataset.target;
            mokotowSelectedTargetFilter = (mokotowSelectedTargetFilter === target) ? null : target;
            updateMokotowTargetChips(mokotowLastPayload?.summary?.reachable_targets || []);
            renderMokotowConnections(map);
        });
    });
}

// --- START APLIKACJI ---

document.addEventListener('DOMContentLoaded', () => {
    const map = new maplibregl.Map({
        container: 'map',
        style: 'https://basemaps.cartocdn.com/gl/positron-gl-style/style.json',
        center: [21.012, 52.230],
        zoom: 13.5
    });

    map.addControl(new maplibregl.NavigationControl(), 'top-right');
    const geolocateControl = new maplibregl.GeolocateControl({
        positionOptions: { enableHighAccuracy: true },
        trackUserLocation: true,
        showUserLocation: true
    });
    geolocateControlRef = geolocateControl;
    map.addControl(geolocateControl, 'top-right');

    geolocateControl.on('trackuserlocationstart', () => {
        isTrackingUserLocation = true;
        mokotowUsingManualPin = false;
        if (mokotowRadarActive && trackedUserCoords) {
            mokotowLastLiveCoords = { ...trackedUserCoords };
            mokotowLastLiveSyncAt = Date.now();
            queryMokotowRadar(map, trackedUserCoords.lat, trackedUserCoords.lon, true);
        }
    });

    geolocateControl.on('trackuserlocationend', () => {
        isTrackingUserLocation = false;
    });

    geolocateControl.on('error', () => {
        isTrackingUserLocation = false;
    });

    geolocateControl.on('geolocate', (e) => {
        if (!e?.coords) return;
        const coords = { lat: e.coords.latitude, lon: e.coords.longitude };
        trackedUserCoords = coords;

        if (!mokotowRadarActive || mokotowUsingManualPin) return;

        const now = Date.now();
        const isFirstLiveFix = mokotowLastLiveCoords === null;
        const movedEnough = distanceMetersApprox(mokotowLastLiveCoords, coords) >= 35;
        const staleEnough = (now - mokotowLastLiveSyncAt) >= 30000;

        if (isFirstLiveFix || movedEnough || staleEnough) {
            mokotowLastLiveCoords = { ...coords };
            mokotowLastLiveSyncAt = now;
            queryMokotowRadar(map, coords.lat, coords.lon, isFirstLiveFix);
        }
    });

    const toggleMobile = () => {
        const legend = document.getElementById('legend');
        if (!legend) return;
        const willOpen = !legend.classList.contains('active');
        if (willOpen) {
            closeStopSheet(map, false);
            if (mokotowRadarActive) collapseMokotowSheet();
        }
        legend.classList.toggle('active', willOpen);
    };
    document.getElementById('btn-toggle-filters')?.addEventListener('click', toggleMobile);
    document.getElementById('btn-close-legend')?.addEventListener('click', () => {
        document.getElementById('legend')?.classList.remove('active');
    });
    document.addEventListener('keydown', (e) => {
        if (e.key === 'Escape') {
            if (mokotowRadarActive) {
                closeMokotowRadarMode(map);
            } else {
                closeStopSheet(map, true);
            }
        }
    });

    setupSheetInteractions(map);
    setupMokotowRadarInteractions(map);

    ['filter-ddr', 'filter-lane', 'filter-woonerf', 'filter-tempo30'].forEach(id => {
        document.getElementById(id)?.addEventListener('change', () => updateCyclewaysFilter(map));
    });
    document.getElementById('filter-trams')?.addEventListener('change', () => toggleTramTracks(map));
    document.getElementById('filter-gtfs-stops')?.addEventListener('change', () => toggleGtfsStops(map));

    map.on('load', () => {
        setupLayers(map);
    });
});
