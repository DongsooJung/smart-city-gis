# Changelog

## [Unreleased]

### Added
- `robustness_analysis.py` reports `lisa_edge_sensitivity`: LISA clusters rerun
  without the 81 edge-dependent cells and on the pre-buffer scores, with cluster
  transitions and, for cells that lose significance, whether their permutation p-value
  rose or only the Benjamini-Hochberg cutoff moved (`docs/research/robustness.md` §6).
- `lisa_edge_sensitivity.fixed_cutoff`: the same comparisons with the full analysis's
  Benjamini-Hochberg p cutoff applied to every run, so cluster changes are separated
  from cutoff shifts caused by changing the number of cells.
- `smartcity_gis.boundary`: `clip_inputs` rebuilds the inputs of a collection cut at
  the study boundary from a buffered one, in three modes (`previous_collector`: whole
  OSM ways that touch the area, as the unbuffered `way(bbox)` query returned them;
  `crossing_edges`; `induced`), and `distance_to_boundary`.
- Walk-graph edges carry the IDs of every OSM way that contains them
  (`[a, b, length_m, [way_id, ...]]`, `methodVersion` `osm-node-ids-buffered-v6`), so
  `previous_collector` is exact: a segment shared by two ways is kept when either way
  touches the study area. Older edges without way IDs still load.
- Dashboard **edge dependence**: each cell gets `distance_to_edge_m`, `buffer_gain`
  (score with the buffer minus score with inputs cut at the boundary) and
  `edge_rescued` (unscorable without the buffer). A toggle outlines cells that gain at
  least 1 point or were rescued, and the cell popup shows both values. The same fields
  are in `grid.csv`/`grid.geojson`, and counts are in `stats.json`.

### Changed
- **Edge-effect correction.** `scripts/fetch_osm_data.py` now collects POIs and the
  walk graph 1,600 m beyond the study rectangle on every side (`CONTEXT_BUFFER_M`,
  the farthest distance the walkability score weights), in 16 Overpass tiles instead
  of 4. Buffer POIs carry `in_study_area=false`: they serve as destinations for edge
  cells but are excluded from POI counts, category totals and the dashboard map.
  Metadata records `collectionBbox`, `contextBufferM` and `studyPoiCount`
  (`methodVersion` `osm-node-ids-buffered-v4`). Snapshots without the flag are read as
  before, and their scores are unchanged.
- **Collection source.** `fetch_osm_data.py --source geofabrik` (now the default and
  what the monthly workflow runs) downloads Geofabrik's daily South Korea extract,
  verifies its published MD5, records its SHA-256 and replication timestamp, and cuts
  the collection rectangle with `osmium extract --strategy complete_ways` plus
  `osmium tags-filter`. The result is shaped like an Overpass payload, so POI and graph
  rules are unchanged. The scheduled Overpass refresh had failed every month from
  2026-09 to 2026-12, and two buffered attempts on 2026-12-07 failed on 504 and HTML
  error pages even for 400 m tiles. `--source overpass` remains available.
- A tile that every mirror times out on is quartered and retried (up to twice,
  1/16 of the area) instead of aborting the refresh; the first buffered run failed on
  `504 Gateway Time-out` for the dense Apgujeong/Cheongdam tile. The Overpass query
  budget is raised from 60 s to 180 s and the client timeout default to 210 s.
- `scripts/robustness_analysis.py` reports `context_buffer`: the study-grid score with
  the buffer minus the score with inputs cut at the study boundary, by distance to the
  edge. It is `null` until a buffered snapshot is collected.

### Fixed
- `Refresh OSM dashboard data` no longer fails on a single Overpass outage. The
  2026-12-02 run died at `curl: (7) Failed to connect to overpass-api.de port 443`
  because the collector used one hard-coded endpoint and no retry. The collector now
  fails over across four global Overpass mirrors, retries transient failures with
  exponential backoff and jitter, honours `Retry-After`, and treats an HTTP 200 with
  an HTML/`<remark>` error body as a mirror failure instead of a valid snapshot.
- A malformed query (HTTP 4xx other than 429) now fails fast with the server's message
  instead of retrying every mirror.

### Added
- `smartcity_gis.spatial_stats`: queen contiguity weights, global Moran's I with a
  permutation test, and LISA clusters with conditional permutation and
  Benjamini-Hochberg correction. Statistics are cross-checked against PySAL in tests.
- `scripts/robustness_analysis.py` and `docs/research/robustness.md`: sensitivity of the
  Gangnam walkability scores to grid size, decay function and study-area truncation.
