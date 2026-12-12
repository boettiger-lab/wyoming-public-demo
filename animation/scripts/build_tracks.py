#!/usr/bin/env python3
"""Build timed migration tracks for the animated map from the USGS routes.

Reads the public USGS ungulate migration routes (one LineString per animal
migration, with first_date and last_date) and writes animation/data/tracks.json,
a compact file the browser animates on a shared seasonal clock.

Each track gets a time at every vertex. The routes are GPS trajectories with
roughly regular fixes, so vertex i of n is placed at
first_date + (last_date - first_date) * i / (n - 1). This is an approximation:
fix intervals vary within a track, so an animal's pace along its route is
smoothed, but where and when each migration starts and ends is exact.

The clock is a "migration year" that starts on 1 August, so fall migrations
(Sep to Jan) play first and spring migrations (Feb to Jul) after them. Every
track keeps its real year too, so a player can also run in calendar order.

Usage:
    python3 animation/scripts/build_tracks.py ROUTES.parquet [--out animation/data/tracks.json]

ROUTES.parquet is the collection's GeoParquet asset, downloaded once (45 MB):
    https://s3-west.nrp-nautilus.io/public-usgs-ungulate-migration/ungulate-routes.parquet
"""
import argparse
import gzip
import json
from datetime import datetime
from pathlib import Path

import duckdb
import numpy as np

SPECIES = {"Elk": "E", "MuleDeer": "M", "Pronghorn": "P", "Moose": "O"}
TOLERANCE_DEG = 0.0015   # Douglas-Peucker tolerance, about 150 m
MAX_DAYS = 150           # longer "migrations" are data errors or whole seasons
MIN_DAYS = 0.5
MAX_STEP_KM = 10         # a longer jump between consecutive fixes is a gap in the data


def rdp_mask(xy, tol):
    """Douglas-Peucker on an (n, 2) array; returns a boolean mask of kept vertices."""
    n = len(xy)
    keep = np.zeros(n, dtype=bool)
    keep[0] = keep[-1] = True
    stack = [(0, n - 1)]
    while stack:
        a, b = stack.pop()
        if b - a < 2:
            continue
        p, q = xy[a], xy[b]
        seg = q - p
        pts = xy[a + 1:b] - p
        L = np.hypot(*seg)
        if L == 0:
            d = np.hypot(pts[:, 0], pts[:, 1])
        else:
            d = np.abs(seg[0] * pts[:, 1] - seg[1] * pts[:, 0]) / L
        i = int(np.argmax(d))
        if d[i] > tol:
            k = a + 1 + i
            keep[k] = True
            stack.append((a, k))
            stack.append((k, b))
    return keep


