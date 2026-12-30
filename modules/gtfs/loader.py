import argparse
import asyncio
import csv
import json
import logging
import statistics
import sys
import time
import zipfile
from collections import Counter, defaultdict
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional, Tuple
from zoneinfo import ZoneInfo

import asyncpg
import httpx

from config import BASE_DIR, HTTP_HEADERS
from core.database import DATABASE_URL, get_pool

logger = logging.getLogger(__name__)

WARSAW_TZ = ZoneInfo("Europe/Warsaw")

GTFS_URL = "https://mkuran.pl/gtfs/warsaw.zip"
GTFS_RAW_DIR = BASE_DIR / "data" / "gtfs_raw"
GTFS_ZIP_PATH = GTFS_RAW_DIR / "warsaw.zip"
SCHEMA_PATH = Path(__file__).resolve().parent / "schema_gtfs.sql"

TARGET_BUS_LINES = frozenset({
    "107", "108", "116", "148", "163", "166", "172",
    "185", "187", "189", "402", "503", "519",
})
TARGET_NIGHT_LINES = frozenset({"N03", "N31", "N33", "N37", "N50", "N81", "N83"})
MOKOTOW_TARGET_ZESPOLY = ("Warneńska", "Tor Stegny", "Mangalia", "Czarnomorska", "Stegny")
REQUIRED_GTFS_FILES = (
    "routes.txt",
    "stops.txt",
    "trips.txt",
    "stop_times.txt",
    "shapes.txt",
    "calendar_dates.txt",
)

DAILY_SYNC_HOUR = 3
DAILY_SYNC_MINUTE = 30
RETRY_DELAY_SECONDS = 30 * 60
STARTUP_CHECK_DELAY_SECONDS = 20
MIN_CALENDAR_HORIZON_DAYS = 7

_SYNC_LOCK = asyncio.Lock()
_LAST_SYNC_STATE: Dict[str, Any] = {
    "running": False,
    "last_started_at": None,
    "last_finished_at": None,
    "last_result": None,
    "last_error": None,
}


def get_sync_state() -> Dict[str, Any]:
    """Zwraca bieżący stan synchronizacji GTFS w pamięci procesu."""
    return dict(_LAST_SYNC_STATE)


def _parse_gtfs_time_sec(value: str) -> int:
    """Parsuje czas GTFS HH:MM:SS (w tym wartości >= 24:00:00) na sekundy."""
    h, m, s = value.strip().split(":")
    return int(h) * 3600 + int(m) * 60 + int(s)


def _format_planned_time(dep_sec: int) -> str:
    """Formatuje liczbę sekund od północy (z zawijaniem modulo 86400) na HH:MM."""
    mod_sec = dep_sec % 86400
    hh = mod_sec // 3600
    mm = (mod_sec % 3600) // 60
    return f"{hh:02d}:{mm:02d}"


def _is_zip_from_today(zip_path: Path) -> bool:
    if not zip_path.exists() or zip_path.stat().st_size == 0:
        return False
    mtime_date = datetime.fromtimestamp(zip_path.stat().st_mtime).date()
    return mtime_date == datetime.now().date()


def _extracted_files_ready(raw_dir: Path, zip_path: Path) -> bool:
    if not zip_path.exists():
        return False
    zip_mtime = zip_path.stat().st_mtime
    for fname in REQUIRED_GTFS_FILES:
        fpath = raw_dir / fname
        if not fpath.exists() or fpath.stat().st_size == 0:
            return False
        if fpath.stat().st_mtime < zip_mtime - 1.0:
            return False
    return True


def _safe_extract_zip(zip_path: Path, target_dir: Path) -> None:
    target_resolved = target_dir.resolve()
    with zipfile.ZipFile(zip_path, "r") as zf:
        for member in zf.infolist():
            dest = (target_dir / member.filename).resolve()
            if target_resolved not in dest.parents and dest != target_resolved:
                raise ValueError(f"Niebezpieczna ścieżka w archiwum ZIP: {member.filename}")
        zf.extractall(target_dir)


def cleanup_extracted_files(raw_dir: Path = GTFS_RAW_DIR) -> int:
    """Usuwa rozpakowane pliki *.txt z data/gtfs_raw/ (oszczędność ~550 MB dysku)."""
    removed = 0
    if not raw_dir.exists():
        return removed
    for txt_file in raw_dir.glob("*.txt"):
        try:
            txt_file.unlink()
            removed += 1
        except OSError as exc:
            logger.warning("[GTFS] Nie udało się usunąć %s: %s", txt_file, exc)
    if removed:
        logger.info("[GTFS] Posprzątano %d rozpakowanych plików *.txt z %s.", removed, raw_dir)
    return removed


async def ensure_gtfs_files(
    force_download: bool = False,
    raw_dir: Path = GTFS_RAW_DIR,
    url: str = GTFS_URL,
) -> Dict[str, Any]:
    """
    Zapewnia obecność rozpakowanych plików GTFS w data/gtfs_raw/.
    Używa lokalnego cache, jeśli warsaw.zip pochodzi z dzisiaj i force_download=False.
    """
    raw_dir.mkdir(parents=True, exist_ok=True)
    zip_path = raw_dir / "warsaw.zip"
    used_cache = False

    if not force_download and _is_zip_from_today(zip_path):
        used_cache = True
        logger.info("[GTFS] Wykorzystuję lokalny cache z dzisiaj: %s", zip_path)
    else:
        logger.info("[GTFS] Pobieranie archiwum GTFS z %s ...", url)
        tmp_path = raw_dir / "warsaw.zip.tmp"
        async with httpx.AsyncClient(
            follow_redirects=True,
            timeout=httpx.Timeout(connect=30.0, read=180.0, write=30.0, pool=30.0),
            headers={"User-Agent": HTTP_HEADERS["User-Agent"]},
        ) as client:
            async with client.stream("GET", url) as resp:
                resp.raise_for_status()
                with tmp_path.open("wb") as out_f:
                    async for chunk in resp.aiter_bytes(chunk_size=1024 * 256):
                        out_f.write(chunk)
        tmp_path.replace(zip_path)
        logger.info(
            "[GTFS] Pobrano %s (%.2f MB)",
            zip_path,
            zip_path.stat().st_size / (1024 * 1024),
        )

    if force_download or not _extracted_files_ready(raw_dir, zip_path):
        if force_download:
            await asyncio.to_thread(cleanup_extracted_files, raw_dir)
        logger.info("[GTFS] Rozpakowywanie %s -> %s ...", zip_path, raw_dir)
        await asyncio.to_thread(_safe_extract_zip, zip_path, raw_dir)

    return {
        "source": "cache" if used_cache else "download",
        "zip_path": str(zip_path),
        "raw_dir": str(raw_dir),
    }


