import json
import logging
from datetime import datetime, timedelta
from typing import Optional
from zoneinfo import ZoneInfo

from fastapi import APIRouter, BackgroundTasks, HTTPException, Query, Response
from pydantic import BaseModel

from core.database import get_pool
from modules.gtfs.loader import get_gtfs_stats, get_sync_state, sync_gtfs_to_postgis

logger = logging.getLogger(__name__)

WARSAW_TZ = ZoneInfo("Europe/Warsaw")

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
                WHEN COUNT(DISTINCT sl.transport_type) > 1 THEN 'mixed'
                ELSE MIN(sl.transport_type)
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
            ) AS bus_lines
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
                    'bus_lines', sa.bus_lines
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
                  AND d.departure_sec >= 86400
                  AND d.departure_sec BETWEEN ($4 + 86400 - 60) AND ($4 + 86400 + $5)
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
