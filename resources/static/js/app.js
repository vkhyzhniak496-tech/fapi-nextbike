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
        const tCls = activeRouteData.transport_type === 'tram' ? 'tram' : 'bus';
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

    const tCls = activeRouteData.transport_type === 'tram' ? 'tram' : 'bus';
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
    document.body.classList.remove('gtfs-sheet-open', 'gtfs-sheet-expanded', 'gtfs-sheet-collapsed');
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

    const routeColor = data.transport_type === 'tram' ? '#dc2626' : '#2563eb';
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
    return 'Przystanek tramwajowo-autobusowy';
}

function buildStopCardHtml(props) {
    const label = escapeHtml(props.label || `${props.zespol_nazwa || ''} ${props.nr_slupka || ''}`.trim());
    const ttype = props.transport_type || 'tram';
    const tramSet = new Set(parsePropArray(props.tram_lines));
    const lines = parsePropArray(props.lines);

    const badgesHtml = lines.map(line => {
        const cls = tramSet.has(line) ? 'tram' : (ttype === 'tram' ? 'tram' : 'bus');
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
        const tCls = dep.transport_type === 'tram' ? 'tram' : 'bus';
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
                    // Po wyborze wariantu automatycznie zwiń dolny panel, aby odsłonić mapę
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

    map.on('click', 'gtfs-stops-hit', (e) => {
        const feat = pickNearestFeature(e.features, e.lngLat);
        if (!feat) return;
        openGtfsStopCard(map, feat);
    });

    map.on('mouseenter', 'gtfs-stops-hit', () => { map.getCanvas().style.cursor = 'pointer'; });
    map.on('mouseleave', 'gtfs-stops-hit', () => { map.getCanvas().style.cursor = ''; });

    // Kliknięcie w odcinek torowiska -> podświetlenie + popup (z priorytetem dla słupków GTFS)
    map.on('click', 'tram-tracks', (e) => {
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

    map.on('mouseenter', 'tram-tracks', () => { map.getCanvas().style.cursor = 'pointer'; });
    map.on('mouseleave', 'tram-tracks', () => { map.getCanvas().style.cursor = ''; });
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

    // Kliknięcie w zwiniętą belkę zawsze rozwija panel
    collapsedBar?.addEventListener('click', () => {
        expandStopSheet();
    });

    // Kliknięcie w uchwyt przełącza stan zwinięty <-> rozwinięty
    handleBar?.addEventListener('click', () => {
        if (!sheet?.classList.contains('open')) return;
        if (sheet.classList.contains('collapsed')) {
            expandStopSheet();
        } else {
            collapseStopSheet();
        }
    });

    // Główny krzyżyk zamyka panel i usuwa aktywny wariant z mapy
    closeBtn?.addEventListener('click', () => {
        closeStopSheet(map, true);
    });

    // Gesty swipe na uchwycie (w dół: zwiń lub zamknij; w górę: rozwiń)
    let startY = null;
    handleBar?.addEventListener('touchstart', (e) => {
        if (e.touches.length === 1) {
            startY = e.touches[0].clientY;
        }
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

// --- START APLIKACJI ---

document.addEventListener('DOMContentLoaded', () => {
    const map = new maplibregl.Map({
        container: 'map',
        style: 'https://basemaps.cartocdn.com/gl/positron-gl-style/style.json',
        center: [21.012, 52.230],
        zoom: 13.5
    });

    map.addControl(new maplibregl.NavigationControl(), 'top-right');
    map.addControl(new maplibregl.GeolocateControl({
        positionOptions: { enableHighAccuracy: true },
        trackUserLocation: true,
        showUserLocation: true
    }), 'top-right');

    const toggleMobile = () => {
        const legend = document.getElementById('legend');
        if (!legend) return;
        const willOpen = !legend.classList.contains('active');
        if (willOpen) {
            closeStopSheet(map, false);
        }
        legend.classList.toggle('active', willOpen);
    };
    document.getElementById('btn-toggle-filters')?.addEventListener('click', toggleMobile);
    document.getElementById('btn-close-legend')?.addEventListener('click', () => {
        document.getElementById('legend')?.classList.remove('active');
    });
    document.addEventListener('keydown', (e) => {
        if (e.key === 'Escape') {
            closeStopSheet(map, true);
        }
    });

    setupSheetInteractions(map);

    ['filter-ddr', 'filter-lane', 'filter-woonerf', 'filter-tempo30'].forEach(id => {
        document.getElementById(id)?.addEventListener('change', () => updateCyclewaysFilter(map));
    });
    document.getElementById('filter-trams')?.addEventListener('change', () => toggleTramTracks(map));
    document.getElementById('filter-gtfs-stops')?.addEventListener('change', () => toggleGtfsStops(map));

    map.on('load', () => {
        setupLayers(map);
    });
});