def _parse_gtfs_directory(raw_dir: Path) -> Dict[str, Any]:
    """
    Parsuje i deduplikuje przefiltrowane pliki GTFS w pamięci oraz przygotowuje
    lekką, kompaktową reprezentację odjazdów do bezpośredniego strumieniowania
    (COPY) do gtfs_stop_departures (łącząc calendar_dates.txt, trips.txt i stop_times.txt).
    """
    t0_parse = time.perf_counter()

    feed_version: Optional[str] = None
    feed_info_path = raw_dir / "feed_info.txt"
    if feed_info_path.exists():
        with feed_info_path.open("r", encoding="utf-8-sig", newline="") as f:
            reader = csv.DictReader(f)
            first = next(reader, None)
            if first:
                feed_version = first.get("feed_version") or None

    # 1. routes.txt (tramwaje + wybrane autobusy dzienne + linie nocne korytarza Mokotowa/Stegien/Wilanowa)
    filtered_routes: Dict[str, Tuple[str, str]] = {}  # route_id -> (line, transport_type)
    with (raw_dir / "routes.txt").open("r", encoding="utf-8-sig", newline="") as f:
        reader = csv.DictReader(f)
        for row in reader:
            rt = row.get("route_type", "").strip()
            short_name = row.get("route_short_name", "").strip()
            rid = row["route_id"].strip()
            if rt == "0":
                filtered_routes[rid] = (short_name, "tram")
            elif rt == "3" and short_name in TARGET_NIGHT_LINES:
                filtered_routes[rid] = (short_name, "night")
            elif rt == "3" and short_name in TARGET_BUS_LINES:
                filtered_routes[rid] = (short_name, "bus")

    # 2. calendar_dates.txt -> service_id -> sorted list[date]
    service_dates_map: Dict[str, List[date]] = defaultdict(list)
    cal_path = raw_dir / "calendar_dates.txt"
    if cal_path.exists():
        seen_pairs: set[Tuple[str, date]] = set()
        with cal_path.open("r", encoding="utf-8-sig", newline="") as f:
            reader = csv.DictReader(f)
            for row in reader:
                if row.get("exception_type", "").strip() != "1":
                    continue
                svc_id = sys.intern(row["service_id"].strip())
                svc_date = datetime.strptime(row["date"].strip(), "%Y%m%d").date()
                pair = (svc_id, svc_date)
                if pair not in seen_pairs:
                    seen_pairs.add(pair)
                    service_dates_map[svc_id].append(svc_date)
        for dates_list in service_dates_map.values():
            dates_list.sort()

    # 3. trips.txt
    # trip_id -> (line, transport_type, shape_id, service_id)
    filtered_trips: Dict[str, Tuple[str, str, str, str]] = {}
    variant_dir_counts: Dict[Tuple[str, str], Counter] = defaultdict(Counter)
    variant_headsigns: Dict[Tuple[str, str], Counter] = defaultdict(Counter)
    variant_codes: Dict[Tuple[str, str], Counter] = defaultdict(Counter)
    variant_type: Dict[Tuple[str, str], str] = {}
    variant_trips_count: Counter = Counter()
    unique_shapes: set[str] = set()

    with (raw_dir / "trips.txt").open("r", encoding="utf-8-sig", newline="") as f:
        reader = csv.reader(f)
        headers = next(reader)
        idx_trip = headers.index("trip_id")
        idx_route = headers.index("route_id")
        idx_service = headers.index("service_id")
        idx_shape = headers.index("shape_id")
        idx_headsign = headers.index("trip_headsign")
        idx_dir = headers.index("direction_id")
        idx_vcode = headers.index("variant_code") if "variant_code" in headers else -1

        for row in reader:
            rid = row[idx_route]
            route_meta = filtered_routes.get(rid)
            if route_meta is None:
                continue
            sid = sys.intern(row[idx_shape].strip())
            if not sid:
                continue

            line, ttype = route_meta
            line = sys.intern(line)
            ttype = sys.intern(ttype)
            service_id = sys.intern(row[idx_service].strip())
            tid = row[idx_trip]
            dir_raw = row[idx_dir].strip()
            dir_id = int(dir_raw) if dir_raw in ("0", "1") else 0
            hs = sys.intern(row[idx_headsign].strip() or line)
            vcode = row[idx_vcode].strip() if idx_vcode >= 0 else ""

            filtered_trips[tid] = (line, ttype, sid, service_id)
            unique_shapes.add(sid)

            vkey = (line, sid)
            variant_type[vkey] = ttype
            variant_dir_counts[vkey][dir_id] += 1
            variant_headsigns[vkey][hs] += 1
            if vcode:
                variant_codes[vkey][vcode] += 1
            variant_trips_count[vkey] += 1

    # Dominujący direction_id i headsign dla każdego wariantu (line, shape_id)
    variant_primary_dir: Dict[Tuple[str, str], int] = {}
    variant_primary_headsign: Dict[Tuple[str, str], str] = {}
    for vkey, counter in variant_dir_counts.items():
        variant_primary_dir[vkey] = sorted(counter.items(), key=lambda kv: (-kv[1], kv[0]))[0][0]
        variant_primary_headsign[vkey] = sys.intern(variant_headsigns[vkey].most_common(1)[0][0])

    # 4. stop_times.txt (strumieniowo, indeksowany csv.reader)
    # trip_id -> list[(seq, stop_id, arrival_sec, departure_sec, dist_km, is_on_demand, no_pickup)]
    trip_stop_rows: Dict[str, List[Tuple[int, str, int, int, float, bool, bool]]] = defaultdict(list)
    used_stop_ids: set[str] = set()
    raw_stop_times_count = 0

    with (raw_dir / "stop_times.txt").open("r", encoding="utf-8-sig", newline="") as f:
        reader = csv.reader(f)
        headers = next(reader)
        idx_trip = headers.index("trip_id")
        idx_seq = headers.index("stop_sequence")
        idx_stop = headers.index("stop_id")
        idx_arr = headers.index("arrival_time")
        idx_dep = headers.index("departure_time")
        idx_pickup = headers.index("pickup_type") if "pickup_type" in headers else -1
        idx_dropoff = headers.index("drop_off_type") if "drop_off_type" in headers else -1
        idx_dist = headers.index("shape_dist_traveled") if "shape_dist_traveled" in headers else -1

        for row in reader:
            tid = row[idx_trip]
            if tid not in filtered_trips:
                continue
            raw_stop_times_count += 1
            seq = int(row[idx_seq])
            stop_id = sys.intern(row[idx_stop].strip())
            arr_sec = _parse_gtfs_time_sec(row[idx_arr])
            dep_str = row[idx_dep]
            dep_sec = arr_sec if dep_str == row[idx_arr] else _parse_gtfs_time_sec(dep_str)
            dist_km = float(row[idx_dist]) if (idx_dist >= 0 and row[idx_dist]) else 0.0
            pickup_val = row[idx_pickup] if idx_pickup >= 0 else ""
            dropoff_val = row[idx_dropoff] if idx_dropoff >= 0 else ""
            on_demand = (pickup_val == "3") or (dropoff_val == "3")
            no_pickup = pickup_val == "1"
            used_stop_ids.add(stop_id)
            trip_stop_rows[tid].append((seq, stop_id, arr_sec, dep_sec, dist_km, on_demand, no_pickup))

    # Agregacja stop_times po (line, shape_id, stop_sequence) + lekka lista bazowa odjazdów
    # base_departures: (stop_tag, service_id, line, shape_id, dep_sec) — rozwijana strumieniowo przy COPY
    lp_stop_id: Dict[Tuple[str, str, int], str] = {}
    lp_dist_m: Dict[Tuple[str, str, int], float] = {}
    lp_offsets: Dict[Tuple[str, str, int], List[int]] = defaultdict(list)
    lp_on_demand: Dict[Tuple[str, str, int], bool] = defaultdict(bool)
    variant_endpoints: Dict[Tuple[str, str], Tuple[str, str]] = {}
    base_departures: List[Tuple[str, str, str, str, int]] = []

    for tid, rows_list in trip_stop_rows.items():
        rows_list.sort(key=lambda item: item[0])
        line, _ttype, sid, service_id = filtered_trips[tid]
        vkey = (line, sid)
        if vkey not in variant_endpoints:
            variant_endpoints[vkey] = (rows_list[0][1], rows_list[-1][1])
        base_sec = rows_list[0][2]
        last_idx = len(rows_list) - 1
        has_dates = bool(service_dates_map.get(service_id))
        for idx_pos, (seq, stop_id, arr_sec, dep_sec, dist_km, on_demand, no_pickup) in enumerate(rows_list):
            offset_sec = max(0, arr_sec - base_sec)
            lp_key = (line, sid, seq)
            if lp_key not in lp_stop_id:
                lp_stop_id[lp_key] = stop_id
                lp_dist_m[lp_key] = round(dist_km * 1000.0, 1)
            lp_offsets[lp_key].append(offset_sec)
            if on_demand:
                lp_on_demand[lp_key] = True
            if has_dates and idx_pos < last_idx and not no_pickup:
                base_departures.append((stop_id, service_id, line, sid, dep_sec))

    del trip_stop_rows  # zwolnij pamięć przed czytaniem shapes.txt

    # 5. stops.txt -> zespoły + słupki
    zespoly: Dict[str, Tuple[str, Optional[str]]] = {}
    slupki: List[Tuple[str, str, str, Optional[str], Optional[str], Optional[int], float, float]] = []

    with (raw_dir / "stops.txt").open("r", encoding="utf-8-sig", newline="") as f:
        reader = csv.DictReader(f)
        for row in reader:
            stop_tag = row["stop_id"].strip()
            if stop_tag not in used_stop_ids:
                continue

            if len(stop_tag) >= 6:
                zespol_id = stop_tag[:4]
                nr_slupka = row.get("stop_code", "").strip() or stop_tag[4:]
            else:
                zespol_id = row.get("parent_station", "").strip() or stop_tag
                nr_slupka = row.get("stop_code", "").strip() or "00"

            nazwa = row["stop_name"].strip()
            town_name = row.get("town_name", "").strip() or None
            street_name = row.get("street_name", "").strip() or None
            zone_id = row.get("zone_id", "").strip() or None
            wb_raw = row.get("wheelchair_boarding", "").strip()
            wheelchair = int(wb_raw) if wb_raw.isdigit() else None
            lat = float(row["stop_lat"])
            lon = float(row["stop_lon"])

            if zespol_id not in zespoly:
                zespoly[zespol_id] = (nazwa, town_name)

            slupki.append(
                (stop_tag, zespol_id, nr_slupka, street_name, zone_id, wheelchair, lon, lat)
            )

    # 6. shapes.txt -> geometrie LineString WKT (EPSG:4326) + długość [m]
    shape_points: Dict[str, List[Tuple[int, float, float, float]]] = defaultdict(list)
    with (raw_dir / "shapes.txt").open("r", encoding="utf-8-sig", newline="") as f:
        reader = csv.reader(f)
        headers = next(reader)
        idx_sid = headers.index("shape_id")
        idx_seq = headers.index("shape_pt_sequence")
        idx_lat = headers.index("shape_pt_lat")
        idx_lon = headers.index("shape_pt_lon")
        idx_dist = headers.index("shape_dist_traveled") if "shape_dist_traveled" in headers else -1

        for row in reader:
            sid = row[idx_sid]
            if sid not in unique_shapes:
                continue
            pt_seq = int(row[idx_seq])
            lat = float(row[idx_lat])
            lon = float(row[idx_lon])
            dist_km = float(row[idx_dist]) if (idx_dist >= 0 and row[idx_dist]) else 0.0
            shape_points[sid].append((pt_seq, lon, lat, dist_km))

    shape_wkt: Dict[str, str] = {}
    shape_length_m: Dict[str, Optional[float]] = {}
    for sid, pts in shape_points.items():
        pts.sort(key=lambda item: item[0])
        if len(pts) < 2:
            continue
        coords_str = ", ".join(f"{lon} {lat}" for _, lon, lat, _ in pts)
        shape_wkt[sid] = f"LINESTRING({coords_str})"
        max_dist = max(p[3] for p in pts)
        shape_length_m[sid] = round(max_dist * 1000.0, 1) if max_dist > 0 else None

    del shape_points

    # 7. Zbudowanie docelowych list rekordów
    zespoly_rows = [(zid, nazwa, town) for zid, (nazwa, town) in sorted(zespoly.items())]

    warianty_rows: List[Tuple[str, str, str, int, str, Optional[str], bool, Optional[float], int, str]] = []
    valid_variants: Dict[Tuple[str, str], Tuple[str, str]] = {}  # (line, sid) -> (transport_type, headsign)
    for vkey in sorted(variant_type.keys()):
        line, sid = vkey
        wkt = shape_wkt.get(sid)
        if not wkt:
            logger.warning("[GTFS] Pominięto wariant (%s, %s) — brak geometrii w shapes.txt", line, sid)
            continue
        ttype = variant_type[vkey]
        dir_id = variant_primary_dir[vkey]
        headsign = variant_primary_headsign[vkey]
        valid_variants[vkey] = (ttype, headsign)
        vcode = variant_codes[vkey].most_common(1)[0][0] if variant_codes[vkey] else None
        ep_start, ep_end = variant_endpoints.get(vkey, ("", ""))
        is_depot = bool(
            (vcode and (vcode.startswith("TD-") or vcode.startswith("TZ-")))
            or headsign.lower().startswith("zjazd do zajezdni")
            or ep_start.startswith("R-")
            or ep_end.startswith("R-")
        )
        length_m = shape_length_m.get(sid)
        t_cnt = variant_trips_count[vkey]
        warianty_rows.append(
            (line, ttype, sid, dir_id, headsign, vcode, is_depot, length_m, t_cnt, wkt)
        )

    linia_przystanek_rows: List[
        Tuple[str, str, str, int, int, str, float, int, int, int, bool]
    ] = []
    for lp_key in sorted(lp_stop_id.keys()):
        line, sid, seq = lp_key
        vkey = (line, sid)
        if vkey not in valid_variants:
            continue
        offs = lp_offsets[lp_key]
        med_sec = int(round(statistics.median(offs)))
        min_sec = min(offs)
        max_sec = max(offs)
        linia_przystanek_rows.append(
            (
                line,
                variant_type[vkey],
                sid,
                variant_primary_dir[vkey],
                seq,
                lp_stop_id[lp_key],
                lp_dist_m[lp_key],
                med_sec,
                min_sec,
                max_sec,
                bool(lp_on_demand[lp_key]),
            )
        )

    valid_stop_tags = {s[0] for s in slupki}
    # Odfiltruj base_departures do poprawnych słupków i wariantów, oblicz docelową liczbę rekordów po rozwinięciu dat
    filtered_base_departures: List[Tuple[str, str, str, str, int]] = []
    expanded_departures_count = 0
    for rec in base_departures:
        stop_tag, service_id, line, sid, dep_sec = rec
        if stop_tag in valid_stop_tags and (line, sid) in valid_variants:
            dates_cnt = len(service_dates_map.get(service_id, ()))
            if dates_cnt > 0:
                filtered_base_departures.append(rec)
                expanded_departures_count += dates_cnt
    del base_departures

    elapsed = round(time.perf_counter() - t0_parse, 2)
    logger.info(
        "[GTFS] Sparsowano w %.2fs: zespoły=%d, słupki=%d, warianty=%d, linia_przystanek=%d, odjazdy_docelowe=%d (bazowe=%d z %d stop_times)",
        elapsed,
        len(zespoly_rows),
        len(slupki),
        len(warianty_rows),
        len(linia_przystanek_rows),
        expanded_departures_count,
        len(filtered_base_departures),
        raw_stop_times_count,
    )

    return {
        "feed_version": feed_version,
        "parse_seconds": elapsed,
        "filtered_routes_count": len(filtered_routes),
        "filtered_trips_count": len(filtered_trips),
        "raw_stop_times_count": raw_stop_times_count,
        "zespoly": zespoly_rows,
        "slupki": slupki,
        "warianty": warianty_rows,
        "linia_przystanek": linia_przystanek_rows,
        "base_departures": filtered_base_departures,
        "service_dates_map": dict(service_dates_map),
        "valid_variants": valid_variants,
        "expanded_departures_count": expanded_departures_count,
    }


