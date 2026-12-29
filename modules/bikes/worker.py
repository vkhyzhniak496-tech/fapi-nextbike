import asyncio
from datetime import datetime
import json
import logging
from typing import Any, Dict, List, Optional, Tuple
from zoneinfo import ZoneInfo
import httpx

from config import HTTP_HEADERS
from core.database import get_pool
from modules.bikes.storage import set_cached_stations

logger = logging.getLogger(__name__)

WARSAW_TZ = ZoneInfo("Europe/Warsaw")
CITYBIKES_WARSAW_URL = "https://api.citybik.es/v2/networks/veturilo-nextbike-warsaw"

POLL_INTERVAL_LIVE_SEC = 45
POLL_INTERVAL_UNAVAILABLE_SEC = 15 * 60  # 15 min gdy sieć Veturilo jest chwilowo niedostępna (404 / poza sezonem)

# Pamięć podręczna w RAM filtrująca zbędne snapshoty historyczne (zapisujemy tylko delty)
LAST_KNOWN_STATE: Dict[str, Tuple[int, int]] = {}


def _parse_iso_timestamp(value: Any) -> Optional[datetime]:
    if not value or not isinstance(value, str):
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None


async def save_snapshots_to_postgres(
    stations_live_batch: List[tuple], snapshots_delta_batch: List[tuple]
) -> None:
    """
    Idempotentnie zapisuje strumień CityBikes API v2 do znormalizowanego schematu:
    1. veturilo_stacja (słownik + bieżący stan + geometria EPSG:2180),
    2. station_snapshots (historia zmian stanu rowerów i wolnych stojaków).
    """
    if not stations_live_batch and not snapshots_delta_batch:
        return

    pool = get_pool()
    try:
        async with pool.acquire() as conn:
            async with conn.transaction():
                if stations_live_batch:
                    await conn.execute(
                        """
                        INSERT INTO veturilo_stacja (
                            station_id, citybikes_uid, nazwa, capacity,
                            free_bikes, empty_slots, is_active,
                            geom_2180, citybikes_ts, aktualizacja_at
                        )
                        SELECT
                            station_id,
                            citybikes_uid,
                            nazwa,
                            capacity,
                            free_bikes,
                            empty_slots,
                            TRUE,
                            ST_Transform(ST_SetSRID(ST_MakePoint(lon, lat), 4326), 2180),
                            citybikes_ts,
                            CURRENT_TIMESTAMP
                        FROM UNNEST(
                            $1::text[], $2::text[], $3::text[], $4::smallint[],
                            $5::smallint[], $6::smallint[],
                            $7::double precision[], $8::double precision[],
                            $9::timestamptz[]
                        ) AS t(
                            station_id, citybikes_uid, nazwa, capacity,
                            free_bikes, empty_slots, lon, lat, citybikes_ts
                        )
                        ON CONFLICT (station_id) DO UPDATE SET
                            citybikes_uid = COALESCE(EXCLUDED.citybikes_uid, veturilo_stacja.citybikes_uid),
                            nazwa = EXCLUDED.nazwa,
                            capacity = COALESCE(EXCLUDED.capacity, veturilo_stacja.capacity),
                            free_bikes = EXCLUDED.free_bikes,
                            empty_slots = EXCLUDED.empty_slots,
                            is_active = TRUE,
                            geom_2180 = EXCLUDED.geom_2180,
                            citybikes_ts = COALESCE(EXCLUDED.citybikes_ts, veturilo_stacja.citybikes_ts),
                            aktualizacja_at = CURRENT_TIMESTAMP;
                        """,
                        [r[0] for r in stations_live_batch],
                        [r[1] for r in stations_live_batch],
                        [r[2] for r in stations_live_batch],
                        [r[3] for r in stations_live_batch],
                        [r[4] for r in stations_live_batch],
                        [r[5] for r in stations_live_batch],
                        [r[6] for r in stations_live_batch],
                        [r[7] for r in stations_live_batch],
                        [r[8] for r in stations_live_batch],
                    )

                if snapshots_delta_batch:
                    await conn.execute(
                        """
                        INSERT INTO station_snapshots (station_id, "timestamp", bikes, empty_slots)
                        SELECT station_id, ts, bikes, empty_slots
                        FROM UNNEST($1::text[], $2::timestamptz[], $3::int[], $4::smallint[])
                            AS t(station_id, ts, bikes, empty_slots)
                        ON CONFLICT (station_id, "timestamp") DO NOTHING;
                        """,
                        [r[0] for r in snapshots_delta_batch],
                        [r[1] for r in snapshots_delta_batch],
                        [r[2] for r in snapshots_delta_batch],
                        [r[3] for r in snapshots_delta_batch],
                    )
    except Exception as e:
        logger.error("[BIKES] Błąd transakcji zapisu bazy: %s", e)


