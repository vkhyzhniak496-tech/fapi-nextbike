import asyncio
from contextlib import asynccontextmanager
import logging

from fastapi import FastAPI, HTTPException, Request, Response
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from starlette.exceptions import HTTPException as StarletteHTTPException

from config import RESOURCES_DIR
from core.database import close_db_pool, get_pool, init_db_pool
from modules.bikes.router import router as bikes_router
from modules.bikes.worker import bike_history_poller_worker
from modules.gtfs.loader import gtfs_daily_sync_worker
from modules.gtfs.router import router as gtfs_router
from modules.infrastructure.router import router as infra_router

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s"
)
logger = logging.getLogger("main")


@asynccontextmanager
async def lifespan(app: FastAPI):
    logger.info("Łączenie z bazą PostgreSQL / PostGIS...")
    await init_db_pool()

    bikes_task = asyncio.create_task(bike_history_poller_worker())
    gtfs_task = asyncio.create_task(gtfs_daily_sync_worker())
    all_tasks = [bikes_task, gtfs_task]

    try:
        yield
    finally:
        logger.info("Zamykanie zadań w tle i puli PostgreSQL...")
        for t in all_tasks:
            if not t.done():
                t.cancel()
        await asyncio.gather(*all_tasks, return_exceptions=True)
        await close_db_pool()
        logger.info("System zamknięty pomyślnie.")


app = FastAPI(
    title="Warsaw Transit & Safe Cycleways GIS",
    lifespan=lifespan,
)

# Rejestracja aktywnych routerów
app.include_router(bikes_router)
app.include_router(infra_router)
app.include_router(gtfs_router)

# Zasoby statyczne
app.mount("/static", StaticFiles(directory=RESOURCES_DIR / "static"), name="static")


@app.get("/health/check")
async def health_check():
    pool = get_pool()
    async with pool.acquire() as conn:
        version = await conn.fetchval("SELECT postgis_full_version();")
    return {
        "status": "running",
        "service": "Warsaw GIS Engine (PostgreSQL + PostGIS)",
        "postgis": version.split(" ")[0] if version else "OK"
    }


@app.get("/")
def root():
    return RedirectResponse(url="/map")


@app.get("/map", response_class=HTMLResponse)
async def get_map_view():
    html_file = RESOURCES_DIR / "templates" / "index.html"
    if not html_file.exists():
        raise HTTPException(status_code=404, detail="Brak pliku index.html w templates")
    return HTMLResponse(html_file.read_text(encoding="utf-8"))


@app.get("/stations")
async def list_stations():
    """Zwraca listę zarejestrowanych stacji Veturilo ze znormalizowanej tabeli veturilo_stacja."""
    pool = get_pool()
    async with pool.acquire() as conn:
        rows = await conn.fetch("""
            SELECT
                station_id,
                citybikes_uid,
                nazwa AS name,
                ROUND(ST_Y(ST_Transform(geom_2180, 4326))::numeric, 6)::float AS lat,
                ROUND(ST_X(ST_Transform(geom_2180, 4326))::numeric, 6)::float AS lng,
                capacity,
                free_bikes,
                empty_slots,
                is_active,
                aktualizacja_at
            FROM veturilo_stacja
            WHERE is_active = TRUE
            ORDER BY nazwa ASC;
        """)
        return [dict(r) for r in rows]


@app.get("/favicon.ico", include_in_schema=False)
async def favicon():
    return Response(status_code=204)


@app.middleware("http")
async def add_no_cache_headers(request: Request, call_next):
    response = await call_next(request)
    if request.url.path.startswith(("/static/", "/network/", "/map")):
        response.headers["Cache-Control"] = "no-cache, no-store, must-revalidate"
        response.headers["Pragma"] = "no-cache"
        response.headers["Expires"] = "0"
    return response


@app.exception_handler(StarletteHTTPException)
async def custom_http_exception_handler(request: Request, exc: StarletteHTTPException):
    if exc.status_code == 404:
        accept_header = request.headers.get("accept", "")
        if "text/html" in accept_header:
            template_path = RESOURCES_DIR / "templates" / "404.html"
            if template_path.exists():
                return HTMLResponse(
                    content=template_path.read_text(encoding="utf-8"),
                    status_code=404
                )
        return JSONResponse(status_code=404, content={"detail": exc.detail or "Nie znaleziono zasobu"})
    return JSONResponse(status_code=exc.status_code, content={"detail": exc.detail})


if __name__ == "__main__":
    import uvicorn
    uvicorn.run("main:app", host="0.0.0.0", port=8000, reload=False)