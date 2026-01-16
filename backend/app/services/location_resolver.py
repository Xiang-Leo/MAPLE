from __future__ import annotations

import copy
import hashlib
import logging
import os
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import Iterable, Optional

import geopandas as gpd
from shapely.geometry import Point

from ..models.propagation import (
    LocationResolution,
    LocationResolutionDetailDiagnostics,
    LocationResolveDiagnostics,
)

logger = logging.getLogger(__name__)

# Natural Earth polygons are the default admin-0 reference; admin-1 layers can be supplied
# by the user. All boundaries are treated as neutral geometric references with no political
# interpretation or endorsement.


@dataclass
class LocationCandidateRecord:
    label: str
    latitude: Optional[float]
    longitude: Optional[float]


@dataclass
class Admin1Dataset:
    source: str
    frame: gpd.GeoDataFrame
    name_field: Optional[str]
    country_field: Optional[str]
    path: Path
    sha256: Optional[str]


_ADMIN1_DEFAULT_FIELDS = {
    "naturalearth": {"name_field": "name", "country_field": "adm0_a3"},
    "gadm": {"name_field": "NAME_1", "country_field": "GID_0"},
    "geoboundaries": {"name_field": "shapeName", "country_field": "shapeGroup"},
    "custom": {"name_field": None, "country_field": None},
}


def load_admin1_dataset(
    source: str,
    path: str,
    field_overrides: Optional[dict[str, Optional[str]]] = None,
) -> Admin1Dataset:
    """Load a user-supplied admin-1 dataset as a neutral geometric reference layer."""

    source_key = (source or "naturalearth").strip().lower()
    defaults = _ADMIN1_DEFAULT_FIELDS.get(source_key)
    if defaults is None:
        raise ValueError(f"Unsupported admin-1 source '{source}'.")

    overrides = field_overrides or {}
    name_field = overrides.get("name_field") or defaults.get("name_field")
    country_field = overrides.get("country_field") or defaults.get("country_field")
    if source_key == "custom" and not name_field:
        raise ValueError("custom admin-1 datasets must define MAPLE_ADMIN1_NAME_FIELD.")

    path_obj = Path(path).expanduser()
    if not path_obj.exists():
        raise FileNotFoundError(f"Admin-1 dataset '{path_obj}' does not exist.")

    read_target = path_obj
    if path_obj.is_dir():
        shapefiles = sorted(path_obj.glob("*.shp"))
        if not shapefiles:
            raise FileNotFoundError(
                f"Admin-1 dataset directory '{path_obj}' does not contain a .shp file."
            )
        read_target = shapefiles[0]

    frame = gpd.read_file(read_target).to_crs("EPSG:4326")
    frame = frame[frame.geometry.notnull()].copy()
    if frame.empty:
        raise ValueError("Admin-1 dataset is empty after dropping null geometries.")

    def _resolve_column(desired: Optional[str]) -> Optional[str]:
        if not desired:
            return None
        for column in frame.columns:
            if column == desired:
                return column
            if column.lower() == desired.lower():
                return column
        raise ValueError(f"Column '{desired}' not found in admin-1 dataset.")

    resolved_name_field = _resolve_column(name_field)
    resolved_country_field = _resolve_column(country_field)

    sha256 = None
    if read_target.is_file():
        hasher = hashlib.sha256()
        hasher.update(read_target.read_bytes())
        sha256 = hasher.hexdigest()

    return Admin1Dataset(
        source=source_key,
        frame=frame,
        name_field=resolved_name_field,
        country_field=resolved_country_field,
        path=path_obj,
        sha256=sha256,
    )


