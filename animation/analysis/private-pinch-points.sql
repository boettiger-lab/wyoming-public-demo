-- Private-land pinch points on migration routes, by herd.
--
-- Runs on the duckdb-geo MCP server (geo-query). Routes are indexed at H3
-- resolution 10; the BLM Surface Management Agency layer at resolution 8. A
-- resolution-8 cell counts as private when any PVT polygon falls in it, so mixed
-- cells count as private and the shares are upper bounds. Cells are about
-- 0.74 km2 and are not parcels.
--
-- Output 1 (summary): per herd, the number of dated migrations, the share that
-- cross any private cell, and the share that pass through the herd's ten most
-- used private cells. Output 2 (cells): those ten cells per herd, which
-- pinch-cells.csv records.
WITH r AS (
  SELECT _cng_fid, species, herd
  FROM read_parquet('https://s3-west.nrp-nautilus.io/public-usgs-ungulate-migration/ungulate-routes.parquet')
  WHERE state LIKE '%WY%' AND try_cast(first_date AS TIMESTAMP) IS NOT NULL
    AND ((species = 'Elk' AND herd IN ('Jackson', 'Piney'))
         OR (species = 'Pronghorn' AND herd = 'Sublette')
         OR herd IN ('RedDesertRoutesVer12019update', 'WyomingRangeNorth'))
),
rc AS (
  SELECT DISTINCT r._cng_fid, r.species, r.herd, h.h8, h.h0
  FROM read_parquet('https://s3-west.nrp-nautilus.io/public-usgs-ungulate-migration/ungulate-routes/hex/h0=*/data_0.parquet') h
  JOIN r USING (_cng_fid)
),
pvt AS (
  SELECT DISTINCT h8, h0
  FROM read_parquet('https://s3-west.nrp-nautilus.io/public-blm/surface-management-agency/hex/h0=*/data_0.parquet')
  WHERE ADMIN_AGENCY_CODE = 'PVT' AND h8 IN (SELECT h8 FROM rc)
),
x AS (SELECT rc.* FROM rc JOIN pvt USING (h8, h0)),
per_cell AS (SELECT species, herd, h8, count(DISTINCT _cng_fid) AS n FROM x GROUP BY ALL),
ranked AS (SELECT *, row_number() OVER (PARTITION BY species, herd ORDER BY n DESC) AS rk FROM per_cell),
tot AS (SELECT species, herd, count(DISTINCT _cng_fid) AS n_tracks FROM rc GROUP BY ALL),
anyp AS (SELECT species, herd, count(DISTINCT _cng_fid) AS n_any FROM x GROUP BY ALL),
top AS (
  SELECT x.species, x.herd, count(DISTINCT x._cng_fid) AS n_top10
  FROM x JOIN ranked k ON x.species = k.species AND x.herd = k.herd AND x.h8 = k.h8 AND k.rk <= 10
  GROUP BY ALL
)
SELECT t.species, t.herd, t.n_tracks, a.n_any,
       round(100.0 * a.n_any / t.n_tracks, 1) AS pct_any_private,
       top.n_top10, round(100.0 * top.n_top10 / t.n_tracks, 1) AS pct_through_top10_cells
FROM tot t JOIN anyp a USING (species, herd) JOIN top USING (species, herd)
ORDER BY pct_through_top10_cells DESC;

-- Output 2: replace the final SELECT above with
-- SELECT species, herd, rk, h3_h3_to_string(h8) AS cell, n AS migrations,
--        round(h3_cell_to_lng(h8), 4) AS lon, round(h3_cell_to_lat(h8), 4) AS lat
-- FROM ranked WHERE rk <= 10 ORDER BY species, herd, rk;
