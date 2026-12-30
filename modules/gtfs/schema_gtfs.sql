-- =============================================================================
-- Schemat GTFS ZTM Warszawa (PostGIS, EPSG:2180 / PUWG 1992)
-- Źródło danych: https://mkuran.pl/gtfs/warsaw.zip
-- Zakres: wszystkie linie tramwajowe (route_type = 0) oraz wybrane linie
--         autobusowe (route_type = 3: 107, 116, 148, 166, 172, 189, 402, 503).
--
-- Schemat jest całkowicie odseparowany od istniejących tabel infrastruktury
-- i rowerów (infra_odcinek_toru, stations, station_snapshots, veturilo_stations,
-- cycleway_edges) i w pełni idempotentny (IF NOT EXISTS / ON CONFLICT).
-- =============================================================================

CREATE EXTENSION IF NOT EXISTS postgis;

-- -----------------------------------------------------------------------------
-- 1. Zespoły przystankowe (np. '1001' -> 'Kijowska', 'R-03' -> 'R-3 Zajezdnia Mokotów')
--    Uwaga: w warsaw.zip kolumna parent_station jest pusta dla przystanków
--    naziemnych (location_type = 0); identyfikator zespołu to 4-znakowy prefiks
--    stop_id (stop_id[:4]), w 100% jednoznaczny względem stop_name.
-- -----------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS ztm_zespol_przystankowy (
    zespol_id        TEXT PRIMARY KEY,
    nazwa            TEXT NOT NULL,
    town_name        TEXT,
    aktualizacja_at  TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

ALTER TABLE ztm_zespol_przystankowy
    ADD COLUMN IF NOT EXISTS town_name TEXT;

CREATE INDEX IF NOT EXISTS idx_ztm_zespol_nazwa
    ON ztm_zespol_przystankowy USING btree (nazwa);

COMMENT ON TABLE ztm_zespol_przystankowy IS
    'Zespoły przystankowe ZTM wyodrębnione z 4-znakowego prefiksu stop_id w GTFS (mkuran.pl).';


-- -----------------------------------------------------------------------------
-- 2. Słupki peronowe / przystankowe (np. stop_tag = '100101', nr_slupka = '01')
--    Geometria punktowa w układzie metrycznym EPSG:2180 (PUWG 1992).
-- -----------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS ztm_slupek_peronowy (
    stop_tag             TEXT PRIMARY KEY,
    zespol_id            TEXT NOT NULL
                             REFERENCES ztm_zespol_przystankowy (zespol_id)
                             ON UPDATE CASCADE
                             ON DELETE RESTRICT,
    nr_slupka            TEXT NOT NULL,
    street_name          TEXT,
    zone_id              TEXT,
    wheelchair_boarding  SMALLINT,
    geom_2180            GEOMETRY(Point, 2180) NOT NULL,
    aktualizacja_at      TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    CONSTRAINT uq_ztm_slupek_zespol_nr UNIQUE (zespol_id, nr_slupka)
);

ALTER TABLE ztm_slupek_peronowy
    ADD COLUMN IF NOT EXISTS street_name TEXT,
    ADD COLUMN IF NOT EXISTS zone_id TEXT,
    ADD COLUMN IF NOT EXISTS wheelchair_boarding SMALLINT;

CREATE INDEX IF NOT EXISTS idx_ztm_slupek_zespol_id
    ON ztm_slupek_peronowy USING btree (zespol_id);

CREATE INDEX IF NOT EXISTS idx_ztm_slupek_geom_2180
    ON ztm_slupek_peronowy USING gist (geom_2180);

COMMENT ON TABLE ztm_slupek_peronowy IS
    'Fizyczne słupki przystankowe/peronowe ZTM (stop_id z stops.txt) z geometrią EPSG:2180.';


-- -----------------------------------------------------------------------------
-- 3. Warianty tras (geometrie LineString z shapes.txt w EPSG:2180)
--    UWAGA ARCHITEKTONICZNA: Klucz główny to złożony (line, shape_id), ponieważ
--    6 kształtów zjazdowych/wyjazdowych w feedzie (np. 0:100, 0:105 dla 18 i 31)
--    jest współdzielonych przez dwie linie. Złożony PK zapewnia bezstratny upsert
--    (ON CONFLICT (line, shape_id) DO UPDATE) oraz ścisły klucz obcy z
--    ztm_linia_przystanek.
--    direction_id przechowuje wartość dominującą (modę) dla pary (line, shape_id),
--    gdyż w wielodniowym feedzie ZTM direction_id potrafi zmieniać się między dniami.
-- -----------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS gtfs_wariant_trasy (
    line              TEXT NOT NULL,
    transport_type    TEXT NOT NULL CHECK (transport_type IN ('tram', 'bus', 'night')),
    shape_id          TEXT NOT NULL,
    direction_id      INT NOT NULL CHECK (direction_id IN (0, 1)),
    headsign          TEXT NOT NULL,
    variant_code      TEXT,
    is_depot_variant  BOOLEAN NOT NULL DEFAULT FALSE,
    length_m          NUMERIC(9,1) CHECK (length_m IS NULL OR length_m >= 0),
    trips_count       INT NOT NULL DEFAULT 0 CHECK (trips_count >= 0),
    geom_2180         GEOMETRY(LineString, 2180) NOT NULL,
    aktualizacja_at   TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    PRIMARY KEY (line, shape_id)
);

ALTER TABLE gtfs_wariant_trasy
    DROP CONSTRAINT IF EXISTS gtfs_wariant_trasy_transport_type_check;
ALTER TABLE gtfs_wariant_trasy
    ADD CONSTRAINT gtfs_wariant_trasy_transport_type_check
    CHECK (transport_type IN ('tram', 'bus', 'night'));

CREATE INDEX IF NOT EXISTS idx_gtfs_wariant_shape_id
    ON gtfs_wariant_trasy USING btree (shape_id);

CREATE INDEX IF NOT EXISTS idx_gtfs_wariant_type_line_dir
    ON gtfs_wariant_trasy USING btree (transport_type, line, direction_id);

CREATE INDEX IF NOT EXISTS idx_gtfs_wariant_geom_2180
    ON gtfs_wariant_trasy USING gist (geom_2180);

COMMENT ON TABLE gtfs_wariant_trasy IS
    'Zdeduplikowane warianty tras (linia + shape_id) z geometrią LineString EPSG:2180 do rozdzielania kierunków w korytarzach.';


-- -----------------------------------------------------------------------------
-- 4. Zdeduplikowana sekwencja słupków wariantu wraz z kilometrażem i rozkładowym
--    czasem przejazdu od początku trasy.
--    Redukcja z ~1,89 mln wierszy stop_times.txt (58 tys. kursów) do ~9,6 tys.
--    unikalnych rekordów (line, shape_id, stop_sequence) przy zachowaniu 100%
--    informacji topologicznej (każde shape_id ma dokładnie jedną sekwencję słupków).
--    sched_offset_sec to mediana rozkładowego czasu przejazdu od startu kursu [s],
--    a min/max zachowują rozpiętość między porą szczytową i pozaszczytową.
-- -----------------------------------------------------------------------------
-- Bezpieczna migracja ze starszego, pustego schematu ztm_linia_przystanek
-- (jeśli istnieje tabela bez kolumny stop_tag/shape_id i nie zawiera danych)
DO $$
DECLARE
    has_old_schema BOOLEAN;
    row_cnt BIGINT;
BEGIN
    SELECT EXISTS (
        SELECT 1
        FROM information_schema.tables
        WHERE table_schema = 'public'
          AND table_name = 'ztm_linia_przystanek'
    ) AND NOT EXISTS (
        SELECT 1
        FROM information_schema.columns
        WHERE table_schema = 'public'
          AND table_name = 'ztm_linia_przystanek'
          AND column_name = 'stop_tag'
    ) INTO has_old_schema;

    IF has_old_schema THEN
        EXECUTE 'SELECT COUNT(*) FROM ztm_linia_przystanek' INTO row_cnt;
        IF row_cnt = 0 THEN
            EXECUTE 'DROP TABLE ztm_linia_przystanek';
        ELSE
            RAISE EXCEPTION 'Tabela ztm_linia_przystanek istnieje w starym schemacie i zawiera % wierszy — wymagana ręczna migracja.', row_cnt;
        END IF;
    END IF;
END
$$;

CREATE TABLE IF NOT EXISTS ztm_linia_przystanek (
    line                  TEXT NOT NULL,
    transport_type        TEXT NOT NULL CHECK (transport_type IN ('tram', 'bus', 'night')),
    shape_id              TEXT NOT NULL,
    direction_id          INT NOT NULL CHECK (direction_id IN (0, 1)),
    stop_sequence         INT NOT NULL CHECK (stop_sequence >= 0),
    stop_tag              TEXT NOT NULL
                              REFERENCES ztm_slupek_peronowy (stop_tag)
                              ON UPDATE CASCADE
                              ON DELETE RESTRICT,
    dist_from_start_m     NUMERIC(8,1) NOT NULL CHECK (dist_from_start_m >= 0),
    sched_offset_sec      INT NOT NULL CHECK (sched_offset_sec >= 0),
    sched_offset_min_sec  INT CHECK (sched_offset_min_sec IS NULL OR sched_offset_min_sec >= 0),
    sched_offset_max_sec  INT CHECK (sched_offset_max_sec IS NULL OR sched_offset_max_sec >= 0),
    is_on_demand          BOOLEAN NOT NULL DEFAULT FALSE,
    aktualizacja_at       TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    PRIMARY KEY (line, shape_id, stop_sequence),
    CONSTRAINT fk_ztm_lp_wariant
        FOREIGN KEY (line, shape_id)
        REFERENCES gtfs_wariant_trasy (line, shape_id)
        ON UPDATE CASCADE
        ON DELETE CASCADE,
    CONSTRAINT chk_ztm_lp_offset_range
        CHECK (
            sched_offset_min_sec IS NULL
            OR sched_offset_max_sec IS NULL
            OR (sched_offset_min_sec <= sched_offset_sec AND sched_offset_sec <= sched_offset_max_sec)
        )
);

CREATE INDEX IF NOT EXISTS idx_ztm_lp_stop_tag
    ON ztm_linia_przystanek USING btree (stop_tag);

CREATE INDEX IF NOT EXISTS idx_ztm_lp_line_stop
    ON ztm_linia_przystanek USING btree (line, stop_tag);

CREATE INDEX IF NOT EXISTS idx_ztm_lp_type_line_dir
    ON ztm_linia_przystanek USING btree (transport_type, line, direction_id);

ALTER TABLE ztm_linia_przystanek
    DROP CONSTRAINT IF EXISTS ztm_linia_przystanek_transport_type_check;
ALTER TABLE ztm_linia_przystanek
    ADD CONSTRAINT ztm_linia_przystanek_transport_type_check
    CHECK (transport_type IN ('tram', 'bus', 'night'));

COMMENT ON TABLE ztm_linia_przystanek IS
    'Sekwencje przystanków (stop_sequence 0-based) dla wariantów tras wraz z dystansem w metrach i rozkładowym czasem przejazdu.';


-- -----------------------------------------------------------------------------
-- Usunięcie wcześniejszych tabel pośrednich i widoku zmaterializowanego
-- -----------------------------------------------------------------------------
DROP MATERIALIZED VIEW IF EXISTS mv_gtfs_stop_departures CASCADE;
DROP TABLE IF EXISTS gtfs_odjazdy CASCADE;
DROP TABLE IF EXISTS gtfs_kalendarz CASCADE;


-- -----------------------------------------------------------------------------
-- 5. Zdenormalizowana, lekka tabela docelowa planowanych odjazdów per data
--    Łączy dane z calendar_dates.txt, trips.txt i stop_times.txt bezpośrednio
--    w strumieniu parsowania (bez tabel stagingowych i bez JOIN-ów przy odczycie).
--    departure_sec: sekundy od północy doby komunikacyjnej (>= 86400 po północy).
-- -----------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS gtfs_stop_departures (
    stop_tag        TEXT NOT NULL,
    service_date    DATE NOT NULL,
    line            TEXT NOT NULL,
    transport_type  TEXT NOT NULL,
    headsign        TEXT NOT NULL,
    shape_id        TEXT NOT NULL,
    departure_sec   INT NOT NULL CHECK (departure_sec >= 0),
    planned_time    TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_gtfs_stop_departures_lookup
    ON gtfs_stop_departures USING btree (stop_tag, service_date, departure_sec);

COMMENT ON TABLE gtfs_stop_departures IS
    'Gotowe, zdenormalizowane odjazdy GTFS per (stop_tag, service_date, departure_sec) dla szybkich odczytów bez JOIN-ów.';


-- -----------------------------------------------------------------------------
-- 6. Podgraf dojazdowy na Dolny Mokotów (Warneńska, Tor Stegny, Mangalia, Czarnomorska, Stegny)
--    Przechowuje wyłącznie warianty (line, shape_id) i słupki poprzedzające
--    (start_seq < target_seq) bezpośredni dojazd do PIERWSZEGO napotkanego
--    z 5 węzłów docelowych wraz z przyciętą geometrią segment_geom_2180
--    (ST_LineSubstring) oraz ułamkami start_frac..target_frac gotowymi pod GPS.
-- -----------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS gtfs_mokotow_feeder (
    start_stop_tag            TEXT NOT NULL
                                  REFERENCES ztm_slupek_peronowy (stop_tag)
                                  ON UPDATE CASCADE
                                  ON DELETE CASCADE,
    start_zespol_id           TEXT NOT NULL,
    start_zespol_nazwa        TEXT NOT NULL,
    start_nr_slupka           TEXT NOT NULL,
    target_stop_tag           TEXT NOT NULL
                                  REFERENCES ztm_slupek_peronowy (stop_tag)
                                  ON UPDATE CASCADE
                                  ON DELETE CASCADE,
    target_zespol_id          TEXT NOT NULL,
    target_zespol             TEXT NOT NULL CHECK (target_zespol IN ('Warneńska', 'Tor Stegny', 'Mangalia', 'Czarnomorska', 'Stegny')),
    line                      TEXT NOT NULL,
    transport_type            TEXT NOT NULL CHECK (transport_type IN ('tram', 'bus', 'night')),
    shape_id                  TEXT NOT NULL,
    headsign                  TEXT NOT NULL,
    start_seq                 INT NOT NULL CHECK (start_seq >= 0),
    target_seq                INT NOT NULL CHECK (target_seq > start_seq),
    intermediate_stops_count  INT NOT NULL CHECK (intermediate_stops_count >= 0),
    travel_time_sec           INT NOT NULL CHECK (travel_time_sec >= 0),
    travel_time_min           NUMERIC(5, 1) NOT NULL CHECK (travel_time_min >= 0),
    start_frac                DOUBLE PRECISION NOT NULL CHECK (start_frac >= 0.0 AND start_frac <= 1.0),
    target_frac               DOUBLE PRECISION NOT NULL CHECK (target_frac >= 0.0 AND target_frac <= 1.0 AND target_frac >= start_frac),
    start_geom_2180           GEOMETRY(Point, 2180) NOT NULL,
    segment_geom_2180         GEOMETRY(LineString, 2180) NOT NULL,
    aktualizacja_at           TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (start_stop_tag, target_zespol, line, shape_id),
    CONSTRAINT fk_mokotow_feeder_wariant
        FOREIGN KEY (line, shape_id)
        REFERENCES gtfs_wariant_trasy (line, shape_id)
        ON UPDATE CASCADE
        ON DELETE CASCADE
);

ALTER TABLE gtfs_mokotow_feeder
    DROP CONSTRAINT IF EXISTS gtfs_mokotow_feeder_target_zespol_check,
    DROP CONSTRAINT IF EXISTS gtfs_mokotow_feeder_transport_type_check;
ALTER TABLE gtfs_mokotow_feeder
    ADD CONSTRAINT gtfs_mokotow_feeder_target_zespol_check
        CHECK (target_zespol IN ('Warneńska', 'Tor Stegny', 'Mangalia', 'Czarnomorska', 'Stegny')),
    ADD CONSTRAINT gtfs_mokotow_feeder_transport_type_check
        CHECK (transport_type IN ('tram', 'bus', 'night'));

CREATE INDEX IF NOT EXISTS idx_gtfs_mokotow_feeder_start_geom
    ON gtfs_mokotow_feeder USING gist (start_geom_2180);

CREATE INDEX IF NOT EXISTS idx_gtfs_mokotow_feeder_segment_geom
    ON gtfs_mokotow_feeder USING gist (segment_geom_2180);

CREATE INDEX IF NOT EXISTS idx_gtfs_mokotow_feeder_lookup
    ON gtfs_mokotow_feeder USING btree (start_stop_tag, line, shape_id);

COMMENT ON TABLE gtfs_mokotow_feeder IS
    'Podgraf bezpośrednich dojazdów na Dolny Mokotów (Warneńska, Tor Stegny, Mangalia, Czarnomorska, Stegny) w EPSG:2180 (pierwszy napotkany przystanek docelowy).';
