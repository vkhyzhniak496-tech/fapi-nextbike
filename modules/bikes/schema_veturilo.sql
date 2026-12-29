-- =============================================================================
-- Schemat znormalizowany Veturilo / CityBikes API v2 (PostGIS, EPSG:2180)
--   - Jedna tabela słownikowo-stanowa veturilo_stacja (zamiast rozdzielonych
--     stations i veturilo_stations, bez redundantnych kolumn lat/lng).
--   - Zachowana pełna historia 615k+ wpisów w station_snapshots z FK do
--     veturilo_stacja i wsparciem dla empty_slots z CityBikes API v2.
--   - Usunięcie przestarzałej tabeli veturilo_station_infrastructure.
-- =============================================================================

CREATE EXTENSION IF NOT EXISTS postgis;

CREATE TABLE IF NOT EXISTS veturilo_stacja (
    station_id       TEXT PRIMARY KEY,
    citybikes_uid    TEXT,
    nazwa            TEXT NOT NULL,
    capacity         SMALLINT CHECK (capacity IS NULL OR capacity >= 0),
    free_bikes       SMALLINT NOT NULL DEFAULT 0 CHECK (free_bikes >= 0),
    empty_slots      SMALLINT NOT NULL DEFAULT 0 CHECK (empty_slots >= 0),
    is_active        BOOLEAN NOT NULL DEFAULT TRUE,
    geom_2180        GEOMETRY(Point, 2180) NOT NULL,
    citybikes_ts     TIMESTAMPTZ,
    aktualizacja_at  TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP
);

CREATE INDEX IF NOT EXISTS idx_veturilo_stacja_geom
    ON veturilo_stacja USING gist (geom_2180);

CREATE INDEX IF NOT EXISTS idx_veturilo_stacja_nazwa
    ON veturilo_stacja USING btree (nazwa);

COMMENT ON TABLE veturilo_stacja IS
    'Znormalizowana tabela stacji Veturilo (CityBikes API v2) z pojedynczą geometrią EPSG:2180.';

CREATE TABLE IF NOT EXISTS station_snapshots (
    station_id   TEXT NOT NULL
                     REFERENCES veturilo_stacja (station_id)
                     ON UPDATE CASCADE
                     ON DELETE CASCADE,
    "timestamp"  TIMESTAMPTZ NOT NULL,
    bikes        INT NOT NULL DEFAULT 0 CHECK (bikes >= 0),
    empty_slots  SMALLINT CHECK (empty_slots IS NULL OR empty_slots >= 0),
    PRIMARY KEY (station_id, "timestamp")
);

ALTER TABLE station_snapshots
    ADD COLUMN IF NOT EXISTS empty_slots SMALLINT CHECK (empty_slots IS NULL OR empty_slots >= 0);

CREATE INDEX IF NOT EXISTS idx_station_snapshots_station_time
    ON station_snapshots USING btree (station_id, "timestamp" DESC);

-- -----------------------------------------------------------------------------
-- Bezstratne scalenie starych tabel stations + veturilo_stations -> veturilo_stacja,
-- przepięcie FK z station_snapshots oraz usunięcie veturilo_station_infrastructure.
-- -----------------------------------------------------------------------------
DO $$
DECLARE
    has_old_stations BOOLEAN;
    has_old_veturilo BOOLEAN;