- `FetchReceipt` content per bounding box: endpoint, attempt number, per-attempt
  outcome (`ok` / `connection-error` / `http-error` / `empty-body` /
  `invalid-payload`), payload SHA-256 and `osm_base` timestamp.
- `data/raw/osm/*.failure.json` is written for every failure, including validation
  failures, and the workflow uploads `data/raw/osm` as a 14-day artifact.
- CLI flags `--endpoints`, `--attempts`, `--timeout` and `$OVERPASS_ENDPOINTS`.
- `tests/test_osm_collector.py` expanded from 4 to 30 cases: mirror failover,
  rate-limit handling, fail-fast on 4xx, payload validation, atomic publication,
  tag mapping and way/node merge rules.

### Changed
- `scripts/` is now linted in CI (`ruff check src tests scripts`) with an explicit,
  in-repo ruff rule set so a ruff upgrade cannot change CI silently.

All notable changes to this project are documented here.
Format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/).

## [0.4.0] - 2026-11-23

### Added
- `compute_walkability(..., distance_method=...)` -- walkability index on road-network
  shortest paths (`"auto"` / `"straight"` / `"network"`), keeping only the nearest amenity
  and the per-category count so the working set stays at cells x categories
- `NetworkDistanceCalculator.nearest_by_category()` -- per-category minimum network
  distance and amenity counts without materializing a full distance matrix
- `NetworkDistanceCalculator.isolated_origins()` -- detects cells whose graph component
  holds no amenity at all, i.e. cells where a network distance cannot be computed
- `_network_isolated` column on `compute_walkability(..., distance_method="network")`
- Test suite `tests/test_network_isolation.py` (7 cases: fragment detection, label
  agnosticism, empty inputs, flag propagation, straight-mode behaviour)

### Changed
- Gangnam dashboard now scores walkability and the 15-minute city index on **network
  shortest-path distance** instead of straight-line distance; every label that claimed
  "straight distance" was corrected to "network distance"
- Dashboard aggregates exclude cells that are not computable: 396 cells, 380 scored,
  16 road-network-isolated cells (the published graph splits into 40 components, with
  96.7 % of nodes in the largest one). Isolated cells are rendered gray/dashed and
  labeled "not computable" on the map and in popups
- `docs/dashboard/data/grid.csv` and `grid.geojson` carry a `network_isolated` column /
  property, and `metric_basis` now reads `network_shortest_path_osm_tagged_nodes`
- `stats.json` adds `n_cells_scored`, `isolated_cells` and a `graph` block
  (nodes, edges, components, largest component share)

## [0.3.0] - 2026-11-22

### Added
- Network distance accessibility: `two_sfca(..., distance_method="network")` computes
  catchment weights from road-network shortest paths instead of straight-line distance
- `AccessibilityAnalyzer.network_distance_matrix(origins, destinations, cutoff_m)` --
  public pairwise network distance surface in meters (`np.inf` for unreachable pairs)
- `NetworkDistanceCalculator` (exported from the package root) with node snapping,
  edge-length weighting, and catchment cutoff
- `fifteen_min_city_score(..., network=...)` now judges reachability on actual network
  distance instead of ignoring the `network` argument
- `distance_method` option (`"auto"` / `"straight"` / `"network"`) on 2SFCA and the
  15-minute city score
- `docs/network_distance.md` -- methodology, validation checklist, and performance guidance
- Test suite `tests/test_network_distance.py` (17 cases: distance matrix, unreachable
  components, both reachability directions, conservation law, cutoff semantics)

### Changed
- `_decay` now evaluates only inside the catchment radius, so unreachable (`inf`) pairs
  are weighted 0 without infinite arithmetic
- `get_isochrone` shares the graph-node coordinate helper with the new calculator

## [0.2.0] - 2026-11-22

### Added
- `pyproject.toml` packaging -- `pip install smartcity-gis` support
- Optional extras: `network` (OSMnx, Pandana), `viz` (Folium, matplotlib), `stats` (PySAL), `dev`
- PyPI publish workflow (`.github/workflows/publish.yml`): tests then upload on release
- `CHANGELOG.md`

### Fixed
- Add `scipy` to runtime dependencies -- used by `accessibility.py` (`scipy.spatial.distance.cdist`) but missing from `requirements.txt`

## [0.1.0] - 2026-04-16

### Added
- Initial public release: walkability index, Shannon diversity, `create_fishnet` grid
- 2SFCA / gravity accessibility, isochrones, 15-minute city score
- OSM Overpass collector and Gangnam interactive dashboard
