import json
import logging
from datetime import datetime, timedelta
from typing import Optional
from zoneinfo import ZoneInfo

from fastapi import APIRouter, BackgroundTasks, HTTPException, Query, Response
from pydantic import BaseModel

from core.database import get_pool
from modules.gtfs.loader import (
    MOKOTOW_TARGET_ZESPOLY,
    get_gtfs_stats,
    get_sync_state,
    sync_gtfs_to_postgis,
)

logger = logging.getLogger(__name__)

WARSAW_TZ = ZoneInfo("Europe/Warsaw")
HOME_RADIUS_M = 500
HOME_MULTI_HUB_RADIUS_M = 750
HOME_MULTI_HUB_MIN_COUNT = 2
HOME_WIDE_HUB_MIN_COUNT = 3
HOME_MAX_SEARCH_RADIUS_M = 750

router = APIRouter(prefix="/gtfs", tags=["GTFS Transit Schedule"])


class GtfsSyncRequest(BaseModel):
    force_download: bool = False
    background: bool = True


async def _run_sync_background(force_download: bool) -> None:
    try:
        await sync_gtfs_to_postgis(force_download=force_download, ensure_schema=True)
    except Exception as exc:
        logger.error("[GTFS] Synchronizacja w tle zakończona błędem: %s", exc)


@router.post("/sync")
async def trigger_gtfs_sync(
    background_tasks: BackgroundTasks,
    payload: Optional[GtfsSyncRequest] = None,
):
    """
    Ręcznie uruchamia idempotentną synchronizację GTFS (mkuran.pl/gtfs/warsaw.zip
    lub lokalnego cache z dzisiaj w data/gtfs_raw/) do tabel PostGIS.
    """
    state = get_sync_state()
    if state["running"]:
        raise HTTPException(
            status_code=409,
            detail="Synchronizacja GTFS jest już uruchomiona w tle.",
        )

    force_download = payload.force_download if payload else False
    run_in_background = payload.background if payload else True

    if run_in_background:
        background_tasks.add_task(_run_sync_background, force_download)
        return {
            "status": "accepted",
            "message": "Synchronizacja GTFS uruchomiona w tle.",
            "force_download": force_download,
        }

    result = await sync_gtfs_to_postgis(force_download=force_download, ensure_schema=True)
    return result


@router.get("/stats")
async def gtfs_stats():
    """Zwraca liczności rekordów w tabelach GTFS oraz raport integralności."""
    try:
        return await get_gtfs_stats()
    except Exception as exc:
        logger.exception("[GTFS] Błąd odczytu statystyk GTFS: %s", exc)
        raise HTTPException(
            status_code=500,
            detail=f"Nie udało się odczytać statystyk GTFS: {exc}",
        )


@router.get("/stops")
async def get_gtfs_stops(response: Response) -> Response:
    """
    Zwraca GeoJSON (EPSG:4326) wszystkich aktywnych słupków z ztm_slupek_peronowy
    obsługiwanych przez przefiltrowane 35 linii wraz z typem i posortowaną listą linii.
    """
    query = """
    WITH stop_lines AS (
        SELECT DISTINCT
            lp.stop_tag,
            lp.line,
            lp.transport_type
        FROM ztm_linia_przystanek lp
    ),
    stop_agg AS (
        SELECT
            sl.stop_tag,
            CASE
                WHEN BOOL_OR(sl.transport_type = 'tram')
                     AND BOOL_OR(sl.transport_type IN ('bus', 'night')) THEN 'mixed'
                WHEN BOOL_OR(sl.transport_type = 'tram') THEN 'tram'
                WHEN BOOL_OR(sl.transport_type = 'bus') THEN 'bus'
                ELSE 'night'
            END AS transport_type,
            ARRAY_AGG(
                sl.line
                ORDER BY CASE WHEN sl.line ~ '^\\d+$' THEN sl.line::int ELSE 99999 END, sl.line
            ) AS lines,
            COALESCE(
                ARRAY_AGG(
                    sl.line
                    ORDER BY CASE WHEN sl.line ~ '^\\d+$' THEN sl.line::int ELSE 99999 END, sl.line
                ) FILTER (WHERE sl.transport_type = 'tram'),
                ARRAY[]::text[]
            ) AS tram_lines,
            COALESCE(
                ARRAY_AGG(
                    sl.line
                    ORDER BY CASE WHEN sl.line ~ '^\\d+$' THEN sl.line::int ELSE 99999 END, sl.line
                ) FILTER (WHERE sl.transport_type = 'bus'),
                ARRAY[]::text[]
            ) AS bus_lines,
            COALESCE(
                ARRAY_AGG(
                    sl.line
                    ORDER BY sl.line
                ) FILTER (WHERE sl.transport_type = 'night'),
                ARRAY[]::text[]
            ) AS night_lines
        FROM stop_lines sl
        GROUP BY sl.stop_tag
    )
    SELECT json_build_object(
        'type', 'FeatureCollection',
        'generator', 'postgis-gtfs-stops',
        'features', COALESCE(json_agg(
            json_build_object(
                'type', 'Feature',
                'id', sp.stop_tag,
                'properties', json_build_object(
                    'stop_tag', sp.stop_tag,
                    'zespol_id', sp.zespol_id,
                    'zespol_nazwa', zp.nazwa,
                    'nr_slupka', sp.nr_slupka,
                    'label', zp.nazwa || ' ' || sp.nr_slupka,
                    'transport_type', sa.transport_type,
                    'lines', sa.lines,
                    'tram_lines', sa.tram_lines,
                    'bus_lines', sa.bus_lines,
                    'night_lines', sa.night_lines
                ),
                'geometry', ST_AsGeoJSON(ST_Transform(sp.geom_2180, 4326))::json
            )
            ORDER BY sp.stop_tag
        ), '[]'::json)
    )::text
    FROM stop_agg sa
    JOIN ztm_slupek_peronowy sp ON sp.stop_tag = sa.stop_tag
    JOIN ztm_zespol_przystankowy zp ON zp.zespol_id = sp.zespol_id
    WHERE sp.geom_2180 IS NOT NULL;
    """
    pool = get_pool()
    async with pool.acquire() as conn:
        geojson_str = await conn.fetchval(query)

    response.headers["Cache-Control"] = "public, max-age=300"
    return Response(
        content=geojson_str or '{"type":"FeatureCollection","features":[]}',
        media_type="application/json",
    )


