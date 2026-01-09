/* global window */

(function initMapLibreEngine() {
  const DEFAULT_CENTER = [0, 0];
  const DEFAULT_ZOOM = 1.5;
  const DEFAULT_TILE_URL = 'https://{s}.tile.openstreetmap.org/{z}/{x}/{y}.png';
  const DEFAULT_SUBDOMAINS = ['a', 'b', 'c'];

  const GEOJSON_SOURCE_ID = 'maple-geojson';
  const EDGE_LAYER_ID = 'maple-edges';
  const NODE_LAYER_ID = 'maple-nodes';

  /** @type {any} */
  let map = null;
  /** @type {any} */
  let maplibregl = null;
  /** @type {any|null} */
  let lastGeoJSON = null;
  let interactionsBound = false;
  const edgeFilterState = {
    metricKey: null,
    threshold: null,
  };

  function escapeHtml(value) {
    return `${value}`
      .replace(/&/g, '&amp;')
      .replace(/</g, '&lt;')
      .replace(/>/g, '&gt;')
      .replace(/"/g, '&quot;')
      .replace(/'/g, '&#39;');
  }

  function formatKeyLabel(key) {
    return escapeHtml(`${key}`.replace(/_/g, ' '));
  }

  function formatPopupTable(rows) {
    if (!rows.length) {
      return '<div style="color:#64748b">No details.</div>';
    }
    const body = rows.map(([key, value]) => `
      <div style="display:flex;gap:10px;justify-content:space-between;align-items:flex-start;margin:4px 0;">
        <div style="font-weight:600;color:#0f172a;max-width:45%;">${formatKeyLabel(key)}</div>
        <div style="color:#0f172a;text-align:right;max-width:55%;word-break:break-word;">${escapeHtml(value)}</div>
      </div>`).join('');
    return `<div style="min-width:220px;max-width:320px">${body}</div>`;
  }

  function buildPopupHtmlForFeature(feature) {
    const props = feature && feature.properties ? feature.properties : {};
    const geomType = feature && feature.geometry ? feature.geometry.type : '';
    /** @type {Array<[string, string]>} */
    const rows = [];

    if (geomType === 'Point') {
      if (props.label) rows.push(['label', props.label]);
      if (props.id) rows.push(['id', props.id]);
      if (props.location) rows.push(['location', props.location]);
      if (props.time_before_present !== undefined && props.time_before_present !== null) {
        rows.push(['time_before_present', `${props.time_before_present}`]);
      }
      if (props.time_from_root !== undefined && props.time_from_root !== null) {
        rows.push(['time_from_root', `${props.time_from_root}`]);
      }
      if (props.ancestral_weight !== undefined && props.ancestral_weight !== null) {
        rows.push(['ancestral_weight', `${props.ancestral_weight}`]);
      }
      if (props.tip_weight !== undefined && props.tip_weight !== null) {
        rows.push(['tip_weight', `${props.tip_weight}`]);
      }
      if (props.traits && typeof props.traits === 'object' && Object.keys(props.traits).length) {
        rows.push(['traits', JSON.stringify(props.traits)]);
      }
    } else if (geomType === 'LineString') {
      if (props.src) rows.push(['src', props.src]);
      if (props.dst) rows.push(['dst', props.dst]);
      if (props.parent) rows.push(['parent', props.parent]);
      if (props.child) rows.push(['child', props.child]);
      if (props.weight !== undefined && props.weight !== null) rows.push(['weight', `${props.weight}`]);
      if (props.posterior_support !== undefined && props.posterior_support !== null) {
        rows.push(['posterior_support', `${props.posterior_support}`]);
      }
      if (props.bayes_factor !== undefined && props.bayes_factor !== null) {
        rows.push(['bayes_factor', `${props.bayes_factor}`]);
      }
      if (props.time_median !== undefined && props.time_median !== null) rows.push(['time_median', `${props.time_median}`]);
      if (props.time_hpd_low !== undefined && props.time_hpd_low !== null) rows.push(['time_hpd_low', `${props.time_hpd_low}`]);
      if (props.time_hpd_high !== undefined && props.time_hpd_high !== null) rows.push(['time_hpd_high', `${props.time_hpd_high}`]);
      if (props.jumps_mean !== undefined && props.jumps_mean !== null) rows.push(['jumps_mean', `${props.jumps_mean}`]);
      if (props.jumps_hpd_low !== undefined && props.jumps_hpd_low !== null) rows.push(['jumps_hpd_low', `${props.jumps_hpd_low}`]);
      if (props.jumps_hpd_high !== undefined && props.jumps_hpd_high !== null) rows.push(['jumps_hpd_high', `${props.jumps_hpd_high}`]);
    } else {
      Object.keys(props).slice(0, 12).forEach((key) => {
        rows.push([key, `${props[key]}`]);
      });
    }

    return formatPopupTable(rows);
  }

  function normalizeNumber(value) {
    if (typeof value === 'number' && Number.isFinite(value)) {
      return value;
    }
    if (typeof value === 'string') {
      const parsed = Number.parseFloat(value);
      if (Number.isFinite(parsed)) {
        return parsed;
      }
    }
    return null;
  }

  function expandSubdomainTemplate(tileUrl, subdomains = DEFAULT_SUBDOMAINS) {
    if (typeof tileUrl !== 'string' || !tileUrl.trim()) {
      return [DEFAULT_TILE_URL.replace('{s}', DEFAULT_SUBDOMAINS[0])];
    }
    if (tileUrl.includes('{s}')) {
      return subdomains.map((sub) => tileUrl.replace('{s}', sub));
    }
    return [tileUrl];
  }

  function buildRasterStyle(tileUrl) {
    const tiles = expandSubdomainTemplate(tileUrl);
    return {
      version: 8,
      sources: {
        'raster-tiles': {
          type: 'raster',
          tiles,
          tileSize: 256,
        },
      },
      layers: [
        {
          id: 'raster-tiles',
          type: 'raster',
          source: 'raster-tiles',
        },
      ],
    };
  }

  function buildEdgeFilterExpression() {
    const base = ['==', ['geometry-type'], 'LineString'];
    const metricKey = edgeFilterState.metricKey;
    const threshold = edgeFilterState.threshold;
    if (!metricKey || typeof threshold !== 'number' || !Number.isFinite(threshold)) {
      return base;
    }
    // MapLibre expression: to-number(value, fallback)
    return ['all', base, ['>=', ['to-number', ['get', metricKey], -1e12], threshold]];
  }

  function applyEdgeFilter() {
    if (!map || !map.getLayer) {
      return;
    }
    if (!map.getLayer(EDGE_LAYER_ID)) {
      return;
    }
    map.setFilter(EDGE_LAYER_ID, buildEdgeFilterExpression());
  }

  function ensureGeoLayersLoaded() {
    if (!map || !map.getStyle || !map.isStyleLoaded()) {
      return false;
    }
    if (!map.getSource(GEOJSON_SOURCE_ID)) {
      map.addSource(GEOJSON_SOURCE_ID, {
        type: 'geojson',
        data: {
          type: 'FeatureCollection',
          features: [],
        },
      });
    }
    if (!map.getLayer(EDGE_LAYER_ID)) {
      map.addLayer({
        id: EDGE_LAYER_ID,
        type: 'line',
        source: GEOJSON_SOURCE_ID,
        filter: buildEdgeFilterExpression(),
        paint: {
          'line-color': '#334155',
          'line-width': 1.5,
          'line-opacity': 0.5,
        },
      });
    }
    if (!map.getLayer(NODE_LAYER_ID)) {
      map.addLayer({
        id: NODE_LAYER_ID,
        type: 'circle',
        source: GEOJSON_SOURCE_ID,
        filter: ['==', ['geometry-type'], 'Point'],
        paint: {
          'circle-radius': 4.5,
          'circle-color': '#0f172a',
          'circle-opacity': 0.85,
          'circle-stroke-width': 1,
          'circle-stroke-color': '#ffffff',
        },
      });
    }
    return true;
  }

  function bindInteractions() {
    if (!map || !maplibregl || interactionsBound) {
      return;
    }
    interactionsBound = true;

    const setCursor = (value) => {
      try {
        map.getCanvas().style.cursor = value;
      } catch (error) {
        // Ignore.
      }
    };

    map.on('mouseenter', NODE_LAYER_ID, () => setCursor('pointer'));
    map.on('mouseleave', NODE_LAYER_ID, () => setCursor(''));
    map.on('mouseenter', EDGE_LAYER_ID, () => setCursor('pointer'));
    map.on('mouseleave', EDGE_LAYER_ID, () => setCursor(''));

    map.on('click', NODE_LAYER_ID, (event) => {
      const feature = event?.features?.[0];
      if (!feature) {
        return;
      }
      new maplibregl.Popup({ closeButton: true, closeOnClick: true })
        .setLngLat(event.lngLat)
        .setHTML(buildPopupHtmlForFeature(feature))
        .addTo(map);
    });

    map.on('click', EDGE_LAYER_ID, (event) => {
      const feature = event?.features?.[0];
      if (!feature) {
        return;
      }
      new maplibregl.Popup({ closeButton: true, closeOnClick: true })
        .setLngLat(event.lngLat)
        .setHTML(buildPopupHtmlForFeature(feature))
        .addTo(map);
    });
  }

  function fitToGeoJSON(geojson) {
    if (!map || !geojson || !Array.isArray(geojson.features)) {
      return;
    }
    const coords = [];
    geojson.features.forEach((feature) => {
      const geometry = feature && feature.geometry;
      if (!geometry) {
        return;
      }
      if (geometry.type === 'Point' && Array.isArray(geometry.coordinates)) {
        const lng = normalizeNumber(geometry.coordinates[0]);
        const lat = normalizeNumber(geometry.coordinates[1]);
        if (lng !== null && lat !== null) {
          coords.push([lng, lat]);
        }
      } else if (geometry.type === 'LineString' && Array.isArray(geometry.coordinates)) {
        geometry.coordinates.forEach((coord) => {
          const lng = normalizeNumber(coord?.[0]);
          const lat = normalizeNumber(coord?.[1]);
          if (lng !== null && lat !== null) {
            coords.push([lng, lat]);
          }
        });
      }
    });
    if (!coords.length) {
      map.jumpTo({ center: DEFAULT_CENTER, zoom: DEFAULT_ZOOM });
      return;
    }
    let minLng = coords[0][0];
    let minLat = coords[0][1];
    let maxLng = coords[0][0];
    let maxLat = coords[0][1];
    coords.forEach(([lng, lat]) => {
      minLng = Math.min(minLng, lng);
      minLat = Math.min(minLat, lat);
      maxLng = Math.max(maxLng, lng);
      maxLat = Math.max(maxLat, lat);
    });
    map.fitBounds([[minLng, minLat], [maxLng, maxLat]], { padding: 20, duration: 0 });
  }

  async function ensureMap(options = {}) {
    if (map) {
      return map;
    }
    if (!window.MAPLEMapLibreLoader || typeof window.MAPLEMapLibreLoader.loadMapLibreGL !== 'function') {
      throw new Error('MAPLEMapLibreLoader is missing; cannot load MapLibre.');
    }
    maplibregl = await window.MAPLEMapLibreLoader.loadMapLibreGL();

    const containerId = typeof options.containerId === 'string' ? options.containerId : 'map';
    const tileUrl = typeof options.tileUrl === 'string' && options.tileUrl.trim() ? options.tileUrl.trim() : DEFAULT_TILE_URL;

    map = new maplibregl.Map({
      container: containerId,
      style: buildRasterStyle(tileUrl),
      center: DEFAULT_CENTER,
      zoom: DEFAULT_ZOOM,
      attributionControl: true,
    });
    map.addControl(new maplibregl.NavigationControl({ showCompass: false }), 'top-right');

    map.on('load', () => {
      ensureGeoLayersLoaded();
      bindInteractions();
      if (lastGeoJSON) {
        const source = map.getSource(GEOJSON_SOURCE_ID);
        if (source && typeof source.setData === 'function') {
          source.setData(lastGeoJSON);
        }
        fitToGeoJSON(lastGeoJSON);
      }
    });

    return map;
  }

  async function setGeoJSON(geojson, options = {}) {
    lastGeoJSON = geojson;
    const instance = await ensureMap(options);
    if (!instance.isStyleLoaded()) {
      instance.once('load', () => {
        setGeoJSON(geojson, options);
      });
      return;
    }
    ensureGeoLayersLoaded();
    applyEdgeFilter();
    const source = instance.getSource(GEOJSON_SOURCE_ID);
    if (source && typeof source.setData === 'function') {
      source.setData(geojson);
    }
    fitToGeoJSON(geojson);
  }

  function setEdgeFilter(metricKey, threshold) {
    edgeFilterState.metricKey = typeof metricKey === 'string' && metricKey.trim() ? metricKey.trim() : null;
    edgeFilterState.threshold = (typeof threshold === 'number' && Number.isFinite(threshold)) ? threshold : null;
    applyEdgeFilter();
  }

  async function setBaseTileUrl(tileUrl) {
    const url = typeof tileUrl === 'string' && tileUrl.trim() ? tileUrl.trim() : DEFAULT_TILE_URL;
    const instance = await ensureMap({ tileUrl: url });
    instance.once('style.load', () => {
      ensureGeoLayersLoaded();
      bindInteractions();
      applyEdgeFilter();
      if (lastGeoJSON) {
        const source = instance.getSource(GEOJSON_SOURCE_ID);
        if (source && typeof source.setData === 'function') {
          source.setData(lastGeoJSON);
        }
        fitToGeoJSON(lastGeoJSON);
      }
    });
    instance.setStyle(buildRasterStyle(url));
  }

  function destroy() {
    if (map) {
      map.remove();
    }
    map = null;
    maplibregl = null;
    lastGeoJSON = null;
    interactionsBound = false;
  }

  window.MAPLEMapLibreEngine = {
    ensureMap,
    setGeoJSON,
    setBaseTileUrl,
    setEdgeFilter,
    destroy,
  };
}());


