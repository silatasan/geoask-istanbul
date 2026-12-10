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

## Site selection (yer seçimi)
*"Kadıköy'de yeni bir eczane nereye açılmalı?"* is answered by a suitability analysis instead of SQL: the model
fills an `analiz` object (`{"tur": "yer_secimi", "kategori": …, "ilce": …}`) in its tool call, and the server
scores every candidate cell in the district and returns the best locations in the same answer format (table,
map, İndir). The same analysis is available directly:

```
GET /api/yer-secimi?kategori=eczane&ilce=Kadıköy&n=10&w_talep=0.4&w_rekabet=0.4&w_erisim=0.2
GET /api/yer-secimi?kategori=eczane&merkez=Kadıköy İskelesi&yaricap_m=1000
```

Categories: `eczane`, `market`, `kafe`, `restoran`, `saglik_merkezi`, `kutuphane`, `anaokulu`. The area is a
district (`ilce`) or the circle around a named place (`merkez`, below). One of them is required: scoring all of
İstanbul takes about 0.2 s, but the response (every cell as a polygon) is 7 MB, against 26–48 ms and 0.1 MB for
one district. If the question names no district or place, or a place type that is not supported, the server asks
back instead of letting the model guess. The endpoint has its own rate limit (`ANALYSIS_RATE_LIMIT_PER_HOUR`,
default 1200 per IP).

**Around a place.** *"Kadıköy iskelede en iyi nereye eczane açabilirim"* or *"Taksim'e 500 m içinde kafe açmak
için en iyi yer"* analyse the circle around the place instead of the whole district. The model fills
`analiz.merkez` with the place name (`"Kadıköy İskelesi"`, `"Taksim"`) and `yaricap_m` only if the question gives
a distance; the default is 1,000 m, and the radius is kept between 300 and 5,000 m. The server looks the place up
itself, with the same stages as the model's SQL place lookup ([`app/places.py`](app/places.py)): `yerler`
first, or the named transport stops first if the name has a transport word (*iskele, metro, metrobüs, tramvay,
tren, Marmaray, istasyon, durak*), exact names before prefix matches, then neighbourhoods. A name that matches
places more than 2 km apart in different districts (*Cumhuriyet*) is asked back with the options. A name that
is not found gets the usual answer: *"'Atlantis Meydanı' veride bulunamadı."*, or *"… bulunamadı. Bunlardan
birini mi demek istediniz: …?"* with the most similar real names and a suggested question. A district name given
as the place (*Kadıköy*) is treated as the district, and a place the question does not mention is ignored.
The candidate cells are those whose centre lies within the radius (across district borders), and all
percentiles are computed among them, so the score compares spots inside that circle only. The map shows the
place's marker and the dashed circle, as for other questions that refer to a place, and the title names the
area: *"Kadıköy İskelesi çevresinde (1 km) yeni eczane için uygun yerler"*. In a small circle the choice is
narrow (500 m around Taksim holds 6 cells and 3 candidates 500 m apart), and in a dense centre every cell has
competition nearby: the best spot inside the circle can still be close to an existing place.

**Saturation warning (doygunluk uyarısı).** Because the scores are relative to the analysed area, the best
candidate of a saturated area can still be a poor spot. The server therefore also looks at the area in absolute
terms and adds a short warning to the answer and to the result card when either holds:

| Condition | Threshold (`DOYGUNLUK` in [`app/site_selection.py`](app/site_selection.py)) |
|---|---|
| places of that type per 10,000 residents in the area ≥ this multiple of the İstanbul average | `oran_kat` = 1.5 |
| … counted only if the area has at least this many residents (a small circle gives an unstable ratio) | `min_nufus` = 5,000 |
| the best candidate's nearest competitor is closer than | `en_yakin_m` = 100 m |

The area's population is the sum of all its cells (candidates or not: the circle, or the whole district), its
places are those inside the circle or the district, and the İstanbul average is all places of that type over
the city's population. Example: *"Bu çevre eczane açısından doygun görünüyor: 10 bin kişiye 20,6 eczane (İstanbul
ortalaması 3,2). En iyi aday bile en yakın eczaneye 28 m. Daha geniş bir alana bak: 2 km çevresinde ya da Kadıköy
genelinde."* For an area around a place the suggested question becomes the district-wide analysis (or, if the
district is unknown, twice the radius). Esenyurt / market gets no warning (0.55 markets per 10,000 against 2.6;
best candidate 1,035 m from the nearest market). Over the 39 districts the warning appears in 4 (eczane) to 9
(market, restoran) per category. The ratio uses residents only, so commercial centres look extremely saturated
for cafés and restaurants (500 m around Taksim: 97 cafés per 10,000 residents), where visitors and workers are
the real customers. The warning follows the weights: with the sliders the best candidate changes, and so does
the distance part.

