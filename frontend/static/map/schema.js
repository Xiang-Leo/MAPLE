/* global window */

/**
 * 统一 GeoJSON schema（Leaflet 与 MapLibre 共享）。
 * 约定：坐标均为 GeoJSON 标准 [lng, lat]。
 *
 * @typedef {Object<string, any>} AnyProps
 *
 * @typedef {Object} MaplePointProperties
 * @property {string=} id
 * @property {string=} label
 * @property {string=} location
 * @property {number=} time_before_present
 * @property {number=} time_from_root
 * @property {number=} ancestral_weight
 * @property {number=} tip_weight
 * @property {AnyProps=} traits
 *
 * @typedef {Object} MapleLineProperties
 * @property {string=} parent
 * @property {string=} child
 * @property {string=} src
 * @property {string=} dst
 * @property {number=} weight
 * @property {number=} time_median
 * @property {number=} time_hpd_low
 * @property {number=} time_hpd_high
 * @property {number|null=} bayes_factor
 * @property {number|null=} posterior_support
 * @property {number|null=} jumps_mean
 * @property {number|null=} jumps_hpd_low
 * @property {number|null=} jumps_hpd_high
 *
 * @typedef {Object} GeoJSONPointGeometry
 * @property {"Point"} type
 * @property {[number, number]} coordinates
 *
 * @typedef {Object} GeoJSONLineGeometry
 * @property {"LineString"} type
 * @property {Array<[number, number]>} coordinates
 *
 * @typedef {Object} GeoJSONFeature
 * @property {"Feature"} type
 * @property {GeoJSONPointGeometry|GeoJSONLineGeometry} geometry
 * @property {MaplePointProperties|MapleLineProperties|AnyProps} properties
 *
 * @typedef {Object} MapleFeatureCollection
 * @property {"FeatureCollection"} type
 * @property {GeoJSONFeature[]} features
 */

// 留一个稳定的全局命名空间，避免散落在 main.js 中。
window.MAPLEMapSchema = window.MAPLEMapSchema || {};