BEGIN
    SELECT EXISTS (
        SELECT 1 FROM pg_tables WHERE schemaname = 'public' AND tablename = 'stations'
    ) INTO has_old_stations;

    SELECT EXISTS (
        SELECT 1 FROM pg_tables WHERE schemaname = 'public' AND tablename = 'veturilo_stations'
    ) INTO has_old_veturilo;

    IF has_old_stations AND has_old_veturilo THEN
        INSERT INTO veturilo_stacja (
            station_id, nazwa, capacity, free_bikes, empty_slots,
            is_active, geom_2180, aktualizacja_at
        )
        SELECT
            COALESCE(v.station_id, s.station_id) AS station_id,
            COALESCE(v.name, s.name) AS nazwa,
            GREATEST(
                COALESCE(NULLIF(s.capacity, 0), 0),
                COALESCE(v.free_bikes, 0) + COALESCE(v.empty_slots, 0)
            )::smallint AS capacity,
            COALESCE(v.free_bikes, 0)::smallint AS free_bikes,
            COALESCE(v.empty_slots, 0)::smallint AS empty_slots,
            (v.station_id IS NOT NULL) AS is_active,
            COALESCE(
                v.geom_2180,
                ST_Transform(ST_SetSRID(ST_MakePoint(s.lon, s.lat), 4326), 2180)
            ) AS geom_2180,
            COALESCE(v.updated_at, s.updated_at, CURRENT_TIMESTAMP) AS aktualizacja_at
        FROM stations s
        FULL OUTER JOIN veturilo_stations v ON v.station_id = s.station_id
        WHERE COALESCE(
            v.geom_2180,
            ST_Transform(ST_SetSRID(ST_MakePoint(s.lon, s.lat), 4326), 2180)
        ) IS NOT NULL
        ON CONFLICT (station_id) DO UPDATE SET
            nazwa = EXCLUDED.nazwa,
            capacity = COALESCE(EXCLUDED.capacity, veturilo_stacja.capacity),
            free_bikes = EXCLUDED.free_bikes,
            empty_slots = EXCLUDED.empty_slots,
            is_active = EXCLUDED.is_active,
            geom_2180 = EXCLUDED.geom_2180,
            aktualizacja_at = EXCLUDED.aktualizacja_at;
    ELSIF has_old_stations THEN
        INSERT INTO veturilo_stacja (
            station_id, nazwa, capacity, free_bikes, empty_slots,
            is_active, geom_2180, aktualizacja_at
        )
        SELECT
            s.station_id,
            s.name,
            COALESCE(s.capacity, 0)::smallint,
            0,
            0,
            TRUE,
            ST_Transform(ST_SetSRID(ST_MakePoint(s.lon, s.lat), 4326), 2180),
            COALESCE(s.updated_at, CURRENT_TIMESTAMP)
        FROM stations s
        ON CONFLICT (station_id) DO NOTHING;
    ELSIF has_old_veturilo THEN
        INSERT INTO veturilo_stacja (
            station_id, nazwa, capacity, free_bikes, empty_slots,
            is_active, geom_2180, aktualizacja_at
        )
        SELECT
            v.station_id,
            v.name,
            (COALESCE(v.free_bikes, 0) + COALESCE(v.empty_slots, 0))::smallint,
            COALESCE(v.free_bikes, 0)::smallint,
            COALESCE(v.empty_slots, 0)::smallint,
            TRUE,
            v.geom_2180,
            COALESCE(v.updated_at, CURRENT_TIMESTAMP)
        FROM veturilo_stations v
        ON CONFLICT (station_id) DO NOTHING;
    END IF;

    -- Przepięcie klucza obcego station_snapshots na veturilo_stacja
    ALTER TABLE station_snapshots
        DROP CONSTRAINT IF EXISTS station_snapshots_station_id_fkey;

    IF NOT EXISTS (
        SELECT 1
        FROM pg_constraint
        WHERE conname = 'fk_station_snapshots_veturilo_stacja'
    ) THEN
        ALTER TABLE station_snapshots
            ADD CONSTRAINT fk_station_snapshots_veturilo_stacja
            FOREIGN KEY (station_id)
            REFERENCES veturilo_stacja (station_id)
            ON UPDATE CASCADE
            ON DELETE CASCADE;
    END IF;

    -- Usunięcie zbędnych/przestarzałych widoków i tabel
    DROP VIEW IF EXISTS v_station_snapshots CASCADE;
    DROP VIEW IF EXISTS v_stations_snapshots CASCADE;
    DROP TABLE IF EXISTS veturilo_station_infrastructure CASCADE;
    DROP TABLE IF EXISTS veturilo_stations CASCADE;
    DROP TABLE IF EXISTS stations CASCADE;
END
$$;

CREATE OR REPLACE VIEW v_stations_snapshots AS
SELECT
    vs.nazwa AS stacja,
    ss.bikes,
    ss.empty_slots,
    (ss."timestamp" AT TIME ZONE 'Europe/Warsaw') AS czas_warszawa
FROM station_snapshots ss
JOIN veturilo_stacja vs ON vs.station_id = ss.station_id;
