// ==========================================
// WARSZAWA MULTIMODAL GIS - JEDNOLITY KONTROLER MAPY
// ==========================================

const FILTER_RULES = {
    ddr: ['==', ['get', 'infra_type'], 'ddr'],
    lane: ['==', ['get', 'infra_type'], 'lane'],
    woonerf: ['==', ['get', 'infra_type'], 'woonerf'],
    tempo30: ['==', ['get', 'infra_type'], 'tempo30'],
};

let selectedWayId = null;
let selectedStopTag = null;
let activeRouteKey = null;
let activeRouteBounds = null;
let activeStopPopup = null;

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

function clearHighlightedRoute(map) {
    activeRouteKey = null;
    activeRouteBounds = null;

    const emptyFc = { type: 'FeatureCollection', features: [] };
    map.getSource('gtfs-selected-route')?.setData(emptyFc);
    map.getSource('gtfs-selected-route-stops')?.setData(emptyFc);

    document.getElementById('gtfs-route-banner')?.classList.add('hidden');
    document.querySelectorAll('.gtfs-departure-row.active').forEach(el => {
        el.classList.remove('active');
    });
}

function updateRouteBanner(shapeData) {
    const banner = document.getElementById('gtfs-route-banner');
    const badge = document.getElementById('gtfs-route-badge');
    const title = document.getElementById('gtfs-route-title');
    const meta = document.getElementById('gtfs-route-meta');
    if (!banner || !badge || !title || !meta) return;

    badge.textContent = shapeData.line;
    badge.className = `gtfs-line-badge ${shapeData.transport_type === 'tram' ? 'tram' : 'bus'}`;
    title.textContent = `Kierunek: ${shapeData.headsign}`;

    const stopsCnt = Array.isArray(shapeData.stops) ? shapeData.stops.length : 0;
    const lenKm = shapeData.length_m ? `${(shapeData.length_m / 1000).toFixed(1)} km` : '';
    const lastOffsetMin = stopsCnt > 0
        ? Math.round((shapeData.stops[stopsCnt - 1].sched_offset_sec || 0) / 60)
        : 0;
    const parts = [
        `${stopsCnt} przystanków`,
        lenKm,
        lastOffsetMin > 0 ? `~${lastOffsetMin} min` : ''
    ].filter(Boolean);
    meta.textContent = parts.join(' • ');

    banner.classList.remove('hidden');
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

    updateRouteBanner(data);
    return true;
}

function formatStopTypeLabel(transportType) {
    if (transportType === 'tram') return 'Przystanek tramwajowy';
    if (transportType === 'bus') return 'Przystanek autobusowy';
    return 'Przystanek tramwajowo-autobusowy';
}

function buildStopPopupHtml(props) {
    const label = escapeHtml(props.label || `${props.zespol_nazwa || ''} ${props.nr_slupka || ''}`.trim());
    const ttype = props.transport_type || 'tram';
    const tramSet = new Set(parsePropArray(props.tram_lines));
    const lines = parsePropArray(props.lines);

    const badgesHtml = lines.map(line => {
        const cls = tramSet.has(line) ? 'tram' : (ttype === 'tram' ? 'tram' : 'bus');
        return `<span class="gtfs-line-badge ${cls}">${escapeHtml(line)}</span>`;
    }).join('');

    return `
        <div class="gtfs-popup-card" data-stop-tag="${escapeHtml(props.stop_tag)}">
            <div class="gtfs-popup-header">
                <div class="gtfs-popup-title-row">
                    <span class="gtfs-stop-type-dot ${escapeHtml(ttype)}"></span>
                    <h3 class="gtfs-popup-title">${label}</h3>
                </div>
                <div class="gtfs-popup-subtitle">${formatStopTypeLabel(ttype)} • kod ${escapeHtml(props.stop_tag)}</div>
                <div class="gtfs-lines-strip">${badgesHtml}</div>
            </div>
            <div class="gtfs-popup-section-bar">
                <span>Najbliższe odjazdy</span>
                <span class="gtfs-popup-clock-now">Europe/Warsaw</span>
            </div>
            <div class="gtfs-departures-list">
                <div class="gtfs-popup-state">Ładowanie planowanych odjazdów…</div>
            </div>
            <div class="gtfs-popup-footer-hint">Kliknij wiersz odjazdu, aby podświetlić trasę wariantu</div>
        </div>
    `;
}

