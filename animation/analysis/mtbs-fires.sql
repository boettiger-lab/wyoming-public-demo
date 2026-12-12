-- MTBS burn perimeters from 2000 on that touch a dated Wyoming migration route.
-- Run on the duckdb-geo MCP server; the result is mtbs-fires.csv.
-- "Touch" is at H3 resolution 8 (about 0.7 km2): a route counts when it shares
-- a resolution-8 cell with the burn, so `routes` is an upper bound. It counts
-- migrations from every year, before and after the fire.
WITH wy AS (
  SELECT _cng_fid FROM read_parquet('https://s3-west.nrp-nautilus.io/public-usgs-ungulate-migration/ungulate-routes.parquet')
  WHERE list_contains(string_split(state, ','), 'WY') AND first_date IS NOT NULL
),
rc AS (
  SELECT DISTINCT h3_cell_to_parent(r.h10, 8) AS h8, r.h0, r._cng_fid
  FROM read_parquet('s3://public-usgs-ungulate-migration/ungulate-routes/hex/h0=*/data_0.parquet') r
  SEMI JOIN wy USING (_cng_fid)
),
cells AS (SELECT DISTINCT h8, h0 FROM rc),
fc AS (
  SELECT DISTINCT f._cng_fid AS fire, f.h8, f.h0
  FROM read_parquet('s3://public-fire/mtbs-perimeters-1984-2024/hex/h0=*/data_0.parquet') f
  SEMI JOIN cells USING (h8, h0)
),
x AS (SELECT fc.fire, COUNT(DISTINCT rc._cng_fid) AS routes FROM fc JOIN rc USING (h8, h0) GROUP BY 1)
SELECT a._cng_fid AS id, replace(a.Incid_Name, ',', ' ') AS name, a.Incid_Type AS type,
       a.Ig_Date AS ig_date, a.BurnBndAc AS acres, x.routes
FROM read_parquet('https://s3-west.nrp-nautilus.io/public-fire/mtbs-perimeters-1984-2024.parquet') a
JOIN x ON x.fire = a._cng_fid
WHERE a.Ig_Date >= DATE '2000-01-01'
ORDER BY ig_date;
