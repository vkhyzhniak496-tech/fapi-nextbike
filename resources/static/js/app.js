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

    // Warstwa podświetlenia klikniętego odcinka torowiska (pod główną linią jako poświata + na wierzchu)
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

    // Główna warstwa prędkości torowisk
    map.addLayer({
        id: 'tram-tracks',
        type: 'line',
        source: 'tram-network',
        layout: { 'line-join': 'round', 'line-cap': 'round' },
        paint: {
            'line-color': [
                'case',
                ['==', ['get', 'maxspeed_kmh'], null],
                '#000000',     // Brak danych (NULL) -> czarny
                [
                    'step',
                    ['to-number', ['get', 'maxspeed_kmh']],
                    '#720404',     // <= 20 km/h
                    25, '#b6520b', // 25–35 km/h
                    40, '#9a9503', // 40–45 km/h
                    50, '#1f6037', // 50–55 km/h
                    60, '#611268'  // >= 60 km/h
                ]
            ],
            'line-width': 3.2,
            'line-opacity': 0.95,
        },
    });

    // Kliknięcie w odcinek torowiska -> podświetlenie + popup
    map.on('click', 'tram-tracks', (e) => {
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

    // C. Perony tramwajowe
    map.addSource('tram-platforms', { type: 'geojson', data: '/network/tram/platforms' });
    map.addLayer({
        id: 'tram-platforms-circle',
        type: 'circle',
        source: 'tram-platforms',
        paint: {
            'circle-radius': 4,
            'circle-color': '#ffffff',
            'circle-stroke-width': 2,
            'circle-stroke-color': '#8e44ad',
        },
    });
    map.addLayer({
        id: 'tram-platforms-label',
        type: 'symbol',
        source: 'tram-platforms',
        minzoom: 13.5,
        layout: {
            'text-field': ['get', 'name'],
            'text-size': 11,
            'text-offset': [0, 1.2],
            'text-anchor': 'top',
            'text-max-width': 10,
        },
        paint: {
            'text-color': '#2c3e50',
            'text-halo-color': '#ffffff',
            'text-halo-width': 1.5,
        },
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
        'tram-platforms-circle',
        'tram-platforms-label'
    ];

    tramLayers.forEach(id => {
        if (map.getLayer(id)) map.setLayoutProperty(id, 'visibility', state);
    });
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

    map.on('load', () => {
        setupLayers(map);
    });
});
