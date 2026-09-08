# MAPLE

> **Legacy release notice:** MAPLE is preserved as the original implementation
> and provenance record. Future research and product development may continue
> under a new name and architecture. Do not rewrite or remove this repository's
> Git history when redistributing archival copies.

Migration Annotation of Phylogeographic Lineage Evolution (MAPLE) provides a local viewer for continuous phylogeographic MCC trees. The FastAPI backend parses BEAST-generated MCC tree files and exposes JSON endpoints, while the static frontend renders time-scaled phylogenies, geographic spread, and trait summaries directly in the browser.

## Authorship, Citation, and Copyright

MAPLE was conceived and implemented by **Xiang Li**
([@Xiang-Leo](https://github.com/Xiang-Leo)). Detailed provenance is recorded
in [AUTHORS.md](AUTHORS.md), [CONTRIBUTORS.md](CONTRIBUTORS.md), and the
[CRediT contribution statement](CREDIT.md).

Citation metadata is provided in [CITATION.cff](CITATION.cff). Cite the
immutable archived release using DOI
[`10.5281/zenodo.22662142`](https://doi.org/10.5281/zenodo.22662142).

Copyright (c) 2025-2026 Xiang Li. **All rights reserved.** This repository does
not grant an open-source license or permission to copy, modify, distribute,
publish, sublicense, commercially exploit, or create derivative works. See the
full [copyright notice](COPYRIGHT). Third-party components remain under their
respective terms.

## Feature Overview

- Upload or point to a default MCC tree file (`.tree`, `.nexus`, `.nex`, `.newick`, `.nwk`, etc.) and parse node trait metadata.
- FastAPI endpoints expose tree structure, edge data, and trait information in a modular layout that is easy to extend.
- D3.js renders the time-scaled tree (with layout switches, colour controls, zoom, node radius, tip labels, and HPD overlays) and Leaflet displays the geographic distribution with migration paths.
- Trait summary cards highlight the frequency of discrete and continuous traits for rapid inspection.
- Choose a custom basemap by entering a tile URL template or uploading a JSON map configuration, and revert to the default OpenStreetMap layer at any time.
- Compare multiple MCC trees via `/api/analysis/discrete/compare`; the backend re-runs the discrete analysis for each tree and returns the migration paths whose support differs the most between epidemics or scenarios.

## Project Layout

```
MAPLE/
├── backend/
│   ├── app/
│   │   ├── api/            # REST API routes
│   │   ├── core/           # Settings and configuration
│   │   ├── models/         # Pydantic data models
│   │   ├── services/       # MCC tree parsing and helpers
│   │   └── main.py         # FastAPI entrypoint
├── frontend/
│   └── static/             # Frontend HTML/CSS/JS assets
├── data/                   # Runtime data directory (created on demand)
├── requirements.txt        # Python dependencies
└── README.md
```

## Environment Setup

1. Python 3.10+ is recommended.
2. Create and activate a virtual environment:

   ```bash
   python -m venv .venv
   source .venv/bin/activate  # On Windows use .venv\Scripts\activate
   ```

3. Install dependencies:

   ```bash
   pip install -r requirements.txt
   ```

## Run The Backend

```bash
uvicorn backend.app.main:app --reload
```

- The server listens on `http://127.0.0.1:8000/` by default.
- Visiting the root path serves the frontend; REST endpoints live under `/api`.

### Provide a Default MCC Tree

- Place the MCC tree file in the `data/` directory and set an environment variable:

  ```bash
  export LOCALPHYLOGEO_TREE_PATH=data/your_tree.tree
  ```

- Alternatively, upload a tree through the UI; uploaded files are stored under `data/`.

### Compare Multiple MCC Trees

- Upload (or otherwise place) each tree file under `data/` and call:

  ```bash
  curl -X POST http://127.0.0.1:8000/api/analysis/discrete/compare \
       -H "Content-Type: application/json" \
       -d '{
             "filenames": ["first.tree", "second.tree"],
             "labels": ["Outbreak A", "Outbreak B"],
             "top_k": 5
           }'
  ```

- The response lists per-tree summaries plus `path_differences`, which highlight the migration routes whose posterior support diverges most between the supplied trees.

## Frontend

- The left sidebar is divided into **File Input**, **Tree & Operations**, and **Map & Operations** panels.
- Upload a tree to trigger an automatic re-render.
- The time-scaled tree uses “time before present” on the x-axis, with leaves on the right and the root on the left, and supports label toggles, brushing, and HPD overlays.
- The map draws markers using latitude/longitude traits (`location_lat/location_lon`, `latitude/longitude`, etc.) and connects parent and child nodes with migration polylines.
- The map panel lets you:
  - Enter a tile layer template URL containing `{z}`, `{x}`, and `{y}` placeholders.
  - Upload a JSON configuration with a `tileUrl` field (and optional `name`, `attribution`, `maxZoom`, or a nested `options` object).
  - Restore the default OpenStreetMap basemap.

### Map engine switch (Leaflet / MapLibre)

MAPLE keeps **Leaflet as the default map engine**. An experimental **MapLibre (WebGL)** renderer is available to draw the same GeoJSON layers (points + migration lines).

- **UI switch**: In **Map & Operations**, change **Map engine** to `MapLibre (experimental)`. The page will reload with the selected engine.
- **URL switch**: append `?map=maplibre` to the page URL. Remove it to go back to Leaflet.
- **Data source**:
  - If you have run **Discrete Pathways** analysis, MapLibre will prefer the backend-exported `map.geojson` (includes `weight`, `posterior_support`, etc. when available).
  - Otherwise it falls back to a frontend-derived GeoJSON built from the currently loaded tree.
- **Edge threshold filter**: In MapLibre mode, the **Edge threshold** slider is enabled only when a numeric edge metric exists (prefers `weight`, then `posterior_support`, then `bayes_factor`).

Note: MapLibre is **lazy-loaded** from `unpkg.com` (pinned to `maplibre-gl@4.7.1`) only when you switch to MapLibre mode, so the default Leaflet flow is not impacted.

Example JSON configuration:

```json
{
  "name": "CartoDB Positron",
  "tileUrl": "https://{s}.basemaps.cartocdn.com/light_all/{z}/{x}/{y}{r}.png",
  "attribution": "© CartoDB",
  "maxZoom": 19
}
```

- The trait summary panel ranks trait values by frequency.

### Propagation Explorer & LLM summaries

The **Propagation Explorer** panel ingests the trio of BEAST artefacts (MCC tree, `.log`, and `.trees`) to estimate transmission pathways for either the full tree or a selected clade.

- Upload a support table/log file and a posterior `.trees` file, optionally target a node ID/label, and specify how many posterior samples to scan.
- The backend endpoint (`POST /api/analysis/propagation`) merges MCC-derived transitions with BSSVS/Markov jumps support, posterior frequencies (by iterating the `.trees` file), and a lightweight geographic resolver (based on Natural Earth polygons).
- The backend endpoint (`POST /api/analysis/propagation`) merges MCC-derived transitions with BSSVS/Markov jumps support, posterior frequencies (by iterating the `.trees` file), and a lightweight geographic resolver (based on Natural Earth polygons). Posterior summarisation is multi-threaded; tune `MAPLE_PROPAGATION_WORKERS=<int>` if you want to control the number of worker threads.
- Artefacts are stored under `data/propagation/<analysis_id>/` and exposed via `GET /api/analysis/propagation/{analysis_id}/{paths.json|paths.txt|map.geojson|map.png}` for publication-ready downloads.
- Arrows on the map are colour-scaled by a `support_score` that blends MCC weights, posterior inclusion, and log-derived metrics; the PNG export draws the same arrows over a Natural Earth basemap.

A minimalist location-resolution API (`POST /api/locations/resolve`) is also available; submit `{ "locations": [{"label": "Tip1", "latitude": 34.0, "longitude": 108.9}, ...] }` and the service will return inferred country/region fields (confidence-weighted).

### Admin-1 Resolver Configuration

- Set `MAPLE_ADMIN_LEVEL=1` to enable optional Admin-1 (state/province) lookups; the existing Natural Earth admin-0 resolver stays active as a fallback.
- Supply an admin-1 dataset via `MAPLE_ADMIN1_PATH` (GeoJSON file or a directory containing a `.shp`) and choose a source tag with `MAPLE_ADMIN1_SOURCE` (`naturalearth`, `gadm`, `geoboundaries`, or `custom`).
- Override column names by exporting `MAPLE_ADMIN1_NAME_FIELD` / `MAPLE_ADMIN1_COUNTRY_FIELD` when fields differ from the defaults listed in `summary.md`. `MAPLE_ADMIN1_EPSILON` controls the buffer (degrees) used when matching points that fall exactly on a polygon boundary.
- Results now expose neutral fields (`admin0_name`, `admin1_name`, `region_name`) plus per-point diagnostics: whether admin-1/admin-0 resolved, whether a fallback occurred, and what epsilon was used. Points are cached by rounded coordinates (0.1° by default) to avoid re-reading geometries.
- All boundaries are treated strictly as they are encoded in the supplied dataset; swap in your preferred source to satisfy regional compliance rules, and record the source/version/checksum alongside any published results.

#### LLM integration

Propagation now ships with a deterministic textual summary (no API keys are stored on disk). If you would like to rephrase the output with your own LLM credentials, use the **Bring-your-own LLM** block inside the Propagation Explorer:

1. Paste your API base URL (e.g. `https://api.deepseek.com/v1`) and API key in the browser-only form.
2. Inspect/copy the JSON payload plus the system prompt.
3. Click **Generate summary with my API** to call the remote endpoint directly from the browser, or paste the payload into any external tool.

The baked-in system prompt is:

```
You are an evolutionary dynamics assistant. Summarize the likely geographic transmission routes described in the JSON payload. Highlight high-confidence flows, mention notable origins/destinations, and describe temporal ordering when available. Respond in concise academic English with one short paragraph followed by up to three bullet points emphasising strong routes or lingering uncertainty.
```

If you skip the API step, the deterministic summary remains available for reporting.

## Extension Ideas

- **Additional parsing logic**: expand `backend/app/services/tree_parser.py` to support custom traits or alternative tree formats.
- **Multiple tree management**: maintain a tree index in `tree_service.py` and extend the API to list or switch trees.
- **Timeline interaction**: add time sliders to filter map routes by sampling date.
- **Statistical analysis**: expose new endpoints that compute migration rates or HPD intervals and render new charts in the frontend.

## Testing & Development

- Add PyTest suites in `tests/` to cover parsing, trait extraction, and geographic utilities.
- Place sample MCC trees in `data/` for quick reloads during development.

### Smoke test

If you want a lightweight check that the frontend can be served and the map engine switch is present:

```bash
chmod +x scripts/smoke/map_engine_switch.sh
./scripts/smoke/map_engine_switch.sh
```

Contributions and feature requests are always welcome—tailor the tool to suit your analyses.

### Some Custom Map Links

* OpenStreetMap: https://tile.openstreetmap.org/{z}/{x}/{y}.png
* OpenTopoMap: https://{s}.tile.opentopomap.org/{z}/{x}/{y}.png
* CartoDB (Positron): https://{s}.basemaps.cartocdn.com/light_all/{z}/{x}/{y}.png
