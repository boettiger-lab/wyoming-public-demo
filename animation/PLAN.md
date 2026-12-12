# Animated migration routes

This folder holds a prototype that animates the public USGS ungulate migration routes on a
seasonal clock, the scripts that build its data, and the tools that record it as a video. The
aim is a short film and then a live app, in the style of the Movebank film and in support of the
Connected Landscapes story about private land in the Greater Yellowstone Ecosystem. Once the
animation works here in plain MapLibre, we port it to GLEN as a plugin.

## Background

**Three pieces of earlier work set the target.**

- *Room to Roam* (Movebank and 422 South, https://www.youtube.com/watch?v=IoyYhM3gW4A, 4 min
  18 s) shows animal tracks as glowing comet heads with fading trails on a dark, tilted satellite
  and terrain globe. A soft halo outlines the region, the captions are short lower-third lines,
  and the camera moves slowly. Its Wyoming sequence follows the Red Desert to Hoback mule deer,
  a herd in our data.
- The Connected Landscapes draft (SchmidtDSE/connected-landscapes-site, private, SvelteKit with
  MapLibre 4 and Scrollama) tells the story in scrolling steps. Its migration section shows the
  Jackson elk and mule deer routes with a light pulse moving along each route
  (`line-gradient` on `line-progress`), with severed routes in static grey. The severance figures
  come from a restricted parcel development model, so we do not reuse them here. The site uses
  a light Voyager basemap, Hedvig Letters Serif body type, an olive accent (#999B27) and species
  colors Elk #ea7af4, Mule deer #b43e8f and Pronghorn #6200b3.
- glen-website (`tools/demo/record.py`, `edit.py`) records a GLEN app with a Chrome DevTools
  screencast in headless Chromium with SwiftShader WebGL. This works for a chat session, but a
  screencast of a software-rendered animation drops frames. For the film we drive the
  animation clock ourselves and capture one frame at a time, and we reuse the encoding steps.

**Our public data carry a time for every migration.** The routes collection
(`usgs-ungulate-migration-routes`) has one line per animal migration with `first_date` and
`last_date`. In Wyoming 7,048 tracks in 40 herds have usable dates. The vertex order is
time order: spring tracks end north of where they start and fall tracks end south. The largest
herds are the Jackson elk (650 tracks), Sublette pronghorn (688, the Path of the Pronghorn),
Piney elk and the Red Desert to Hoback and Wyoming Range mule deer.

## Approach

**Each vertex gets a time by interpolation between the first and last dates.** GPS fixes are
roughly regular, so vertex *i* of *n* sits at a fraction *i*/(*n*−1) of the migration. Pace
within a track is smoothed by this, but the start, end and route of every migration are
exact. We simplify each line to about 150 m after assigning times, so each kept vertex keeps its
own time.

**All years share one seasonal clock.** The clock runs from 1 August to 31 July, so fall
migrations play first and spring migrations follow. Overlaying fifteen years of collars shows
the season's flow as a whole; a calendar mode can replay a single year later.

**The animation is plain MapLibre.** Every frame we compute, for each migration under way, a
trail from a few days back to the animal's current position and write these to a GeoJSON
source with `lineMetrics`. A `line-gradient` on `line-progress` then fades every trail from
transparent at its tail to bright at its head, whatever its length. Blurred circles mark the
heads, and the full route network sits underneath at low opacity. MapLibre does not allow
data-driven `line-gradient`, so there is one trail layer per species. No deck.gl is needed,
which keeps the port to GLEN simple.

**Video frames are rendered deterministically.** The page exposes `window.anim` (`setTime`,
`jumpTo`, `setCaption`, `setFilter`, `frameReady`). `render/record.py` reads a storyboard of
shots, each with a clock range, camera keyframes, a caption and an optional herd filter. For
each frame it sets the clock and camera, waits until every tile is loaded and the frame is
drawn, and saves a JPEG. ffmpeg then encodes the frames at 30 fps. Slow software WebGL
changes only how long the render takes, not the result.

**Rendering is limited by memory in the shared pod.** One headless Chromium with this page
peaks at about 1.9 GB, and the JupyterHub pod has 16 GB shared with other sessions. A first
attempt with 16 workers crashed a tab. `record.py` now defaults to 2 workers and refuses to
start workers that would use more than half the free memory. A frame takes about 3 s at
1600 x 900 after the first, so a 52 s film at 30 fps (1,560 frames) takes about 40 minutes on
2 workers. Longer or final renders should run as a Job on NRP. MapLibre's `idle` event lagged
by over 20 s with terrain, so `frameReady()` polls `loaded()` and `areTilesLoaded()` instead.

## Phases

1. **Timed tracks.** `scripts/build_tracks.py` writes `data/tracks.json` from the routes
   GeoParquet. Done.
2. **MapLibre prototype.** `index.html` plays the season on satellite imagery with terrain,
   with species colors, a date readout and URL parameters for herd, species, speed and camera.
   Working; framing and colors to tune.
3. **First film.** `render/record.py` and `storyboards/first-cut.json`. A storyboard (camera keyframes, clock ranges and captions) and the frame
   renderer. The first cut is about 60 s: Wyoming wide, then the Jackson elk spring migration
   into the Tetons and Yellowstone, then the Path of the Pronghorn.
4. **Story layers.** Private land from the BLM surface management layer (`PVT`), protected
   areas from PAD-US and conservation easements, drawn under the animation. Measured with hex
   joins on the MCP server: how many tracks and how much route length cross private land, by
   herd. These are public data only.
5. **Live app.** A scrolling story page or an app mode with play and pause, a season scrubber
   and herd focus. Its look will be settled with the Connected Landscapes team.
6. **Port to GLEN.** A `core/plugins/migrations.js` plugin in SchmidtDSE/glen that adds the
   animation to any app whose collection has timed lines, plus agent tools to play a herd, set
   the season and fly the camera. This needs a change upstream, not in this repo.

## Deployment

**The prototype is served at https://wyoming-migrations.nrp-nautilus.io/ by the app's own
pod.** The init container copies `animation/index.html`, `analysis/` and
`data/tracks.json.gz` into `migrations/`, and a second nginx server block in
`k8s/configmap.yaml` serves that folder for the `wyoming-migrations` host, which the Ingress
routes to the same Service. It is also reachable at
https://wyoming-public-demo.nrp-nautilus.io/migrations/. Deploying follows the git-clone
pattern in AGENTS.md: merge to `main`, apply the manifests, restart the Deployment.

`data/tracks.json.gz` (4.5 MB) is committed because the pod clones the repo for its content;
`data/tracks.json` is not. Rebuild both with `scripts/build_tracks.py` when the routes change.

## Real time in GLEN

**The animation runs in real time in a browser with a GPU.** The slow frames in the renderer
come from software WebGL and from waiting for every tile. In a browser each frame recomputes
the trails of the animals moving at that moment and updates small GeoJSON sources, and the
camera stays free to pan, zoom, tilt and rotate. The GLEN port is a plugin
(`core/plugins/migrations.js`): plugins receive the MapLibre map (`ctx.map.map`) and register
agent tools (`ctx.tools.registerLocal`), as `draw.js` does. It would add the animated layers, a
play and date control, and tools to play a herd or season and show the pinch points.

## Private-land pinch points

**A few private cells carry most of some herds' migrations.** `analysis/private-pinch-points.sql`
runs on the duckdb-geo MCP server. It joins each route's H3 cells to the BLM Surface Management
Agency layer at resolution 8 (cells of about 0.74 km2) and counts, for each private cell, how
many recorded migrations pass through it. A cell counts as private if any `PVT` polygon falls in
it, so the shares are upper bounds, and the cells are not parcels.

| Herd | Dated migrations | Cross any private cell | Pass through the ten most used private cells |
|---|---:|---:|---:|
| Red Desert to Hoback mule deer | 377 | 99.5% | 86.7% |
| Wyoming Range North mule deer | 271 | 97.0% | 69.4% |
| Jackson elk | 650 | 87.2% | 37.2% |
| Piney elk | 522 | 81.2% | 33.7% |
| Sublette pronghorn | 686 | 99.0% | 32.9% |

Each herd's ten cells cover about 7.6 km2. The Sublette pronghorn cells sit at Trappers Point
(-110.02, 42.97), the bottleneck where Wyoming built highway crossings for pronghorn, which
suggests the method finds known pinch points. One cell (8826b2bae9fffff, near Big Piney) is
among the ten for both the Piney elk and the Wyoming Range mule deer. `analysis/pinch-cells.csv`
lists the cells, and `index.html?pinch=1` draws them, brightening as animals pass through.

Next steps for this analysis: replace the presence test with the private share of each cell
(the SMA polygons give area), add PAD-US and conservation easements so protected private land
is separated from unprotected, and check the cells against parcel boundaries with the
Connected Landscapes team before the film names any place.

## Open questions

- `data/tracks.json` (14 MB) is built by the script and kept out of git. The live app needs it
  hosted, for example next to the routes in the `public-usgs-ungulate-migration` bucket, or
  split into one file per herd.
- The fixed light pulse in the Connected Landscapes draft and the comet trails here read
  differently. The team should choose one look for both the site and the film.
- The ESRI World Imagery basemap is what GLEN uses. A film for wide release may need a basemap
  with clearer terms, such as Sentinel-2 cloudless (EOX) or NAIP over Wyoming.
- Some herds have no dates (Atlantic Rim, Mesa, Platte Valley) and are dropped. Herds whose
  source stored routes as one multi-part line have null `ind_year`, and their segments are
  animated as separate tracks.

## Progress log

- 2026-12-12. Reviewed the Movebank film (frames at 6 s intervals), the Connected Landscapes
  source and the glen-website recorder. Wrote `scripts/build_tracks.py`: 7,048 tracks,
  631,057 vertices, 14.4 MB (4.4 MB gzipped). Checked migration direction for the Jackson elk,
  Sublette pronghorn and Red Desert mule deer.
- 2026-12-12. Prototype `index.html` renders comet trails for all 7,048 tracks on ESRI imagery
  with AWS Terrarium terrain. Wrote `render/record.py` and the first storyboard. A 16-worker
  render exceeded pod memory; added the memory guard and set the default to 2 workers.
- 2026-12-12. Pinch-point analysis on the MCP server; `analysis/private-pinch-points.sql`,
  `analysis/pinch-cells.csv` and a `pinch` layer in the prototype and storyboards.
- 2026-12-12. Second pass: split tracks at GPS gaps over 10 km (1,781 splits), gzipped data,
  captions and HUD scaled to the frame, no zoom control in capture mode, preview at the
  film's framing through the device scale factor, cameras set from track extents, per-shot
  trail length, `--frames` for stills. One browser at a 1920x1080 viewport peaks at 2.85 GB.
  Added the `wyoming-migrations` host to the deployment.
- 2026-12-12. GLEN trajectory trails and seasonal clock merged (SchmidtDSE/glen#614). Timed
  Wyoming tracks published as a STAC GeoJSON asset (SchmidtDSE/geo-workflows#1164, #1165):
  `public-usgs-ungulate-migration/ungulate-routes-wy-timed/collection.json`.
- 2026-12-12. Years mode (`mode=years`, or the Years button): 2000 to 2024 in calendar order,
  each track in its own year, at 30 days a second. MTBS burn perimeters that touch a Wyoming
  route (`analysis/mtbs-fires.sql`, 164 fires from 2000 on) are drawn from the published
  MTBS PMTiles. Each fire flares on its ignition date and cools to a charcoal scar with an ash
  rim, through feature state. MTBS records no end date, so the flare's length is a visual
  choice. The route network is faint white in this mode so that colour is left to moving
  animals and to fire.