@router.get("/stops/{stop_tag}/departures")
async def get_stop_departures(
    stop_tag: str,
    limit: int = Query(12, ge=1, le=50),
    window_min: int = Query(180, ge=15, le=720),
    lines: Optional[str] = Query(None, description="Opcjonalny filtr linii rozdzielonych przecinkiem, np. 16,116"),
):
    """
    Zwraca najbliższe planowane odjazdy ze słupka w czasie Europe/Warsaw
    bezpośrednio z gtfs_stop_departures (bez JOIN-ów): dzisiejsza data dla
    departure_sec < 86400 (oraz przejścia przez północ) i wczorajsza dla
    departure_sec >= 86400.
    """
    now_waw = datetime.now(WARSAW_TZ)
    today = now_waw.date()
    yesterday = today - timedelta(days=1)
    tomorrow = today + timedelta(days=1)
    now_sec = now_waw.hour * 3600 + now_waw.minute * 60 + now_waw.second
    window_sec = window_min * 60
    line_filter = [x.strip() for x in lines.split(",") if x.strip()] if lines else None

    pool = get_pool()
    async with pool.acquire() as conn:
        stop_info = await conn.fetchrow(
            """
            SELECT
                sp.stop_tag,
                sp.zespol_id,
                zp.nazwa AS zespol_nazwa,
                sp.nr_slupka
            FROM ztm_slupek_peronowy sp
            JOIN ztm_zespol_przystankowy zp ON zp.zespol_id = sp.zespol_id
            WHERE sp.stop_tag = $1;
            """,
            stop_tag,
        )
        if not stop_info:
            raise HTTPException(status_code=404, detail=f"Nie znaleziono słupka '{stop_tag}'.")

        rows = await conn.fetch(
            """
            WITH candidate_departures AS (
                -- Dzisiejsza data (departure_sec < 86400)
                SELECT
                    d.line,
                    d.transport_type,
                    d.headsign,
                    d.shape_id,
                    d.planned_time,
                    (d.departure_sec - $4) AS rel_sec
                FROM gtfs_stop_departures d
                WHERE d.stop_tag = $1
                  AND d.service_date = $2
                  AND d.departure_sec < 86400
                  AND d.departure_sec BETWEEN ($4 - 60) AND ($4 + $5)
                  AND ($8::text[] IS NULL OR d.line = ANY($8::text[]))

                UNION ALL

                -- Dzisiejsza data po północy (gdy okno +window_sec przekracza 24:00)
                SELECT
                    d.line,
                    d.transport_type,
                    d.headsign,
                    d.shape_id,
                    d.planned_time,
                    (d.departure_sec - $4) AS rel_sec
                FROM gtfs_stop_departures d
                WHERE d.stop_tag = $1
                  AND d.service_date = $2
                  AND ($4 + $5) >= 86400
                  AND d.departure_sec >= 86400
                  AND d.departure_sec <= ($4 + $5)
                  AND ($8::text[] IS NULL OR d.line = ANY($8::text[]))

                UNION ALL

                -- Wczorajsza data dla kursów po północy (departure_sec >= 86400)
                SELECT
                    d.line,
                    d.transport_type,
                    d.headsign,
                    d.shape_id,
                    d.planned_time,
                    ((d.departure_sec - 86400) - $4) AS rel_sec
                FROM gtfs_stop_departures d
                WHERE d.stop_tag = $1
                  AND d.service_date = $3
                  AND d.departure_sec >= GREATEST(86400, ($4 + 86400 - 60))
                  AND d.departure_sec <= ($4 + 86400 + $5)
                  AND ($8::text[] IS NULL OR d.line = ANY($8::text[]))

                UNION ALL

                -- Kolejna data (gdy okno +window_sec przekracza północ)
                SELECT
                    d.line,
                    d.transport_type,
                    d.headsign,
                    d.shape_id,
                    d.planned_time,
                    ((d.departure_sec + 86400) - $4) AS rel_sec
                FROM gtfs_stop_departures d
                WHERE d.stop_tag = $1
                  AND d.service_date = $6
                  AND ($4 + $5) >= 86400
                  AND d.departure_sec BETWEEN 0 AND (($4 + $5) - 86400)
                  AND ($8::text[] IS NULL OR d.line = ANY($8::text[]))
            )
            SELECT
                line,
                transport_type,
                headsign,
                shape_id,
                planned_time,
                GREATEST(0, (rel_sec / 60))::int AS in_minutes
            FROM candidate_departures
            ORDER BY
                rel_sec ASC,
                CASE WHEN line ~ '^\\d+$' THEN line::int ELSE 99999 END,
                line
            LIMIT $7;
            """,
            stop_tag,
            today,
            yesterday,
            now_sec,
            window_sec,
            tomorrow,
            limit,
            line_filter,
        )

        if rows:
            has_calendar = True
        else:
            has_calendar = await conn.fetchval(
                """
                SELECT EXISTS (
                    SELECT 1
                    FROM gtfs_stop_departures
                    WHERE stop_tag = $1
                      AND service_date IN ($2, $3)
                    LIMIT 1
                );
                """,
                stop_tag,
                today,
                yesterday,
            )

    departures = [
        {
            "line": r["line"],
            "transport_type": r["transport_type"],
            "headsign": r["headsign"],
            "shape_id": r["shape_id"],
            "planned_time": r["planned_time"],
            "in_minutes": r["in_minutes"],
        }
        for r in rows
    ]

    return {
        "stop_tag": stop_info["stop_tag"],
        "zespol_id": stop_info["zespol_id"],
        "zespol_nazwa": stop_info["zespol_nazwa"],
        "nr_slupka": stop_info["nr_slupka"],
        "timezone": "Europe/Warsaw",
        "current_time": now_waw.strftime("%H:%M:%S"),
        "service_date": today.isoformat(),
        "calendar_active": bool(has_calendar),
        "departures": departures,
    }