def _iter_expanded_stop_departures(
    base_departures: List[Tuple[str, str, str, str, int]],
    service_dates_map: Dict[str, List[date]],
    valid_variants: Dict[Tuple[str, str], Tuple[str, str]],
) -> Iterator[Tuple[str, date, str, str, str, str, int, str]]:
    """
    Generator strumieniujący zdenormalizowane wiersze prosto do binarnego COPY
    bez alokowania milionów krotek w RAM.
    """
    planned_cache: Dict[int, str] = {}
    for stop_tag, service_id, line, shape_id, dep_sec in base_departures:
        ttype, headsign = valid_variants[(line, shape_id)]
        planned = planned_cache.get(dep_sec)
        if planned is None:
            planned = _format_planned_time(dep_sec)
            planned_cache[dep_sec] = planned
        for svc_date in service_dates_map[service_id]:
            yield (stop_tag, svc_date, line, ttype, headsign, shape_id, dep_sec, planned)


async def apply_gtfs_schema(pool: Optional[asyncpg.Pool] = None) -> None:
    """Idempotentnie wykonuje DDL z modules/gtfs/schema_gtfs.sql na PostGIS."""
    db_pool = pool or get_pool()
    ddl = SCHEMA_PATH.read_text(encoding="utf-8")
    async with db_pool.acquire() as conn:
        async with conn.transaction():
            await conn.execute(ddl, timeout=300.0)
    logger.info("[GTFS] Migracja schematu %s wykonana pomyślnie.", SCHEMA_PATH.name)


