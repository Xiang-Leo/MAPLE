/* global window, document */

(function initMapLibreLoader() {
  const CDN_VERSION = '4.7.1';
  const CDN_BASE = `https://unpkg.com/maplibre-gl@${CDN_VERSION}/dist/`;
  const CSS_HREF = `${CDN_BASE}maplibre-gl.css`;
  const JS_SRC = `${CDN_BASE}maplibre-gl.js`;

  let cssPromise = null;
  let jsPromise = null;

  function loadCssOnce(href) {
    if (cssPromise) {
      return cssPromise;
    }
    cssPromise = new Promise((resolve, reject) => {
      const existing = document.querySelector(`link[rel="stylesheet"][href="${href}"]`);
      if (existing) {
        resolve();
        return;
      }
      const link = document.createElement('link');
      link.rel = 'stylesheet';
      link.href = href;
      link.onload = () => resolve();
      link.onerror = () => reject(new Error(`Failed to load stylesheet: ${href}`));
      document.head.appendChild(link);
    });
    return cssPromise;
  }

  function loadScriptOnce(src) {
    if (jsPromise) {
      return jsPromise;
    }
    jsPromise = new Promise((resolve, reject) => {
      if (window.maplibregl) {
        resolve(window.maplibregl);
        return;
      }
      const existing = document.querySelector(`script[src="${src}"]`);
      if (existing) {
        existing.addEventListener('load', () => resolve(window.maplibregl));
        existing.addEventListener('error', () => reject(new Error(`Failed to load script: ${src}`)));
        return;
      }
      const script = document.createElement('script');
      script.src = src;
      script.async = true;
      script.onload = () => resolve(window.maplibregl);
      script.onerror = () => reject(new Error(`Failed to load script: ${src}`));
      document.head.appendChild(script);
    });
    return jsPromise;
  }

  async function loadMapLibreGL() {
    if (window.maplibregl) {
      return window.maplibregl;
    }
    await loadCssOnce(CSS_HREF);
    const value = await loadScriptOnce(JS_SRC);
    if (!value) {
      throw new Error('MapLibre GL JS loaded, but window.maplibregl is missing.');
    }
    return value;
  }

  window.MAPLEMapLibreLoader = {
    loadMapLibreGL,
    version: CDN_VERSION,
  };
}());



