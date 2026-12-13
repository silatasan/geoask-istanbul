# GeoAsk İstanbul

[![build](https://github.com/silatasan/geoask-istanbul/actions/workflows/build.yml/badge.svg)](https://github.com/silatasan/geoask-istanbul/actions/workflows/build.yml)

**Canlı demo: https://geoask.icysand-bd3342d0.germanywestcentral.azurecontainerapps.io**
The app scales to zero when idle, so the first visit after a quiet period can take a few seconds.

**Ask Istanbul a question in plain Turkish — get the answer on a map.**
*İstanbul'a Türkçe soru sor, harita cevaplasın.*

> "Kadıköy'de yeni eczane nereye açılmalı?"
> "Beşiktaş'ta metroya 500 metreden yakın okullar"
> "İlçelere göre km² başına park sayısı"
> "Üsküdar'da en yakın hastaneye 2 km'den uzak mahalleler"

GeoAsk turns natural-language questions into **DuckDB Spatial SQL** with an LLM, validates the query,
runs it against an OpenStreetMap-based Istanbul database and renders the result on an interactive map.
Answers are short and in everyday Turkish; add `?gelistirici=1` to the address to see how each one was made.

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
6. **Reference places resolved by the server**: when a question depends on a named place (*"Kadıköy
   iskelesindeki eczaneler"*, *"Moda civarında"*), the model does not look the place up by name in SQL. It fills
   `referans_yer = {ad, tur, ilce}`, the server resolves it to one record with [`app/places.py`](app/places.py)
   (exact name, then exact name within the district, then prefix matches and neighbourhoods) and sends back
   *"Referans: poi.id=9657, Kadıköy (iskele), Kadıköy"*; the model then writes the SQL with `r.id = 9657`.
   Same-name places in different districts more than 150 m apart (the two *Turyol İskelesi* piers on either
   side of the Golden Horn, 402 m apart; *Göztepe* metro in Üsküdar and Bağcılar) are separated by a district
   named in the question, otherwise the user is asked which one. Unknown names get *"… bulunamadı. Bunlardan
   birini mi demek istediniz: …?"*. A query that still looks a reference place up with `LIKE`, or ignores the
   resolved id, is sent back to the model once. This step costs one extra model turn per place question.
7. **Rendering**: if the result has a numeric `deger` column, the map becomes a choropleth automatically.

## Plain mode and developer mode

The page is written for people who do not know GIS or statistics: one to three short sentences, plain labels
(*Çok yoğun / Yoğun / Ortalama / Az yoğun / Seyrek*, *Park eksik*), a neighbourhood name and one simple result per
row. Terms such as Moran's I, z-score, p-value, confidence level or H3 cell never appear there
(`tests/test_sade_dil.py` checks the answer, card, legend and popup on the real page).

**Developer mode** (`?gelistirici=1`) shows the technical version of the same answer: the generated SQL, analysis
steps, z and p values, confidence classes, cell counts, the reason line of each candidate, method notes, timing
and the cache tag. The server always sends both versions, and the page picks one. Where the sections below
describe confidence classes, z-scores, reason lines or method notes, they mean developer mode.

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
- **When the app asks for your location**: when the question refers to your own position (*"bana en yakın"*,
  *"yakınımda"*, *"bulunduğum yer"*, *"konumuma"*), even if it names a place (*"Kadıköy'de bana en yakın eczane"*);
  when it asks for something nearby without saying near what (*"en yakın eczane"*, *"yakındaki parklar"*); or when it
  asks for directions and no start point is set. *"Kadıköy'de en yakın eczane"*, *"Taksim'e yakın duraklar"* and
  *"metroya en yakın okullar"* need no location. The server decides this from the question with its own
  place lookup ([`app/places.py`](app/places.py)), before any LLM call, and returns it as `konum_gerekli` (directions
  use `rota`); the page then asks for the location and resends the question. It never searches the answer text.
  Greetings and small talk (*"merhaba"*, *"teşekkürler"*, *"sen kimsin"*) get a fixed short reply without an LLM call
  ([`app/sohbet.py`](app/sohbet.py)).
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
itself, with the same resolver that SQL questions use ([`app/places.py`](app/places.py)): `yerler`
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
"eczanelerin kümelendiği yerler", "nüfusa göre eczane sıcak noktaları") run the server's hot spot analysis
instead of SQL. Questions about where they are insufficient or missing go to the
[service gap analysis](#service-gaps-hizmet-açığı) instead. The model only picks the category,
district and measure (`analiz = {tur: "sicak_nokta", kategori, ilce, olcu}`); the server computes everything,
writes the findings and the follow-up suggestion. A hot spot found by Gi\* is **a statistically significant
cluster of high values, not merely a dense area**: a cell is hot only if it *and its neighbours* together hold
clearly more than chance would give.

**Method** (`app/hotspot.py`, plain numpy; constants at the top of the file).

| parameter | value |
|---|---|
| unit | H3 hexagons: resolution 8 (~0.74 km²) for all of İstanbul, 9 (~0.1 km²) inside a district |
| study area | **settled cells**: land cells of `aday_hucreler` with at least 200 residents (`MIN_NUFUS`), for both measures, **including settled cells with zero places** |
| neighbours | H3 k-ring, binary weights; k chosen per analysis (`K_ARALIK` 1–6, see below) |
| statistic | Getis-Ord Gi\* z-score per cell (shown on the map) |
| significance | conditional permutation, 9,999 permutations, fixed seed (`PERMUTASYON`, `TOHUM`); two-sided pseudo p = 2 × (permutations at least as extreme + 1) / 10,000 |
| multiple testing | Benjamini–Hochberg FDR at 10 / 5 / 1 %; a cell takes the strictest level it passes |
| classes | seven: hot spot 99 / 95 / 90 % confidence, not significant, cold spot 90 / 95 / 99 % |
| global test | Moran's I (row-standardised k-ring weights without the cell itself), randomisation p-value |

Resolution-8 cells are the parents of the resolution-9 cells: population is summed, the neighbourhood name comes
from the most populous child. A place is counted in the cell of its representative point (`ST_PointOnSurface`),
so a large park counts once. `tests/test_hotspot.py` checks against PySAL `esda` (a dev dependency only): the
Gi\* z-scores and Moran's I, E[I], z and p to 1e-9, and the conditional permutation exactly: given esda's own
permutation table, the pseudo p-values equal `G_Local(star=True, permutations=…).p_sim` (esda's one-sided
"directed" value; ours is twice that, two-sided, as esda itself recommends).

**Choosing the neighbourhood** (ArcGIS *Incremental Spatial Autocorrelation*). For k = 1…6 rings the server
computes global Moran's I and its z-score and picks k in this order (rule and thresholds in one place,
`k_sec`, `DUZLESME_ORANI`, `DUZLESME_UST_K`):
1. the **first peak** of the z-score curve (a k whose z is higher than both neighbouring k): *tepe*;
2. no peak, curve rising: the first k where the curve **flattens**, i.e. the rise to the next k is below 25 % of
   the first rise (k = 1 → 2): *düzleşme*; at most **4 rings**, the cap is taken if it has not flattened by then:
   *üst sınır*;
3. no peak, curve falling from the start (clustering strongest at the smallest scale): the highest z up to 4
   rings.

One ring is about 0.9 km at resolution 8 and 0.35 km at resolution 9 (distance between neighbouring cell
centres). The answer states the choice, e.g. "komşuluk: 4 halka ≈ 3,7 km, Moran's I'nın tepe yaptığı mesafe" or
"…; Moran's I'da tepe yok, eğrinin düzleştiği mesafe seçildi", and returns the whole curve (`moran_egrisi`).
The cap exists because a curve that keeps rising (pharmacy density across İstanbul: z 46 → 82 from 1 to 6 rings)
would otherwise always take the largest k, and at 5.5 km neighbourhoods every rural area becomes one big cold
spot.

**Study area: settled cells only.** Both measures analyse only cells where at least 200 people live. A forest,
the airport, a reservoir or open farmland without a pharmacy is not a finding: nobody lives there to be served.
Kept in, those cells dominate the low end of the distribution and every rural area turns into a cold spot,
which hides the shortages that matter, inside the city. Places in non-settled cells are not counted, and the
answer says how many. Non-settled cells are not drawn on the
map. Across İstanbul 2,419 of 7,128 resolution-8 cells are settled; in Kadıköy 227 of 242 resolution-9 cells.

**Conditional permutation.** For each cell its own value stays, and the values of its k-ring neighbours are drawn
at random from all other cells, 9,999 times; the cell is significant if its observed neighbourhood sum is in a
tail of that distribution. Unlike the normal approximation this respects the real, very skewed distribution of
counts (many zeros, a few cells with 50 pharmacies). It is vectorised: neighbour sums for all cells come from one
sorted permutation table and a `searchsorted` per row; across İstanbul (2,419 cells, 4 rings = 60 neighbours,
9,999 permutations) the first answer takes about 3–3.7 s, a district about 0.5 s. Results are cached per
(category, measure, district); the seed is fixed, so the cache never changes an answer. 9,999 permutations
(smallest p 0.0002) were needed for the 99 % class: with 999 (smallest p 0.002) the FDR correction required at
least a fifth of all cells at the minimum p, and Kadıköy's strongest café cluster stayed at 95 %.

**Two measures** (`olcu`):
- `yogunluk` (default): the number of places per cell. Answers "where are they clustered".
- `nufus`: places per 10,000 residents, with the same empirical Bayes shrinkage as the scorecard (toward the
  cell's district rate, K = 0.4 × median cell population, ~900 at resolution 8); with the settled-cell study
  area, a single pharmacy in a nearly empty cell cannot look like a huge rate. Answers "where are they
  plentiful / scarce for the people living there".

**Why both changes were needed (cold spots).** The first version used a fixed k = 1 and normal p-values. With
right-skewed values a cell whose whole neighbourhood is empty then reaches only z ≈ −(x̄ / s)·√7 (−0.66 for
pharmacies across İstanbul), short of the −1.65 needed even before the FDR correction, so **no cold spot could
ever appear**. A larger k gives the low tail room, and the permutation test measures it against the real,
skewed distribution, where an empty neighbourhood is rarer than the normal curve says.

**Follow-up suggestion** (server-made). With the population measure and a category that site selection supports,
a cold spot suggests site selection there, and with no cold spot in a district, site selection in that district;
otherwise the scorecard of the neighbourhood of the strongest hot (or cold) spot.

**Permutation check.** Shuffling the values over the same cells five times destroys any spatial structure, so
hardly any cell should stay significant. On the real data, with each analysis' chosen k (mean of five shuffles,
9,999 permutations + FDR):

| analysis | cells | k | significant, real | significant, shuffled |
|---|---:|---:|---:|---:|
| pharmacies, İstanbul | 2,419 | 4 | 69.2 % | 0 % |
| pharmacies per resident, İstanbul | 2,419 | 4 | 25.1 % | 0 % |
| cafés, Kadıköy | 227 | 2 | 20.3 % | 0 % |
| parks per resident, Esenyurt | 370 | 1 | 3.8 % | 0.11 % (2 cells in one of five shuffles) |

The first version (k = 1, normal p-values) kept 0.7–1.6 % of shuffled cells significant: with very skewed counts
the normal approximation produces false hot spots (wherever a cell with 52 pharmacies lands, its neighbours look
hot). `tests/test_hotspot.py::test_permutation_sanity` repeats the check on synthetic data.

**Results** (live data). *First*: k = 1, normal p-values, all land cells. *Previous*: k from the incremental
Moran's I without cap, 999 permutations, all land cells for density. *Now*: flattening rule with a 4-ring cap,
9,999 permutations, settled cells only.

| question | k now (choice) | hot / cold, first | hot / cold, previous | hot / cold, now | 99 % cells now (hot / cold) | strongest hot spots | strongest cold spots |
|---|---|---:|---:|---:|---:|---|---|
| İstanbul'da eczanelerin sıcak noktaları | 4 ≈ 3.7 km (no peak, cap) | 500 / 0 | 1,179 / 5,206 | 522 / 1,153 | 401 / 778 | Şahkulu (Beyoğlu), Koca Mustafapaşa (Fatih), Maltepe (Zeytinburnu) | Çavuşbaşı Çiftlik, Baklacı (Beykoz), Türkoba (Büyükçekmece) |
| İstanbul'da eczanelerin nüfusa göre sıcak noktaları | 4 ≈ 3.7 km (peak) | 96 / 0 | 149 / 432 | 162 / 446 | 98 / 131 | Küçük Ayasofya, Nişanca, Cankurtaran (Fatih) | Baklacı (Beykoz), Türkoba (Büyükçekmece), Çavuşbaşı Çiftlik (Beykoz) |
| Kadıköy'de kafelerin sıcak noktaları | 2 ≈ 0.7 km (peak) | 14 / 0 | 22 / 15 | 22 / 24 | 19 / 7 | Osmanağa, Caferağa, Rasimpaşa | Merdivenköy, Dumlupınar, Fikirtepe |
| Esenyurt'ta parkların nüfusa göre sıcak ve soğuk noktaları | 1 ≈ 0.35 km (falling curve) | 14 / 0 | 0 / 9 | 0 / 14 | 0 / 0 | – | Necip Fazıl Kısakürek, İncirtepe, Şehitler |

The 14 park hot spots of the first version in Esenyurt were exactly the outlier effect described above and
disappear under permutation. Esenyurt's park cold spots reach 95 % at most, even with 9,999 permutations.
These questions were run through the chat as well (same numbers as the table, with the note on excluded
cells in the legend; Esenyurt has no cell under 200 residents, so the note is absent there).

**Map and API.** Cells are coloured with CARTOColors *TealRose* (diverging, colour-blind safe; teal = cold,
rose = hot; CARTO has no pure blue–red diverging scheme), non-significant cells in a very faint grey. Clicking
a cell shows z, p, FDR-adjusted p, the count, population, rate and neighbourhood. `GET /api/sicak-nokta?kategori=eczane&ilce=Kadıköy&olcu=yogunluk|nufus`
returns the same answer without the LLM (`ilce` omitted = all of İstanbul). İndir exports every cell of the
analysis as one layer (`POST /api/export {analiz: {tur: "sicak_nokta", kategori, ilce, olcu}, format, crs}`).
Categories: eczane, market, kafe, restoran, park, okul, anaokulu, universite, hastane, saglik_merkezi, kutuphane,
cami, diger_ibadethane, akaryakit, polis, itfaiye, otobus_duragi, metro_istasyonu, toplanma_alani.

**Limitations.**
- **MAUP**: results depend on the hexagon size and the neighbourhood k; another resolution can move, merge or
  dissolve clusters. The incremental Moran's I choice of k is a heuristic; the flattening threshold (25 %) and
  the 4-ring cap are judgement calls, stated in the answer.
- The 200-resident threshold for "settled" is a judgement call too: it drops forest and farmland, but also
  industrial zones and campuses where people work rather than live.
- **Edge effect**: cells on the coast or the city boundary have fewer neighbours, so their z-scores rest on less
  information. Coastal cells whose centre lies in the sea are kept (they hold piers and waterfront places);
  lakes and reservoirs inside neighbourhood polygons count as land with zero places.
- **OpenStreetMap gaps**: a missing place is indistinguishable from a real absence, and coverage is uneven
  between districts (see Site selection).
- Cell population is an areal approximation, and the per-resident measure ignores daytime population.

## Service gaps (hizmet açığı)

A cold spot says "few places here"; it does not say whether many people live there. Questions about where a
service is insufficient, missing or lacking ("İstanbul'da eczane açığı en büyük bölgeler", "Esenyurt'ta park
açığı", "Kadıköy'de nerede kafe eksik") run a **bivariate local Moran's I** (bivariate LISA) that puts demand
and supply side by side (`analiz = {tur: "hizmet_acigi", kategori, ilce}`; "where should a new X be opened"
stays site selection).

| parameter | value |
|---|---|
| cells, study area, k | the same as the hot spot analysis with the population measure: settled H3 cells (≥ 200 residents), k from the incremental Moran's I of the per-resident rate |
| demand (x) | population living in the cell's k-ring (cell included) |
| supply (y) | places per 10,000 residents in the k-ring, empirical Bayes rate (default, `arz=oran`); `arz=sayi` uses the raw count in the ring |
| statistic | I = (n − 1) · z<sub>x</sub> · lag(z<sub>y</sub>) / Σ z<sub>x</sub>², row-standardised k-ring weights (PySAL `Moran_Local_BV`) |
| significance | conditional permutation of y (the cell's own x and y stay), 9,999 permutations, fixed seed, Benjamini–Hochberg FDR at 5 % |
| classes | **service gap** (high demand – low supply), high – high, low – low, low – high, not significant |

`tests/test_hotspot.py` checks I, the quadrants and the permutation p-values against esda's `Moran_Local_BV`
(given esda's permutation table), with and without the cell's own weight.

**Why a rate and not a count.** Pharmacies, cafés and parks sit where people live, so the raw count in a ring
rises with the ring's population: nearly every significant cell is high–high or low–low and there are hardly
any gaps (pharmacies across İstanbul: 3 gap cells; parks in Esenyurt: none). Supply per resident asks the
actual question: are there few places *for the number of people here*.

**Results** (live data, chat; screenshots checked in the browser):

| question | cells | k | gap cells | people in gap cells | largest gaps (people living in gap cells) | gap cells with the raw count |
|---|---:|---|---:|---:|---|---:|
| İstanbul'da eczane açığı en büyük bölgeler | 2,419 | 4 ≈ 3.7 km (peak) | 62 | 504,277 | Atatürk, Sancaktepe (47,793); Atakent, Küçükçekmece (44,502); İsmetpaşa, Sultangazi (43,044); Sultançiftliği, Sultangazi (33,583); İnönü, Sancaktepe (26,466) | 3 |
| Esenyurt'ta park açığı | 370 | 1 ≈ 0.35 km (falling curve) | 9 | 54,618 | Necip Fazıl Kısakürek (18,155); İncirtepe (7,690); Şehitler (6,957); Hürriyet (6,294); Pınar (5,691) | 0 |
| Kadıköy'de nerede kafe eksik | 227 | 3 ≈ 1.0 km (peak) | 42 | 96,824 | Merdivenköy (19,693); Sahrayıcedit (17,783); Göztepe (16,778); Eğitim (10,925); Erenköy (8,612) | 9 |

In the pharmacy gap cells the ring has a median of 1.82 pharmacies per 10,000 residents, against 2.46 across
all settled cells. The five Esenyurt gap areas have no park, or one, within ~0.35 km for 40–45 thousand people.
In Kadıköy the cells around Caferağa and Osmanağa (the café hot spots) come out with high supply, and the gaps
lie in the residential neighbourhoods to the east (Merdivenköy, Sahrayıcedit, Göztepe, Eğitim, Erenköy).

**Answer and map.** The answer gives the number of gap cells, the people living in them and the largest gap
neighbourhoods (gap cells grouped by neighbourhood, sorted by population); the follow-up suggestion is site
selection in the largest gap if the category supports it, otherwise that neighbourhood's scorecard. The map uses
the same TealRose palette: gaps dark rose, low–low light rose, high-supply classes teal, not significant faint
grey; non-settled cells are not drawn. `GET /api/hizmet-acigi?kategori=eczane&ilce=Kadıköy&arz=oran|sayi`
returns the answer without the LLM; İndir exports every cell (`POST /api/export {analiz: {tur:
"hizmet_acigi", kategori, ilce, arz}}`).

**Data coverage.** A gap can come from missing OpenStreetMap records as well as from a real shortage. An
official per-district pharmacy count to measure OSM coverage was looked for and **not found** in a
downloadable form (December 2026): İBB's open data portal has no pharmacy list (its only pharmacy-tagged
dataset, *34 Dakika İstanbul Sağlık İndeksi*, is a hexagon index without counts); the Ministry of Health's
*Sağlık İstatistikleri Yıllığı 2024* reports pharmacists per province, not pharmacies per district; the
İstanbul Chamber of Pharmacists publishes on-duty lists and a name search, no counts. The answer therefore
carries only a general note ("OSM'de eksik kayıt varsa açık olduğundan büyük görünebilir"), not a coverage
percentage.

**Yön gösterici, resmi değil: pharmacy directory sites.** Commercial pharmacy directories list pharmacies per
district. They are not official, give no update date for these totals, and disagree with each other by a few
percent, so the figures below only indicate the direction. They are not used in the answer. Accessed
10 December 2026; OSM = pharmacies in this project's database (OSM extract), counted by district.

| district | OSM | [eczaneler.gen.tr](https://www.eczaneler.gen.tr/eczaneler/istanbul-sancaktepe) | [nobetcieczanen.com](https://nobetcieczanen.com/istanbul) | [enyakineczane.com.tr](https://enyakineczane.com.tr/istanbul) | OSM / directory (rough) |
|---|---:|---:|---:|---:|---:|
| Sancaktepe | 92 | 146 | – | 153 | ~60–63 % |
| Sultangazi | 118 | 146 | – | 157 | ~75–81 % |
| Küçükçekmece | 175 | 236–237 | 242 | 262 | ~67–74 % |
| Esenyurt | 286 | 272–274 | 275 | 301 | ~95–105 % |

- eczaneler.gen.tr shows the count next to each district in its district menu
  ([Sultangazi](https://www.eczaneler.gen.tr/eczaneler/istanbul-sultangazi),
  [Küçükçekmece](https://www.eczaneler.gen.tr/eczaneler/istanbul-kucukcekmece),
  [Esenyurt](https://www.eczaneler.gen.tr/eczaneler/istanbul-esenyurt)); it varied by one or two between page
  loads.
- nobetcieczanen.com gives "kayıtlı eczane" totals only for the districts in its top-five list.
- enyakineczane.com.tr shows two unlabelled numbers per district; the larger one is taken as the total (the
  smaller matches on-duty counts). This is an assumption.

Read this way, OSM appears to hold roughly two thirds to four fifths of the pharmacies in Sancaktepe,
Sultangazi and Küçükçekmece (the districts with the largest pharmacy gaps) and about all of them in Esenyurt.
Part of the pharmacy gap in those three districts may therefore be missing data rather than a real shortage.

**Limitations.** Everything listed for hot spots applies (MAUP, k heuristic, settled-cell threshold, edge
effects, residents rather than daytime population). The ring is a straight-line neighbourhood: a motorway or the
sea between a cell and a pharmacy is ignored. A significant gap is relative to the rest of the study area, not
to a planning standard.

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

## Evaluation

`eval/sorular.yaml` holds 55 questions with expected results; `scripts/run_eval.py` asks each one through the
app's own flow (in-process `POST /api/ask`: guard, self-correction, the reference-place feedback, server
analyses and the model fallback list; answer cache off) and scores it. The questions are not the prompt's
examples (one deliberate exception: "kadikoy eczane", a misspelt form of an example), and the prompt was not
tuned to them.

- **SQL questions** (35): execution accuracy. The model's SQL and a hand-written gold SQL are run on the
  database and their record sets compared: records are identified by their geometry (point on surface, 5
  decimals), or by name; `deger` is compared where the question asks for a metric (|difference| ≤ max(0.051,
  0.5 %), i.e. rounding), and order is compared for ranking questions (rows with equal `deger` may swap). Count
  questions accept the count or the listed records. All gold SQL was run and checked by hand
  (`--altin-kontrol`).
- **Analysis questions** (10): the parameters of the analysis the server actually ran (tur, kategori, ilce,
  olcu, merkez).
- **Behaviour** (10): unanswerable questions (price, traffic, rating, opening hours) must return no SQL and an
  explanation; non-existent places must be reported as not found; follow-ups are two-turn chats sent with the
  same history the web client sends, the second turn scored against gold SQL.

Requests are spaced (`--bekle`, default 8 s) for the free quota; progress is appended to
`eval/sonuclar/<etiket>.jsonl` and a rerun with the same `--etiket` continues where it stopped (`--en-cok N`
splits a run over days). The summary and every wrong answer (gold and model output) go to
`eval/sonuclar/<etiket>.json`.

A separate **control set**, `eval/kontrol.yaml` (10 questions, results in `eval/sonuclar/kontrol/`), checks
that the 10 December fixes generalise rather than fit two eval items: ranking by rating or popularity (4
questions, must be refused with an explanation) and places that share a name (6 questions: the server must ask
which one is meant, or use the district in the question to pick the right one). None of them is a prompt
example (a test checks this). `--karsilastir ETIKET...` prints runs side by side and lists the questions whose
result changed.

**Results, 10-13 December 2026** (Gemini `gemini-flash-lite-latest`, with `gemini-flash-latest` as fallback,
temperature 0).
- Runs a and b came after the reference-place and prompt fixes. They started on 10 December and finished on
  12 December with `--sadece-eksikler` after the free quota reset.
- Run c was on 12 December, after the prompt stopped naming the location buttons (`takip-1` timed out at Gemini
  and was asked again with `--sadece-eksikler`).
- Runs d, e and f were on 12 December, after the fix batch for the three questions that failed in b and c
  (below); each run is on the code after the previous fix. A question the provider could not answer (one Gemini
  503 in run d) was asked again with `--sadece-eksikler`. Every question was scored in every run.
- Run g was on 13 December, after the plain-language rewrite of the prompt and the server texts.

| category | run a | run b | run c | run d | run e | run f | run g |
|---|---:|---:|---:|---:|---:|---:|---:|
| simple filter | 6 / 6 | 6 / 6 | 6 / 6 | 6 / 6 | 6 / 6 | 6 / 6 | 6 / 6 |
| distance / proximity | 6 / 6 | 6 / 6 | 5 / 6 | 5 / 6 | 6 / 6 | 6 / 6 | 6 / 6 |
| ratio / population | 5 / 5 | 5 / 5 | 5 / 5 | 5 / 5 | 5 / 5 | 5 / 5 | 5 / 5 |
| ranking / top N | 5 / 5 | 5 / 5 | 5 / 5 | 5 / 5 | 5 / 5 | 5 / 5 | 5 / 5 |
| place names | 6 / 6 | 5 / 6 | 5 / 6 | 6 / 6 | 6 / 6 | 6 / 6 | 6 / 6 |
| misspelt / unaccented | 4 / 4 | 3 / 4 | 4 / 4 | 4 / 4 | 4 / 4 | 4 / 4 | 4 / 4 |
| scorecard | 3 / 3 | 3 / 3 | 3 / 3 | 3 / 3 | 3 / 3 | 3 / 3 | 3 / 3 |
| site selection | 4 / 4 | 4 / 4 | 4 / 4 | 4 / 4 | 4 / 4 | 4 / 4 | 4 / 4 |
| hot spots | 3 / 3 | 3 / 3 | 3 / 3 | 3 / 3 | 3 / 3 | 3 / 3 | 3 / 3 |
| service gaps | 3 / 3 | 3 / 3 | 3 / 3 | 3 / 3 | 3 / 3 | 3 / 3 | 3 / 3 |
| unanswerable | 4 / 4 | 4 / 4 | 4 / 4 | 4 / 4 | 4 / 4 | 4 / 4 | 4 / 4 |
| non-existent place | 2 / 2 | 2 / 2 | 2 / 2 | 2 / 2 | 1 / 2 | 1 / 2 | 2 / 2 |
| follow-up | 4 / 4 | 4 / 4 | 4 / 4 | 4 / 4 | 4 / 4 | 4 / 4 | 4 / 4 |
| **total** | **55 / 55** | **53 / 55** | **53 / 55** | **54 / 55** | **54 / 55** | **54 / 55** | **55 / 55** |
| SQL questions | 35 / 35 | 33 / 35 | 33 / 35 | 34 / 35 | 35 / 35 | 35 / 35 | 35 / 35 |
| right on the first attempt | 53 | 51 | 52 | 53 | 53 | 53 | 54 |
| median / worst time | 2.3 s / 38.6 s | 2.3 s / 36.9 s | 1.8 s / 41.4 s | 2.1 s / 5.4 s | 1.8 s / 5.2 s | 1.7 s / 5.6 s | 1.6 s / 6.0 s |

**Current code (run g): 55 / 55. Average of the seven runs: 378 / 385 (98 %).**
`sira-1` and `sira-3` (ranking) sometimes need a second model turn; in runs d–g only `sira-3` did.

**Control set: 10 / 10** (4 / 4 rating and popularity questions refused, 6 / 6 same-name places resolved or
asked about), all on the first attempt.

The failures in runs b and c (all right in run a), and the fix batch after them:
- *Moda'daki restoranlar* (runs b and c): the model used a 600 m radius instead of 500 m (46 restaurants
  instead of 37). Fix: when the server has resolved a named place and the question gives no distance, a query
  with any radius other than 500 m is sent back once.
- *besiktas metro* (run b): this short "place + category" question was read as a request for an analysis
  (service gaps for metro stations). Fix: a bare place + category question (at most three words, suffixes after
  an apostrophe not counted, no analysis words) answered with an analysis is sent back once as a list request.
- *Üsküdar'da metroya 300 m'den yakın parklar* (run c, and once in three separate retries): "metro" was read
  broadly enough to include Metrobüs stops. Fix: a transport word selects only its own category; when the
  question names one or more kinds of transport, a query that also uses kinds it does not name is sent back once.
  A general phrase (*raylı sistem*, *toplu taşıma*) or a bare *durak* / *istasyon* allows all of them.

Each check sends the answer back at most once and does not use up an attempt; if the model gives the same answer
again, it stands. The first version of the metro rule named the kinds side by side in the prompt, and in run d
the model added metro stations to a tram question (`mesafe-5`); the general rule fixed it. In run e a
non-existent square's cafés became a site selection analysis (`olmayan-1`); now a site selection for a question
with no word about opening or a suitable location (*açmak*, *açılmalı*, *nereye*, *uygun*, *yeni*) is sent back
once too. In run f the answer to `olmayan-2` said the place is not in the data, but without the word the scorer
looks for (*bulunamadı*). No question was wrong in both e and f.

For reference, the first run on the morning of 10 December, before the fixes (`eval/sonuclar/2026-12-10.json`),
scored 53 / 55: it matched every Turyol pier with `LIKE '%turyol%'` and answered a rating question with the
access score. Both questions were right in runs a and b.

55 questions are a small sample and the model is not deterministic, even at temperature 0: runs differ by up to two answers, so the
numbers show the order of magnitude, not a precise rate.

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

The image installs only `requirements.txt` and copies a database you have already built, plus the cached
answers of the example cards:

```bash
python scripts/build_cache_seed.py   # data/cache → data/cache_seed: only the 8 example cards, checked
docker build -t geoask-istanbul .
docker run -p 7860:7860 -e GEMINI_API_KEY=... geoask-istanbul   # http://127.0.0.1:7860
```

Logs and the answer cache go to `/tmp` (`LOG_PATH`, `ANSWER_CACHE_DIR`), so the container also runs as a
non-root user (Hugging Face Spaces). At start-up the seed (`ANSWER_CACHE_SEED_DIR`) is copied into the empty
cache, so the example cards answer from cache right after a cold start. A cache record's fingerprint is the
database's size and content hash plus the prompt hash (not its modification time, which changes when the file is
copied into the image); the seed script refuses to run if an example has no valid record yet. `.dockerignore`
is an allow-list: `.env`, raw data, the local cache and the query log never reach the build context.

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

This enables questions like *"İlçelerde nüfusa göre ne kadar eczane var?"* or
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

**Example answer cache.** Answers to the example questions (the eight cards on the empty screen, one per
capability, served by `/api/ornekler` from one list in `app/main.py`) are stored in `data/cache/` after the first successful run, keyed by the
normalised question text, and served instantly afterwards; in developer mode (`?gelistirici=1`) the answer
shows an *önbellekten* tag with the time it was computed. Analysis answers (site selection, hot spots, service gaps) are cached the same way.
Requests with a location or conversation history never use the cache. Entries carry a fingerprint of the
database file (size and modification time) and of the system prompt, so rebuilding the database invalidates
them. Disable with `ANSWER_CACHE=0`.

## Deployment (dağıtım)

```mermaid
flowchart LR
    R[GitHub Release<br/>data-2026-12d<br/>database + cache seed] -->|download, SHA256 check| A[GitHub Actions<br/>docker build]
    M[push to main<br/>app/ web/ Dockerfile] --> A
    A -->|:short-sha, :latest| G[GHCR<br/>public image]
    G -->|pull| C[Azure Container Apps<br/>0.5 vCPU / 1 GiB<br/>0–1 replicas]
    U[Browser] -->|HTTPS| C
    C --> L[Gemini API]
```

- **Build.** [`.github/workflows/build.yml`](.github/workflows/build.yml) builds the Dockerfile on GitHub Actions
  (linux/amd64, spatial extension installed at build time). The database and the example-card cache seed are
  not in git: they come from the
  [`data-2026-12d`](https://github.com/silatasan/geoask-istanbul/releases/tag/data-2026-12d) release and are
  checked against the SHA256 values in the workflow. The job fails if the image contains a `.env`, a query log
  or raw data, then pushes `ghcr.io/silatasan/geoask-istanbul:<short sha>` and `:latest`.
- **Run.** Azure Container Apps (Germany West Central) pulls the public image: 0.5 vCPU / 1 GiB, scales to zero
  when idle and to at most one replica, HTTPS only. The Gemini key is a Container Apps secret. Deploying a new
  image is manual for now:
  `az containerapp update -g rg-geoask -n geoask --image ghcr.io/silatasan/geoask-istanbul:<short sha>`.
- **DuckDB resources.** The container sees the host's cores and memory, so the Dockerfile sets
  `DUCKDB_THREADS=1`, `DUCKDB_MEMORY_LIMIT=256MB` and `DUCKDB_TEMP_DIR=/tmp/duckdb`. Unset (local runs), DuckDB
  keeps its defaults. Peak memory in the live tests was 363 MiB (`scripts/measure_memory.py` for local
  measurements).
- **Rate limit.** Questions are limited per client (`RATE_LIMIT_PER_HOUR`, default 30). The client is the
  rightmost `X-Forwarded-For` value, which the Container Apps ingress appends, so a made-up header does not get
  around the limit; the analysis and OGC limits use the same address.
- **Daily LLM cap.** `LLM_DAILY_CAP` (default 500, `0` = off) caps LLM calls across all users per Istanbul day,
  failed attempts included. Once it is reached new questions get a polite message; cached example answers keep
  working. The counter lives in the process, so it starts again with a new replica.

## Limitations
- Distances in query results are straight-line (`mesafe_m` included); only the directions feature uses the road
  network, one destination at a time. Driving times ignore traffic.
- Directions use the public FOSSGIS OSRM server (routing.openstreetmap.de), which is meant for demos and light
  use only, has no uptime guarantee and logs requests: the start point and destination are sent to it from the
  browser. A production deployment needs its own OSRM or Valhalla server, or an openrouteservice API key.
- OSM completeness varies by category and district.
- District/neighbourhood assignment follows OSM administrative boundaries; stations on a boundary (e.g. Kozyatağı, Göztepe on the E-5) may fall into the neighbouring district.
- LLM output can still be semantically wrong even when the SQL is valid; the SQL of every answer can be checked in developer mode (`?gelistirici=1`).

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