async def rebuild_mokotow_feeder(
    conn: Optional[asyncpg.Connection] = None,
    pool: Optional[asyncpg.Pool] = None,
) -> int:
    """
    Idempotentnie przebudowuje podgraf gtfs_mokotow_feeder (EPSG:2180) dla
    5 docelowych zespołów: Warneńska, Tor Stegny, Mangalia, Czarnomorska i Stegny.
    Dla każdej pary (słupek startowy, linia, wariant) zachowuje wyłącznie trasę
    do PIERWSZEGO napotkanego na trasie przystanku z tych 5 zespołów (target_seq ASC).
    Wylicza travel_time_min, intermediate_stops_count, start_frac..target_frac
    oraz przycięty odcinek segment_geom_2180 (ST_LineSubstring po ST_LineLocatePoint).
    """
    insert_sql = """
    WITH targets AS (
        SELECT DISTINCT ON (lp.line, lp.shape_id, zp.nazwa)
            lp.line,
            lp.shape_id,
            lp.stop_sequence AS target_seq,
            lp.stop_tag AS target_stop_tag,
            lp.sched_offset_sec AS target_offset_sec,
            lp.dist_from_start_m AS target_dist_m,
            sp.zespol_id AS target_zespol_id,
            zp.nazwa AS target_zespol,
            sp.geom_2180 AS target_geom_2180
        FROM ztm_linia_przystanek lp
        JOIN ztm_slupek_peronowy sp ON sp.stop_tag = lp.stop_tag
        JOIN ztm_zespol_przystankowy zp ON zp.zespol_id = sp.zespol_id
        WHERE zp.nazwa = ANY($1::text[])
        ORDER BY lp.line, lp.shape_id, zp.nazwa, lp.stop_sequence ASC
    ),
    pairs AS (
        SELECT DISTINCT ON (lp_s.stop_tag, wt.line, wt.shape_id)
            lp_s.stop_tag AS start_stop_tag,
            sp_s.zespol_id AS start_zespol_id,
            zp_s.nazwa AS start_zespol_nazwa,
            sp_s.nr_slupka AS start_nr_slupka,
            t.target_stop_tag,
            t.target_zespol_id,
            t.target_zespol,
            wt.line,
            wt.transport_type,
            wt.shape_id,
            wt.headsign,
            lp_s.stop_sequence AS start_seq,
            t.target_seq,
            GREATEST(0, (t.target_seq - lp_s.stop_sequence) - 1) AS intermediate_stops_count,
            GREATEST(0, t.target_offset_sec - lp_s.sched_offset_sec) AS travel_time_sec,
            ROUND((GREATEST(0, t.target_offset_sec - lp_s.sched_offset_sec) / 60.0)::numeric, 1) AS travel_time_min,
            sp_s.geom_2180 AS start_geom_2180,
            t.target_geom_2180,
            wt.geom_2180 AS route_geom_2180,
            ST_LineLocatePoint(wt.geom_2180, sp_s.geom_2180) AS loc_start,
            ST_LineLocatePoint(wt.geom_2180, t.target_geom_2180) AS loc_target,
            LEAST(1.0, GREATEST(0.0, (lp_s.dist_from_start_m / NULLIF(wt.length_m, 0))::double precision)) AS dist_start,
            LEAST(1.0, GREATEST(0.0, (t.target_dist_m / NULLIF(wt.length_m, 0))::double precision)) AS dist_target
        FROM targets t
        JOIN gtfs_wariant_trasy wt
          ON wt.line = t.line AND wt.shape_id = t.shape_id
        JOIN ztm_linia_przystanek lp_s
          ON lp_s.line = t.line
         AND lp_s.shape_id = t.shape_id
         AND lp_s.stop_sequence < t.target_seq
        JOIN ztm_slupek_peronowy sp_s ON sp_s.stop_tag = lp_s.stop_tag
        JOIN ztm_zespol_przystankowy zp_s ON zp_s.zespol_id = sp_s.zespol_id
        WHERE NOT (zp_s.nazwa = ANY($1::text[]))
        ORDER BY lp_s.stop_tag, wt.line, wt.shape_id, t.target_seq ASC, lp_s.stop_sequence DESC
    ),
    resolved AS (
        SELECT
            p.*,
            CASE
                WHEN p.loc_start < p.loc_target THEN p.loc_start
                WHEN p.dist_start IS NOT NULL AND p.dist_target IS NOT NULL AND p.dist_start < p.dist_target THEN p.dist_start
                ELSE LEAST(p.loc_start, p.loc_target)
            END AS start_frac,
            CASE
                WHEN p.loc_start < p.loc_target THEN p.loc_target
                WHEN p.dist_start IS NOT NULL AND p.dist_target IS NOT NULL AND p.dist_start < p.dist_target THEN p.dist_target
                ELSE GREATEST(p.loc_start, p.loc_target)
            END AS target_frac
        FROM pairs p
    ),
    segmented AS (
        SELECT
            r.*,
            CASE
                WHEN r.start_frac < r.target_frac THEN ST_LineSubstring(r.route_geom_2180, r.start_frac, r.target_frac)
                ELSE ST_MakeLine(r.start_geom_2180, r.target_geom_2180)
            END AS raw_segment
        FROM resolved r
    )
    INSERT INTO gtfs_mokotow_feeder (
        start_stop_tag, start_zespol_id, start_zespol_nazwa, start_nr_slupka,
        target_stop_tag, target_zespol_id, target_zespol,
        line, transport_type, shape_id, headsign,
        start_seq, target_seq, intermediate_stops_count,
        travel_time_sec, travel_time_min,
        start_frac, target_frac,
        start_geom_2180, segment_geom_2180, aktualizacja_at
    )
    SELECT DISTINCT ON (start_stop_tag, target_zespol, line, shape_id)
        start_stop_tag,
        start_zespol_id,
        start_zespol_nazwa,
        start_nr_slupka,
        target_stop_tag,
        target_zespol_id,
        target_zespol,
        line,
        transport_type,
        shape_id,
        headsign,
        start_seq,
        target_seq,
        intermediate_stops_count,
        travel_time_sec,
        travel_time_min,
        start_frac,
        target_frac,
        start_geom_2180,
        CASE
            WHEN GeometryType(raw_segment) = 'LINESTRING' AND ST_NPoints(raw_segment) >= 2 THEN raw_segment
            ELSE ST_MakeLine(start_geom_2180, target_geom_2180)
        END AS segment_geom_2180,
        CURRENT_TIMESTAMP
    FROM segmented
    ORDER BY start_stop_tag, target_zespol, line, shape_id, start_seq DESC;
    """

    if conn is not None:
        await conn.execute("TRUNCATE TABLE gtfs_mokotow_feeder;", timeout=60.0)
        await conn.execute(insert_sql, list(MOKOTOW_TARGET_ZESPOLY), timeout=120.0)
        cnt = await conn.fetchval("SELECT COUNT(*) FROM gtfs_mokotow_feeder;")
        logger.info("[GTFS] Przebudowano podgraf gtfs_mokotow_feeder: %d krawędzi.", cnt)
        return int(cnt)

    db_pool = pool or get_pool()
    async with db_pool.acquire() as own_conn:
        async with own_conn.transaction():
            await own_conn.execute("TRUNCATE TABLE gtfs_mokotow_feeder;", timeout=60.0)
            await own_conn.execute(insert_sql, list(MOKOTOW_TARGET_ZESPOLY), timeout=120.0)
            cnt = await own_conn.fetchval("SELECT COUNT(*) FROM gtfs_mokotow_feeder;")
        await own_conn.execute("ANALYZE gtfs_mokotow_feeder;", timeout=60.0)
    logger.info("[GTFS] Przebudowano podgraf gtfs_mokotow_feeder: %d krawędzi.", cnt)
    return int(cnt)