class LocationResolverService:
    """Map coordinates to neutral admin-0/admin-1 labels using user-supplied datasets."""

    def __init__(self) -> None:
        self._world: Optional[gpd.GeoDataFrame] = None
        self._world_centroids: Optional[gpd.GeoSeries] = None
        self._buffer_epsilon = 1e-5

        self._admin_level = self._get_int_env("MAPLE_ADMIN_LEVEL", 0)
        self._admin1_source = os.environ.get("MAPLE_ADMIN1_SOURCE", "naturalearth")
        self._admin1_path = os.environ.get("MAPLE_ADMIN1_PATH")
        self._admin1_name_field = os.environ.get("MAPLE_ADMIN1_NAME_FIELD")
        self._admin1_country_field = os.environ.get("MAPLE_ADMIN1_COUNTRY_FIELD")
        self._admin1_epsilon = max(0.0, self._get_float_env("MAPLE_ADMIN1_EPSILON", 0.0))
        self._cache_decimals = max(0, self._get_int_env("MAPLE_RESOLVER_CACHE_DECIMALS", 1))

        self._admin1_dataset: Optional[Admin1Dataset] = None
        self._admin1_signature = "admin0-only"
        self._resolution_cache: dict[tuple[float, float, str], dict[str, object]] = {}

        if self._admin_level >= 1:
            self._initialise_admin1()

    def resolve_one(
        self, candidate: LocationCandidateRecord
    ) -> tuple[LocationResolution, LocationResolveDiagnostics]:
        results, diagnostics = self.resolve_many([candidate])
        return results[0], diagnostics

    def resolve_many(
        self, candidates: Iterable[LocationCandidateRecord]
    ) -> tuple[list[LocationResolution], LocationResolveDiagnostics]:
        self._load_world()
        results: list[LocationResolution] = []
        diagnostics = LocationResolveDiagnostics()
        unresolved_examples: list[str] = []
        cache_hits = 0
        cache_misses = 0
        fallback_count = 0
        resolved_admin0 = 0
        resolved_admin1 = 0

        for candidate in candidates:
            label = candidate.label or "Unknown"
            latitude = candidate.latitude
            longitude = candidate.longitude
            if latitude is None or longitude is None:
                detail = LocationResolutionDetailDiagnostics(
                    unresolved_reason="missing coordinates",
                )
                diagnostics.unresolved_count += 1
                if len(unresolved_examples) < 5:
                    unresolved_examples.append(f"{label}: missing coordinates")
                results.append(
                    LocationResolution(
                        label=label,
                        latitude=latitude,
                        longitude=longitude,
                        confidence=0.0,
                        notes="Missing coordinates; unable to resolve region.",
                        diagnostics=detail,
                    )
                )
                continue

            payload, from_cache = self._resolve_point_with_cache(float(latitude), float(longitude))
            if from_cache:
                cache_hits += 1
            else:
                cache_misses += 1
            resolution = self._build_resolution(label, float(latitude), float(longitude), payload)
            results.append(resolution)

            detail = resolution.diagnostics
            if detail.fallback_to_admin0:
                fallback_count += 1
            if detail.resolved_admin0:
                resolved_admin0 += 1
            if detail.resolved_admin1:
                resolved_admin1 += 1
            if detail.resolved_admin0 or detail.resolved_admin1:
                diagnostics.resolved_count += 1
            else:
                diagnostics.unresolved_count += 1
                reason = detail.unresolved_reason or "unmatched coordinates"
                if len(unresolved_examples) < 5:
                    unresolved_examples.append(f"{label}: {reason}")

        diagnostics.unresolved_examples = unresolved_examples
        diagnostics.resolved_admin0_count = resolved_admin0
        diagnostics.resolved_admin1_count = resolved_admin1
        diagnostics.fallback_count = fallback_count
        diagnostics.cache_hits = cache_hits
        diagnostics.cache_misses = cache_misses
        return results, diagnostics

    def _build_resolution(
        self,
        label: str,
        latitude: float,
        longitude: float,
        payload: dict[str, object],
    ) -> LocationResolution:
        diagnostics_payload = payload.get("diagnostics") or {}
        detail = LocationResolutionDetailDiagnostics(**diagnostics_payload)
        return LocationResolution(
            label=label,
            latitude=latitude,
            longitude=longitude,
            admin0_name=payload.get("admin0_name"),
            admin1_name=payload.get("admin1_name"),
            region_name=payload.get("region_name"),
            source=payload.get("source"),
            inferred_name=payload.get("inferred_name"),
            confidence=float(payload.get("confidence", 0.0)),
            notes=payload.get("notes"),
            diagnostics=detail,
        )

    def _resolve_point_with_cache(
        self, latitude: float, longitude: float
    ) -> tuple[dict[str, object], bool]:
        key = self._cache_key(latitude, longitude)
        cached = self._resolution_cache.get(key)
        if cached is not None:
            return copy.deepcopy(cached), True
        point = Point(float(longitude), float(latitude))
        payload = self._resolve_point(point)
        self._resolution_cache[key] = copy.deepcopy(payload)
        return payload, False

    def _resolve_point(self, point: Point) -> dict[str, object]:
        if self._admin1_enabled:
            admin1_match = self._match_admin1(point)
            if admin1_match is not None:
                if (not admin1_match.get("admin0_name")) or (not admin1_match.get("region_name")):
                    admin0_backfill = self._match_admin0(point, fallback=False)
                    backfill_diag = admin0_backfill.get("diagnostics", {})
                    if backfill_diag.get("resolved_admin0"):
                        admin1_match["admin0_name"] = admin1_match.get("admin0_name") or admin0_backfill.get("admin0_name")
                        admin1_match["region_name"] = admin1_match.get("region_name") or admin0_backfill.get("region_name")
                        diag = admin1_match["diagnostics"]
                        diag["resolved_admin0"] = True
                        diag.setdefault("epsilon_used", backfill_diag.get("epsilon_used"))
                admin1_match.setdefault("inferred_name", admin1_match.get("admin1_name") or admin1_match.get("admin0_name"))
                return admin1_match
            return self._match_admin0(point, fallback=True)
        return self._match_admin0(point, fallback=False)

    def _match_admin1(self, point: Point) -> Optional[dict[str, object]]:
        dataset = self._admin1_dataset
        if dataset is None or dataset.frame.empty:
            return None
        frame = dataset.frame
        subset = frame
        try:
            candidates = list(frame.sindex.intersection(point.bounds))
            subset = frame.iloc[candidates] if candidates else frame.iloc[[]]
        except Exception:  # pragma: no cover - geopandas spatial index optional
            subset = frame
        if subset.empty:
            return None

        try:
            matches = subset[subset.covers(point)]
        except Exception:  # pragma: no cover - shapely guard
            matches = gpd.GeoDataFrame(columns=subset.columns)
        epsilon_used = None
        if matches.empty and self._admin1_epsilon:
            buffered = point.buffer(self._admin1_epsilon)
            try:
                matches = subset[subset.intersects(buffered)]
            except Exception:  # pragma: no cover
                matches = gpd.GeoDataFrame(columns=subset.columns)
            if not matches.empty:
                epsilon_used = self._admin1_epsilon
        if matches.empty:
            return None

        record = matches.iloc[0]
        admin1_name = self._safe_label(record.get(dataset.name_field)) if dataset.name_field else None
        admin0_name = self._safe_label(record.get(dataset.country_field)) if dataset.country_field else None
        diagnostics = {
            "resolved_admin1": True,
            "resolved_admin0": bool(admin0_name),
            "fallback_to_admin0": False,
            "unresolved_reason": None,
            "epsilon_used": epsilon_used,
        }
        return {
            "admin0_name": admin0_name,
            "admin1_name": admin1_name,
            "region_name": None,
            "source": f"admin1:{dataset.source}",
            "inferred_name": admin1_name or admin0_name,
            "confidence": 0.92,
            "notes": None,
            "diagnostics": diagnostics,
        }

    def _match_admin0(self, point: Point, fallback: bool) -> dict[str, object]:
        world = self._load_world()
        diagnostics = {
            "resolved_admin1": False,
            "resolved_admin0": False,
            "fallback_to_admin0": fallback,
            "unresolved_reason": None,
            "epsilon_used": None,
        }
        matches = world[world.covers(point)]
        epsilon_used = None
        if matches.empty and self._buffer_epsilon:
            buffered = point.buffer(self._buffer_epsilon)
            matches = world[world.intersects(buffered)]
            if not matches.empty:
                epsilon_used = self._buffer_epsilon
        notes = None
        source = "admin0:naturalearth_lowres"
        confidence = 0.9
        if matches.empty:
            record = self._nearest_country(point)
            if record is None:
                diagnostics["unresolved_reason"] = "outside admin polygons"
                return {
                    "admin0_name": None,
                    "admin1_name": None,
                    "region_name": None,
                    "source": None,
                    "inferred_name": None,
                    "confidence": 0.0,
                    "notes": "Point falls outside Natural Earth polygons; unable to resolve region.",
                    "diagnostics": diagnostics,
                }
            notes = "Resolved to nearest centroid due to offshore coordinate."
            confidence = 0.6
            source = "admin0:naturalearth_lowres:centroid"
        else:
            record = matches.iloc[0]
        diagnostics["resolved_admin0"] = True
        diagnostics["epsilon_used"] = epsilon_used
        admin0_name = self._safe_label(record.get("name")) or self._safe_label(record.get("iso_a3"))
        region_name = self._safe_label(record.get("continent"))
        inferred_name = admin0_name or region_name
        return {
            "admin0_name": admin0_name,
            "admin1_name": None,
            "region_name": region_name,
            "source": source,
            "inferred_name": inferred_name,
            "confidence": confidence,
            "notes": notes,
            "diagnostics": diagnostics,
        }

    def _cache_key(self, latitude: float, longitude: float) -> tuple[float, float, str]:
        lat_key = round(latitude, self._cache_decimals)
        lon_key = round(longitude, self._cache_decimals)
        signature = self._admin1_signature if self._admin1_enabled else "admin0-only"
        return (lat_key, lon_key, signature)

    def _initialise_admin1(self) -> None:
        if not self._admin1_path:
            logger.info("MAPLE_ADMIN_LEVEL=1 but MAPLE_ADMIN1_PATH is unset; skipping admin-1 layer.")
            return
        try:
            dataset = load_admin1_dataset(
                source=self._admin1_source,
                path=self._admin1_path,
                field_overrides={
                    "name_field": self._admin1_name_field,
                    "country_field": self._admin1_country_field,
                },
            )
        except Exception as exc:  # pragma: no cover - depends on local data availability
            logger.warning("Failed to load admin-1 dataset: %s", exc)
            return
        self._admin1_dataset = dataset
        signature_bits = [dataset.source]
        if dataset.sha256:
            signature_bits.append(dataset.sha256[:12])
        else:
            signature_bits.append(str(dataset.path))
        self._admin1_signature = ":".join(signature_bits)
        logger.info(
            "Loaded admin-1 dataset '%s' from %s.",
            dataset.source,
            dataset.path,
        )

    @property
    def _admin1_enabled(self) -> bool:
        return self._admin1_dataset is not None and self._admin_level >= 1

    def _load_world(self) -> gpd.GeoDataFrame:
        if self._world is None:
            dataset_path = gpd.datasets.get_path("naturalearth_lowres")
            self._world = gpd.read_file(dataset_path).to_crs("EPSG:4326")
        return self._world

    def _nearest_country(self, point: Point) -> Optional[gpd.GeoSeries]:
        world = self._load_world()
        if world.empty:
            return None
        centroids = self._load_world_centroids()
        if centroids is None or centroids.empty:
            return None
        try:
            distances = centroids.distance(point)
        except Exception:  # pragma: no cover - shapely guard
            return None
        if distances.empty:
            return None
        index = distances.idxmin()
        if index is None:
            return None
        return world.loc[index]

    def _load_world_centroids(self) -> Optional[gpd.GeoSeries]:
        if self._world_centroids is None:
            world = self._load_world()
            if world is None:
                return None
            self._world_centroids = world.geometry.centroid
        return self._world_centroids

    @staticmethod
    def _safe_label(value: Optional[object]) -> Optional[str]:
        if value is None:
            return None
        text = str(value).strip()
        return text or None

    @staticmethod
    def _get_int_env(name: str, default: int) -> int:
        try:
            return int(os.environ.get(name, default))
        except Exception:
            return default

    @staticmethod
    def _get_float_env(name: str, default: float) -> float:
        try:
            return float(os.environ.get(name, default))
        except Exception:
            return default


def get_location_resolver_service() -> LocationResolverService:
    return _get_cached_resolver()


@lru_cache(maxsize=1)
def _get_cached_resolver() -> LocationResolverService:
    return LocationResolverService()
