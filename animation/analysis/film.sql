-- Statistics and hex maps for the Wyoming season film, run on the duckdb-geo MCP
-- server on 14 December 2026. Paths are those of the STAC catalog.

-- 1. The 2018 fire season (fires-2018.csv): MTBS perimeters of 2018 that touch a
--    Wyoming migration route at H3 res 8. Alarm and containment dates come from
--    ICS-209-PLUS (DISCOVERY_DATE and WF_CESSATION_DATE, matched by name and state);
--    acres from MTBS BurnBndAc. 2018 is the year since 2000 whose fires touched the
--    most route area after 2000 and 2012, and the only one of those with a
--    LANDFIRE release before it.
WITH r AS (SELECT DISTINCT h8, h0 FROM read_parquet('s3://public-usgs-ungulate-migration/ungulate-routes/hex/h0=*/data_0.parquet', hive_partitioning = true) WHERE state LIKE '%WY%')
SELECT _cng_fid, Incid_Name, Ig_Date, round(BurnBndAc) AS acres
FROM read_parquet('s3://public-fire/mtbs-perimeters-1984-2024/hex/h0=*/data_0.parquet', hive_partitioning = true)
SEMI JOIN r USING (h8, h0) WHERE year(TRY_CAST(Ig_Date AS DATE)) = 2018 GROUP BY ALL;

-- 2. Vegetation burned in 2018 (evt-burned-2018.csv): LANDFIRE 2016 Remap EVT, the
--    release before the fires, at res 10. on_routes_acres is the part in res-8 cells
--    crossed by a Wyoming migration route. Names in evt-2016-classes.csv.
WITH f AS (SELECT DISTINCT h10, h8, h0 FROM read_parquet('s3://public-fire/mtbs-perimeters-1984-2024/hex/h0=*/data_0.parquet', hive_partitioning = true)
  WHERE _cng_fid IN (21163, 21319, 21781, 21085, 21237, 21309, 21084, 21099)),
routes AS (SELECT DISTINCT h8, h0 FROM read_parquet('s3://public-usgs-ungulate-migration/ungulate-routes/hex/h0=*/data_0.parquet', hive_partitioning = true)
  SEMI JOIN f USING (h8, h0) WHERE state LIKE '%WY%'),
e AS (SELECT e.evt, e.h10, e.h8, e.h0 FROM read_parquet('s3://public-landfire/landfire-2016-evt/hex/h0=*/data_0.parquet', hive_partitioning = true) e SEMI JOIN f USING (h10, h0))
SELECT evt, round(SUM(h3_cell_area(h10, 'km^2')) * 247.105)::BIGINT AS burned_acres,
       round(SUM(h3_cell_area(h10, 'km^2')) FILTER (WHERE h8 IN (SELECT h8 FROM routes)) * 247.105)::BIGINT AS on_routes_acres
FROM e GROUP BY 1 ORDER BY 2 DESC LIMIT 15;

-- 3. Where elk spend their migration days (elk-land.csv). Each elk route in a herd
--    that uses Wyoming spends last_date - first_date days in migration (routes of
--    0.5 to 150 days), shared equally among the res-10 cells it crosses, the same
--    even pace the animation assumes. Each cell is classed by PAD-US 4.1: GAP 1 or 2
--    fee land; other GAP 3 or 4 fee land that is not NGO-owned; easements and NGO
--    land; and the rest, private land outside PAD-US. Days on winter and summer
--    range are not counted: the routes cover only the migrations.
WITH r AS (SELECT _cng_fid, h10, h0, first_date, last_date FROM read_parquet('s3://public-usgs-ungulate-migration/ungulate-routes/hex/h0=*/data_0.parquet', hive_partitioning = true)
  WHERE species = 'Elk' AND state LIKE '%WY%'),
per AS (SELECT _cng_fid, COUNT(DISTINCT h10) AS n, MAX(date_diff('day', TRY_CAST(first_date AS DATE), TRY_CAST(last_date AS DATE))) AS days FROM r GROUP BY 1),
cells AS (SELECT DISTINCT r._cng_fid, r.h10, r.h0, p.days * 1.0 / p.n AS d FROM r JOIN per p USING (_cng_fid) WHERE p.days BETWEEN 0.5 AND 150),
fee AS (SELECT h10, h0, MIN(TRY_CAST(GAP_Sts AS INT)) AS g, bool_or(Own_Type = 'PVT') AS ngo
  FROM read_parquet('s3://public-padus/padus-4-1/fee/hex/h0=*/data_0.parquet', hive_partitioning = true) SEMI JOIN cells USING (h10, h0) GROUP BY 1, 2),
ease AS (SELECT DISTINCT h10, h0 FROM read_parquet('s3://public-padus/padus-4-1/easement/hex/h0=*/data_0.parquet', hive_partitioning = true) SEMI JOIN cells USING (h10, h0))
SELECT CASE WHEN fee.g IN (1, 2) THEN 1 WHEN fee.g IN (3, 4) AND NOT fee.ngo THEN 2 WHEN ease.h10 IS NOT NULL OR fee.ngo THEN 3 ELSE 4 END AS land,
       ROUND(SUM(d)) AS elk_days, ROUND(100 * SUM(d) / SUM(SUM(d)) OVER (), 1) AS pct
FROM cells LEFT JOIN fee USING (h10, h0) LEFT JOIN ease USING (h10, h0) GROUP BY 1 ORDER BY 1;

-- 4. Hex maps drawn in the film, from register_hex_tiles (agg MAX, min_res 5).
--    Burned vegetation, dominant EVT per res-9 cell:
--    https://duckdb-mcp.nrp-nautilus.io/tiles/hex/2a4abdc4fa8359e0/{z}/{x}/{y}.pbf
--      SELECT e.h9, MODE(e.evt)::INT AS evt FROM <EVT 2016 hex> e SEMI JOIN f USING (h10, h0) GROUP BY e.h9
--    Elk route cells by land class (1 to 4 as in query 3), dominant per res-9 cell:
--    https://duckdb-mcp.nrp-nautilus.io/tiles/hex/0ba3808ae55e10b2/{z}/{x}/{y}.pbf