@router.get("/shapes/{line}/{shape_id}")
async def get_gtfs_shape(line: str, shape_id: str, response: Response):
    """
    Zwraca geometrię LineString wariantu (EPSG:4326) oraz uporządkowaną listę
    kolejnych przystanków od początku trasy wraz z sched_offset_sec.
    """
    pool = get_pool()
    async with pool.acquire() as conn:
        variant = await conn.fetchrow(
            """
            SELECT
                line,
                transport_type,
                shape_id,
                direction_id,
                headsign,
                variant_code,
                is_depot_variant,
                length_m,
                trips_count,
                ST_AsGeoJSON(ST_Transform(geom_2180, 4326)) AS geometry_json
            FROM gtfs_wariant_trasy
            WHERE line = $1 AND shape_id = $2;
            """,
            line,
            shape_id,
        )
        if not variant:
            raise HTTPException(
                status_code=404,
                detail=f"Nie znaleziono wariantu dla linii '{line}' i shape_id '{shape_id}'.",
            )

        stops = await conn.fetch(
            """
            SELECT
                lp.stop_sequence,
                lp.stop_tag,
                sp.zespol_id,
                zp.nazwa AS zespol_nazwa,
                sp.nr_slupka,
                lp.dist_from_start_m,
                lp.sched_offset_sec,
                lp.is_on_demand,
                ST_X(ST_Transform(sp.geom_2180, 4326)) AS lon,
                ST_Y(ST_Transform(sp.geom_2180, 4326)) AS lat
            FROM ztm_linia_przystanek lp
            JOIN ztm_slupek_peronowy sp ON sp.stop_tag = lp.stop_tag
            JOIN ztm_zespol_przystankowy zp ON zp.zespol_id = sp.zespol_id
            WHERE lp.line = $1 AND lp.shape_id = $2
            ORDER BY lp.stop_sequence ASC;
            """,
            line,
            shape_id,
        )

    response.headers["Cache-Control"] = "public, max-age=300"
    return {
        "line": variant["line"],
        "transport_type": variant["transport_type"],
        "shape_id": variant["shape_id"],
        "direction_id": variant["direction_id"],
        "headsign": variant["headsign"],
        "variant_code": variant["variant_code"],
        "is_depot_variant": variant["is_depot_variant"],
        "length_m": float(variant["length_m"]) if variant["length_m"] is not None else None,
        "trips_count": variant["trips_count"],
        "geometry": json.loads(variant["geometry_json"]),
        "stops": [
            {
                "stop_sequence": s["stop_sequence"],
                "stop_tag": s["stop_tag"],
                "zespol_id": s["zespol_id"],
                "zespol_nazwa": s["zespol_nazwa"],
                "nr_slupka": s["nr_slupka"],
                "dist_from_start_m": float(s["dist_from_start_m"]),
                "sched_offset_sec": s["sched_offset_sec"],
                "is_on_demand": s["is_on_demand"],
                "lon": float(s["lon"]),
                "lat": float(s["lat"]),
            }
            for s in stops
        ],
    }