async def _upsert_parsed_gtfs(
    parsed: Dict[str, Any],
    pool: Optional[asyncpg.Pool] = None,
) -> Dict[str, int]:
    """
    Zapisuje sparsowane struktury GTFS do 5 tabel PostGIS w jednej transakcji:
    - 4 tabele topologiczne przez idempotentny INSERT ... ON CONFLICT ... DO UPDATE,
    - gtfs_stop_departures przez DROP INDEX -> TRUNCATE -> binarny COPY (strumieniowy) -> CREATE INDEX -> ANALYZE.
    """
    db_pool = pool or get_pool()
    sync_ts = datetime.now(timezone.utc)

    zespoly = parsed["zespoly"]
    slupki = parsed["slupki"]
    warianty = parsed["warianty"]
    lp_rows = parsed["linia_przystanek"]
    base_departures = parsed["base_departures"]
    service_dates_map = parsed["service_dates_map"]
    valid_variants = parsed["valid_variants"]
    departures_count = parsed["expanded_departures_count"]

    async with db_pool.acquire() as conn:
        async with conn.transaction():
            # 1. ztm_zespol_przystankowy
            if zespoly:
                await conn.execute(
                    """
                    INSERT INTO ztm_zespol_przystankowy (zespol_id, nazwa, town_name, aktualizacja_at)
                    SELECT zespol_id, nazwa, town_name, $4
                    FROM UNNEST($1::text[], $2::text[], $3::text[]) AS t(zespol_id, nazwa, town_name)
                    ON CONFLICT (zespol_id) DO UPDATE SET
                        nazwa = EXCLUDED.nazwa,
                        town_name = EXCLUDED.town_name,
                        aktualizacja_at = EXCLUDED.aktualizacja_at;
                    """,
                    [r[0] for r in zespoly],
                    [r[1] for r in zespoly],
                    [r[2] for r in zespoly],
                    sync_ts,
                )

            # 2. ztm_slupek_peronowy
            if slupki:
                await conn.execute(
                    """
                    INSERT INTO ztm_slupek_peronowy (
                        stop_tag, zespol_id, nr_slupka, street_name, zone_id,
                        wheelchair_boarding, geom_2180, aktualizacja_at
                    )
                    SELECT
                        stop_tag,
                        zespol_id,
                        nr_slupka,
                        street_name,
                        zone_id,
                        wheelchair_boarding,
                        ST_Transform(ST_SetSRID(ST_MakePoint(lon, lat), 4326), 2180),
                        $9
                    FROM UNNEST(
                        $1::text[], $2::text[], $3::text[], $4::text[],
                        $5::text[], $6::smallint[], $7::double precision[], $8::double precision[]
                    ) AS t(stop_tag, zespol_id, nr_slupka, street_name, zone_id, wheelchair_boarding, lon, lat)
                    ON CONFLICT (stop_tag) DO UPDATE SET
                        zespol_id = EXCLUDED.zespol_id,
                        nr_slupka = EXCLUDED.nr_slupka,
                        street_name = EXCLUDED.street_name,
                        zone_id = EXCLUDED.zone_id,
                        wheelchair_boarding = EXCLUDED.wheelchair_boarding,
                        geom_2180 = EXCLUDED.geom_2180,
                        aktualizacja_at = EXCLUDED.aktualizacja_at;
                    """,
                    [r[0] for r in slupki],
                    [r[1] for r in slupki],
                    [r[2] for r in slupki],
                    [r[3] for r in slupki],
                    [r[4] for r in slupki],
                    [r[5] for r in slupki],
                    [r[6] for r in slupki],
                    [r[7] for r in slupki],
                    sync_ts,
                )

            # 3. gtfs_wariant_trasy
            if warianty:
                await conn.execute(
                    """
                    WITH src AS (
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
                            ST_Transform(ST_GeomFromText(geom_wkt, 4326), 2180) AS geom_2180
                        FROM UNNEST(
                            $1::text[], $2::text[], $3::text[], $4::int[], $5::text[],
                            $6::text[], $7::boolean[], $8::numeric(9,1)[], $9::int[], $10::text[]
                        ) AS t(
                            line, transport_type, shape_id, direction_id, headsign,
                            variant_code, is_depot_variant, length_m, trips_count, geom_wkt
                        )
                    )
                    INSERT INTO gtfs_wariant_trasy (
                        line, transport_type, shape_id, direction_id, headsign,
                        variant_code, is_depot_variant, length_m, trips_count,
                        geom_2180, aktualizacja_at
                    )
                    SELECT
                        line,
                        transport_type,
                        shape_id,
                        direction_id,
                        headsign,
                        variant_code,
                        is_depot_variant,
                        COALESCE(length_m, ROUND(ST_Length(geom_2180)::numeric, 1)),
                        trips_count,
                        geom_2180,
                        $11
                    FROM src
                    ON CONFLICT (line, shape_id) DO UPDATE SET
                        transport_type = EXCLUDED.transport_type,
                        direction_id = EXCLUDED.direction_id,
                        headsign = EXCLUDED.headsign,
                        variant_code = EXCLUDED.variant_code,
                        is_depot_variant = EXCLUDED.is_depot_variant,
                        length_m = EXCLUDED.length_m,
                        trips_count = EXCLUDED.trips_count,
                        geom_2180 = EXCLUDED.geom_2180,
                        aktualizacja_at = EXCLUDED.aktualizacja_at;
                    """,
                    [r[0] for r in warianty],
                    [r[1] for r in warianty],
                    [r[2] for r in warianty],
                    [r[3] for r in warianty],
                    [r[4] for r in warianty],
                    [r[5] for r in warianty],
                    [r[6] for r in warianty],
                    [r[7] for r in warianty],
                    [r[8] for r in warianty],
                    [r[9] for r in warianty],
                    sync_ts,
                )

            # 4. ztm_linia_przystanek
            if lp_rows:
                await conn.execute(
                    """
                    INSERT INTO ztm_linia_przystanek (
                        line, transport_type, shape_id, direction_id, stop_sequence,
                        stop_tag, dist_from_start_m, sched_offset_sec,
                        sched_offset_min_sec, sched_offset_max_sec, is_on_demand,
                        aktualizacja_at
                    )
                    SELECT
                        line, transport_type, shape_id, direction_id, stop_sequence,
                        stop_tag, dist_from_start_m, sched_offset_sec,
                        sched_offset_min_sec, sched_offset_max_sec, is_on_demand,
                        $12
                    FROM UNNEST(
                        $1::text[], $2::text[], $3::text[], $4::int[], $5::int[],
                        $6::text[], $7::numeric(8,1)[], $8::int[],
                        $9::int[], $10::int[], $11::boolean[]
                    ) AS t(
                        line, transport_type, shape_id, direction_id, stop_sequence,
                        stop_tag, dist_from_start_m, sched_offset_sec,
                        sched_offset_min_sec, sched_offset_max_sec, is_on_demand
                    )
                    ON CONFLICT (line, shape_id, stop_sequence) DO UPDATE SET
                        transport_type = EXCLUDED.transport_type,
                        direction_id = EXCLUDED.direction_id,
                        stop_tag = EXCLUDED.stop_tag,
                        dist_from_start_m = EXCLUDED.dist_from_start_m,
                        sched_offset_sec = EXCLUDED.sched_offset_sec,
                        sched_offset_min_sec = EXCLUDED.sched_offset_min_sec,
                        sched_offset_max_sec = EXCLUDED.sched_offset_max_sec,
                        is_on_demand = EXCLUDED.is_on_demand,
                        aktualizacja_at = EXCLUDED.aktualizacja_at;
                    """,
                    [r[0] for r in lp_rows],
                    [r[1] for r in lp_rows],
                    [r[2] for r in lp_rows],
                    [r[3] for r in lp_rows],
                    [r[4] for r in lp_rows],
                    [r[5] for r in lp_rows],
                    [r[6] for r in lp_rows],
                    [r[7] for r in lp_rows],
                    [r[8] for r in lp_rows],
                    [r[9] for r in lp_rows],
                    [r[10] for r in lp_rows],
                    sync_ts,
                )

                await conn.execute(
                    """
                    DELETE FROM ztm_linia_przystanek lp
                    WHERE lp.aktualizacja_at < $1
                      AND EXISTS (
                          SELECT 1
                          FROM gtfs_wariant_trasy wt
                          WHERE wt.line = lp.line
                            AND wt.shape_id = lp.shape_id
                            AND wt.aktualizacja_at = $1
                      );
                    """,
                    sync_ts,
                )

            # 5. gtfs_stop_departures (DROP INDEX -> TRUNCATE -> binarny COPY -> CREATE INDEX)
            await conn.execute("DROP INDEX IF EXISTS idx_gtfs_stop_departures_lookup;", timeout=60.0)
            await conn.execute("TRUNCATE TABLE gtfs_stop_departures;", timeout=60.0)
            if base_departures:
                records_iter = _iter_expanded_stop_departures(
                    base_departures, service_dates_map, valid_variants
                )
                await conn.copy_records_to_table(
                    "gtfs_stop_departures",
                    records=records_iter,
                    columns=(
                        "stop_tag",
                        "service_date",
                        "line",
                        "transport_type",
                        "headsign",
                        "shape_id",
                        "departure_sec",
                        "planned_time",
                    ),
                    timeout=600.0,
                )
            await conn.execute(
                """
                CREATE INDEX idx_gtfs_stop_departures_lookup
                    ON gtfs_stop_departures USING btree (stop_tag, service_date, departure_sec);
                """,
                timeout=600.0,
            )

            # 6. Podgraf dojazdowy na Dolny Mokotów (Warneńska, Tor Stegny, Mangalia)
            mokotow_feeder_count = await rebuild_mokotow_feeder(conn=conn)

        await conn.execute("ANALYZE gtfs_stop_departures;", timeout=120.0)
        await conn.execute("ANALYZE gtfs_mokotow_feeder;", timeout=60.0)

    return {
        "ztm_zespol_przystankowy": len(zespoly),
        "ztm_slupek_peronowy": len(slupki),
        "gtfs_wariant_trasy": len(warianty),
        "ztm_linia_przystanek": len(lp_rows),
        "gtfs_stop_departures": departures_count,
        "gtfs_mokotow_feeder": mokotow_feeder_count,
    }


