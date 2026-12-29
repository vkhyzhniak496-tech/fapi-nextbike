from fastapi import APIRouter, HTTPException, Response

from modules.bikes.charts import generate_station_chart
from modules.bikes.storage import get_cached_stations
from modules.bikes.worker import load_stations_geojson_from_db

router = APIRouter(tags=["Veturilo Bikeshare & Analytics"])


@router.get("/bikes/citybikes/warsaw")
@router.get("/bikes/warsaw", include_in_schema=False)
async def get_warsaw_bikes_live():
    """
    Zwraca GeoJSON stacji Veturilo (CityBikes API v2) z pamięci podręcznej RAM
    lub — gdy sieć jest niedostępna / po starcie — ze znormalizowanej tabeli veturilo_stacja.
    """
    cached = get_cached_stations()
    if cached and cached.get("features"):
        return cached
    return await load_stations_geojson_from_db()


@router.get("/analytics/station/{station_id}/chart.png")
async def get_station_chart_endpoint(station_id: str, name: str = "Stacja"):
    """Generuje wykres PNG 24h historii rotacji rowerów dla wybranej stacji."""
    img_bytes = await generate_station_chart(station_id=station_id, station_name=name)
    if not img_bytes:
        raise HTTPException(status_code=404, detail="Brak danych do wygenerowania wykresu dla podanej stacji")

    return Response(
        content=img_bytes,
        media_type="image/png",
        headers={"Cache-Control": "public, max-age=30"},
    )
