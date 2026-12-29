import logging
from typing import Optional
from fastapi import APIRouter, BackgroundTasks, HTTPException, Response
from pydantic import BaseModel

from core.database import get_pool
from modules.infrastructure.overpass import sync_cycleways_task

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/network", tags=["Infrastructure Network GIS"])


class SyncCustomRequest(BaseModel):
    bbox: Optional[str] = None


# ==============================================================================
# 1. TRASY ROWEROWE (infra_odcinek_rowerowy — EPSG:2180 -> GeoJSON EPSG:4326)
# ==============================================================================

@router.get("/safe-cycleways")
async def get_safe_cycleways(response: Response) -> Response:
    """Zwraca znormalizowane trasy rowerowe z infra_odcinek_rowerowy w GeoJSON."""
    query = """
    SELECT json_build_object(
        'type', 'FeatureCollection',
        'generator', 'postgis-infra-odcinek-rowerowy',
        'features', COALESCE(json_agg(
            json_build_object(
                'type', 'Feature',
                'id', way_id,
                'properties', json_build_object(
                    'way_id', way_id,
                    'infra_type', infra_type,
                    'nazwa', nazwa,
                    'highway', highway,
                    'maxspeed_kmh', maxspeed_kmh,
                    'is_oneway', is_oneway,
                    'dlugosc_m', dlugosc_m
                ),
                'geometry', ST_AsGeoJSON(ST_Transform(geom_2180, 4326))::json
            )
        ), '[]'::json)
    )::text
    FROM infra_odcinek_rowerowy
    WHERE geom_2180 IS NOT NULL;
    """
    pool = get_pool()
    async with pool.acquire() as conn:
        geojson_str = await conn.fetchval(query)

    if not geojson_str:
        raise HTTPException(status_code=404, detail="Baza tras rowerowych jest pusta.")

    response.headers["Cache-Control"] = "public, max-age=3600"
    return Response(content=geojson_str, media_type="application/json")


@router.post("/safe-cycleways/sync")
async def trigger_cycleways_sync(
    background_tasks: BackgroundTasks,
    payload: Optional[SyncCustomRequest] = None,
):
    bbox = payload.bbox if payload and payload.bbox else None
    background_tasks.add_task(sync_cycleways_task, bbox)
    return {
        "status": "accepted",
        "message": "Synchronizacja dróg rowerowych uruchomiona w tle.",
        "target": bbox if bbox else "Cała Warszawa (4 kafelki)",
    }


# ==============================================================================
# 2. TOROWISKA TRAMWAJOWE (infra_odcinek_toru — statyczne prędkości + NULL)
# ==============================================================================

@router.get("/tram")
@router.get("/tram/tracks")
async def get_tram_network(response: Response) -> Response:
    """Zwraca sieć torowisk z infra_odcinek_toru w GeoJSON (zachowując NULL dla maxspeed_kmh)."""
    query = """
    SELECT json_build_object(
        'type', 'FeatureCollection',
        'generator', 'postgis-infra-odcinek-toru',
        'features', COALESCE(json_agg(
            json_build_object(
                'type', 'Feature',
                'id', way_id,
                'properties', json_build_object(
                    'way_id', way_id,
                    'maxspeed_kmh', maxspeed_kmh,
                    'dlugosc_m', dlugosc_m,
                    'is_oneway', is_oneway
                ),
                'geometry', ST_AsGeoJSON(ST_Transform(geom_2180, 4326))::json
            )
        ), '[]'::json)
    )::text
    FROM infra_odcinek_toru
    WHERE geom_2180 IS NOT NULL;
    """
    pool = get_pool()
    async with pool.acquire() as conn:
        geojson_str = await conn.fetchval(query)

    response.headers["Cache-Control"] = "public, max-age=300"
    return Response(
        content=geojson_str or '{"type":"FeatureCollection","features":[]}',
        media_type="application/json",
    )