async def sync_gtfs_to_postgis(
    force_download: bool = False,
    ensure_schema: bool = True,
    cleanup_extracted: bool = False,
    pool: Optional[asyncpg.Pool] = None,
) -> Dict[str, Any]:
    """
    Pełny, idempotentny pipeline synchronizacji GTFS -> PostGIS:
    1. Opcjonalnie upewnia się, że schemat DDL istnieje.
    2. Korzysta z lokalnego cache z dzisiaj (data/gtfs_raw/) lub pobiera warsaw.zip.
    3. Parsuje i deduplikuje dane (27 linii tramwajowych + 8 autobusowych).
    4. Zapisuje 4 tabele topologiczne (ON CONFLICT) oraz gtfs_stop_departures (binarny COPY).
    5. Opcjonalnie usuwa rozpakowane pliki *.txt z data/gtfs_raw/.
    """
    if _SYNC_LOCK.locked():
        raise RuntimeError("Synchronizacja GTFS jest już w toku.")

    async with _SYNC_LOCK:
        started_at = datetime.now(timezone.utc)
        _LAST_SYNC_STATE.update(
            {
                "running": True,
                "last_started_at": started_at.isoformat(),
                "last_error": None,
            }
        )
        t_start = time.perf_counter()
        try:
            if ensure_schema:
                await apply_gtfs_schema(pool=pool)

            file_info = await ensure_gtfs_files(force_download=force_download)
            raw_dir = Path(file_info["raw_dir"])
            parsed = await asyncio.to_thread(_parse_gtfs_directory, raw_dir)

            t_db = time.perf_counter()
            upserted = await _upsert_parsed_gtfs(parsed, pool=pool)
            db_seconds = round(time.perf_counter() - t_db, 2)

            if cleanup_extracted:
                await asyncio.to_thread(cleanup_extracted_files, raw_dir)

            total_seconds = round(time.perf_counter() - t_start, 2)

            result = {
                "status": "ok",
                "source": file_info["source"],
                "feed_version": parsed["feed_version"],
                "filtered_routes_count": parsed["filtered_routes_count"],
                "filtered_trips_count": parsed["filtered_trips_count"],
                "raw_stop_times_count": parsed["raw_stop_times_count"],
                "upserted_rows": upserted,
                "cleaned_extracted": cleanup_extracted,
                "timing_sec": {
                    "parse": parsed["parse_seconds"],
                    "db_upsert": db_seconds,
                    "total": total_seconds,
                },
                "synced_at": datetime.now(timezone.utc).isoformat(),
            }
            _LAST_SYNC_STATE.update(
                {
                    "running": False,
                    "last_finished_at": result["synced_at"],
                    "last_result": result,
                    "last_error": None,
                }
            )
            logger.info("[GTFS] Synchronizacja zakończona w %.2fs: %s", total_seconds, upserted)
            return result
        except Exception as exc:
            _LAST_SYNC_STATE.update(
                {
                    "running": False,
                    "last_finished_at": datetime.now(timezone.utc).isoformat(),
                    "last_error": str(exc),
                }
            )
            logger.exception("[GTFS] Błąd synchronizacji GTFS: %s", exc)
            raise