async function openGtfsStopPopup(map, feature, lngLat) {
    const props = feature.properties;
    const stopTag = props.stop_tag;

    setSelectedTrack(map, null);
    setSelectedStop(map, stopTag);

    if (activeStopPopup) {
        activeStopPopup.remove();
    }

    const popup = new maplibregl.Popup({
        offset: 10,
        maxWidth: '360px',
        className: 'gtfs-stop-popup',
    })
        .setLngLat(lngLat)
        .setHTML(buildStopPopupHtml(props))
        .addTo(map);

    activeStopPopup = popup;

    popup.on('close', () => {
        if (selectedStopTag === stopTag) {
            setSelectedStop(map, null);
        }
        if (activeStopPopup === popup) {
            activeStopPopup = null;
        }
    });

    try {
        const res = await fetch(`/gtfs/stops/${encodeURIComponent(stopTag)}/departures?limit=12`);
        if (!res.ok) throw new Error(`HTTP ${res.status}`);
        const data = await res.json();

        const popupEl = popup.getElement();
        if (!popupEl) return;

        const clockEl = popupEl.querySelector('.gtfs-popup-clock-now');
        if (clockEl && data.current_time) {
            clockEl.textContent = `Stan na ${data.current_time.slice(0, 5)}`;
        }

        const listEl = popupEl.querySelector('.gtfs-departures-list');
        if (!listEl) return;

        const departures = data.departures || [];
        if (departures.length === 0) {
            const msg = data.calendar_active === false
                ? 'Brak aktywnego rozkładu dla dzisiejszej daty (zaktualizuj paczkę GTFS).'
                : 'Brak planowanych odjazdów w najbliższych 3 godzinach.';
            listEl.innerHTML = `<div class="gtfs-popup-state">${escapeHtml(msg)}</div>`;
            return;
        }

        listEl.innerHTML = departures.map(dep => {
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
                    }
                } catch (err) {
                    console.error('[GTFS] Błąd pobierania trasy wariantu:', err);
                }
            });
        });
    } catch (err) {
        const popupEl = popup.getElement();
        const listEl = popupEl?.querySelector('.gtfs-departures-list');
        if (listEl) {
            listEl.innerHTML = '<div class="gtfs-popup-state">Nie udało się pobrać odjazdów.</div>';
        }
        console.error('[GTFS] Błąd pobierania odjazdów:', err);
    }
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

    // B. Torowiska tramwajowe (kolory dopasowane do legendy w index.html)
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

    // C. Podświetlenie wybranego wariantu trasy GTFS (pod słupkami, nad torowiskami)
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
        id: 'gtfs-route-stops',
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

    // D. Słupki przystankowe GTFS (tramwaj / autobus / wspólny)
    map.addSource('gtfs-stops', { type: 'geojson', data: '/gtfs/stops' });

    map.addLayer({
        id: 'gtfs-stops-selected-halo',
        type: 'circle',
        source: 'gtfs-stops',
        filter: ['==', ['get', 'stop_tag'], '__none__'],
        paint: {
            'circle-radius': 13,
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
        paint: {
            'circle-radius': [
                'interpolate', ['linear'], ['zoom'],
                11, 3.2,
                13, 4.6,
                15, 6.5,
                17, 8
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
                11, 1.2,
                14, 1.8,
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
        minzoom: 14,
        layout: {
            'text-field': ['get', 'label'],
            'text-size': [
                'interpolate', ['linear'], ['zoom'],
                14, 10.5,
                16, 12.5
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

    // Kliknięcie w słupek GTFS -> popup w stylu Google Maps
    map.on('click', 'gtfs-stops-circle', (e) => {
        if (!e.features || e.features.length === 0) return;
        const feat = e.features[0];
        const coords = feat.geometry?.coordinates;
        const lngLat = coords ? [coords[0], coords[1]] : e.lngLat;
        openGtfsStopPopup(map, feat, lngLat);
    });

    map.on('mouseenter', 'gtfs-stops-circle', () => { map.getCanvas().style.cursor = 'pointer'; });
    map.on('mouseleave', 'gtfs-stops-circle', () => { map.getCanvas().style.cursor = ''; });

    // Kliknięcie w odcinek torowiska -> podświetlenie + popup (z priorytetem dla słupków GTFS)
    map.on('click', 'tram-tracks', (e) => {
        const gtfsHits = map.queryRenderedFeatures(e.point, { layers: ['gtfs-stops-circle'] });
        if (gtfsHits.length > 0) return;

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
    ];

    gtfsLayers.forEach(id => {
        if (map.getLayer(id)) map.setLayoutProperty(id, 'visibility', state);
    });

    if (!isVisible && activeStopPopup) {
        activeStopPopup.remove();
    }
}

// --- START APLIKACJI ---

document.addEventListener('DOMContentLoaded', () => {
    const map = new maplibregl.Map({
        container: 'map',
        style: 'https://basemaps.cartocdn.com/gl/positron-gl-style/style.json',
        center: [21.012, 52.230],
        zoom: 12.5
    });

    map.addControl(new maplibregl.NavigationControl(), 'top-right');
    map.addControl(new maplibregl.GeolocateControl({
        positionOptions: { enableHighAccuracy: true },
        trackUserLocation: true,
        showUserLocation: true
    }), 'top-right');

    const toggleMobile = () => document.getElementById('legend')?.classList.toggle('active');
    document.getElementById('btn-toggle-filters')?.addEventListener('click', toggleMobile);
    document.getElementById('btn-close-legend')?.addEventListener('click', toggleMobile);

    ['filter-ddr', 'filter-lane', 'filter-woonerf', 'filter-tempo30'].forEach(id => {
        document.getElementById(id)?.addEventListener('change', () => updateCyclewaysFilter(map));
    });
    document.getElementById('filter-trams')?.addEventListener('change', () => toggleTramTracks(map));
    document.getElementById('filter-gtfs-stops')?.addEventListener('change', () => toggleGtfsStops(map));

    document.getElementById('btn-gtfs-clear-route')?.addEventListener('click', () => {
        clearHighlightedRoute(map);
    });
    document.getElementById('btn-gtfs-fit-route')?.addEventListener('click', () => {
        if (activeRouteBounds) {
            map.fitBounds(activeRouteBounds, { padding: 60, maxZoom: 15, duration: 700 });
        }
    });

    map.on('load', () => {
        setupLayers(map);
    });
});
