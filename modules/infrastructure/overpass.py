import asyncio
import logging
from typing import Any, Dict, List, Optional

import httpx

from core.database import get_pool

logger = logging.getLogger(__name__)

OVERPASS_SERVERS = [
    "https://overpass-api.de/api/interpreter",
    "https://overpass.openstreetmap.fr/api/interpreter",
    "https://overpass.kumi.systems/api/interpreter",
]

OVERPASS_HEADERS = {
    "User-Agent": "WarsawTransitGIS/2.0 (urban.gis.research.warsaw@gmail.com)",
    "Accept": "application/json",
}

CYCLEWAY_TILES = [
    {"name": "SW (Mokotów, Ochota, Ursynów)", "bbox": "52.09,20.85,52.23,21.05"},
    {"name": "SE (Praga Płd, Wilanów, Wawer)", "bbox": "52.09,21.05,52.23,21.27"},
    {"name": "NW (Wola, Bemowo, Bielany)",    "bbox": "52.23,20.85,52.37,21.05"},
    {"name": "NE (Śródmieście, Praga Płn)",   "bbox": "52.23,21.05,52.37,21.27"},
]

DEFAULT_WARSAW_BBOX = "52.09,20.85,52.37,21.27"

_LANE_VALUES = {"lane", "opposite_lane", "track", "opposite_track"}
_LANE_SIDE_VALUES = {"lane", "opposite_lane", "track"}
_LANE_EXCLUDED_HW = {"motorway", "motorway_link", "trunk", "trunk_link", "primary_link"}
_TEMPO30_EXCLUDED_HW = {"motorway", "trunk", "primary", "primary_link", "secondary_link"}


def _coords_to_linestring_wkt(coords: List[Dict[str, Any]]) -> str:
    points = [f"{pt['lon']} {pt['lat']}" for pt in coords]
    return f"LINESTRING({', '.join(points)})"


def _sanitize_bbox(bbox: Optional[str]) -> str:
    if not bbox or not isinstance(bbox, str):
        return DEFAULT_WARSAW_BBOX
    val = bbox.strip()
    if val in ("", "string") or len(val.split(",")) != 4:
        return DEFAULT_WARSAW_BBOX
    return val


def _parse_maxspeed(tags: Dict[str, Any]) -> Optional[int]:
    raw = str(tags.get("maxspeed", "")).strip()
    if raw.isdigit():
        val = int(raw)
        if 0 < val <= 200:
            return val
    return None


def classify_cycleway_tags(tags: Dict[str, Any]) -> Optional[str]:
    """Klasyfikuje odcinek OSM do jednej z 4 kategorii (ddr, lane, woonerf, tempo30)."""
    highway = tags.get("highway") or ""
    if highway in ("motorway", "motorway_link"):
        return None

    if highway == "cycleway" or (
        highway in ("path", "footway", "pedestrian") and tags.get("bicycle") == "designated"
    ):
        return "ddr"

    maxspeed = _parse_maxspeed(tags)
    eff_speed = maxspeed if maxspeed is not None else 50
    cycleway = tags.get("cycleway") or ""
    busway = tags.get("busway") or ""

    has_lane_tag = (
        cycleway in _LANE_VALUES
        or tags.get("cycleway:left") in _LANE_SIDE_VALUES
        or tags.get("cycleway:right") in _LANE_SIDE_VALUES
        or tags.get("cycleway:both") in _LANE_SIDE_VALUES
        or tags.get("oneway:bicycle") == "no"
        or tags.get("cycleway:opposite") == "yes"
    )
    if (
        has_lane_tag
        and eff_speed <= 50
        and highway not in _LANE_EXCLUDED_HW
        and "lane" not in busway
        and cycleway != "share_busway"
    ):
        return "lane"

    if highway == "living_street":
        return "woonerf"

    if (
        eff_speed <= 30
        or tags.get("zone:maxspeed") == "PL:zone30"
        or highway == "residential"
    ) and highway not in _TEMPO30_EXCLUDED_HW:
        return "tempo30"

    return None


def build_cycleways_query(bbox: str) -> str:
    return f"""
    [out:json][timeout:90][maxsize:536870912];
    (
      way["highway"="cycleway"]({bbox});
      way["highway"~"^(path|footway|pedestrian)$"]["bicycle"~"^(designated|yes)$"]({bbox});
      way["cycleway"]({bbox});
      way["cycleway:left"]({bbox});
      way["cycleway:right"]({bbox});
      way["cycleway:both"]({bbox});
      way["oneway:bicycle"="no"]({bbox});
      way["highway"="living_street"]({bbox});
      way["highway"="construction"]["construction"="cycleway"]({bbox});
    );
    out body geom;
    """


