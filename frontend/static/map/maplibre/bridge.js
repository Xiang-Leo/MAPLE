/* global window, fetch */

(function initMapLibreBridge() {
  function isFeatureCollection(value) {
    return Boolean(
      value
      && typeof value === 'object'
      && value.type === 'FeatureCollection'
      && Array.isArray(value.features),
    );
  }

  async function fetchGeoJSON(url) {
    const response = await fetch(url, { headers: { Accept: 'application/geo+json, application/json' } });
    if (!response.ok) {
      const text = await response.text();
      throw new Error(text || `Failed to fetch GeoJSON (${response.status})`);
    }
    const json = await response.json();
    if (!isFeatureCollection(json)) {
      throw new Error('GeoJSON response is not a FeatureCollection.');
    }
    return json;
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

  function computeEdgeMetricDomain(geojson, metricKey) {
    if (!geojson || !Array.isArray(geojson.features) || !metricKey) {
      return null;
    }
    let min = null;
    let max = null;
    let count = 0;
    geojson.features.forEach((feature) => {
      const geometry = feature && feature.geometry;
      if (!geometry || geometry.type !== 'LineString') {
        return;
      }
      const value = normalizeNumber(feature?.properties?.[metricKey]);
      if (value === null) {
        return;
      }
      count += 1;
      min = min === null ? value : Math.min(min, value);
      max = max === null ? value : Math.max(max, value);
    });
    if (!count || min === null || max === null) {
      return null;
    }
    return { min, max, count };
  }

  function inferEdgeMetricKey(geojson) {
    const candidates = ['weight', 'posterior_support', 'bayes_factor', 'jumps_mean'];
    for (const key of candidates) {
      const domain = computeEdgeMetricDomain(geojson, key);
      if (domain) {
        return key;
      }
    }
    return null;
  }

  function setEdgeFilterControlsDisabled(sliderEl, labelEl, message) {
    if (sliderEl) {
      sliderEl.disabled = true;
    }
    if (labelEl) {
      labelEl.textContent = message || 'MapLibre-only (requires weight/support fields).';
    }
  }

  function updateEdgeFilterLabel(labelEl, metricKey, threshold, domain) {
    if (!labelEl) {
      return;
    }
    const min = domain ? domain.min : null;
    const max = domain ? domain.max : null;
    if (min === null || max === null) {
      labelEl.textContent = `${metricKey}: >= ${threshold}`;
      return;
    }
    labelEl.textContent = `${metricKey} ≥ ${threshold.toFixed(3)} (min ${min.toFixed(3)}, max ${max.toFixed(3)})`;
  }

  function configureEdgeFilterControls(edgeFilter, geojson) {
    const sliderEl = edgeFilter?.sliderEl || null;
    const labelEl = edgeFilter?.labelEl || null;
    if (!sliderEl) {
      return;
    }
    const metricKey = inferEdgeMetricKey(geojson);
    if (!metricKey) {
      setEdgeFilterControlsDisabled(sliderEl, labelEl, 'No edge weight/support fields detected.');
      if (window.MAPLEMapLibreEngine && typeof window.MAPLEMapLibreEngine.setEdgeFilter === 'function') {
        window.MAPLEMapLibreEngine.setEdgeFilter(null, null);
      }
      return;
    }
    const domain = computeEdgeMetricDomain(geojson, metricKey);
    if (!domain) {
      setEdgeFilterControlsDisabled(sliderEl, labelEl, 'No numeric edge metrics detected.');
      if (window.MAPLEMapLibreEngine && typeof window.MAPLEMapLibreEngine.setEdgeFilter === 'function') {
        window.MAPLEMapLibreEngine.setEdgeFilter(null, null);
      }
      return;
    }

    const range = Math.max(domain.max - domain.min, 0);
    const step = range > 0 ? Math.max(range / 100, 1e-6) : 0.01;
    sliderEl.min = `${domain.min}`;
    sliderEl.max = `${domain.max}`;
    sliderEl.step = `${step}`;
    sliderEl.dataset.mapleEdgeMetricKey = metricKey;
    sliderEl.dataset.mapleEdgeMin = `${domain.min}`;
    sliderEl.dataset.mapleEdgeMax = `${domain.max}`;
    if (sliderEl.disabled) {
      sliderEl.value = `${domain.min}`;
    }
    sliderEl.disabled = false;

    const threshold = normalizeNumber(sliderEl.value);
    const initial = threshold === null ? domain.min : threshold;
    sliderEl.value = `${initial}`;
    updateEdgeFilterLabel(labelEl, metricKey, initial, domain);

    if (window.MAPLEMapLibreEngine && typeof window.MAPLEMapLibreEngine.setEdgeFilter === 'function') {
      window.MAPLEMapLibreEngine.setEdgeFilter(metricKey, initial);
    }

    if (!sliderEl.dataset.mapleEdgeFilterBound) {
      sliderEl.dataset.mapleEdgeFilterBound = '1';
      sliderEl.addEventListener('input', () => {
        const currentMetric = sliderEl.dataset.mapleEdgeMetricKey || metricKey;
        const minValue = normalizeNumber(sliderEl.dataset.mapleEdgeMin);
        const maxValue = normalizeNumber(sliderEl.dataset.mapleEdgeMax);
        const nextValue = normalizeNumber(sliderEl.value);
        const fallbackMin = minValue === null ? 0 : minValue;
        const nextThreshold = nextValue === null ? fallbackMin : nextValue;
        updateEdgeFilterLabel(labelEl, currentMetric, nextThreshold, {
          min: minValue === null ? 0 : minValue,
          max: maxValue === null ? 0 : maxValue,
          count: 0,
        });
        if (window.MAPLEMapLibreEngine && typeof window.MAPLEMapLibreEngine.setEdgeFilter === 'function') {
          window.MAPLEMapLibreEngine.setEdgeFilter(currentMetric, nextThreshold);
        }
      });
    }
  }

  /**
   * 渲染 GeoJSON（优先用后端导出的 map.geojson；缺省则使用前端 fallback）。
   *
   * @param {Object} input
   * @param {string=} input.geojsonUrl
   * @param {any=} input.geojsonFallback
   * @param {string=} input.tileUrl
   * @param {string=} input.containerId
   * @param {{sliderEl?: HTMLInputElement|null, labelEl?: HTMLElement|null}=} input.edgeFilter
   */
  async function render(input) {
    if (!window.MAPLEMapLibreEngine || typeof window.MAPLEMapLibreEngine.setGeoJSON !== 'function') {
      throw new Error('MAPLEMapLibreEngine is missing.');
    }
    const containerId = typeof input.containerId === 'string' ? input.containerId : 'map';
    const tileUrl = typeof input.tileUrl === 'string' ? input.tileUrl : '';
    let geojson = null;
    if (input.geojsonUrl) {
      geojson = await fetchGeoJSON(input.geojsonUrl);
    } else if (input.geojsonFallback) {
      geojson = input.geojsonFallback;
    } else {
      geojson = { type: 'FeatureCollection', features: [] };
    }
    await window.MAPLEMapLibreEngine.setGeoJSON(geojson, { containerId, tileUrl });
    configureEdgeFilterControls(input.edgeFilter, geojson);
  }

  async function setBaseTileUrl(tileUrl) {
    if (!window.MAPLEMapLibreEngine || typeof window.MAPLEMapLibreEngine.setBaseTileUrl !== 'function') {
      throw new Error('MAPLEMapLibreEngine.setBaseTileUrl is missing.');
    }
    await window.MAPLEMapLibreEngine.setBaseTileUrl(tileUrl);
  }

  function destroy() {
    if (window.MAPLEMapLibreEngine && typeof window.MAPLEMapLibreEngine.destroy === 'function') {
      window.MAPLEMapLibreEngine.destroy();
    }
  }

  window.MAPLEMapLibreBridge = {
    render,
    setBaseTileUrl,
    destroy,
  };
}());