**Follow-up suggestion.** The suggested next question of a site-selection answer comes from the server, not
the model, so it always matches the analysed area and category (`takip_onerisi` in `app/site_selection.py`):
the saturation warning's suggestion if there is one; around a place, the same place with a 2 km radius
(*"Haramidere çevresinde 2 km içinde yeni eczane nereye açılmalı?"*; already 2 km or more: the district);
otherwise the scorecard of the best candidate's neighbourhood (*"Esenyurt Necip Fazıl Kısakürek Mahallesi'nin
karnesi"*). It changes with the sliders when the best candidate changes.

**Candidate cells.** `02_build_db.py` (or `python scripts/06_build_candidates.py` alone; the app must not hold
the database open) builds the table `aday_hucreler` from H3 resolution 9 hexagons (about 0.12 km², edge ≈ 175 m)
with DuckDB's `h3` community extension. Water (sea, lakes, reservoirs, riverbanks) and organised industrial zones
(OSB) are cut out with `data/raw/maskeler.geojson` from `python scripts/05_extract_masks.py`; parks are cut out
with the park polygons in `poi`. A cell is a candidate if its centre is inside a neighbourhood and on land, at
most half of it is masked, and at least 100 people live within 500 m. For İstanbul: 47,759 cells, 18,734
candidates, built in about 27 s.

**Population per cell** is areal-weighted: each neighbourhood's population is spread evenly over its habitable
area (the neighbourhood minus the masks), and a cell receives density × the habitable area it covers. The cell
totals add up to the neighbourhood total (15,753,639 vs 15,753,640). This is an approximation: real population
is concentrated in buildings, not spread evenly across a neighbourhood.

**Criteria** (each turned into a percentile among the district's candidate cells, 0–100, higher is better, ties
share the middle percentile, as in the scorecard):

| Criterion | Measured as | Default weight |
|---|---|---:|
| Demand (*talep*) | population within 500 m of the cell centre | 0.4 |
| Competition (*rekabet*) | ½ distance to the nearest existing place of that type (larger is better) + ½ number of them within 500 m (fewer is better), computed at request time | 0.4 |
| Access (*erişim*) | 0.6 distance to the nearest rail / rapid transit stop + 0.4 distance to the nearest bus stop (smaller is better) | 0.2 |