# Alias dla wstecznej kompatybilności
sync_gtfs_data = sync_gtfs_to_postgis


def _seconds_until_next_daily_sync(now_waw: Optional[datetime] = None) -> float:
    """Oblicza liczbę sekund do najbliższego uruchomienia o 03:30 czasu Europe/Warsaw."""
    now = now_waw or datetime.now(WARSAW_TZ)
    target = now.replace(
        hour=DAILY_SYNC_HOUR,
        minute=DAILY_SYNC_MINUTE,
        second=0,
        microsecond=0,
    )
    if target <= now:
        target += timedelta(days=1)
    return max(1.0, (target - now).total_seconds())


async def _get_max_departure_date() -> Optional[date]:
    pool = get_pool()
    async with pool.acquire() as conn:
        exists = await conn.fetchval(
            "SELECT EXISTS (SELECT 1 FROM pg_tables WHERE schemaname = 'public' AND tablename = 'gtfs_stop_departures');"
        )
        if not exists:
            return None
        return await conn.fetchval("SELECT MAX(service_date) FROM gtfs_stop_departures;")


async def gtfs_daily_sync_worker() -> None:
    """
    Automatyczny worker aktualizacji GTFS:
    1. 20 s po starcie serwera sprawdza MAX(service_date) w gtfs_stop_departures —
       jeśli tabela jest pusta lub zakres kończy się za mniej niż 7 dni, uruchamia
       sync_gtfs_to_postgis(force_download=True).
    2. Następnie codziennie o 03:30 (Europe/Warsaw) pobiera świeży warsaw.zip,
       aktualizuje tabele i usuwa stare rozpakowane pliki z data/gtfs_raw/.
       W razie błędu ponawia próbę po 30 minutach.
    """
    logger.info("[GTFS WORKER] Uruchomiono harmonogram aktualizacji GTFS (03:30 Europe/Warsaw).")
    try:
        await asyncio.sleep(STARTUP_CHECK_DELAY_SECONDS)

        # Kontrola startowa horyzontu rozkładu
        try:
            max_date = await _get_max_departure_date()
            today_waw = datetime.now(WARSAW_TZ).date()
            days_left = (max_date - today_waw).days if max_date else -1
            if max_date is None or days_left < MIN_CALENDAR_HORIZON_DAYS:
                logger.info(
                    "[GTFS WORKER] Horyzont rozkładu za krótki (max_date=%s, pozostało %d dni < %d) — uruchamiam sync...",
                    max_date,
                    days_left,
                    MIN_CALENDAR_HORIZON_DAYS,
                )
                await sync_gtfs_to_postgis(
                    force_download=True,
                    ensure_schema=True,
                    cleanup_extracted=True,
                )
            else:
                logger.info(
                    "[GTFS WORKER] Rozkład aktualny do %s (%d dni zapasu) — pomijam sync startowy.",
                    max_date,
                    days_left,
                )
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.error("[GTFS WORKER] Błąd kontroli/synchronizacji startowej: %s", exc)

        # Pętla codzienna o 03:30 Europe/Warsaw z ponawianiem co 30 min w razie błędu
        while True:
            wait_sec = _seconds_until_next_daily_sync()
            logger.info(
                "[GTFS WORKER] Następna automatyczna synchronizacja za %.1f min (03:30 Europe/Warsaw).",
                wait_sec / 60.0,
            )
            await asyncio.sleep(wait_sec)

            while True:
                try:
                    logger.info("[GTFS WORKER] Start nocnej synchronizacji GTFS (03:30)...")
                    await sync_gtfs_to_postgis(
                        force_download=True,
                        ensure_schema=True,
                        cleanup_extracted=True,
                    )
                    break
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    logger.error(
                        "[GTFS WORKER] Błąd nocnej synchronizacji GTFS (%s). Ponowię za 30 min.",
                        exc,
                    )
                    await asyncio.sleep(RETRY_DELAY_SECONDS)
    except asyncio.CancelledError:
        logger.info("[GTFS WORKER] Zatrzymano worker aktualizacji GTFS.")
        raise


