# GeoAsk İstanbul

**Ask Istanbul a question in plain Turkish — get the answer on a map.**
*İstanbul'a Türkçe soru sor, harita cevaplasın.*

> "Beşiktaş'ta metro istasyonuna 500 metreden yakın okullar"
> "İlçelere göre km² başına park sayısı"
> "Üsküdar'da en yakın hastaneye 2 km'den uzak mahalleler"

GeoAsk turns natural-language questions into **DuckDB Spatial SQL** with an LLM, validates the query,
runs it against an OpenStreetMap-based Istanbul database and renders the result on an interactive map.
Every answer shows the generated SQL, so the result is transparent and verifiable, not a black box.

<!-- Add demo GIF here: docs/demo.gif -->

## How it works

```mermaid
flowchart LR
    Q[Turkish question] --> L[LLM<br/>schema-aware prompt<br/>forced tool call]
    L --> G[SQL guard<br/>sqlglot AST checks]
    G --> D[(DuckDB Spatial<br/>read-only)]
    D -->|error| L
    D --> M[MapLibre<br/>points / polygons / choropleth]
```

1. **Schema-aware prompt**: the live schema, POI categories and all 39 district names are injected into the
   prompt, together with spatial rules (metric CRS for distances, output conventions) and few-shot examples.
2. **Structured output**: the model must answer through a tool call (`sql` + `explanation`), with no free-text parsing.
3. **Guard**: the SQL is parsed into an AST; only a single `SELECT` on whitelisted tables is allowed.
   DDL/DML, file/network readers (`read_csv`, `st_read`, …), `ATTACH`, `PRAGMA`, `SET` are rejected.
4. **Sandboxed execution**: read-only connection, `enable_external_access=false`, locked configuration,
   query timeout and row cap.
5. **Self-correction**: if the guard or DuckDB raises an error, the error is fed back to the model,
   which fixes its query (up to 3 attempts).
6. **Rendering**: if the result has a numeric `deger` column, the map becomes a choropleth automatically.

## Data model

| table | content |
|---|---|
| `ilceler` | 39 districts, area (km²), optional population (sum of neighbourhoods) |
| `mahalleler` | neighbourhood boundaries, district link, area, optional population (TÜİK ADNKS 2025) |
| `yerler` | named places that are not districts/neighbourhoods (OSM `place=neighbourhood/quarter/suburb/square/locality`), e.g. Moda, Taksim, Nişantaşı |
| `poi` | schools, hospitals, pharmacies, metro/tram/train stations, Metrobüs stops, bus stops, parks, assembly points, fire stations, libraries, mosques, cafés, restaurants, supermarkets… |

Each geometry is stored twice: `geom` (EPSG:4326, output) and `geom_m` (EPSG:32635 / UTM 35N, metres, analysis),
with R-tree indexes on `geom_m`. A `norm()` macro and `*_norm` columns make Turkish name matching
robust (`İ/ı/ş/ğ/ç/ö/ü`).

## Location & directions

- **Start point (opt-in)**: *Konumumu kullan* uses the browser's geolocation, *Haritadan seç* lets you click a
  point on the map; the marker can be dragged and *Konumu temizle* removes it. Nothing is used until you turn it on,
  and the point lives only in the open page.
- **Questions about your position**: while a start point is set, `/api/ask` receives it as
  `"konum": {"lon": …, "lat": …}` (rejected with 422 outside lon 27–31 / lat 40–42). The model gets it as context
  and answers *"bana en yakın 3 eczane"*, *"yakınımda kafe"* with a `mesafe_m` column ordered by distance
  (straight-line, `ST_Distance` on `geom_m`). Without a start point it asks you to turn location on.
  Coordinates are masked (`<lon>`, `<lat>`) in the query log.