async def execute_overpass_query(
    query: str, client: httpx.AsyncClient, max_retries: int = 2
) -> List[Dict[str, Any]]:
    for server in OVERPASS_SERVERS:
        for attempt in range(1, max_retries + 1):
            try:
                res = await client.post(
                    server,
                    data={"data": query},
                    headers=OVERPASS_HEADERS,
                    timeout=120.0,
                )

                if res.status_code == 200:
                    try:
                        payload = res.json()
                    except Exception:
                        break

                    if "remark" in payload and "error" in payload["remark"].lower():
                        logger.warning("[OVERPASS] Błąd składni na %s: %s", server, payload["remark"])
                        break

                    elements = payload.get("elements", [])
                    if elements:
                        logger.info("[OVERPASS] Sukces z %s. Pobrano: %d el.", server, len(elements))
                        return elements
                    break

                elif res.status_code == 429:
                    wait_time = attempt * 20
                    logger.warning("[OVERPASS] Rate Limit (429) na %s. Pauza %ds...", server, wait_time)
                    await asyncio.sleep(wait_time)

                elif res.status_code in (403, 500, 502, 504):
                    logger.warning("[OVERPASS] Status %d na %s. Zmiana mirrora...", res.status_code, server)
                    break

            except Exception as e:
                logger.warning("[OVERPASS] Błąd sieciowy z %s: %s", server, e)
                await asyncio.sleep(3)

    return []


async def save_cycleways_to_postgis(elements: List[Dict[str, Any]]) -> int:
    """Zapisuje sklasyfikowane odcinki OSM do znormalizowanej tabeli infra_odcinek_rowerowy (EPSG:2180)."""
    dedup: Dict[int, tuple] = {}
    for el in elements:
        if el.get("type") != "way" or "geometry" not in el:
            continue
        coords = el["geometry"]
        if len(coords) < 2:
            continue

        tags = el.get("tags", {})
        infra_type = classify_cycleway_tags(tags)
        if not infra_type:
            continue

        way_id = int(el["id"])
        nazwa = (tags.get("name") or "").strip() or None
        highway = (tags.get("highway") or "").strip() or None
        maxspeed_kmh = _parse_maxspeed(tags)
        is_oneway = str(tags.get("oneway", "")).strip().lower() in ("yes", "1", "true", "-1")
        linestring_wkt = _coords_to_linestring_wkt(coords)

        dedup[way_id] = (way_id, infra_type, nazwa, highway, maxspeed_kmh, is_oneway, linestring_wkt)

    if not dedup:
        return 0

    records = list(dedup.values())
    pool = get_pool()
    async with pool.acquire() as conn:
        async with conn.transaction():
            await conn.execute(
                """
                WITH src AS (
                    SELECT
                        way_id,
                        infra_type,
                        nazwa,
                        highway,
                        maxspeed_kmh,
                        is_oneway,
                        ST_Transform(ST_SetSRID(ST_GeomFromText(geom_wkt), 4326), 2180) AS geom_2180
                    FROM UNNEST(
                        $1::bigint[], $2::text[], $3::text[], $4::text[],
                        $5::smallint[], $6::boolean[], $7::text[]
                    ) AS t(way_id, infra_type, nazwa, highway, maxspeed_kmh, is_oneway, geom_wkt)
                )
                INSERT INTO infra_odcinek_rowerowy (
                    way_id, infra_type, nazwa, highway, maxspeed_kmh,
                    is_oneway, dlugosc_m, geom_2180, aktualizacja_at
                )
                SELECT
                    way_id,
                    infra_type,
                    nazwa,
                    highway,
                    maxspeed_kmh,
                    is_oneway,
                    ROUND(ST_Length(geom_2180)::numeric, 2),
                    geom_2180,
                    CURRENT_TIMESTAMP
                FROM src
                WHERE ST_Length(geom_2180) > 0
                ON CONFLICT (way_id) DO UPDATE SET
                    infra_type = EXCLUDED.infra_type,
                    nazwa = EXCLUDED.nazwa,
                    highway = EXCLUDED.highway,
                    maxspeed_kmh = EXCLUDED.maxspeed_kmh,
                    is_oneway = EXCLUDED.is_oneway,
                    dlugosc_m = EXCLUDED.dlugosc_m,
                    geom_2180 = EXCLUDED.geom_2180,
                    aktualizacja_at = CURRENT_TIMESTAMP;
                """,
                [r[0] for r in records],
                [r[1] for r in records],
                [r[2] for r in records],
                [r[3] for r in records],
                [r[4] for r in records],
                [r[5] for r in records],
                [r[6] for r in records],
            )

    return len(records)


async def sync_cycleways_task(custom_bbox: Optional[str] = None):
    logger.info("[INFRA_GIS] Synchronizacja dróg rowerowych z OSM do infra_odcinek_rowerowy...")
    sanitized = _sanitize_bbox(custom_bbox) if custom_bbox else None
    targets = [sanitized] if sanitized else [t["bbox"] for t in CYCLEWAY_TILES]

    total = 0
    async with httpx.AsyncClient(timeout=120.0) as client:
        for bbox in targets:
            elements = await execute_overpass_query(build_cycleways_query(bbox), client)
            added = await save_cycleways_to_postgis(elements)
            total += added
            await asyncio.sleep(6)

    logger.info(
        "[INFRA_GIS] Zakończono trasy rowerowe. Zapisano/zaktualizowano łącznie: %d segmentów.",
        total,
    )