async def get_gtfs_stats(pool: Optional[asyncpg.Pool] = None) -> Dict[str, Any]:
    """Zwraca statystyki oraz kontrolę integralności 5 tabel GTFS w PostGIS."""
    db_pool = pool or get_pool()
    async with db_pool.acquire() as conn:
        counts = await conn.fetchrow(
            """
            SELECT
                (SELECT COUNT(*) FROM ztm_zespol_przystankowy) AS ztm_zespol_przystankowy,
                (SELECT COUNT(*) FROM ztm_slupek_peronowy) AS ztm_slupek_peronowy,
                (SELECT COUNT(*) FROM gtfs_wariant_trasy) AS gtfs_wariant_trasy,
                (SELECT COUNT(*) FROM ztm_linia_przystanek) AS ztm_linia_przystanek,
                (SELECT COUNT(*) FROM gtfs_stop_departures) AS gtfs_stop_departures,
                (SELECT COUNT(*) FROM gtfs_mokotow_feeder) AS gtfs_mokotow_feeder,
                (SELECT MIN(service_date) FROM gtfs_stop_departures) AS calendar_from,
                (SELECT MAX(service_date) FROM gtfs_stop_departures) AS calendar_to,
                (SELECT COUNT(DISTINCT shape_id) FROM gtfs_wariant_trasy) AS unique_shape_ids,
                (SELECT MAX(aktualizacja_at) FROM gtfs_wariant_trasy) AS last_updated_at;
            """
        )

        by_type = await conn.fetch(
            """
            SELECT
                transport_type,
                COUNT(DISTINCT line) AS lines_count,
                COUNT(*) AS variants_count,
                COUNT(*) FILTER (WHERE NOT is_depot_variant) AS regular_variants_count,
                COUNT(*) FILTER (WHERE is_depot_variant) AS depot_variants_count
            FROM gtfs_wariant_trasy
            GROUP BY transport_type
            ORDER BY transport_type;
            """
        )

        integrity = await conn.fetchrow(
            """
            WITH seq_check AS (
                SELECT
                    line,
                    shape_id,
                    MIN(stop_sequence) AS min_seq,
                    MAX(stop_sequence) AS max_seq,
                    COUNT(*) AS cnt
                FROM ztm_linia_przystanek
                GROUP BY line, shape_id
            )
            SELECT
                (SELECT COUNT(*) FROM seq_check WHERE min_seq <> 0 OR max_seq <> cnt - 1) AS broken_sequence_variants,
                (
                    SELECT COUNT(*)
                    FROM ztm_linia_przystanek lp
                    LEFT JOIN ztm_slupek_peronowy sp ON sp.stop_tag = lp.stop_tag
                    WHERE sp.stop_tag IS NULL
                ) AS orphan_stop_tags_in_lp,
                (
                    SELECT COUNT(*)
                    FROM ztm_slupek_peronowy sp
                    LEFT JOIN ztm_zespol_przystankowy zp ON zp.zespol_id = sp.zespol_id
                    WHERE zp.zespol_id IS NULL
                ) AS orphan_zespol_in_slupki,
                (
                    SELECT COUNT(*)
                    FROM gtfs_wariant_trasy
                    WHERE geom_2180 IS NULL OR NOT ST_IsValid(geom_2180) OR ST_SRID(geom_2180) <> 2180
                ) AS invalid_variant_geoms,
                (
                    SELECT COUNT(*)
                    FROM ztm_slupek_peronowy
                    WHERE geom_2180 IS NULL OR NOT ST_IsValid(geom_2180) OR ST_SRID(geom_2180) <> 2180
                ) AS invalid_stop_geoms;
            """
        )

    return {
        "tables": {
            "ztm_zespol_przystankowy": counts["ztm_zespol_przystankowy"],
            "ztm_slupek_peronowy": counts["ztm_slupek_peronowy"],
            "gtfs_wariant_trasy": counts["gtfs_wariant_trasy"],
            "ztm_linia_przystanek": counts["ztm_linia_przystanek"],
            "gtfs_stop_departures": counts["gtfs_stop_departures"],
            "gtfs_mokotow_feeder": counts["gtfs_mokotow_feeder"],
        },
        "calendar_range": {
            "from": counts["calendar_from"].isoformat() if counts["calendar_from"] else None,
            "to": counts["calendar_to"].isoformat() if counts["calendar_to"] else None,
        },
        "unique_shape_ids": counts["unique_shape_ids"],
        "last_updated_at": counts["last_updated_at"].isoformat() if counts["last_updated_at"] else None,
        "by_transport_type": [dict(r) for r in by_type],
        "integrity": dict(integrity),
        "sync_state": get_sync_state(),
    }


async def _cli_main(args: argparse.Namespace) -> None:
    if not DATABASE_URL:
        raise RuntimeError("Brak zmiennej DATABASE_URL w .env / środowisku.")
    pool = await asyncpg.create_pool(
        dsn=DATABASE_URL,
        min_size=1,
        max_size=5,
        timeout=10.0,
        command_timeout=600.0,
    )
    try:
        if args.migrate_only:
            await apply_gtfs_schema(pool=pool)
            print("Migracja schema_gtfs.sql zakończona.")
            return

        if args.rebuild_feeder:
            await apply_gtfs_schema(pool=pool)
            cnt = await rebuild_mokotow_feeder(pool=pool)
            print(f"Przebudowano gtfs_mokotow_feeder: {cnt} krawędzi.")
            return

        if not args.stats_only:
            result = await sync_gtfs_to_postgis(
                force_download=args.force_download,
                ensure_schema=True,
                cleanup_extracted=args.cleanup,
                pool=pool,
            )
            print("=== SYNC RESULT ===")
            print(json.dumps(result, indent=2, ensure_ascii=False))

        stats = await get_gtfs_stats(pool=pool)
        print("=== GTFS STATS & INTEGRITY ===")
        print(json.dumps(stats, indent=2, ensure_ascii=False))
    finally:
        await pool.close()


if __name__ == "__main__":
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    )
    parser = argparse.ArgumentParser(description="Loader GTFS ZTM Warszawa (mkuran.pl -> PostGIS)")
    parser.add_argument("--migrate-only", action="store_true", help="Wykonaj tylko migrację schema_gtfs.sql")
    parser.add_argument("--rebuild-feeder", action="store_true", help="Zmigruj schemat i przebuduj podgraf gtfs_mokotow_feeder")
    parser.add_argument("--force-download", action="store_true", help="Wymuś ponowne pobranie warsaw.zip")
    parser.add_argument("--cleanup", action="store_true", help="Usuń rozpakowane *.txt po imporcie")
    parser.add_argument("--stats-only", action="store_true", help="Pokaż tylko statystyki i testy integralności")
    asyncio.run(_cli_main(parser.parse_args()))
