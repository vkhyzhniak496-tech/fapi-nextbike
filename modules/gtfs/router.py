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
HOME_RADIUS_M = 250
NEAREST_CANDIDATE_STOPS_LIMIT = 60
MAX_FEEDER_SEARCH_M = 1500
FREQ_COMPARE_RADIUS_M = 500
FREQ_WALK_DIVISOR_M = 75.0
FREQ_DEPARTURE_WEIGHT = 2.0
TRAM_CORRIDOR_BONUS_PTS = 5.0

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
    limit: int = Query(30, ge=1, le=60, description="Maksymalna liczba połączeń w odpowiedzi"),
    window_min: int = Query(60, ge=15, le=360, description="Okno czasowe odjazdów w minutach (domyślnie 60)"),
    at_time: Optional[str] = Query(None, pattern=r"^\d{2}:\d{2}$", description="Opcjonalna godzina symulacji HH:MM (Europe/Warsaw)"),
):
    """
    Radar bezpośredniego dojazdu na Dolny Mokotów (Warneńska, Tor Stegny, Mangalia, Czarnomorska, Stegny).
    1. Jeśli w promieniu <= 250 m (HOME_RADIUS_M) jest którykolwiek z 5 docelowych zespołów,
       zwraca at_destination=True bez wyznaczania tras.
    2. W przeciwnym razie szuka aktywnych przystanków w maksymalnym promieniu 1,5 km
       (MAX_FEEDER_SEARCH_M = 1500 m, okno odjazdów <= 60 min):
       - gdy w promieniu <= 500 m jest > 1 aktywny zespół, ocenia je wg
         (kursy_h * 2 - dist / 75 + 5 pkt premii za tramwaj);
       - jeśli w promieniu <= 500 m występują jednocześnie przystanki tramwajowe i autobusowe,
         łączy w jeden strumień czasowy odjazdy z najlepszego zespołu tramwajowego
         i najlepszego zespołu autobusowego (sortując po czasie odjazdu i odległości);
       - gdy w promieniu <= 500 m jest <= 1 aktywny zespół, wybiera najbliższy aktywny zespół w 1,5 km.
    3. Każda trasa prowadzona jest wyłącznie do pierwszego napotkanego z 5 przystanków docelowych.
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
        # 1. 4 docelowe węzły na Dolnym Mokotowie (zawsze zwracane jako markery)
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

        # 2. Detekcja „Jesteś w domu”: dowolny z 4 docelowych zespołów w promieniu <= 250 m
        nearest_home = await conn.fetchrow(
            """
            WITH user_pt AS (
                SELECT ST_Transform(ST_SetSRID(ST_MakePoint($1, $2), 4326), 2180) AS geom_2180
            )
            SELECT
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
            ORDER BY distance_m ASC
            LIMIT 1;
            """,
            lon,
            lat,
            targets_list,
            HOME_RADIUS_M,
        )

        if nearest_home is not None:
            home_zespol = nearest_home["zespol_nazwa"]
            home_dist_m = int(nearest_home["distance_m"])
            home_hub_features = [
                {
                    "type": "Feature",
                    "id": h["zespol_id"],
                    "geometry": {"type": "Point", "coordinates": [float(h["lon"]), float(h["lat"])]},
                    "properties": {
                        "zespol_id": h["zespol_id"],
                        "nazwa": h["nazwa"],
                        "reachable": h["nazwa"] == home_zespol,
                        "is_home": h["nazwa"] == home_zespol,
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
                    "home_radius_m": HOME_RADIUS_M,
                    "message": f"Jesteś już w domu! Do zespołu {home_zespol} masz tylko {home_dist_m} m.",
                },
                "query": {
                    "lat": lat,
                    "lon": lon,
                    "timezone": "Europe/Warsaw",
                    "current_time": now_waw.strftime("%H:%M:%S"),
                    "service_date": today.isoformat(),
                },
                "summary": {
                    "nearest_stop_label": None,
                    "nearest_stop_dist_m": None,
                    "selected_stops": [],
                    "departures_per_hour": 0,
                    "selection_reason": "at_destination",
                    "closer_stop_skipped": None,
                    "entry_stops_count": 0,
                    "routes_count": 0,
                    "connections_count": 0,
                    "reachable_targets": [home_zespol],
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

        # 3. Najbliższe słupki wejściowe z podgrafu gtfs_mokotow_feeder (KNN po GIST)
        feeder_rows = await conn.fetch(
            """
            WITH user_pt AS (
                SELECT ST_Transform(ST_SetSRID(ST_MakePoint($1, $2), 4326), 2180) AS geom_2180
            ),
            nearest_stops AS (
                SELECT
                    f.start_stop_tag,
                    MIN(ST_Distance(f.start_geom_2180, u.geom_2180)) AS dist_m
                FROM gtfs_mokotow_feeder f
                CROSS JOIN user_pt u
                WHERE ST_DWithin(f.start_geom_2180, u.geom_2180, $3::double precision)
                GROUP BY f.start_stop_tag
                ORDER BY dist_m ASC
                LIMIT $4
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
                ROUND(ns.dist_m::numeric, 0)::int AS walk_dist_m,
                ST_X(ST_Transform(f.start_geom_2180, 4326)) AS start_lon,
                ST_Y(ST_Transform(f.start_geom_2180, 4326)) AS start_lat,
                ST_AsGeoJSON(ST_Transform(f.segment_geom_2180, 4326)) AS segment_geojson
            FROM nearest_stops ns
            JOIN gtfs_mokotow_feeder f ON f.start_stop_tag = ns.start_stop_tag
            ORDER BY ns.dist_m ASC, f.travel_time_sec ASC, f.target_seq ASC;
            """,
            lon,
            lat,
            MAX_FEEDER_SEARCH_M,
            NEAREST_CANDIDATE_STOPS_LIMIT,
        )

        # 4. Najbliższe planowane odjazdy (<= window_min) -> wybór optymalnego zespołu
        #    (kompromis odległości dojścia i częstotliwości kursów w oknie 60 min)
        connections = []
        nearest_stop_label = None
        nearest_stop_dist_m = None
        selected_stops_summary = []
        selected_departures_per_hour = 0
        selection_reason = "no_departures"
        closer_stop_skipped = None

        if feeder_rows:
            unique_start_stops = sorted({r["start_stop_tag"] for r in feeder_rows})
            if now_sec < 6 * 3600:
                has_yesterday = await conn.fetchval(
                    """
                    SELECT EXISTS (
                        SELECT 1
                        FROM gtfs_stop_departures
                        WHERE stop_tag = ANY($1::text[])
                          AND service_date = $2
                        LIMIT 1
                    );
                    """,
                    unique_start_stops,
                    yesterday,
                )
                night_carryover_date = yesterday if has_yesterday else today
            else:
                night_carryover_date = yesterday

            dep_rows = await conn.fetch(
                """
                WITH candidate_deps AS (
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
                night_carryover_date,
                now_sec,
                window_sec,
                tomorrow,
            )

            feeder_by_key = {}
            for fr in feeder_rows:
                key = (fr["start_stop_tag"], fr["line"], fr["shape_id"])
                feeder_by_key.setdefault(key, []).append(fr)

            # Zbuduj kandydatów odjazdów (<= 60 min) per zespół przystankowy, z deduplikacją kursów
            raw_by_zespol = {}
            for dr in dep_rows:
                key = (dr["stop_tag"], dr["line"], dr["shape_id"])
                matched_targets = feeder_by_key.get(key)
                if not matched_targets:
                    continue
                # Podgraf gwarantuje pierwszy napotkany z 5 docelowych przystanków (target_seq ASC)
                primary = matched_targets[0]

                rel_sec = int(dr["rel_sec"])
                in_min = max(0, rel_sec // 60)
                if in_min > 60:
                    continue

                travel_sec = int(primary["travel_time_sec"])
                travel_min = float(primary["travel_time_min"])
                arr_rel_sec = rel_sec + travel_sec
                arr_mod = (int(dr["departure_sec"]) + travel_sec) % 86400
                arr_hh = arr_mod // 3600
                arr_mm = (arr_mod % 3600) // 60
                walk_dist_m = int(primary["walk_dist_m"])

                raw_by_zespol.setdefault(primary["start_zespol_id"], []).append(
                    {
                        "route_key": f"{primary['start_stop_tag']}|{primary['line']}|{primary['shape_id']}",
                        "start_stop_tag": primary["start_stop_tag"],
                        "start_zespol_nazwa": primary["start_zespol_nazwa"],
                        "start_label": f"{primary['start_zespol_nazwa']} {primary['start_nr_slupka']}",
                        "walk_dist_m": walk_dist_m,
                        "line": primary["line"],
                        "transport_type": primary["transport_type"],
                        "is_night": primary["transport_type"] == "night",
                        "shape_id": primary["shape_id"],
                        "headsign": primary["headsign"],
                        "target_zespol": primary["target_zespol"],
                        "also_reaches": [],
                        "targets": [primary["target_zespol"]],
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

            def _dedupe_cluster_candidates(cands):
                grouped = {}
                for cand in sorted(cands, key=lambda x: x["_arr_rel_sec"]):
                    vkey = (cand["line"], cand["target_zespol"])
                    clusters = grouped.setdefault(vkey, [])
                    if clusters and abs(cand["_arr_rel_sec"] - clusters[-1]["_arr_rel_sec"]) <= 90:
                        best = clusters[-1]
                        if (cand["walk_dist_m"], cand["_rel_sec"]) < (best["walk_dist_m"], best["_rel_sec"]):
                            clusters[-1] = cand
                    else:
                        clusters.append(cand)
                return [c for clusters in grouped.values() for c in clusters]

            # Oceń aktywne zespoły (zasięg <= 1500 m):
            # - w promieniu <= 500 m każdy zespół z tramwajem dostaje premię +5 pkt,
            # - gdy w 500 m jest > 1 aktywny zespół i są zarówno tramwaj, jak i autobus,
            #   łączymy najlepszy zespół tramwajowy + najlepszy autobusowy w jeden strumień czasowy.
            cluster_stats = []
            for zid, raw_cands in raw_by_zespol.items():
                deduped = _dedupe_cluster_candidates(raw_cands)
                if not deduped:
                    continue
                freq_h = len(deduped)
                tram_cands = [c for c in deduped if c["transport_type"] == "tram"]
                bus_cands = [c for c in deduped if c["transport_type"] != "tram"]
                has_tram = len(tram_cands) > 0
                has_bus = any(c["transport_type"] == "bus" for c in deduped)
                has_night = any(c["transport_type"] == "night" for c in deduped)

                closest_cand = min(deduped, key=lambda c: (c["walk_dist_m"], c["in_minutes"]))
                min_dist = closest_cand["walk_dist_m"]
                min_in_min = min(c["in_minutes"] for c in deduped)

                tram_bonus = TRAM_CORRIDOR_BONUS_PTS if has_tram else 0.0
                score = (freq_h * FREQ_DEPARTURE_WEIGHT) - (min_dist / FREQ_WALK_DIVISOR_M) + tram_bonus

                tram_score = None
                if tram_cands:
                    tram_min_dist = min(c["walk_dist_m"] for c in tram_cands)
                    tram_score = (
                        (len(tram_cands) * FREQ_DEPARTURE_WEIGHT)
                        - (tram_min_dist / FREQ_WALK_DIVISOR_M)
                        + TRAM_CORRIDOR_BONUS_PTS
                    )

                bus_score = None
                if bus_cands:
                    bus_min_dist = min(c["walk_dist_m"] for c in bus_cands)
                    bus_score = (len(bus_cands) * FREQ_DEPARTURE_WEIGHT) - (bus_min_dist / FREQ_WALK_DIVISOR_M)

                mode = (
                    "mixed"
                    if (has_tram and (has_bus or has_night))
                    else ("tram" if has_tram else ("bus" if has_bus else "night"))
                )
                cluster_stats.append(
                    {
                        "zespol_id": zid,
                        "zespol_nazwa": closest_cand["start_zespol_nazwa"],
                        "stop_label": closest_cand["start_label"],
                        "min_dist_m": min_dist,
                        "freq_h": freq_h,
                        "has_tram": has_tram,
                        "has_bus_or_night": len(bus_cands) > 0,
                        "mode": mode,
                        "min_in_min": min_in_min,
                        "score": round(score, 3),
                        "tram_score": round(tram_score, 3) if tram_score is not None else None,
                        "bus_score": round(bus_score, 3) if bus_score is not None else None,
                        "deduped": deduped,
                    }
                )

            if cluster_stats:
                physically_closest = min(
                    cluster_stats,
                    key=lambda x: (x["min_dist_m"], not x["has_tram"], -x["freq_h"], x["min_in_min"]),
                )
                within_500 = [c for c in cluster_stats if c["min_dist_m"] <= FREQ_COMPARE_RADIUS_M]

                if len(within_500) > 1:
                    tram_in_500 = [c for c in within_500 if c["has_tram"]]
                    bus_in_500 = [c for c in within_500 if c["has_bus_or_night"]]

                    if tram_in_500 and bus_in_500:
                        best_tram = max(
                            tram_in_500,
                            key=lambda x: (x["tram_score"], x["score"], -x["min_dist_m"], x["freq_h"]),
                        )
                        best_bus = max(
                            bus_in_500,
                            key=lambda x: (x["bus_score"], x["score"], -x["min_dist_m"], x["freq_h"]),
                        )
                        if best_tram["zespol_id"] != best_bus["zespol_id"]:
                            selected_clusters = sorted(
                                [best_tram, best_bus],
                                key=lambda x: (x["min_dist_m"], -x["score"]),
                            )
                            selection_reason = "dual_corridor_tram_bus"
                        else:
                            selected_clusters = [best_tram]
                            selection_reason = (
                                "frequency_optimized"
                                if best_tram["zespol_id"] != physically_closest["zespol_id"]
                                else "nearest_active"
                            )
                    else:
                        best_single = max(
                            within_500,
                            key=lambda x: (x["score"], -x["min_dist_m"], x["freq_h"], -x["min_in_min"]),
                        )
                        selected_clusters = [best_single]
                        selection_reason = (
                            "frequency_optimized"
                            if best_single["zespol_id"] != physically_closest["zespol_id"]
                            else "nearest_active"
                        )
                else:
                    selected_clusters = [physically_closest]
                    selection_reason = "nearest_active"

                selected_ids = {cl["zespol_id"] for cl in selected_clusters}
                selected_stops_summary = [
                    {
                        "zespol_id": cl["zespol_id"],
                        "zespol_nazwa": cl["zespol_nazwa"],
                        "stop_label": cl["stop_label"],
                        "dist_m": cl["min_dist_m"],
                        "departures_per_hour": cl["freq_h"],
                        "mode": cl["mode"],
                        "score": cl["score"],
                    }
                    for cl in selected_clusters
                ]

                nearest_stop_label = selected_clusters[0]["stop_label"]
                nearest_stop_dist_m = selected_clusters[0]["min_dist_m"]

                if physically_closest["zespol_id"] not in selected_ids:
                    closer_stop_skipped = {
                        "zespol_nazwa": physically_closest["zespol_nazwa"],
                        "stop_label": physically_closest["stop_label"],
                        "dist_m": physically_closest["min_dist_m"],
                        "departures_per_hour": physically_closest["freq_h"],
                    }

                merged_raw = [c for cl in selected_clusters for c in cl["deduped"]]
                deduped_connections = _dedupe_cluster_candidates(merged_raw)
                selected_departures_per_hour = len(deduped_connections)

                deduped_connections.sort(
                    key=lambda c: (
                        c["in_minutes"],
                        c["walk_dist_m"],
                        c["travel_time_min"],
                    )
                )

                for idx_c, c in enumerate(deduped_connections[:limit]):
                    c.pop("_arr_rel_sec", None)
                    c.pop("_rel_sec", None)
                    c.pop("start_zespol_nazwa", None)
                    c["is_recommended"] = idx_c == 0
                    connections.append(c)

    # Na mapie rysujemy wyłącznie aktywne w ciągu <= 60 min trasy od najbliższego zespołu
    active_within_hour_pairs = set()
    reachable_targets = set()
    for c in connections:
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
                "zespol_id": fr["start_zespol_id"],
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
        if existing is None or fr["target_seq"] < existing["target_seq"]:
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
                "zespol_id": s["zespol_id"],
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
            "timezone": "Europe/Warsaw",
            "current_time": now_waw.strftime("%H:%M:%S"),
            "service_date": today.isoformat(),
        },
        "summary": {
            "nearest_stop_label": nearest_stop_label,
            "nearest_stop_dist_m": nearest_stop_dist_m,
            "selected_stops": selected_stops_summary,
            "departures_per_hour": selected_departures_per_hour,
            "selection_reason": selection_reason,
            "closer_stop_skipped": closer_stop_skipped,
            "entry_stops_count": len(entry_stops_features),
            "routes_count": len(route_features),
            "connections_count": len(connections),
            "reachable_targets": sorted(reachable_targets),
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