def migration_year_start(t):
    """1 August of the migration year that contains t."""
    y = t.year if t.month >= 8 else t.year - 1
    return datetime(y, 8, 1)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("parquet")
    ap.add_argument("--out", default=str(Path(__file__).resolve().parents[1] / "data" / "tracks.json"))
    ap.add_argument("--state", default="WY")
    args = ap.parse_args()

    con = duckdb.connect()
    con.execute("INSTALL spatial; LOAD spatial")
    rows = con.execute(
        """
        SELECT _cng_fid, species, herd, ind_year,
               try_cast(first_date AS TIMESTAMP) AS t0,
               try_cast(last_date AS TIMESTAMP) AS t1,
               ST_AsWKB(geom) AS wkb
        FROM read_parquet(?)
        WHERE state LIKE '%' || ? || '%'
          AND species IN ('Elk', 'MuleDeer', 'Pronghorn', 'Moose')
          AND ST_GeometryType(geom) = 'LINESTRING'
        """,
        [args.parquet, args.state],
    ).fetchall()

    import shapely

    herds, tracks = [], []
    herd_ix = {}
    dropped = {"no_dates": 0, "duration": 0, "short": 0}   # "gaps" counts splits
    for fid, species, herd, ind_year, t0, t1, wkb in rows:
        if t0 is None or t1 is None or not (1990 <= t0.year <= 2030 and 1990 <= t1.year <= 2030):
            dropped["no_dates"] += 1
            continue
        days = (t1 - t0).total_seconds() / 86400
        if not (MIN_DAYS <= days <= MAX_DAYS):
            dropped["duration"] += 1
            continue
        xy = np.asarray(shapely.from_wkb(bytes(wkb)).coords)[:, :2]
        n = len(xy)
        if n < 3:
            dropped["short"] += 1
            continue
        frac = np.arange(n) / (n - 1)

        key = (species, herd)
        if key not in herd_ix:
            herd_ix[key] = len(herds)
            herds.append({"species": species, "herd": herd})
        start = (t0 - migration_year_start(t0)).total_seconds() / 86400
        season = "spring" if 2 <= t0.month <= 7 else "fall"

        # Split at gaps in the fixes: a straight jump of many km would draw as a
        # streak across the map. Each piece keeps its own vertex times.
        step = np.hypot(np.diff(xy[:, 0]) * np.cos(np.radians(xy[:-1, 1])) * 111.32,
                        np.diff(xy[:, 1]) * 110.57)
        cuts = np.flatnonzero(step > MAX_STEP_KM) + 1
        if len(cuts):
            dropped["gaps"] = dropped.get("gaps", 0) + len(cuts)
        for a, b in zip(np.r_[0, cuts], np.r_[cuts, n]):
            if b - a < 2:
                continue
            pxy, pf = xy[a:b], frac[a:b]
            keep = rdp_mask(pxy, TOLERANCE_DEG)
            pxy, pf = pxy[keep], pf[keep]
            f0, f1 = pf[0], pf[-1]
            tracks.append({
                "id": fid,
                "s": SPECIES[species],
                "h": herd_ix[key],
                "y": migration_year_start(t0).year,          # migration year (Aug-Jul)
                "sn": season[0],                             # 's' or 'f'
                "d0": round(start + f0 * days, 3),           # days since 1 Aug when this piece starts
                "dur": round(max((f1 - f0) * days, 1e-3), 3),  # days this piece lasts
                "c": [round(v, 4) for v in pxy.ravel().tolist()],   # flat lon,lat pairs
                "f": [round((v - f0) / max(f1 - f0, 1e-9) * 1000) for v in pf.tolist()],  # 0-1000
                "iy": ind_year,
            })

    tracks.sort(key=lambda t: t["d0"])
    out = {
        "meta": {
            "source": "USGS Ungulate Migrations of the Western United States, Volumes 1-6 "
                      "(Kauffman et al. 2020-2026), via the public-usgs-ungulate-migration collection",
            "clock": "d0 is days since 1 August of the migration year; f is each vertex's time as "
                     "thousandths of the migration's duration, interpolated by vertex index",
            "species": {v: k for k, v in SPECIES.items()},
            "tolerance_deg": TOLERANCE_DEG,
            "built": datetime.now().isoformat(timespec="seconds"),
        },
        "herds": herds,
        "tracks": tracks,
    }
    Path(args.out).parent.mkdir(parents=True, exist_ok=True)
    text = json.dumps(out, separators=(",", ":"))
    Path(args.out).write_text(text)
    # The page loads the gzipped copy and decompresses it in the browser, so a
    # plain static server sends 4 MB instead of 14 MB.
    Path(args.out + ".gz").write_bytes(gzip.compress(text.encode(), compresslevel=9, mtime=0))
    npts = sum(len(t["f"]) for t in tracks)
    print(f"{len(tracks)} tracks, {len(herds)} herds, {npts} vertices -> {args.out} "
          f"({Path(args.out).stat().st_size / 1e6:.1f} MB, "
          f"{Path(args.out + '.gz').stat().st_size / 1e6:.1f} MB gzipped); skipped {dropped}")


if __name__ == "__main__":
    main()
