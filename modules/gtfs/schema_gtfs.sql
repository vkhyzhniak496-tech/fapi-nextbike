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
    transport_type    TEXT NOT NULL CHECK (transport_type IN ('tram', 'bus')),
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
    transport_type        TEXT NOT NULL CHECK (transport_type IN ('tram', 'bus')),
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

COMMENT ON TABLE ztm_linia_przystanek IS
    'Sekwencje przystanków (stop_sequence 0-based) dla wariantów tras wraz z dystansem w metrach i rozkładowym czasem przejazdu.';


-- -----------------------------------------------------------------------------
-- 5. Kalendarz obowiązywania rozkładów (z calendar_dates.txt, exception_type = 1)
-- -----------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS gtfs_kalendarz (
    service_id    TEXT NOT NULL,
    service_date  DATE NOT NULL,
    PRIMARY KEY (service_id, service_date)
);

CREATE INDEX IF NOT EXISTS idx_gtfs_kalendarz_date
    ON gtfs_kalendarz USING btree (service_date);

COMMENT ON TABLE gtfs_kalendarz IS
    'Mapowanie aktywnych service_id na konkretne daty kalendarzowe (z calendar_dates.txt).';


-- -----------------------------------------------------------------------------
-- 6. Surowe czasy odjazdów (tabela zasilająca dla mv_gtfs_stop_departures)
--    departure_sec: sekundy od północy dnia rozkładowego (wartości >= 86400 dla
--    kursów po północy należących do poprzedniej doby komunikacyjnej).
--    Tabela celowo bez triggerów FK i ciężkich indeksów dla ultraszybkiego COPY.
-- -----------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS gtfs_odjazdy (
    stop_tag       TEXT NOT NULL,
    line           TEXT NOT NULL,
    shape_id       TEXT NOT NULL,
    service_id     TEXT NOT NULL,
    departure_sec  INT NOT NULL CHECK (departure_sec >= 0)
);

ALTER TABLE gtfs_odjazdy
    DROP CONSTRAINT IF EXISTS gtfs_odjazdy_stop_tag_fkey,
    DROP CONSTRAINT IF EXISTS fk_gtfs_odjazdy_wariant;

DROP INDEX IF EXISTS idx_gtfs_odjazdy_lookup;

COMMENT ON TABLE gtfs_odjazdy IS
    'Tabela źródłowa z surowymi czasami odjazdów (sekundy od północy) zasilająca mv_gtfs_stop_departures.';


-- -----------------------------------------------------------------------------
-- 7. Widok zmaterializowany gotowych odjazdów per (stop_tag, service_id, departure_sec)
--    Wstępnie złączony z gtfs_wariant_trasy i fizycznie posortowany dla szybkich
--    odczytów tablicy przystankowej bez złączeń w locie.
-- -----------------------------------------------------------------------------
CREATE MATERIALIZED VIEW IF NOT EXISTS mv_gtfs_stop_departures AS
SELECT DISTINCT
    o.stop_tag,
    o.service_id,
    o.line,
    wt.transport_type,
    wt.headsign,
    o.shape_id,
    o.departure_sec,
    LPAD(((o.departure_sec % 86400) / 3600)::text, 2, '0')
        || ':' ||
    LPAD(((o.departure_sec % 3600) / 60)::text, 2, '0') AS planned_time
FROM gtfs_odjazdy o
JOIN gtfs_wariant_trasy wt
  ON wt.line = o.line
 AND wt.shape_id = o.shape_id
ORDER BY
    o.stop_tag,
    o.service_id,
    o.departure_sec,
    o.line,
    o.shape_id;

CREATE UNIQUE INDEX IF NOT EXISTS uq_mv_gtfs_stop_departures
    ON mv_gtfs_stop_departures (stop_tag, service_id, departure_sec, line, shape_id);

CREATE INDEX IF NOT EXISTS idx_mv_gtfs_stop_departures_lookup
    ON mv_gtfs_stop_departures USING btree (stop_tag, service_id, departure_sec);

COMMENT ON MATERIALIZED VIEW mv_gtfs_stop_departures IS
    'Zmaterializowane, wstępnie złączone i posortowane planowane odjazdy GTFS gotowe do odczytu w API.';
