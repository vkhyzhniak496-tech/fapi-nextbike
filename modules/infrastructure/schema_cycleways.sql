-- =============================================================================
-- Schemat znormalizowanej infrastruktury rowerowej OSM (PostGIS, EPSG:2180)
-- Wzorowany bezpośrednio na infra_odcinek_toru:
--   - czysty klucz BIGINT (OSM way_id bez prefiksu 'way/'),
--   - pojedyncza geometria LineString w EPSG:2180 (PUWG 1992),
--   - zmaterializowana klasyfikacja infra_type + dlugosc_m + is_oneway.
-- =============================================================================

CREATE EXTENSION IF NOT EXISTS postgis;

CREATE TABLE IF NOT EXISTS infra_odcinek_rowerowy (
    way_id           BIGINT PRIMARY KEY,
    infra_type       TEXT NOT NULL CHECK (infra_type IN ('ddr', 'lane', 'woonerf', 'tempo30')),
    nazwa            TEXT,
    highway          TEXT,
    maxspeed_kmh     SMALLINT CHECK (maxspeed_kmh IS NULL OR maxspeed_kmh > 0),
    is_oneway        BOOLEAN NOT NULL DEFAULT FALSE,
    dlugosc_m        NUMERIC(10, 2) NOT NULL CHECK (dlugosc_m > 0),
    geom_2180        GEOMETRY(LineString, 2180) NOT NULL,
    aktualizacja_at  TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP
);

CREATE INDEX IF NOT EXISTS idx_infra_odcinek_rowerowy_geom
    ON infra_odcinek_rowerowy USING gist (geom_2180);

CREATE INDEX IF NOT EXISTS idx_infra_odcinek_rowerowy_typ
    ON infra_odcinek_rowerowy USING btree (infra_type);

COMMENT ON TABLE infra_odcinek_rowerowy IS
    'Znormalizowana sieć bezpiecznej infrastruktury rowerowej z OSM (EPSG:2180), analogiczna do infra_odcinek_toru.';

-- -----------------------------------------------------------------------------
-- Jednorazowa, bezstratna migracja z przestarzałej tabeli cycleway_edges
-- (odfiltrowuje niesklasyfikowane drogi i usuwa redundantne geom 4326 + JSONB).
-- -----------------------------------------------------------------------------
DO $$
BEGIN
    IF EXISTS (
        SELECT 1
        FROM pg_tables
        WHERE schemaname = 'public'
          AND tablename = 'cycleway_edges'
    ) THEN
        WITH classified AS (
            SELECT
                SUBSTRING(way_id FROM 5)::bigint AS way_id_num,
                CASE
                    WHEN (properties_json->>'highway' = 'cycleway')
                         OR (properties_json->>'highway' IN ('path', 'footway', 'pedestrian')
                             AND properties_json->>'bicycle' = 'designated')
                    THEN 'ddr'

                    WHEN (
                            properties_json->>'cycleway' IN ('lane', 'opposite_lane', 'track', 'opposite_track')
                            OR properties_json->>'cycleway:left' IN ('lane', 'opposite_lane', 'track')
                            OR properties_json->>'cycleway:right' IN ('lane', 'opposite_lane', 'track')
                            OR properties_json->>'cycleway:both' IN ('lane', 'opposite_lane', 'track')
                            OR properties_json->>'oneway:bicycle' = 'no'
                            OR properties_json->>'cycleway:opposite' = 'yes'
                         )
                         AND COALESCE(
                             CASE WHEN (properties_json->>'maxspeed') ~ '^\d+$'
                                  THEN (properties_json->>'maxspeed')::integer END,
                             50
                         ) <= 50
                         AND COALESCE(properties_json->>'highway', '') NOT IN ('motorway', 'motorway_link', 'trunk', 'trunk_link', 'primary_link')
                         AND COALESCE(properties_json->>'busway', '') NOT LIKE '%lane%'
                         AND COALESCE(properties_json->>'cycleway', '') != 'share_busway'
                    THEN 'lane'

                    WHEN properties_json->>'highway' = 'living_street'
                    THEN 'woonerf'

                    WHEN (
                            COALESCE(
                                CASE WHEN (properties_json->>'maxspeed') ~ '^\d+$'
                                     THEN (properties_json->>'maxspeed')::integer END,
                                50
                            ) <= 30
                            OR properties_json->>'zone:maxspeed' = 'PL:zone30'
                            OR properties_json->>'highway' = 'residential'
                         )
                         AND COALESCE(properties_json->>'highway', '') NOT IN ('motorway', 'trunk', 'primary', 'primary_link', 'secondary_link')
                    THEN 'tempo30'

                    ELSE NULL
                END AS infra_type,
                NULLIF(TRIM(COALESCE(name, properties_json->>'name')), '') AS nazwa,
                NULLIF(TRIM(COALESCE(highway, properties_json->>'highway')), '') AS highway,
                CASE
                    WHEN maxspeed IS NOT NULL AND maxspeed > 0 AND maxspeed <= 200 THEN maxspeed::smallint
                    WHEN (properties_json->>'maxspeed') ~ '^\d+$'
                         AND (properties_json->>'maxspeed')::integer > 0
                         AND (properties_json->>'maxspeed')::integer <= 200
                    THEN (properties_json->>'maxspeed')::smallint
                    ELSE NULL
                END AS maxspeed_kmh,
                COALESCE(properties_json->>'oneway' IN ('yes', '1', 'true', '-1'), FALSE) AS is_oneway,
                ROUND(ST_Length(geom_2180)::numeric, 2) AS dlugosc_m,
                geom_2180,
                COALESCE(updated_at, CURRENT_TIMESTAMP) AS aktualizacja_at
            FROM cycleway_edges
            WHERE geom_2180 IS NOT NULL
              AND way_id ~ '^way/[0-9]+$'
              AND COALESCE(properties_json->>'highway', '') NOT IN ('motorway', 'motorway_link')
        )
        INSERT INTO infra_odcinek_rowerowy (
            way_id, infra_type, nazwa, highway, maxspeed_kmh,
            is_oneway, dlugosc_m, geom_2180, aktualizacja_at
        )
        SELECT
            way_id_num, infra_type, nazwa, highway, maxspeed_kmh,
            is_oneway, dlugosc_m, geom_2180, aktualizacja_at
        FROM classified
        WHERE infra_type IS NOT NULL
          AND dlugosc_m > 0
        ON CONFLICT (way_id) DO UPDATE SET
            infra_type = EXCLUDED.infra_type,
            nazwa = EXCLUDED.nazwa,
            highway = EXCLUDED.highway,
            maxspeed_kmh = EXCLUDED.maxspeed_kmh,
            is_oneway = EXCLUDED.is_oneway,
            dlugosc_m = EXCLUDED.dlugosc_m,
            geom_2180 = EXCLUDED.geom_2180,
            aktualizacja_at = EXCLUDED.aktualizacja_at;

        DROP TABLE cycleway_edges CASCADE;
    END IF;
END
$$;