- **Directions**: every result row and the pinned map popup (click a feature) have a *Yol tarifi* button.
  The route is fetched from the public [FOSSGIS OSRM server](https://routing.openstreetmap.de/)
  (`routed-foot` / `routed-car`), drawn on the map, and its distance (km) and duration (min) are shown on the card.
  Area targets (parks, neighbourhoods) use an interior representative point.
- **Asking for directions**: if the question explicitly asks for directions
  (*"Moda'daki kafelerden en yakınına yürüyerek yol tarifi"*), the model returns `"rota": true` and the map routes
  to the first result automatically.

## Neighbourhood scorecard (mahalle karnesi)
With population loaded, `02_build_db.py` also builds the table `mahalle_karnesi` (rebuild only the scorecard
with `python scripts/04_build_scorecard.py`; the app must not hold the database open). For each of the 961
neighbourhoods: population, area, density, and

| Metric | Better when | Weight |
|---|---|---:|
| Distance to the nearest hospital | smaller | 0.15 |
| Distance to the nearest rail / rapid transit stop (metro, metrobüs, tram, train, funicular) | smaller | 0.15 |
| Distance to the nearest pharmacy | smaller | 0.10 |
| Distance to the nearest school | smaller | 0.10 |
| Distance to the nearest park | smaller | 0.10 |
| Pharmacies per 10,000 residents | larger | 0.10 |
| Schools per 10,000 residents | larger | 0.10 |
| Parks per 10,000 residents | larger | 0.10 |
| Health facilities (hospital + health centre) per 10,000 residents | larger | 0.10 |

Each metric is turned into a percentile against all of İstanbul (0–100, higher is always better), and
`erisim_skoru` (0–100) is the weighted mean of those percentiles. Tied distances share the middle percentile of
their group; tied ratios get the lowest one, and a neighbourhood with none of the thing counts as 0, so a zero is
always in the bottom band. Labels follow the percentile: ≥ 67 *iyi*, 33–67 *orta*, < 33 *zayıf*. On the card
each bar marks the İstanbul median, or the İstanbul mean (dashed, with a note) where the median is 0. The table
also has the İstanbul rank (out of 961) and the rank within the district. The weights live in one place,
[`app/scorecard.py`](app/scorecard.py).

**Distances.** A regular grid of points every 150 m (`IZGARA_ADIM`) is laid over the city and the points that
fall inside each neighbourhood are kept; a neighbourhood too small to catch any grid point gets one point from
`ST_PointOnSurface`. For each metric, every point's straight-line distance to the nearest target is measured
(to the edge of area targets such as parks, 0 inside them) with a shapely STRtree. The table stores the mean
(`hastane_m`, …, used for the score) and the farthest point (`hastane_m_maks`, …) per neighbourhood, plus the
point count (`nokta_sayisi`). The whole city is about 240,000 points and takes roughly 12 seconds; the build
prints both. A single representative point was too arbitrary: one that happened to fall next to a pharmacy or
inside a park decided the value for the whole neighbourhood.

**Small-population correction.** The per-10,000 ratios are empirical-Bayes smoothed:
`corrected = (count + k × district_rate) / (population + k)`, with `k = 5,000` residents (`EB_K` in
`app/scorecard.py`). Without it, a single pharmacy in a 142-resident neighbourhood is a ratio of 70 per 10,000
and dominates the ranking; with it, small neighbourhoods are pulled towards their district's rate, while large
ones keep almost their raw ratio. The raw ratio (`*_ham_10b`) and the count (`*_sayisi`) stay in the table and
on the card.

**The score is an indicator, not an official measure.** Limitations:
- Distances are straight-line (*kuş uçuşu*), not along roads, so rivers, motorways and hills that lengthen
  the real walk are ignored.
- The grid samples area, not people: every 150 m cell counts the same whether it holds apartment blocks,
  a forest or a lake shore. In large rural neighbourhoods the mean is dominated by empty land, and in small ones
  the 2–4 points that fit can still miss part of the built-up area.
- Counts come from OpenStreetMap, which is incomplete in places; a missing school in OSM lowers the score.
- Per-person ratios are unstable for very small populations. The correction above damps them, but the small
  historic-centre neighbourhoods of Fatih still rank near the top: they are close to everything (distances are
  60% of the score) and Fatih's own district rate, which they are pulled towards, is the highest in İstanbul.
- Assembly areas (*toplanma alanı*) are not used: OSM coverage is far too sparse (129 in all of İstanbul).

## Export

Every answer and the result card have an **İndir** menu. Results open directly in ArcGIS Pro, QGIS or Excel:

| format | made in | notes |
|---|---|---|
| GeoJSON | browser | the FeatureCollection on the map, as is; always WGS84 (RFC 7946 allows nothing else) |
| CSV | browser (WGS84) / server (projected) | all result columns + `lon`/`lat` for points, `wkt` for other geometries; in a projected CRS `x`/`y` in metres; UTF-8 with BOM, `;` separator and decimal comma so Turkish Excel opens it correctly |
| Shapefile (.zip) | server | `.shp/.shx/.dbf/.prj/.cpg` (UTF-8); field names shortened to 10 characters without collisions, mapping in `alanlar.txt`; mixed results get one shapefile per geometry type |
| GeoPackage (.gpkg) | server | single file, full column names; one layer per geometry type if mixed |

**Coordinate system.** The menu offers WGS84 (EPSG:4326, default), UTM 35N (EPSG:32635),
TUREF / TM30 (EPSG:5254) and TUREF / TM27 (EPSG:5253) for Shapefile, GeoPackage and CSV; the `.prj` and the
GeoPackage SRS follow the choice. Coordinates are transformed with pyproj (`always_xy`, i.e. easting/northing).
İstanbul straddles the TM zone boundary at 28.5°E: TM27 covers the west (all of Silivri, most of Çatalca, part
of Büyükçekmece and a sliver of Arnavutköy), TM30 the east. If the result falls outside the chosen zone the menu says how many records do,
and marks the better zone as *önerilen*; the download is never blocked. The CRS is appended to the file name
(`kadikoy-eczaneler-2026-12-09-tm30.gpkg`). `tests/test_crs.py` checks a 4326 → 5254 → 4326 round trip of
Galata Kulesi and Kız Kulesi below 1 cm and equality with PROJ's direct TM definition.

File names come from the value label or title (`kadikoy-eczaneler-2026-12-09-wgs84.geojson`).
`POST /api/export {sql, format: "shp" | "gpkg" | "csv", crs}` treats the SQL as untrusted: it goes through the
same guard, row limit, timeout and rate limit as `/api/ask`, and the SQL is not written to the log.

## OGC API – Features (QGIS ve ArcGIS Pro'dan bağlanma)

The whole database is also published read-only as an
[OGC API – Features](https://ogcapi.ogc.org/features/) service at **`/ogc`**, so GIS software can load the
layers directly, without asking a question first. No LLM is involved.

| collection | contents |
|---|---|
| `ilceler` | 39 districts: area, population |
| `mahalleler` | 961 neighbourhoods with population and all scorecard fields (`erisim_skoru`, distances, services per 10,000) |
| `poi` | points of interest: `kategori`, `ilce`, `mahalle`, … |
| `yerler` | named places (squares, landmarks, piers) |

- Part 1 Core: `/ogc`, `/ogc/conformance`, `/ogc/collections`, `/ogc/collections/{id}`,
  `/ogc/collections/{id}/items`, `/ogc/collections/{id}/items/{fid}`.
- `items` parameters: `bbox` (+ `bbox-crs`), `limit` (default 100, max 10000), `offset`; responses carry
  `numberMatched`, `numberReturned` and `next`/`prev` links. Any property can be filtered by equality
  (`?kategori=eczane&ilce=Kadıköy`); names (`ad`, `ilce`, `mahalle`) ignore case and Turkish letters.
- Part 2 CRS: `crs=EPSG:5254` (TM30), `EPSG:5253` (TM27), `EPSG:32635` (UTM 35N) or the default CRS84.
  As the standard requires, coordinates come in the CRS's own axis order: for TUREF/TM that is
  northing, easting (`Content-Crs` header says which CRS was used).
- HTML in a browser, JSON for clients (`?f=json` / `?f=html` force one). Queries are parametrized and run on
  the read-only connection; the service has its own rate limit (`OGC_RATE_LIMIT_PER_HOUR`, default 3600 per IP,
  since GIS clients page through many requests).

**QGIS:** *Layer → Add Layer → Add WFS / OGC API – Features Layer* → *New*, URL
`http://127.0.0.1:8000/ogc`, Version *OGC API – Features* → *Connect*, pick a collection and *Add*. For a
smaller download tick *Only request features overlapping the view extent*.

**ArcGIS Pro:** *Insert → Connections → Server → New OGC API Server*, URL `http://127.0.0.1:8000/ogc`. The
connection appears under *Servers* in the Catalog pane; drag a collection onto the map.

Also works from Python: `geopandas.read_file("http://127.0.0.1:8000/ogc/collections/mahalleler/items?f=json&limit=1000")`
or `owslib.ogcapi.features.Features("http://127.0.0.1:8000/ogc")` (both covered by `tests/test_ogc.py`).

## Quick start

```bash
conda create -n geoask python=3.11 -y && conda activate geoask
pip install -r requirements-dev.txt   # app + data preparation + tests
cp .env.example .env            # add a free GEMINI_API_KEY (aistudio.google.com/apikey)

python scripts/01_download_osm.py   # OSM → data/raw/*.geojson (5–15 min first run)
python scripts/02_build_db.py       # → data/istanbul.duckdb
uvicorn app.main:app --reload       # http://127.0.0.1:8000
```

Share a query: `http://127.0.0.1:8000/?q=Kadıköy'deki eczaneler`

Dependencies are split in two:

| file | for | contents |
|---|---|---|
| `requirements.txt` | running the app (and the Docker image) | FastAPI, DuckDB, sqlglot, httpx/anthropic, geopandas + pyogrio + shapely + pyproj for export and the OGC service |
| `requirements-dev.txt` | building the database and running tests | `-r requirements.txt` plus osmnx, osmium (PBF import), xlrd (TÜİK population), pytest, owslib (OGC client test) |

To only serve an existing `data/istanbul.duckdb`, `pip install -r requirements.txt` is enough.

### Docker

The image installs only `requirements.txt` and copies a database you have already built:

```bash
docker build -t geoask-istanbul .
docker run -p 7860:7860 -e GEMINI_API_KEY=... geoask-istanbul   # http://127.0.0.1:7860
```

Logs and the answer cache go to `/tmp` (`LOG_PATH`, `ANSWER_CACHE_DIR`), so the container also runs as a
non-root user (Hugging Face Spaces).

### Optional: population (TÜİK ADNKS 2025)
Neighbourhood population comes from TÜİK's Address-Based Population Registration System (ADNKS) 2025 results,
exported from the [MEDAS](https://biruni.tuik.gov.tr/medas/) database (İstanbul, mahalle level). The raw file is
not redistributed in this repo; download it yourself:

```bash
# save the MEDAS export as data/raw/mahalle_nufus_tuik.xls, then
python scripts/03_prepare_population.py   # → data/raw/mahalle_nufus.csv (ilce,mahalle,nufus)
python scripts/02_build_db.py             # rebuild; matches population to OSM neighbourhoods
```

Matching: **961 / 961 TÜİK neighbourhoods (100%)** are joined to an OSM boundary, 957 automatically
(Turkish-folded names, without the *Mahallesi/Mah.* suffix, spaces and punctuation) and 4 through the reviewed
correction table [`data/raw/mahalle_eslestirme.csv`](data/raw/mahalle_eslestirme.csv). İstanbul total
15,753,640 (TÜİK's published 2025 total: 15,754,053, −413). With population loaded, the 15 OSM objects that
are not neighbourhoods (muhtarlık buildings, a police station, three OSB industrial zones, a sub-area) are
dropped, so `mahalleler` has exactly 961 rows; POIs inside them are reassigned to the enclosing neighbourhood,
and those in an OSB keep their district but no neighbourhood. `ilceler.nufus` is the sum of its neighbourhoods.

This enables questions like *"İlçelere göre 10 bin kişiye düşen eczane sayısı"* or
*"Nüfus yoğunluğu en yüksek 10 mahalle"*.

### Tests
```bash
pytest -q    # guard, self-correction loop, LLM backends, API and export (no API key or spatial extension needed)
             # web/export.js tests run in headless Edge/Chrome (CHROME_PATH), skipped if none is found
```

### LLM providers
Set `LLM_PROVIDER` in `.env`:
- `gemini` (default): free tier via Google AI Studio, OpenAI-compatible endpoint
- `anthropic`: Claude models
- `openai_compat`: any OpenAI-compatible server (Ollama, Groq, vLLM…) via `LLM_BASE_URL` + `LLM_API_KEY`

`LLM_MODEL` takes a comma-separated fallback list; `LLM_TIMEOUT_S` (default 20) is the wait per model before
moving on. A model whose free quota is used up for hours (429 with a long retry delay) or that is no longer
offered (404) is skipped for up to an hour instead of being retried on every question. Every LLM attempt is
logged to `data/query_log.jsonl` as `{model, ms, sonuc}` (`ok`, `timeout`, `429`, `503`, `404`, …).

**Gemini model comparison** (`python scripts/bench_models.py`, free tier, 9 Dec 2026). Five fixed questions per
model, one request each (no retries or self-correction), 5 s apart, 27 requests in total:

| Model | Median | Worst | Success | Valid SQL on first try | Note |
|---|---:|---:|---:|---:|---|
| `gemini-flash-lite-latest` | 2.3 s | 2.9 s | 5/5 | 5/5 | |
| `gemini-flash-latest` | – | – | 0/5 | 0/5 | 429: free tier allows 20 requests/day for this model (now `gemini-3.8-flash`) |
| `gemini-2.5-flash` | – | – | 0/5 | 0/5 | 404: no longer available to new API keys |

`reasoning_effort`: on the same 4 questions, `gemini-flash-lite-latest` took a median of 2.6 s with `low` and
1.8 s without it (worst 2.9 s vs 3.7 s), with all answers valid either way. The difference is within noise
at this sample size, so the default stays `low`. Hence the default order is `gemini-flash-lite-latest`, with
`gemini-flash-latest` only as a fallback.

**Example answer cache.** Answers to the example questions (the four cards on the empty screen and
`/api/ornekler`) are stored in `data/cache/` after the first successful run, keyed by the normalised question
text, and served instantly afterwards; the answer shows an *önbellekten* tag with the time it was computed.
Requests with a location or conversation history never use the cache. Entries carry a fingerprint of the
database file (size and modification time) and of the system prompt, so rebuilding the database invalidates
them. Disable with `ANSWER_CACHE=0`.

## Limitations
- Distances in query results are straight-line (`mesafe_m` included); only the directions feature uses the road
  network, one destination at a time. Driving times ignore traffic.
- Directions use the public FOSSGIS OSRM server (routing.openstreetmap.de), which is meant for demos and light
  use only, has no uptime guarantee and logs requests: the start point and destination are sent to it from the
  browser. A production deployment needs its own OSRM or Valhalla server, or an openrouteservice API key.
- OSM completeness varies by category and district.
- District/neighbourhood assignment follows OSM administrative boundaries; stations on a boundary (e.g. Kozyatağı, Göztepe on the E-5) may fall into the neighbouring district.
- LLM output can still be semantically wrong even when the SQL is valid; that is why the SQL is always shown.

## Roadmap
- Network-based accessibility (walking time) with OSMnx / r5py
- Official earthquake assembly areas (AFAD / İBB) — OSM coverage of emergency=assembly_point is sparse; the model flags this via a referans_sayisi column.
- Evaluation set of question → expected-result pairs to measure accuracy across models
- More layers: İBB open data (earthquake scenario, green areas), land use

## Stack
Python · DuckDB Spatial · sqlglot · FastAPI · Gemini / Claude (pluggable) · MapLibre GL JS · OSMnx · OSRM · OpenStreetMap

Data © OpenStreetMap contributors (ODbL). Population: TÜİK, ADNKS 2025 (via MEDAS). Routing: OSRM on the FOSSGIS server, © OpenStreetMap contributors.

Map icons: [Maki](https://github.com/mapbox/maki) v8.0.0 by Mapbox, released under
[CC0 1.0](https://creativecommons.org/publicdomain/zero/1.0/) (public domain dedication; license text in
[`web/icons/LICENSE-maki.txt`](web/icons/LICENSE-maki.txt)). The 21 SVGs in `web/icons/` are unmodified; the
map draws each one in a circle coloured by its category group (CARTOColors "Safe" palette).