async def load_stations_geojson_from_db() -> Dict[str, Any]:
    """Buduje GeoJSON z veturilo_stacja w PostGIS jako fallback gdy CityBikes API jest niedostępne."""
    pool = get_pool()
    async with pool.acquire() as conn:
        geojson_str = await conn.fetchval(
            """
            SELECT json_build_object(
                'type', 'FeatureCollection',
                'system_name', 'VETURILO 3.0',
                'network_status', 'offline_cached',
                'total_stations', COUNT(*),
                'last_update', MAX(aktualizacja_at),
                'features', COALESCE(json_agg(
                    json_build_object(
                        'type', 'Feature',
                        'id', station_id,
                        'geometry', ST_AsGeoJSON(ST_Transform(geom_2180, 4326))::json,
                        'properties', json_build_object(
                            'id', station_id,
                            'uid', citybikes_uid,
                            'name', nazwa,
                            'capacity', capacity,
                            'free_bikes', free_bikes,
                            'empty_slots', empty_slots,
                            'occupancy_pct', CASE
                                WHEN (free_bikes + empty_slots) > 0
                                THEN ROUND((free_bikes::numeric / (free_bikes + empty_slots)) * 100, 1)
                                ELSE 0.0
                            END,
                            'is_active', is_active,
                            'updated_at', aktualizacja_at
                        )
                    )
                    ORDER BY nazwa ASC
                ), '[]'::json)
            )::text
            FROM veturilo_stacja
            WHERE geom_2180 IS NOT NULL
              AND is_active = TRUE;
            """
        )
    return json.loads(geojson_str) if geojson_str else {
        "type": "FeatureCollection",
        "system_name": "VETURILO 3.0",
        "network_status": "offline_cached",
        "total_stations": 0,
        "features": [],
    }