The weights are normalised to sum to 1, and the score (0–100) is the weighted mean of the percentiles. The
top N cells are picked greedily, best first, skipping any cell within 500 m of one already picked, so the
candidates do not cluster. Each candidate has a reason line (*"500 m içinde 12.400 kişi · en yakın eczane
640 m · metroya 220 m"*). On the map, all cells are drawn as a choropleth with the existing places faded and
the candidates numbered; three sliders change the weights and re-run only `/api/yer-secimi`.

**Download.** The İndir menu offers the same formats and coordinate systems as for query results. GeoJSON and
CSV hold the candidates and all cells in one table with a `katman` column (`aday` / `hucre`); Shapefile and
GeoPackage write them as two layers (`…_aday` points, `…_hucre` hexagons). For the server-made files the
browser sends the analysis parameters with the current slider weights instead of SQL
(`POST /api/export {analiz: {kategori, ilce | merkez + yaricap_m, n, w_talep, w_rekabet, w_erisim}, format, crs}`), and the server
re-runs the analysis with the same rules and rate limit as `/api/yer-secimi`.

**Method check** (`python scripts/07_validate_site_selection.py`). If the score measures something real,
existing places should sit in cells that score high on demand and access. Each district was scored for every
category, every existing place was mapped to the candidate cell it lies in, and the mean score of those cells
was compared with the mean of all cells (50 by construction). Without competition (weights ⅔ demand, ⅓ access),
existing pharmacies and markets sit in cells averaging 67, 79–80% of them in the upper half and 48% in the top
fifth. With the default weights they drop below 50, as expected: they are the competition.

| Category | Places | Mean of their cells, no competition | Upper half | Top 20% | Mean of their cells, default weights | Outside candidate cells |
|---|---:|---:|---:|---:|---:|---:|
| eczane | 4,917 | 67.3 | 79% | 48% | 47.3 | 132 |
| market | 3,971 | 67.4 | 80% | 48% | 46.6 | 116 |
| kafe | 4,111 | 56.3 | 55% | 31% | 39.3 | 311 |
| restoran | 5,209 | 56.1 | 56% | 31% | 40.1 | 428 |
| saglik_merkezi | 690 | 63.5 | 72% | 38% | 42.0 | 30 |
| kutuphane | 285 | 59.5 | 62% | 39% | 38.5 | 14 |
| anaokulu | 216 | 63.6 | 71% | 43% | 40.1 | 3 |

Cafés and restaurants follow residents less closely; they gather on shopping streets, the waterfront and
around offices, which residential population does not capture.

**Limitations.** The result is a screening aid, **not investment advice**.
- Cell population is an areal approximation (see above), not a count of residents.
- All distances are straight-line (*kuş uçuşu*), not along streets.
- Competition and access come from OpenStreetMap, which is incomplete in places: Esenyurt, for example, has only
  54 markets in OSM, so competition there looks weaker than it is.
- Rent, footfall, visibility, zoning, licensing rules (e.g. pharmacy distance rules) and daytime population
  (offices, students, tourists) are not considered.

## Hot spot analysis (sıcak nokta)

Questions about where places of one kind are clustered ("İstanbul'da kafelerin sıcak noktaları",
"eczanelerin kümelendiği yerler") or where they are scarce relative to population ("Esenyurt'ta parklar nüfusa
göre nerede yetersiz") run the server's hot spot analysis instead of SQL. The model only picks the category,
district and measure (`analiz = {tur: "sicak_nokta", kategori, ilce, olcu}`); the server computes everything,
writes the findings and the follow-up suggestion. A hot spot found by Gi\* is **a statistically significant
cluster of high values, not merely a dense area**: a cell is hot only if it *and its neighbours* together hold
clearly more than chance would give.

**Method** (`app/hotspot.py`, plain numpy; constants at the top of the file).

| parameter | value |
|---|---|
| unit | H3 hexagons: resolution 8 (~0.74 km²) for all of İstanbul, 9 (~0.1 km²) inside a district |
| study area | every land cell of `aday_hucreler` (cells touching a neighbourhood polygon), **including cells with zero places** |
| neighbours | H3 k-ring, k = 1 (the cell and its 6 neighbours), binary weights; `K_KOMSU`, one place |
| statistic | Getis-Ord Gi\* z-score per cell, two-sided normal p-value |
| multiple testing | Benjamini–Hochberg FDR at 10 / 5 / 1 %; a cell takes the strictest level it passes |
| classes | seven: hot spot 99 / 95 / 90 % confidence, not significant, cold spot 90 / 95 / 99 % |
| global test | Moran's I (row-standardised k-ring weights without the cell itself), randomisation p-value |

Resolution-8 cells are the parents of the resolution-9 cells: population is summed, the neighbourhood name comes
from the most populous child. A place is counted in the cell of its representative point (`ST_PointOnSurface`),
so a large park counts once. `tests/test_hotspot.py` checks the Gi\* z / p values and Moran's I, E[I], z and p
against PySAL `esda` (`G_Local(star=True)`, `Moran`) to 1e-9 (`esda` is a dev dependency only).

**Two measures** (`olcu`):
- `yogunluk` (default): the number of places per cell. Answers "where are they clustered".
- `nufus`: places per 10,000 residents, with the same empirical Bayes shrinkage as the scorecard (toward the
  cell's district rate, K = 0.4 × median cell population, ~900 at resolution 8). Cells with fewer than 200
  residents are left out: a single pharmacy in an empty cell would otherwise look like a huge rate. Answers
  "where are they plentiful / scarce for the people living there".

**Reading the result.** Gi\* finds clusters, so it needs neighbouring cells that agree. With k = 1 and right-skewed
values (many zeros or low rates, a few very high ones), **cold spots are practically impossible**: a cell whose whole neighbourhood is empty reaches only
z ≈ −(x̄ / s)·√7: −0.66 for pharmacies across İstanbul, −1.2 to −1.4 in the other examples below, all short of
the −1.65 needed even before the FDR correction. "No significant
cold spot" therefore means "not detectable at this scale", not "no shortage". A larger k (2: 19 cells, 3: 37
cells) would allow cold spots at the cost of coarser clusters.

**Follow-up suggestion** (server-made). With the population measure and a category that site selection supports,
a cold spot suggests site selection there, and with no cold spot in a district, site selection in that district;
otherwise the scorecard of the neighbourhood of the strongest hot (or cold) spot.

**Permutation check.** Shuffling the values over the same cells five times destroys any spatial structure, so
hardly any cell should stay significant. On the real data (mean of five shuffles):

| analysis | cells | significant, real | significant, shuffled (FDR) | p ≤ 0.10 shuffled, uncorrected |
|---|---:|---:|---:|---:|
| pharmacies, İstanbul | 7,128 | 7.0 % | 1.6 % | 6.7 % |
| pharmacies per resident, İstanbul | 2,419 | 4.0 % | 1.1 % | 5.0 % |
| cafés, Kadıköy | 242 | 5.8 % | 0.7 % | 9.9 % |
| parks per resident, Esenyurt | 370 | 3.8 % | 0.8 % | 8.4 % |

The shuffled share stays well below the loosest FDR level (10 %), but it is not zero. With very skewed counts
(one cell with 52 pharmacies among thousands of zeros) the normal approximation of Gi\* is generous: wherever
the outlier lands, its neighbours look hot. Read weak hot spots (90 %) in sparse categories with care.
`tests/test_hotspot.py::test_permutation_sanity` repeats the check on synthetic data.

**Results** (live data):

| question | Moran's I | hot / cold cells | strongest hot spots |
|---|---|---:|---|
| İstanbul'da eczanelerin sıcak noktaları | 0.63, p < 0.001 | 500 / 0 | Molla Gürani, Silivrikapı, Şehremini (Fatih) |
| İstanbul'da eczaneler nüfusa göre nerede yetersiz | 0.28, p < 0.001 | 96 / 0 | Kalenderhane, Cankurtaran, Hocapaşa (Fatih) |
| Kadıköy'de kafelerin sıcak noktaları | 0.46, p < 0.001 | 14 / 0 | Caferağa, Osmanağa, Rasimpaşa |
| Esenyurt'ta parklar nüfusa göre | 0.06, p = 0.033 | 14 / 0 | Akçaburgaz, Mevlana, Cumhuriyet |

**Map and API.** Cells are coloured with CARTOColors *TealRose* (diverging, colour-blind safe; teal = cold,
rose = hot; CARTO has no pure blue–red diverging scheme), non-significant cells in a very faint grey. Clicking
a cell shows z, p, FDR-adjusted p, the count, population, rate and neighbourhood. `GET /api/sicak-nokta?kategori=eczane&ilce=Kadıköy&olcu=yogunluk|nufus`
returns the same answer without the LLM (`ilce` omitted = all of İstanbul). İndir exports every cell of the
analysis as one layer (`POST /api/export {analiz: {tur: "sicak_nokta", kategori, ilce, olcu}, format, crs}`).
Categories: eczane, market, kafe, restoran, park, okul, anaokulu, universite, hastane, saglik_merkezi, kutuphane,
cami, diger_ibadethane, akaryakit, polis, itfaiye, otobus_duragi, metro_istasyonu, toplanma_alani.

**Limitations.**
- **MAUP**: results depend on the hexagon size and the neighbourhood k; another resolution can move, merge or
  dissolve clusters.
- **Edge effect**: cells on the coast or the city boundary have fewer neighbours, so their z-scores rest on less
  information. Coastal cells whose centre lies in the sea are kept (they hold piers and waterfront places);
  lakes and reservoirs inside neighbourhood polygons count as land with zero places.
- **OpenStreetMap gaps**: a missing place is indistinguishable from a real absence, and coverage is uneven
  between districts (see Site selection).
- Cell population is an areal approximation, and the per-resident measure ignores daytime population.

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
python scripts/05_extract_masks.py        # water / OSB masks for site selection (needs the OSM PBF)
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
- Site selection: commercial-density criterion (POIs within 500 m as a footfall proxy) for cafés and restaurants.

## Stack
Python · DuckDB Spatial · sqlglot · FastAPI · Gemini / Claude (pluggable) · MapLibre GL JS · OSMnx · OSRM · OpenStreetMap

Data © OpenStreetMap contributors (ODbL). Population: TÜİK, ADNKS 2025 (via MEDAS). Routing: OSRM on the FOSSGIS server, © OpenStreetMap contributors.

Map icons: [Maki](https://github.com/mapbox/maki) v8.0.0 by Mapbox, released under
[CC0 1.0](https://creativecommons.org/publicdomain/zero/1.0/) (public domain dedication; license text in
[`web/icons/LICENSE-maki.txt`](web/icons/LICENSE-maki.txt)). The 21 SVGs in `web/icons/` are unmodified; the
map draws each one in a circle coloured by its category group (CARTOColors "Safe" palette).