@router.get("/direct-to-mokotow")
async def get_direct_to_mokotow(
    lat: float = Query(..., ge=51.9, le=52.5, description="Szerokość geograficzna (WGS84)"),
    lon: float = Query(..., ge=20.6, le=21.5, description="Długość geograficzna (WGS84)"),
    radius_m: int = Query(500, ge=100, le=1500, description="Promień geofencingu w metrach (100-1500)"),
    limit: int = Query(25, ge=1, le=60, description="Maksymalna liczba połączeń w odpowiedzi"),
    window_min: int = Query(60, ge=15, le=360, description="Okno czasowe odjazdów w minutach (domyślnie 60)"),
    at_time: Optional[str] = Query(None, pattern=r"^\d{2}:\d{2}$", description="Opcjonalna godzina symulacji HH:MM (Europe/Warsaw)"),
):
    """
    Radar bezpośredniego dojazdu na Dolny Mokotów (Warneńska, Tor Stegny, Mangalia, Czarnomorska).
    1. Sprawdza warunek „Jesteś w domu” wyłącznie dla zespołów mieszczących się w aktywnym okręgu radius_m:
       - radius_m <= 500:       min. 1 docelowy zespół w okręgu (<= radius_m),
       - 500 < radius_m <= 750: min. 1 zespół <= 500 m LUB min. 2 zespoły w okręgu (<= radius_m),
       - radius_m > 750:        min. 3 docelowe zespoły w okręgu (<= radius_m).
       Jeśli spełniony, zwraca at_destination=True bez wyznaczania tras.
    2. W przeciwnym razie wyszukuje w gtfs_mokotow_feeder słupki w promieniu radius_m, łączy z
       najbliższymi odjazdami (z obsługą kursów po północy 00:00–04:00 z yesterday >= 86400 oraz
       today >= now_sec) i zwraca trasy, słupki wejściowe, 4 węzły docelowe oraz live_vehicles=[].
    """
    now_waw = datetime.now(WARSAW_TZ)
    if at_time:
        hh_s, mm_s = at_time.split(":")
        hh_i, mm_i = int(hh_s), int(mm_s)
        if not (0 <= hh_i <= 23 and 0 <= mm_i <= 59):
            raise HTTPException(status_code=422, detail="Nieprawidłowy format at_time (wymagane HH:MM).")
        now_waw = now_waw.replace(hour=hh_i, minute=mm_i, second=0, microsecond=0)

    today = now_waw.date()
    yesterday = today - timedelta(days=1)
    tomorrow = today + timedelta(days=1)
    now_sec = now_waw.hour * 3600 + now_waw.minute * 60 + now_waw.second
    window_sec = window_min * 60
    targets_list = list(MOKOTOW_TARGET_ZESPOLY)

    def _sort_line_key(val: str):
        return (0, int(val)) if val.isdigit() else (1, val)

    pool = get_pool()
    async with pool.acquire() as conn:
        # 1. Okrąg wyszukiwania (EPSG:2180 -> WGS84)
        circle_json = await conn.fetchval(
            """
            SELECT ST_AsGeoJSON(
                ST_Transform(
                    ST_Buffer(
                        ST_Transform(ST_SetSRID(ST_MakePoint($1, $2), 4326), 2180),
                        $3::double precision,
                        48
                    ),
                    4326
                )
            );
            """,
            lon,
            lat,
            radius_m,
        )

        # 2. 4 docelowe węzły na Dolnym Mokotowie (zawsze zwracane jako markery)
        hub_rows = await conn.fetch(
            """
            SELECT
                zp.zespol_id,
                zp.nazwa,
                ST_X(ST_Transform(ST_Centroid(ST_Collect(sp.geom_2180)), 4326)) AS lon,
                ST_Y(ST_Transform(ST_Centroid(ST_Collect(sp.geom_2180)), 4326)) AS lat,
                ARRAY_AGG(
                    DISTINCT lp.line
                    ORDER BY lp.line
                ) AS lines
            FROM ztm_zespol_przystankowy zp
            JOIN ztm_slupek_peronowy sp ON sp.zespol_id = zp.zespol_id
            JOIN ztm_linia_przystanek lp ON lp.stop_tag = sp.stop_tag
            WHERE zp.nazwa = ANY($1::text[])
            GROUP BY zp.zespol_id, zp.nazwa
            ORDER BY zp.nazwa;
            """,
            targets_list,
        )

        # 3. Detekcja „Jesteś w domu” — zawsze wyłącznie wewnątrz aktywnego okręgu radius_m:
        #    - radius_m <= 500:       min. 1 zespół w okręgu (<= radius_m)
        #    - 500 < radius_m <= 750: min. 1 zespół <= 500 m LUB min. 2 zespoły w okręgu (<= radius_m)
        #    - radius_m > 750:        min. 3 zespoły w okręgu (<= radius_m)
        home_hubs_nearby = await conn.fetch(
            """
            WITH user_pt AS (
                SELECT ST_Transform(ST_SetSRID(ST_MakePoint($1, $2), 4326), 2180) AS geom_2180
            ),
            per_zespol AS (
                SELECT DISTINCT ON (zp.zespol_id)
                    zp.zespol_id,
                    zp.nazwa AS zespol_nazwa,
                    sp.stop_tag,
                    sp.nr_slupka,
                    ROUND(ST_Distance(sp.geom_2180, u.geom_2180)::numeric, 0)::int AS distance_m
                FROM ztm_slupek_peronowy sp
                JOIN ztm_zespol_przystankowy zp ON zp.zespol_id = sp.zespol_id
                CROSS JOIN user_pt u
                WHERE zp.nazwa = ANY($3::text[])
                  AND ST_DWithin(sp.geom_2180, u.geom_2180, $4::double precision)
                ORDER BY zp.zespol_id, distance_m ASC
            )
            SELECT *
            FROM per_zespol
            ORDER BY distance_m ASC;
            """,
            lon,
            lat,
            targets_list,
            radius_m,
        )

        if radius_m <= HOME_RADIUS_M:
            is_at_home = len(home_hubs_nearby) >= 1
        elif radius_m <= HOME_MAX_SEARCH_RADIUS_M:
            is_at_home = bool(
                home_hubs_nearby
                and (
                    int(home_hubs_nearby[0]["distance_m"]) <= HOME_RADIUS_M
                    or len(home_hubs_nearby) >= HOME_MULTI_HUB_MIN_COUNT
                )
            )
        else:
            is_at_home = len(home_hubs_nearby) >= HOME_WIDE_HUB_MIN_COUNT

        if is_at_home:
            nearest_home = home_hubs_nearby[0]
            home_zespol = nearest_home["zespol_nazwa"]
            home_dist_m = int(nearest_home["distance_m"])
            nearby_names = [r["zespol_nazwa"] for r in home_hubs_nearby]
            nearby_set = set(nearby_names)

            if radius_m <= HOME_MAX_SEARCH_RADIUS_M and home_dist_m <= HOME_RADIUS_M:
                home_msg = f"Jesteś już w domu! Do zespołu {home_zespol} masz tylko {home_dist_m} m."
            else:
                home_msg = (
                    f"Jesteś już w domu! W promieniu {radius_m} m masz {len(nearby_names)} zespoły "
                    f"({', '.join(nearby_names)}; najbliżej: {home_zespol}, {home_dist_m} m)."
                )

            home_hub_features = [
                {
                    "type": "Feature",
                    "id": h["zespol_id"],
                    "geometry": {"type": "Point", "coordinates": [float(h["lon"]), float(h["lat"])]},
                    "properties": {
                        "zespol_id": h["zespol_id"],
                        "nazwa": h["nazwa"],
                        "reachable": h["nazwa"] in nearby_set,
                        "is_home": h["nazwa"] in nearby_set,
                        "lines": sorted(h["lines"], key=_sort_line_key),
                    },
                }
                for h in hub_rows
            ]
            return {
                "at_destination": True,
                "destination_info": {
                    "nearest_zespol": home_zespol,
                    "nearest_zespol_id": nearest_home["zespol_id"],
                    "nearest_stop_tag": nearest_home["stop_tag"],
                    "nearest_stop_label": f"{home_zespol} {nearest_home['nr_slupka']}",
                    "distance_m": home_dist_m,
                    "nearby_zespoly": nearby_names,
                    "home_radius_m": HOME_RADIUS_M,
                    "home_multi_hub_radius_m": HOME_MULTI_HUB_RADIUS_M,
                    "message": home_msg,
                },
                "query": {
                    "lat": lat,
                    "lon": lon,
                    "radius_m": radius_m,
                    "timezone": "Europe/Warsaw",
                    "current_time": now_waw.strftime("%H:%M:%S"),
                    "service_date": today.isoformat(),
                },
                "summary": {
                    "entry_stops_count": 0,
                    "routes_count": 0,
                    "connections_count": 0,
                    "reachable_targets": nearby_names,
                },
                "search_circle": {
                    "type": "Feature",
                    "geometry": json.loads(circle_json) if circle_json else None,
                    "properties": {"radius_m": radius_m},
                },
                "target_hubs": {
                    "type": "FeatureCollection",
                    "features": home_hub_features,
                },
                "entry_stops": {"type": "FeatureCollection", "features": []},
                "routes": {"type": "FeatureCollection", "features": []},
                "connections": [],
                "live_vehicles": [],
            }

        # 4. Krawędzie podgrafu w promieniu radius_m + przycięte geometrie
        feeder_rows = await conn.fetch(
            """
            WITH user_pt AS (
                SELECT ST_Transform(ST_SetSRID(ST_MakePoint($1, $2), 4326), 2180) AS geom_2180
            )
            SELECT
                f.start_stop_tag,
                f.start_zespol_id,
                f.start_zespol_nazwa,
                f.start_nr_slupka,
                f.target_stop_tag,
                f.target_zespol,
                f.line,
                f.transport_type,
                f.shape_id,
                f.headsign,
                f.start_seq,
                f.target_seq,
                f.intermediate_stops_count,
                f.travel_time_sec,
                f.travel_time_min,
                f.start_frac,
                f.target_frac,
                ROUND(ST_Distance(f.start_geom_2180, u.geom_2180)::numeric, 0)::int AS walk_dist_m,
                ST_X(ST_Transform(f.start_geom_2180, 4326)) AS start_lon,
                ST_Y(ST_Transform(f.start_geom_2180, 4326)) AS start_lat,
                ST_AsGeoJSON(ST_Transform(f.segment_geom_2180, 4326)) AS segment_geojson
            FROM gtfs_mokotow_feeder f
            CROSS JOIN user_pt u
            WHERE ST_DWithin(f.start_geom_2180, u.geom_2180, $3::double precision)
            ORDER BY walk_dist_m ASC, f.travel_time_sec ASC, f.target_seq ASC;
            """,
            lon,
            lat,
            radius_m,
        )

        # 5. Najbliższe planowane odjazdy z pasujących słupków wejściowych (today + yesterday >= 86400 + tomorrow)
        connections = []
        if feeder_rows:
            unique_start_stops = sorted({r["start_stop_tag"] for r in feeder_rows})
            dep_rows = await conn.fetch(
                """
                WITH candidate_deps AS (
                    -- Dzisiejsza doba: kursy od now_sec - 60 do now_sec + window_sec (poniżej 24h)
                    SELECT
                        d.stop_tag, d.line, d.transport_type, d.headsign, d.shape_id,
                        d.departure_sec, d.planned_time,
                        (d.departure_sec - $4) AS rel_sec
                    FROM gtfs_stop_departures d
                    WHERE d.stop_tag = ANY($1::text[])
                      AND d.service_date = $2
                      AND d.departure_sec < 86400
                      AND d.departure_sec >= GREATEST(0, ($4 - 60))
                      AND d.departure_sec <= ($4 + $5)

                    UNION ALL

                    -- Dzisiejsza doba po północy (gdy okno +window_sec przekracza 24:00)
                    SELECT
                        d.stop_tag, d.line, d.transport_type, d.headsign, d.shape_id,
                        d.departure_sec, d.planned_time,
                        (d.departure_sec - $4) AS rel_sec
                    FROM gtfs_stop_departures d
                    WHERE d.stop_tag = ANY($1::text[])
                      AND d.service_date = $2
                      AND ($4 + $5) >= 86400
                      AND d.departure_sec >= 86400
                      AND d.departure_sec <= ($4 + $5)

                    UNION ALL

                    -- Wczorajsza doba: kursy nocne i końcówki dziennych po północy (departure_sec >= 86400)
                    SELECT
                        d.stop_tag, d.line, d.transport_type, d.headsign, d.shape_id,
                        d.departure_sec, d.planned_time,
                        ((d.departure_sec - 86400) - $4) AS rel_sec
                    FROM gtfs_stop_departures d
                    WHERE d.stop_tag = ANY($1::text[])
                      AND d.service_date = $3
                      AND d.departure_sec >= GREATEST(86400, ($4 + 86400 - 60))
                      AND d.departure_sec <= ($4 + 86400 + $5)

                    UNION ALL

                    -- Kolejna doba (gdy okno +window_sec przekracza północ)
                    SELECT
                        d.stop_tag, d.line, d.transport_type, d.headsign, d.shape_id,
                        d.departure_sec, d.planned_time,
                        ((d.departure_sec + 86400) - $4) AS rel_sec
                    FROM gtfs_stop_departures d
                    WHERE d.stop_tag = ANY($1::text[])
                      AND d.service_date = $6
                      AND ($4 + $5) >= 86400
                      AND d.departure_sec BETWEEN 0 AND (($4 + $5) - 86400)
                )
                SELECT
                    stop_tag, line, transport_type, headsign, shape_id,
                    departure_sec, planned_time, rel_sec
                FROM candidate_deps
                ORDER BY rel_sec ASC;
                """,
                unique_start_stops,
                today,
                yesterday,
                now_sec,
                window_sec,
                tomorrow,
            )

            feeder_by_key = {}
            for fr in feeder_rows:
                key = (fr["start_stop_tag"], fr["line"], fr["shape_id"])
                feeder_by_key.setdefault(key, []).append(fr)

            # Zbieramy wszystkie kandydujące odjazdy i grupujemy po konkretnym fizycznym kursie
            # (line, shape_id + przybliżony czas przyjazdu na pierwszy węzeł docelowy w klastrze <= 120 s),
            # wybierając z każdego kursu JEDEN słupek najbliższy pozycji użytkownika (min walk_dist_m).
            raw_candidates = []
            for dr in dep_rows:
                key = (dr["stop_tag"], dr["line"], dr["shape_id"])
                matched_targets = feeder_by_key.get(key)
                if not matched_targets:
                    continue

                primary = matched_targets[0]
                also_reaches = [t["target_zespol"] for t in matched_targets[1:]]
                all_targets = [t["target_zespol"] for t in matched_targets]

                rel_sec = int(dr["rel_sec"])
                in_min = max(0, rel_sec // 60)
                travel_sec = int(primary["travel_time_sec"])
                travel_min = float(primary["travel_time_min"])
                arr_rel_sec = rel_sec + travel_sec
                arr_mod = (int(dr["departure_sec"]) + travel_sec) % 86400
                arr_hh = arr_mod // 3600
                arr_mm = (arr_mod % 3600) // 60
                walk_dist_m = int(primary["walk_dist_m"])

                raw_candidates.append(
                    {
                        "route_key": f"{primary['start_stop_tag']}|{primary['line']}|{primary['shape_id']}",
                        "start_stop_tag": primary["start_stop_tag"],
                        "start_label": f"{primary['start_zespol_nazwa']} {primary['start_nr_slupka']}",
                        "walk_dist_m": walk_dist_m,
                        "line": primary["line"],
                        "transport_type": primary["transport_type"],
                        "is_night": primary["transport_type"] == "night",
                        "shape_id": primary["shape_id"],
                        "headsign": primary["headsign"],
                        "target_zespol": primary["target_zespol"],
                        "also_reaches": also_reaches,
                        "targets": all_targets,
                        "planned_time": dr["planned_time"],
                        "in_minutes": in_min,
                        "travel_time_min": travel_min,
                        "estimated_arrival_time": f"{arr_hh:02d}:{arr_mm:02d}",
                        "total_time_min": round(in_min + travel_min, 1),
                        "intermediate_stops_count": int(primary["intermediate_stops_count"]),
                        "start_frac": float(primary["start_frac"]),
                        "target_frac": float(primary["target_frac"]),
                        "_arr_rel_sec": arr_rel_sec,
                        "_rel_sec": rel_sec,
                    }
                )

            # Grupowanie po konkretnym kursie: dla (line, target_zespol) klastrujemy
            # zdarzenia z czasem przyjazdu na cel różniącym się o <= 90 s (ten sam pojazd mijający
            # kolejne słupki w promieniu) i zachowujemy wyłącznie słupek najbliższy użytkownikowi.
            grouped_by_line = {}
            for cand in sorted(raw_candidates, key=lambda x: x["_arr_rel_sec"]):
                vkey = (cand["line"], cand["target_zespol"])
                clusters = grouped_by_line.setdefault(vkey, [])
                if clusters and abs(cand["_arr_rel_sec"] - clusters[-1]["_arr_rel_sec"]) <= 90:
                    best = clusters[-1]
                    if (cand["walk_dist_m"], cand["_rel_sec"]) < (best["walk_dist_m"], best["_rel_sec"]):
                        clusters[-1] = cand
                else:
                    clusters.append(cand)

            deduped_connections = [
                c for clusters in grouped_by_line.values() for c in clusters
            ]

            # Sortowanie: priorytet dla najbliższego słupka i najszybszego odjazdu
            # (każde 100 m odległości waży 1 pkt równoważny 1 min oczekiwania)
            deduped_connections.sort(
                key=lambda c: (
                    c["in_minutes"] + (c["walk_dist_m"] / 100.0),
                    c["walk_dist_m"],
                    c["in_minutes"],
                    c["travel_time_min"],
                )
            )

            for idx_c, c in enumerate(deduped_connections[:limit]):
                c.pop("_arr_rel_sec", None)
                c.pop("_rel_sec", None)
                c["is_recommended"] = idx_c == 0
                connections.append(c)

    # Na mapie (routes + entry_stops + reachable_targets) wyświetlamy WYŁĄCZNIE linie
    # i słupki wejściowe mające odjazd w ciągu najbliższej godziny (in_minutes <= 60).
    active_within_hour_pairs = set()
    reachable_targets = set()
    for c in connections:
        if c["in_minutes"] <= 60:
            active_within_hour_pairs.add((c["line"], c["shape_id"], c["start_stop_tag"]))
            for t_name in c.get("targets", [c["target_zespol"]]):
                reachable_targets.add(t_name)

    entry_stops_map = {}
    routes_map = {}

    for fr in feeder_rows:
        if (fr["line"], fr["shape_id"], fr["start_stop_tag"]) not in active_within_hour_pairs:
            continue
        stag = fr["start_stop_tag"]
        if stag not in entry_stops_map:
            entry_stops_map[stag] = {
                "stop_tag": stag,
                "label": f"{fr['start_zespol_nazwa']} {fr['start_nr_slupka']}",
                "walk_dist_m": int(fr["walk_dist_m"]),
                "lon": float(fr["start_lon"]),
                "lat": float(fr["start_lat"]),
                "types": set(),
                "lines": set(),
                "targets": set(),
            }
        entry_stops_map[stag]["types"].add(fr["transport_type"])
        entry_stops_map[stag]["lines"].add(fr["line"])
        entry_stops_map[stag]["targets"].add(fr["target_zespol"])

        rkey = f"{stag}|{fr['line']}|{fr['shape_id']}"
        existing = routes_map.get(rkey)
        if existing is None or fr["target_seq"] > existing["target_seq"]:
            routes_map[rkey] = {
                "route_key": rkey,
                "start_stop_tag": stag,
                "start_label": f"{fr['start_zespol_nazwa']} {fr['start_nr_slupka']}",
                "line": fr["line"],
                "transport_type": fr["transport_type"],
                "is_night": fr["transport_type"] == "night",
                "shape_id": fr["shape_id"],
                "headsign": fr["headsign"],
                "target_zespol": fr["target_zespol"],
                "targets": set(existing["targets"]) if existing else set(),
                "target_seq": fr["target_seq"],
                "travel_time_min": float(fr["travel_time_min"]),
                "intermediate_stops_count": int(fr["intermediate_stops_count"]),
                "start_frac": float(fr["start_frac"]),
                "target_frac": float(fr["target_frac"]),
                "geometry": json.loads(fr["segment_geojson"]),
            }
        routes_map[rkey]["targets"].add(fr["target_zespol"])

    def _entry_stop_type(types_set):
        if "tram" in types_set and ("bus" in types_set or "night" in types_set):
            return "mixed"
        if "tram" in types_set:
            return "tram"
        if "bus" in types_set:
            return "bus"
        return "night"

    entry_stops_features = [
        {
            "type": "Feature",
            "id": s["stop_tag"],
            "geometry": {"type": "Point", "coordinates": [s["lon"], s["lat"]]},
            "properties": {
                "stop_tag": s["stop_tag"],
                "label": s["label"],
                "walk_dist_m": s["walk_dist_m"],
                "transport_type": _entry_stop_type(s["types"]),
                "lines": sorted(s["lines"], key=_sort_line_key),
                "targets": sorted(s["targets"]),
            },
        }
        for s in sorted(entry_stops_map.values(), key=lambda x: x["walk_dist_m"])
    ]

    route_features = [
        {
            "type": "Feature",
            "id": r["route_key"],
            "geometry": r["geometry"],
            "properties": {
                "route_key": r["route_key"],
                "start_stop_tag": r["start_stop_tag"],
                "start_label": r["start_label"],
                "line": r["line"],
                "transport_type": r["transport_type"],
                "is_night": r["is_night"],
                "shape_id": r["shape_id"],
                "headsign": r["headsign"],
                "target_zespol": r["target_zespol"],
                "targets": sorted(r["targets"]),
                "travel_time_min": r["travel_time_min"],
                "intermediate_stops_count": r["intermediate_stops_count"],
                "start_frac": r["start_frac"],
                "target_frac": r["target_frac"],
            },
        }
        for r in routes_map.values()
    ]

    target_hub_features = [
        {
            "type": "Feature",
            "id": h["zespol_id"],
            "geometry": {"type": "Point", "coordinates": [float(h["lon"]), float(h["lat"])]},
            "properties": {
                "zespol_id": h["zespol_id"],
                "nazwa": h["nazwa"],
                "reachable": h["nazwa"] in reachable_targets,
                "is_home": False,
                "lines": sorted(h["lines"], key=_sort_line_key),
            },
        }
        for h in hub_rows
    ]

    return {
        "at_destination": False,
        "destination_info": None,
        "query": {
            "lat": lat,
            "lon": lon,
            "radius_m": radius_m,
            "timezone": "Europe/Warsaw",
            "current_time": now_waw.strftime("%H:%M:%S"),
            "service_date": today.isoformat(),
        },
        "summary": {
            "entry_stops_count": len(entry_stops_features),
            "routes_count": len(route_features),
            "connections_count": len(connections),
            "reachable_targets": sorted(reachable_targets),
        },
        "search_circle": {
            "type": "Feature",
            "geometry": json.loads(circle_json) if circle_json else None,
            "properties": {"radius_m": radius_m},
        },
        "target_hubs": {
            "type": "FeatureCollection",
            "features": target_hub_features,
        },
        "entry_stops": {
            "type": "FeatureCollection",
            "features": entry_stops_features,
        },
        "routes": {
            "type": "FeatureCollection",
            "features": route_features,
        },
        "connections": connections,
        "live_vehicles": [],
    }