async def bike_history_poller_worker() -> None:
    """
    Worker odpytujący CityBikes API v2 dla Warszawy, zasilający veturilo_stacja
    oraz station_snapshots i odświeżający GeoJSON w RAM.
    Przy niedostępności sieci (404 / przerwa sezonowa) przechodzi w spokojny tryb 15-min backoffu.
    """
    backoff_delay = POLL_INTERVAL_LIVE_SEC
    unavailable_logged = False
    LAST_KNOWN_STATE.clear()

    async with httpx.AsyncClient(
        timeout=20.0, follow_redirects=True, headers=HTTP_HEADERS
    ) as client:
        logger.info("[BIKES] Uruchomiono worker telemetrii Veturilo (CityBikes API v2)...")
        while True:
            try:
                res = await client.get(CITYBIKES_WARSAW_URL)

                if res.status_code == 200:
                    if unavailable_logged:
                        logger.info("[BIKES] Sieć Veturilo ponownie dostępna w CityBikes API!")
                        unavailable_logged = False
                    backoff_delay = POLL_INTERVAL_LIVE_SEC

                    network_data = res.json().get("network", {})
                    stations = network_data.get("stations", [])

                    now_warsaw_dt = datetime.now(WARSAW_TZ)
                    now_warsaw_iso = now_warsaw_dt.isoformat()

                    features = []
                    stations_live_batch = []
                    snapshots_delta_batch = []

                    for st in stations:
                        lat = st.get("latitude")
                        lng = st.get("longitude")
                        if lat is None or lng is None:
                            continue

                        s_id = str(st.get("id"))
                        extra = st.get("extra") or {}
                        cb_uid = str(extra["uid"]) if extra.get("uid") is not None else None
                        s_name = str(st.get("name") or "Stacja")
                        current_bikes = max(0, int(st.get("free_bikes") or 0))
                        empty_slots = max(0, int(st.get("empty_slots") or 0))
                        raw_slots = extra.get("slots")
                        capacity = (
                            max(0, int(raw_slots))
                            if raw_slots is not None and str(raw_slots).isdigit()
                            else (current_bikes + empty_slots)
                        )
                        lat_val = float(lat)
                        lon_val = float(lng)
                        cb_ts = _parse_iso_timestamp(st.get("timestamp"))

                        stations_live_batch.append((
                            s_id, cb_uid, s_name, capacity,
                            current_bikes, empty_slots, lon_val, lat_val, cb_ts,
                        ))

                        state_pair = (current_bikes, empty_slots)
                        if LAST_KNOWN_STATE.get(s_id) != state_pair:
                            snapshots_delta_batch.append((s_id, now_warsaw_dt, current_bikes, empty_slots))
                            LAST_KNOWN_STATE[s_id] = state_pair

                        total = current_bikes + empty_slots
                        pct = round((current_bikes / total) * 100, 1) if total > 0 else 0.0
                        features.append({
                            "type": "Feature",
                            "id": s_id,
                            "geometry": {
                                "type": "Point",
                                "coordinates": [lon_val, lat_val],
                            },
                            "properties": {
                                "id": s_id,
                                "uid": cb_uid,
                                "name": s_name,
                                "capacity": capacity,
                                "free_bikes": current_bikes,
                                "empty_slots": empty_slots,
                                "occupancy_pct": pct,
                                "is_active": True,
                                "updated_at": now_warsaw_iso,
                            },
                        })

                    if stations_live_batch:
                        await save_snapshots_to_postgres(stations_live_batch, snapshots_delta_batch)

                    geojson_payload = {
                        "type": "FeatureCollection",
                        "system_name": network_data.get("name", "VETURILO 3.0"),
                        "network_status": "live",
                        "total_stations": len(features),
                        "last_update": now_warsaw_iso,
                        "features": features,
                    }
                    set_cached_stations(geojson_payload)

                elif res.status_code == 404:
                    if not unavailable_logged:
                        logger.info(
                            "[BIKES] Sieć Veturilo niedostępna w CityBikes API (HTTP 404). "
                            "Przechodzę w tryb czuwania — sprawdzam ponownie co %d min.",
                            POLL_INTERVAL_UNAVAILABLE_SEC // 60,
                        )
                        unavailable_logged = True
                    backoff_delay = POLL_INTERVAL_UNAVAILABLE_SEC

                elif res.status_code == 429:
                    retry_after = res.headers.get("Retry-After")
                    wait_time = int(retry_after) if retry_after and retry_after.isdigit() else 120
                    logger.warning("[BIKES] 429 Rate Limit z CityBikes. Pauza na %ds...", wait_time)
                    backoff_delay = wait_time

                else:
                    logger.warning("[BIKES] CityBikes API status: %d. Ponawiam za 120s.", res.status_code)
                    backoff_delay = 120

            except asyncio.CancelledError:
                logger.info("[BIKES] Worker Veturilo zatrzymany pomyślnie.")
                break
            except Exception as e:
                logger.warning("[BIKES] Błąd w pętli Veturilo: %s", e)
                backoff_delay = 120

            await asyncio.sleep(backoff_delay)
