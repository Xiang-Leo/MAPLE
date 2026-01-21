from __future__ import annotations

import json
import logging
import math
from collections import defaultdict
from datetime import datetime
from dataclasses import dataclass, field
from pathlib import Path
from statistics import median
from typing import Iterable, Optional
from uuid import uuid4

import matplotlib
import matplotlib.cm as cm
import matplotlib.colors as mcolors
import matplotlib.pyplot as plt
from functools import lru_cache

from ..core.config import get_settings
from ..models.propagation import (
    LocationResolution,
    LocationResolveDiagnostics,
    PropagationAnalysisResult,
    PropagationDiagnostics,
    PropagationExports,
    PropagationFocus,
    PropagationPath,
    PropagationTimeline,
    RepresentativePointDiagnostics,
)
from ..models.tree import TreeEdge, TreeNode, TreePayload
from ..models.discrete import NodeAggregate
from .discrete_analysis import (
    DiscreteAnalysisService,
    get_discrete_analysis_service,
)
from .location_resolver import LocationCandidateRecord, get_location_resolver_service
from .tree_parser import iter_posterior_trees

from shapely.geometry import LineString, Point
from matplotlib.lines import Line2D

matplotlib.use("Agg")

logger = logging.getLogger(__name__)

CANONICAL_CONTINENT_LABELS = {
    "africa": "Africa",
    "asia": "Asia",
    "europe": "Europe",
    "north america": "North America",
    "south america": "South America",
    "oceania": "Oceania",
    "australia": "Oceania",
    "australasia": "Oceania",
    "central america": "North America",
    "caribbean": "North America",
    "asia-pacific": "Asia",
    "middle east": "Asia",
    "antarctica": "Other",
    "seven seas (open ocean)": "Other",
    "world": "Other",
}

COUNTRY_CONTINENT_HINTS = {
    "united states": "North America",
    "united states of america": "North America",
    "usa": "North America",
    "canada": "North America",
    "mexico": "North America",
    "brazil": "South America",
    "argentina": "South America",
    "chile": "South America",
    "peru": "South America",
    "colombia": "South America",
    "united kingdom": "Europe",
    "england": "Europe",
    "scotland": "Europe",
    "wales": "Europe",
    "ireland": "Europe",
    "france": "Europe",
    "germany": "Europe",
    "spain": "Europe",
    "italy": "Europe",
    "netherlands": "Europe",
    "belgium": "Europe",
    "norway": "Europe",
    "sweden": "Europe",
    "finland": "Europe",
    "china": "Asia",
    "japan": "Asia",
    "south korea": "Asia",
    "india": "Asia",
    "thailand": "Asia",
    "vietnam": "Asia",
    "singapore": "Asia",
    "malaysia": "Asia",
    "indonesia": "Asia",
    "philippines": "Asia",
    "australia": "Oceania",
    "new zealand": "Oceania",
    "papua new guinea": "Oceania",
    "fiji": "Oceania",
    "south africa": "Africa",
    "kenya": "Africa",
    "nigeria": "Africa",
    "ghana": "Africa",
    "egypt": "Africa",
    "morocco": "Africa",
}

DEFAULT_CONTINENT = "Other"

DEFAULT_LLM_PROMPT = (
    "You are a MAPLE/LocalPhyloGEO engineer. Use the JSON payload to describe "
    "continuous propagation in two parts: first summarise local (same-continent) spread, "
    "then summarise export (cross-continent) routes. Mention high-confidence origins, "
    "destinations, timing, and country-level signals when available, but avoid "
    "speculating about disputed or politically sensitive territories. Close with up to "
    "three bullet points highlighting notable flows or remaining uncertainty."
)

PRIORITY_BANDS = [
    {"threshold": 0.85, "label": "Critical", "color": "#be123c"},
    {"threshold": 0.65, "label": "High", "color": "#ea580c"},
    {"threshold": 0.45, "label": "Moderate", "color": "#2563eb"},
    {"threshold": 0.25, "label": "Guarded", "color": "#0ea5e9"},
]
PRIORITY_FALLBACK = {"label": "Exploratory", "color": "#475569"}

PUBLICATION_PROJECTION = "ESRI:54030"
PUBLICATION_CMAP_NAME = "viridis"
LOCAL_LOOP_COLOR = "#1d4ed8"


@dataclass
class FocusContext:
    type: str
    node_id: Optional[str]
    label: Optional[str]
    size: int
    node_ids: set[str]
    description: str
    tip_labels: set[str] = field(default_factory=set)


@dataclass
class PathEventAggregate:
    key: tuple[str, str, str, str]
    src_label: str
    dst_label: str
    src_country: str
    dst_country: str
    src_continent: str
    dst_continent: str
    count: int = 0
    time_samples: list[float] = field(default_factory=list)
    distance_samples: list[float] = field(default_factory=list)

    def add_event(
        self,
        time_point: Optional[float],
        distance_km: Optional[float],
    ) -> None:
        self.count += 1
        if time_point is not None:
            self.time_samples.append(time_point)
        if distance_km is not None:
            self.distance_samples.append(distance_km)


@dataclass
class BranchTrajectory:
    parent_id: str
    child_id: str
    src_label: str
    dst_label: str
    src_country: str
    dst_country: str
    src_admin0: str
    dst_admin0: str
    src_admin1: Optional[str]
    dst_admin1: Optional[str]
    src_continent: str
    dst_continent: str
    src_coords: tuple[float, float]
    dst_coords: tuple[float, float]
    time_point: Optional[float]
    src_is_tip: bool
    dst_is_tip: bool


@dataclass
class LocalGroup:
    label: str
    mode: str


@dataclass
class LocalNetworkNode:
    label: str
    latitude: float
    longitude: float
    count: int
    time_median: Optional[float]
    tip_count: int = 0
    internal_count: int = 0


@dataclass
class LocalNetworkEdge:
    src: str
    dst: str
    count: int
    time_median: Optional[float]
    is_minor: bool = False


@dataclass
class CoordinateStats:
    latitudes: list[float] = field(default_factory=list)
    longitudes: list[float] = field(default_factory=list)
    weights: list[float] = field(default_factory=list)

    def add(self, latitude: float, longitude: float, weight: float = 1.0) -> None:
        if not (math.isfinite(latitude) and math.isfinite(longitude)):
            return
        self.latitudes.append(latitude)
        self.longitudes.append(longitude)
        self.weights.append(max(weight, 0.0))

    @property
    def weight_sum(self) -> float:
        return sum(self.weights) if self.weights else float(self.sample_count)

    @property
    def sample_count(self) -> int:
        return len(self.latitudes)

    @property
    def lat_range(self) -> tuple[Optional[float], Optional[float]]:
        if not self.latitudes:
            return (None, None)
        return (min(self.latitudes), max(self.latitudes))

    @property
    def lon_range(self) -> tuple[Optional[float], Optional[float]]:
        if not self.longitudes:
            return (None, None)
        return (min(self.longitudes), max(self.longitudes))

    def median_lat(self) -> Optional[float]:
        if not self.latitudes:
            return None
        return median(self.latitudes)

    def median_lon(self) -> Optional[float]:
        if not self.longitudes:
            return None
        return median(self.longitudes)

    def mean_lat(self) -> Optional[float]:
        weights = self.weights or None
        if not self.latitudes:
            return None
        if not weights:
            return sum(self.latitudes) / len(self.latitudes)
        total = sum(weights)
        if not total:
            return sum(self.latitudes) / len(self.latitudes)
        return sum(lat * weight for lat, weight in zip(self.latitudes, weights)) / total

    def mean_lon(self) -> Optional[float]:
        weights = self.weights or None
        if not self.longitudes:
            return None
        if not weights:
            return sum(self.longitudes) / len(self.longitudes)
        total = sum(weights)
        if not total:
            return sum(self.longitudes) / len(self.longitudes)
        return sum(lon * weight for lon, weight in zip(self.longitudes, weights)) / total

@dataclass
class EventExtractionResult:
    aggregates: list[PathEventAggregate]
    location_lookup: dict[str, NodeAggregate]
    locations: list[LocationResolution]
    diagnostics: PropagationDiagnostics
    branch_trajectories: list[BranchTrajectory]


class PropagationAnalysisService:
    """Compute propagation pathways by merging MCC, log, and posterior trees."""

    def __init__(self) -> None:
        settings = get_settings()
        self.analysis_dir = settings.data_dir / "propagation"
        self.analysis_dir.mkdir(parents=True, exist_ok=True)
        self.discrete_service: DiscreteAnalysisService = get_discrete_analysis_service()
        self.location_resolver = get_location_resolver_service()
        self.color_map = cm.get_cmap("YlOrRd")
        self.world_background = None
        self.local_background = None
        self.max_workers = max(1, settings.propagation_workers)
        self.local_admin_level = max(0, min(int(settings.local_admin_level), 1))
        self.min_local_count = max(1, int(settings.min_local_count))
        self.local_max_nodes = max(5, int(settings.local_max_nodes))
        self.local_label_top_n = max(1, int(settings.local_label_top_n))
        self.local_arrow_top_n = max(0, int(settings.local_arrow_top_n))

    def run_analysis(
        self,
        payload: TreePayload,
        log_text: Optional[str] = None,
        posterior_path: Optional[Path] = None,
        clade_node_id: Optional[str] = None,
        clade_label: Optional[str] = None,
        top_k: int = 10,
        posterior_limit: int = 50,
        max_workers: Optional[int] = None,
        latest_date: Optional[str] = None,
    ) -> PropagationAnalysisResult:
        focus = self._resolve_focus(payload, clade_node_id=clade_node_id, clade_label=clade_label)
        logger.info(
            "Running propagation analysis",
            extra={
                "focus": focus.description,
                "top_k": top_k,
                "posterior_limit": posterior_limit,
            },
        )

        reference_year_override = self._parse_reference_year_override(latest_date)
        inferred_reference_year = DiscreteAnalysisService._infer_reference_year(payload.nodes)
        effective_reference_year = (
            reference_year_override
            if reference_year_override is not None
            else inferred_reference_year
        )

        extraction = self._extract_continuous_events(
            payload=payload,
            focus=focus,
            reference_year=effective_reference_year,
        )

        workers = max(1, max_workers or self.max_workers)
        posterior_stats, posterior_count = self._summarise_posterior_samples(
            posterior_path,
            limit=max(1, posterior_limit),
            max_workers=workers,
            focus=focus,
            reference_year=effective_reference_year,
        )
        ranked_events = sorted(extraction.aggregates, key=lambda item: item.count, reverse=True)
        max_count = max((event.count for event in ranked_events), default=1) or 1
        ranked_paths = [
            self._make_path(rank, event, max_count, posterior_stats, posterior_count)
            for rank, event in enumerate(ranked_events, start=1)
        ]
        top_overall_paths = ranked_paths[:top_k] if top_k else ranked_paths
        top_local_paths = self._filter_paths_by_route_type(top_overall_paths, "local", top_k)
        top_export_paths = self._select_export_paths(ranked_paths, top_k)
        top_diverse_paths = self._select_diverse_paths(ranked_paths, top_k)
        context_limit = min(len(ranked_paths), max(top_k * 3, 20)) if ranked_paths else 0
        context_paths = self._select_diverse_paths(ranked_paths, context_limit)

        analysis_id = uuid4().hex
        output_dir = self.analysis_dir / analysis_id
        output_dir.mkdir(parents=True, exist_ok=False)
        resolved_locations = extraction.locations
        location_lookup = extraction.location_lookup
        diagnostics = extraction.diagnostics
        branch_trajectories = extraction.branch_trajectories

        self._write_paths_json(
            directory=output_dir,
            top_overall=top_overall_paths,
            top_local=top_local_paths,
            top_export=top_export_paths,
            top_diverse=top_diverse_paths,
            locations=resolved_locations,
            diagnostics=diagnostics,
        )
        self._write_paths_txt(
            directory=output_dir,
            focus=focus,
            top_overall=top_overall_paths,
            top_local=top_local_paths,
            top_export=top_export_paths,
            top_diverse=top_diverse_paths,
        )
        timeline = self._compute_timeline(context_paths or top_overall_paths)
        self._write_geojson(output_dir, top_overall_paths, location_lookup)
        map_outputs = self._write_map_artifacts(output_dir, top_overall_paths, location_lookup)
        publication_outputs, publication_context = self._write_publication_map_artifacts(
            output_dir, top_overall_paths, location_lookup, timeline
        )
        (
            local_overview_outputs,
            local_context,
            local_per_continent,
        ) = self._write_local_overview_artifacts(
            output_dir,
            top_overall_paths,
            location_lookup,
            branch_trajectories,
            timeline,
        )
        summary_text = self._build_readable_summary(
            focus=focus,
            overall_paths=context_paths or top_overall_paths,
            local_paths=top_local_paths,
            export_paths=top_export_paths,
            diverse_paths=top_diverse_paths,
            posterior_samples=posterior_count,
            timeline=timeline,
            diagnostics=diagnostics,
        )
        export_caption, local_caption = self._build_caption_summaries(
            focus=focus,
            export_paths=top_export_paths,
            local_paths=top_local_paths,
            timeline=timeline,
        )
        if summary_text:
            summary_text = "\n".join(
                [
                    summary_text,
                    "",
                    f"Export routes: {export_caption}",
                    f"Local circulation: {local_caption}",
                ]
            )
        else:
            summary_text = f"Export routes: {export_caption}\nLocal circulation: {local_caption}"
        prompt_text = DEFAULT_LLM_PROMPT
        llm_payload = self._build_llm_payload(
            focus=focus,
            top_overall_paths=top_overall_paths,
            top_local_paths=top_local_paths,
            top_export_paths=top_export_paths,
            top_diverse_paths=top_diverse_paths,
            locations=resolved_locations,
            timeline=timeline,
            posterior_samples=posterior_count,
            context_paths=context_paths,
            location_context=self._build_location_context(
                {record.label: record for record in resolved_locations}
            ),
            diagnostics=diagnostics,
        )

        summary_md_path = self._write_summary_markdown(
            directory=output_dir,
            focus=focus,
            timeline=timeline,
            diagnostics=diagnostics,
            publication_settings=publication_context,
            local_settings=local_context,
            export_caption=export_caption,
            local_caption=local_caption,
        )

        local_export_links: dict[str, dict[str, Optional[str]]] = {}
        for continent, files in local_per_continent.items():
            slug = self._slugify_label(continent)
            entry: dict[str, Optional[str]] = {}
            png_path = files.get("png")
            if png_path:
                entry["png"] = f"/api/analysis/propagation/{analysis_id}/map_local_network_{slug}.png"
            svg_path = files.get("svg")
            if svg_path:
                entry["svg"] = f"/api/analysis/propagation/{analysis_id}/map_local_network_{slug}.svg"
            pdf_path = files.get("pdf")
            if pdf_path:
                entry["pdf"] = f"/api/analysis/propagation/{analysis_id}/map_local_network_{slug}.pdf"
            geojson_path = files.get("geojson")
            if geojson_path:
                entry["geojson"] = f"/api/analysis/propagation/{analysis_id}/map_local_network_{slug}.geojson"
            local_export_links[continent] = entry

        exports = PropagationExports(
            paths_json=f"/api/analysis/propagation/{analysis_id}/paths.json",
            paths_txt=f"/api/analysis/propagation/{analysis_id}/paths.txt",
            map_geojson=f"/api/analysis/propagation/{analysis_id}/map.geojson",
            map_png=f"/api/analysis/propagation/{analysis_id}/map.png"
            if map_outputs.get("png")
            else None,
            map_svg=f"/api/analysis/propagation/{analysis_id}/map.svg"
            if map_outputs.get("svg")
            else None,
            map_pdf=f"/api/analysis/propagation/{analysis_id}/map.pdf"
            if map_outputs.get("pdf")
            else None,
            map_publication_png=f"/api/analysis/propagation/{analysis_id}/map_publication.png"
            if publication_outputs.get("png")
            else None,
            map_publication_svg=f"/api/analysis/propagation/{analysis_id}/map_publication.svg"
            if publication_outputs.get("svg")
            else None,
            map_publication_pdf=f"/api/analysis/propagation/{analysis_id}/map_publication.pdf"
            if publication_outputs.get("pdf")
            else None,
            map_publication_geojson=f"/api/analysis/propagation/{analysis_id}/map_publication.geojson"
            if publication_outputs.get("geojson")
            else None,
            map_local_png=f"/api/analysis/propagation/{analysis_id}/map_local_overview.png"
            if local_overview_outputs.get("png")
            else None,
            map_local_svg=f"/api/analysis/propagation/{analysis_id}/map_local_overview.svg"
            if local_overview_outputs.get("svg")
            else None,
            map_local_pdf=f"/api/analysis/propagation/{analysis_id}/map_local_overview.pdf"
            if local_overview_outputs.get("pdf")
            else None,
            summary_md=f"/api/analysis/propagation/{analysis_id}/summary.md"
            if summary_md_path
            else None,
            map_local_exports={k: v for k, v in local_export_links.items() if v},
        )

        return PropagationAnalysisResult(
            analysis_id=analysis_id,
            focus=PropagationFocus(
                type=focus.type,
                node_id=focus.node_id,
                label=focus.label,
                size=focus.size,
                description=focus.description,
            ),
            path_count=len(top_overall_paths),
            summary_text=summary_text,
            llm_prompt=prompt_text,
            llm_payload=llm_payload,
            posterior_samples=posterior_count,
            reference_year=effective_reference_year,
            exports=exports,
            paths=top_overall_paths,
            leading_path=top_overall_paths[0] if top_overall_paths else None,
            top_overall_paths=top_overall_paths,
            top_local_paths=top_local_paths,
            top_export_paths=top_export_paths,
            top_diverse_paths=top_diverse_paths,
            locations=resolved_locations,
            timeline=timeline,
            diagnostics=diagnostics,
        )

    def _resolve_focus(
        self,
        payload: TreePayload,
        clade_node_id: Optional[str],
        clade_label: Optional[str],
    ) -> FocusContext:
        node_lookup = {node.id: node for node in payload.nodes}
        children_map: dict[str, list[str]] = defaultdict(list)
        for edge in payload.edges:
            children_map[edge.parent_id].append(edge.child_id)
        selected_id: Optional[str] = None
        selected_label: Optional[str] = None

        if clade_node_id and clade_node_id in node_lookup:
            selected_id = clade_node_id
        elif clade_label:
            for node in payload.nodes:
                if node.label and node.label.lower() == clade_label.lower():
                    selected_id = node.id
                    selected_label = node.label
                    break
        if selected_id is None:
            all_ids = {node.id for node in payload.nodes}
            description = f"Full MCC tree ({len(all_ids)} nodes)"
            tip_labels = self._collect_tip_labels(children_map, node_lookup, all_ids)
            return FocusContext("full", None, None, len(all_ids), all_ids, description, tip_labels)

        descendants = self._collect_descendants(payload.edges, selected_id)
        size = len(descendants)
        label = selected_label or node_lookup[selected_id].label or selected_id
        description = f"Clade rooted at {label} ({size} nodes)"
        tip_labels = self._collect_tip_labels(children_map, node_lookup, descendants)
        return FocusContext("clade", selected_id, label, size, descendants, description, tip_labels)

    def _parse_reference_year_override(self, latest_date: Optional[str]) -> Optional[float]:
        if not latest_date:
            return None
        parsed = DiscreteAnalysisService._parse_date(latest_date)
        if not parsed:
            try:
                parsed = datetime.fromisoformat(latest_date.strip())
            except (ValueError, AttributeError):
                return None
        year = parsed.year
        start_of_year = datetime(year, 1, 1, tzinfo=parsed.tzinfo)
        delta = parsed - start_of_year
        return year + delta.days / 365.25

    @staticmethod
    def _collect_descendants(edges: Iterable[TreeEdge], root_id: str) -> set[str]:
        children_map: dict[str, list[str]] = defaultdict(list)
        for edge in edges:
            children_map[edge.parent_id].append(edge.child_id)
        result: set[str] = set()
        stack = [root_id]
        while stack:
            node_id = stack.pop()
            if node_id in result:
                continue
            result.add(node_id)
            stack.extend(children_map.get(node_id, []))
        return result

    def _collect_tip_labels(
        self,
        children_map: dict[str, list[str]],
        node_lookup: dict[str, TreeNode],
        allowed_ids: set[str],
    ) -> set[str]:
        labels: set[str] = set()
        for node_id in allowed_ids:
            if children_map.get(node_id):
                continue
            node = node_lookup.get(node_id)
            if not node:
                continue
            normalized = self._normalize_tip_label(node.label)
            if normalized:
                labels.add(normalized)
        return labels

    @staticmethod
    def _normalize_tip_label(label: Optional[str]) -> Optional[str]:
        if not label:
            return None
        text = str(label).strip()
        if not text:
            return None
        return text.lower()

    def _focus_nodes_for_payload(
        self,
        payload: TreePayload,
        focus: FocusContext,
    ) -> set[str]:
        if focus.type == "full" or not focus.tip_labels:
            return {node.id for node in payload.nodes}
        children_map: dict[str, list[str]] = defaultdict(list)
        for edge in payload.edges:
            children_map[edge.parent_id].append(edge.child_id)
        node_lookup = {node.id: node for node in payload.nodes}
        memo: dict[str, set[str]] = {}

        def gather(node_id: str) -> set[str]:
            if node_id in memo:
                return memo[node_id]
            children = children_map.get(node_id, [])
            if not children:
                node = node_lookup.get(node_id)
                normalized = self._normalize_tip_label(node.label if node else None)
                tips = {normalized} if normalized else set()
                memo[node_id] = tips
                return tips
            tips: set[str] = set()
            for child_id in children:
                tips.update(gather(child_id))
            memo[node_id] = tips
            return tips

        allowed: set[str] = set()
        for node in payload.nodes:
            tips = gather(node.id)
            if tips and tips.issubset(focus.tip_labels):
                allowed.add(node.id)
        return allowed if allowed else {node.id for node in payload.nodes}

    def _extract_continuous_events(
        self,
        payload: TreePayload,
        focus: FocusContext,
        reference_year: Optional[float],
    ) -> EventExtractionResult:
        node_lookup = {node.id: node for node in payload.nodes}
        coordinate_map: dict[str, tuple[float, float]] = {}
        candidates: list[LocationCandidateRecord] = []
        for node in payload.nodes:
            coords = self.discrete_service._extract_coordinates(node.traits)
            if not coords:
                continue
            coordinate_map[node.id] = coords
            candidates.append(
                LocationCandidateRecord(
                    label=node.id,
                    latitude=coords[0],
                    longitude=coords[1],
                )
            )
        resolved_records, resolver_diag = self.location_resolver.resolve_many(candidates)
        resolution_map = {record.label: record for record in resolved_records}

        aggregates: dict[tuple[str, str, str, str], PathEventAggregate] = {}
        branch_trajectories: list[BranchTrajectory] = []
        total_branches = 0
        resolved_branches = 0
        parent_ids = {edge.parent_id for edge in payload.edges}
        for edge in payload.edges:
            if edge.parent_id not in focus.node_ids or edge.child_id not in focus.node_ids:
                continue
            total_branches += 1
            parent_coords = coordinate_map.get(edge.parent_id)
            child_coords = coordinate_map.get(edge.child_id)
            parent_resolution = resolution_map.get(edge.parent_id)
            child_resolution = resolution_map.get(edge.child_id)
            if (
                parent_coords is None
                or child_coords is None
                or parent_resolution is None
                or child_resolution is None
            ):
                continue
            src_country = self._safe_location_name(self._country_label(parent_resolution))
            dst_country = self._safe_location_name(self._country_label(child_resolution))
            src_admin0 = self._safe_location_name(parent_resolution.admin0_name or src_country)
            dst_admin0 = self._safe_location_name(child_resolution.admin0_name or dst_country)
            src_admin1 = (
                self._safe_location_name(parent_resolution.admin1_name)
                if parent_resolution.admin1_name
                else None
            )
            dst_admin1 = (
                self._safe_location_name(child_resolution.admin1_name)
                if child_resolution.admin1_name
                else None
            )
            src_continent = self._continent_from_record(parent_resolution) or DEFAULT_CONTINENT
            dst_continent = self._continent_from_record(child_resolution) or DEFAULT_CONTINENT
            src_label = self._path_label(src_country, src_continent)
            dst_label = self._path_label(dst_country, dst_continent)
            key = (src_country, dst_country, src_continent, dst_continent)
            aggregate = aggregates.get(key)
            if aggregate is None:
                aggregate = PathEventAggregate(
                    key=key,
                    src_label=src_label,
                    dst_label=dst_label,
                    src_country=src_country,
                    dst_country=dst_country,
                    src_continent=src_continent,
                    dst_continent=dst_continent,
                )
                aggregates[key] = aggregate
            child = node_lookup.get(edge.child_id)
            if not child:
                continue
            time_stats = self.discrete_service._extract_time_stats(child, reference_year)
            aggregate.add_event(
                time_point=time_stats[0],
                distance_km=self._haversine_km(parent_coords, child_coords),
            )
            branch_trajectories.append(
                BranchTrajectory(
                    parent_id=edge.parent_id,
                    child_id=edge.child_id,
                    src_label=src_label,
                    dst_label=dst_label,
                    src_country=src_country,
                    dst_country=dst_country,
                    src_admin0=src_admin0,
                    dst_admin0=dst_admin0,
                    src_admin1=src_admin1,
                    dst_admin1=dst_admin1,
                    src_continent=src_continent,
                    dst_continent=dst_continent,
                    src_coords=parent_coords,
                    dst_coords=child_coords,
                    time_point=time_stats[0],
                    src_is_tip=edge.parent_id not in parent_ids,
                    dst_is_tip=edge.child_id not in parent_ids,
                )
            )
            resolved_branches += 1

        (
            location_lookup,
            resolved_locations,
            representative_points,
        ) = self._build_location_nodes(
            resolution_map=resolution_map,
            focus_node_ids=focus.node_ids,
        )

        diagnostics = PropagationDiagnostics(
            total_branches=total_branches,
            resolved_branches=resolved_branches,
            skipped_branches=max(total_branches - resolved_branches, 0),
            resolved_rate=(resolved_branches / total_branches) if total_branches else 0.0,
            resolver=resolver_diag,
            representative_points=representative_points,
        )

        return EventExtractionResult(
            aggregates=list(aggregates.values()),
            location_lookup=location_lookup,
            locations=resolved_locations,
            diagnostics=diagnostics,
            branch_trajectories=branch_trajectories,
        )

    def _build_location_nodes(
        self,
        resolution_map: dict[str, LocationResolution],
        focus_node_ids: set[str],
    ) -> tuple[
        dict[str, NodeAggregate],
        list[LocationResolution],
        list[RepresentativePointDiagnostics],
    ]:
        region_stats: dict[str, CoordinateStats] = defaultdict(CoordinateStats)
        country_stats: dict[str, CoordinateStats] = defaultdict(CoordinateStats)
        region_exemplars: dict[str, LocationResolution] = {}
        country_exemplars: dict[str, LocationResolution] = {}

        for node_id in focus_node_ids:
            record = resolution_map.get(node_id)
            if not record or record.latitude is None or record.longitude is None:
                continue
            region_label = self._safe_location_name(
                record.region_name
                or record.admin0_name
                or record.admin1_name
                or record.inferred_name
                or record.label
            )
            region_stats[region_label].add(float(record.latitude), float(record.longitude), 1.0)
            region_exemplars[region_label] = record

            country_label = self._safe_location_name(
                record.admin0_name
                or record.admin1_name
                or record.inferred_name
                or record.label
            )
            country_stats[country_label].add(float(record.latitude), float(record.longitude), 1.0)
            country_exemplars[country_label] = record

        location_lookup: dict[str, NodeAggregate] = {}
        resolved_locations: list[LocationResolution] = []
        diag_entries: list[RepresentativePointDiagnostics] = []

        def _extend_lookup(
            stats_map: dict[str, CoordinateStats],
            exemplars: dict[str, LocationResolution],
            scope: str,
        ) -> None:
            for label, coordinate_stats in stats_map.items():
                exemplar = exemplars[label]
                latitude = coordinate_stats.median_lat()
                longitude = coordinate_stats.median_lon()
                resolved_locations.append(
                    LocationResolution(
                        label=label,
                        latitude=latitude,
                        longitude=longitude,
                        admin0_name=exemplar.admin0_name,
                        admin1_name=exemplar.admin1_name,
                        region_name=exemplar.region_name,
                        source=exemplar.source,
                        inferred_name=exemplar.inferred_name or label,
                        confidence=exemplar.confidence,
                        notes=exemplar.notes,
                        diagnostics=exemplar.diagnostics,
                    )
                )
                location_lookup[label] = NodeAggregate(
                    location=label,
                    ancestral_weight=coordinate_stats.weight_sum,
                    tip_weight=coordinate_stats.weight_sum,
                    latitude=latitude,
                    longitude=longitude,
                )
                lat_min, lat_max = coordinate_stats.lat_range
                lon_min, lon_max = coordinate_stats.lon_range
                diag_entries.append(
                    RepresentativePointDiagnostics(
                        label=label,
                        method="median",
                        scope=scope,
                        sample_count=coordinate_stats.sample_count,
                        latitude_median=latitude,
                        longitude_median=longitude,
                        latitude_min=lat_min,
                        latitude_max=lat_max,
                        longitude_min=lon_min,
                        longitude_max=lon_max,
                    )
                )

        _extend_lookup(region_stats, region_exemplars, scope="region")
        _extend_lookup(country_stats, country_exemplars, scope="country")

        resolved_locations.sort(key=lambda record: record.label)
        diag_entries.sort(key=lambda record: (record.scope, record.label))
        return location_lookup, resolved_locations, diag_entries

    def _summarise_posterior_samples(
        self,
        posterior_path: Optional[Path],
        limit: int,
        max_workers: int,
        focus: FocusContext,
        reference_year: Optional[float],
    ) -> tuple[dict[tuple[str, str, str, str], dict[str, float]], int]:
        if not posterior_path or not posterior_path.exists():
            return ({}, 0)

        payloads: list[TreePayload] = []
        try:
            for payload in iter_posterior_trees(posterior_path, limit=limit):
                payloads.append(payload)
                if len(payloads) >= limit:
                    break
        except Exception as exc:  # pragma: no cover - best effort
            logger.exception("Failed to parse posterior trees: %s", exc)
            return ({}, 0)

        if not payloads:
            return ({}, 0)

        focus_nodes_per_tree: list[set[str]] = []
        for payload in payloads:
            focus_nodes_per_tree.append(self._focus_nodes_for_payload(payload, focus))

        stats_counts: dict[tuple[str, str, str, str], list[int]] = defaultdict(list)
        stats_times: dict[tuple[str, str, str, str], list[float]] = defaultdict(list)
        occurrences: dict[tuple[str, str, str, str], int] = defaultdict(int)
        processed = 0

        for payload, node_ids in zip(payloads, focus_nodes_per_tree):
            derived_focus = FocusContext(
                type=focus.type,
                node_id=focus.node_id,
                label=focus.label,
                size=len(node_ids),
                node_ids=node_ids,
                description=focus.description,
                tip_labels=focus.tip_labels,
            )
            extraction = self._extract_continuous_events(
                payload=payload,
                focus=derived_focus,
                reference_year=reference_year,
            )
            processed += 1
            for event in extraction.aggregates:
                occurrences[event.key] += 1
                stats_counts[event.key].append(event.count)
                if event.time_samples:
                    stats_times[event.key].append(median(event.time_samples))

        if not processed:
            return ({}, 0)

        combined: dict[tuple[str, str, str, str], dict[str, float]] = {}
        for key, samples in stats_counts.items():
            frequency = occurrences.get(key, 0) / processed
            count_median = median(samples)
            count_low, count_high = self.discrete_service._basic_hpd(samples)
            time_samples = stats_times.get(key, [])
            if time_samples:
                time_median = median(time_samples)
                time_low, time_high = self.discrete_service._basic_hpd(time_samples)
            else:
                time_median = time_low = time_high = None
            combined[key] = {
                "posterior_frequency": frequency,
                "posterior_count_median": count_median,
                "posterior_count_low": count_low,
                "posterior_count_high": count_high,
                "posterior_time_median": time_median,
                "posterior_time_low": time_low,
                "posterior_time_high": time_high,
            }
        return combined, processed

    def _select_diverse_paths(
        self,
        paths: list[PropagationPath],
        limit: int,
    ) -> list[PropagationPath]:
        if not paths or limit <= 0:
            return []
        selected: list[PropagationPath] = []
        covered: set[str] = set()
        for path in paths:
            if len(selected) >= limit:
                break
            destination = path.dst_continent or DEFAULT_CONTINENT
            if destination in covered:
                continue
            selected.append(path)
            covered.add(destination)
        if len(selected) >= limit:
            return selected[:limit]
        for path in paths:
            if len(selected) >= limit:
                break
            if path in selected:
                continue
            selected.append(path)
        return selected

    def _select_export_paths(
        self,
        paths: list[PropagationPath],
        limit: int,
    ) -> list[PropagationPath]:
        if not paths or limit <= 0:
            return []
        exports = [path for path in paths if path.route_type == "export"]
        if not exports:
            return []
        return self._select_diverse_paths(exports, limit)

    def _make_path(
        self,
        rank: int,
        event: PathEventAggregate,
        max_count: int,
        posterior_stats: dict[tuple[str, str, str, str], dict[str, float]],
        posterior_sample_count: int,
    ) -> PropagationPath:
        posterior_info = posterior_stats.get(event.key, {})
        posterior_frequency = posterior_info.get("posterior_frequency")
        time_median, time_low, time_high = self._summarise_time_values(event.time_samples)
        distance = median(event.distance_samples) if event.distance_samples else None
        normalized = event.count / max_count if max_count else 0.0
        support_score = normalized
        priority_rank, priority_label, priority_color, support_color = self._classify_priority(
            rank, support_score
        )
        description = self._describe_path(
            event=event,
            count=event.count,
            time_median=time_median,
            time_low=time_low,
            time_high=time_high,
            distance=distance,
            posterior_info=posterior_info,
            posterior_sample_count=posterior_sample_count,
        )
        narrative = self._path_narrative(
            rank=rank,
            event=event,
            support_score=support_score,
            time_median=time_median,
            count=event.count,
        )
        route_type = self._classify_route_type(event.src_continent, event.dst_continent)
        return PropagationPath(
            rank=rank,
            src=event.src_label,
            dst=event.dst_label,
            weight=float(event.count),
            normalized_weight=normalized,
            support_score=support_score,
            priority_rank=priority_rank,
            priority_label=priority_label,
            count=event.count,
            src_country=event.src_country,
            dst_country=event.dst_country,
            src_continent=event.src_continent,
            dst_continent=event.dst_continent,
            route_type=route_type,
            posterior_frequency=posterior_frequency,
            posterior_event_frequency=posterior_frequency,
            posterior_count_median=posterior_info.get("posterior_count_median"),
            posterior_count_low=posterior_info.get("posterior_count_low"),
            posterior_count_high=posterior_info.get("posterior_count_high"),
            posterior_time_median=posterior_info.get("posterior_time_median"),
            posterior_time_low=posterior_info.get("posterior_time_low"),
            posterior_time_high=posterior_info.get("posterior_time_high"),
            time_median=time_median,
            time_hpd_low=time_low,
            time_hpd_high=time_high,
            time_low=time_low,
            time_high=time_high,
            distance_km=distance,
            color=priority_color,
            support_color=support_color,
            description=description,
            narrative=narrative,
        )

    def _path_narrative(
        self,
        rank: int,
        event: PathEventAggregate,
        support_score: float,
        time_median: Optional[float],
        count: int,
    ) -> str:
        friendly_support = f"support {support_score:.2f}, {count} events"
        if time_median is not None:
            timing = f"around {time_median:.1f}"
        else:
            timing = "timing uncertain"
        return f"#{rank}: {event.src_label} → {event.dst_label} ({friendly_support}, {timing})."

    def _describe_path(
        self,
        event: PathEventAggregate,
        count: int,
        time_median: Optional[float],
        time_low: Optional[float],
        time_high: Optional[float],
        distance: Optional[float],
        posterior_info: dict[str, float],
        posterior_sample_count: int,
    ) -> str:
        support_bits = [f"count={count}"]
        posterior_frequency = posterior_info.get("posterior_frequency")
        if posterior_frequency is not None and posterior_sample_count:
            support_bits.append(f"posterior {posterior_frequency:.2f} ({posterior_sample_count} trees)")
        timing = "unknown timing"
        if time_median is not None:
            timing = f"median {time_median:.1f}"
            if time_low is not None and time_high is not None:
                timing += f" (95% {time_low:.1f}–{time_high:.1f})"
        if distance is not None:
            support_bits.append(f"distance {distance:.1f} km")
        return f"{event.src_label} → {event.dst_label} ({', '.join(support_bits)}; {timing})"

    def _summarise_time_values(
        self, values: list[float]
    ) -> tuple[Optional[float], Optional[float], Optional[float]]:
        if not values:
            return (None, None, None)
        low, high = self.discrete_service._basic_hpd(values)
        return (median(values), low, high)

    def _classify_priority(
        self, rank: int, score: float
    ) -> tuple[int, str, str, str]:
        normalized = min(max(score, 0.0), 1.0)
        gradient_color = self._support_gradient_color(normalized)
        if rank == 1:
            band = PRIORITY_BANDS[0]
            return (1, band["label"], band["color"], gradient_color)
        for idx, band in enumerate(PRIORITY_BANDS, start=1):
            if normalized >= band["threshold"]:
                return (idx, band["label"], band["color"], gradient_color)
        fallback_rank = len(PRIORITY_BANDS) + 1
        return (
            fallback_rank,
            PRIORITY_FALLBACK["label"],
            PRIORITY_FALLBACK["color"],
            gradient_color,
        )

    def _support_gradient_color(self, score: float) -> str:
        clamped = min(max(score, 0.0), 1.0)
        rgba = self.color_map(clamped)
        return mcolors.to_hex(rgba, keep_alpha=False)

    @staticmethod
    def _build_location_context(
        location_map: dict[str, LocationResolution],
    ) -> dict[str, dict[str, object]]:
        context: dict[str, dict[str, object]] = {}
        for label, record in location_map.items():
            context[label] = {
                "admin0_name": record.admin0_name,
                "admin1_name": record.admin1_name,
                "region_name": record.region_name,
                # Backwards-compatible aliases retained for downstream consumers.
                "country": record.admin0_name,
                "region": record.region_name,
                "admin": record.admin1_name,
                "latitude": record.latitude,
                "longitude": record.longitude,
                "confidence": record.confidence,
                "inferred_name": record.inferred_name,
                "notes": record.notes,
                "source": record.source,
                "diagnostics": record.diagnostics.dict(),
            }
        return context

    @staticmethod
    def _country_label(record: Optional[LocationResolution]) -> Optional[str]:
        if not record:
            return None
        return (
            record.region_name
            or record.admin0_name
            or record.admin1_name
            or record.inferred_name
            or record.label
        )

    @staticmethod
    def _classify_route_type(
        src_continent: Optional[str], dst_continent: Optional[str]
    ) -> str:
        if src_continent and dst_continent and src_continent == dst_continent:
            return "local"
        if src_continent and dst_continent and src_continent != dst_continent:
            return "export"
        return "local"

    def _build_local_groups(self, local_paths: list[PropagationPath]) -> list[LocalGroup]:
        if not local_paths:
            return []
        continent_labels = set(CANONICAL_CONTINENT_LABELS.values())
        groups: dict[str, str] = {}
        for path in local_paths:
            if path.src == path.dst and path.src and path.src not in continent_labels:
                groups[path.src] = "label"
                continue
            key = path.src_continent or DEFAULT_CONTINENT
            if key:
                groups[key] = "continent"
        return [LocalGroup(label=label, mode=mode) for label, mode in sorted(groups.items())]

    def _local_label(self, traj: BranchTrajectory, admin_level: int) -> tuple[str, str]:
        if admin_level >= 1:
            src = traj.src_admin1 or traj.src_admin0 or traj.src_country or traj.src_label
            dst = traj.dst_admin1 or traj.dst_admin0 or traj.dst_country or traj.dst_label
        else:
            src = traj.src_admin0 or traj.src_country or traj.src_label
            dst = traj.dst_admin0 or traj.dst_country or traj.dst_label
        return self._safe_location_name(src), self._safe_location_name(dst)

    def _build_local_network(
        self,
        trajectories: list[BranchTrajectory],
        admin_level: int,
        min_local_count: int,
        max_nodes: int,
    ) -> tuple[list[LocalNetworkNode], list[LocalNetworkEdge]]:
        if not trajectories:
            return ([], [])
        has_admin1 = any(traj.src_admin1 or traj.dst_admin1 for traj in trajectories)
        effective_level = 1 if admin_level >= 1 and has_admin1 else 0
        edge_counts: dict[tuple[str, str], int] = defaultdict(int)
        edge_times: dict[tuple[str, str], list[float]] = defaultdict(list)
        node_counts: dict[str, int] = defaultdict(int)
        node_lats: dict[str, list[float]] = defaultdict(list)
        node_lons: dict[str, list[float]] = defaultdict(list)
        node_times: dict[str, list[float]] = defaultdict(list)

        for traj in trajectories:
            src_label, dst_label = self._local_label(traj, effective_level)
            if not src_label or not dst_label:
                continue
            if src_label == dst_label:
                continue
            edge_key = (src_label, dst_label)
            edge_counts[edge_key] += 1
            if traj.time_point is not None:
                edge_times[edge_key].append(traj.time_point)
                node_times[dst_label].append(traj.time_point)
            node_counts[src_label] += 1
            node_counts[dst_label] += 1
            node_lats[src_label].append(traj.src_coords[0])
            node_lons[src_label].append(traj.src_coords[1])
            node_lats[dst_label].append(traj.dst_coords[0])
            node_lons[dst_label].append(traj.dst_coords[1])

        if not node_counts:
            return ([], [])

        sorted_nodes = sorted(node_counts.items(), key=lambda item: item[1], reverse=True)
        keep_labels = {label for label, _ in sorted_nodes[:max_nodes]}

        nodes: list[LocalNetworkNode] = []
        for label in keep_labels:
            lats = node_lats.get(label, [])
            lons = node_lons.get(label, [])
            if not lats or not lons:
                continue
            lat = median(lats)
            lon = median(lons)
            times = node_times.get(label, [])
            time_median = median(times) if times else None
            nodes.append(
                LocalNetworkNode(
                    label=label,
                    latitude=float(lat),
                    longitude=float(lon),
                    count=int(node_counts.get(label, 0)),
                    time_median=time_median,
                    tip_count=0,
                    internal_count=0,
                )
            )

        node_lookup = {node.label: node for node in nodes}
        edges: list[LocalNetworkEdge] = []
        for (src, dst), count in edge_counts.items():
            if src not in node_lookup or dst not in node_lookup:
                continue
            times = edge_times.get((src, dst), [])
            time_median = median(times) if times else None
            edges.append(
                LocalNetworkEdge(
                    src=src,
                    dst=dst,
                    count=int(count),
                    time_median=time_median,
                    is_minor=count < min_local_count,
                )
            )
        return nodes, edges

    def _build_local_circulation_summary(
        self,
        trajectories: list[BranchTrajectory],
        admin_level: int,
        max_nodes: int,
    ) -> tuple[list[LocalNetworkNode], list[LocalNetworkEdge]]:
        if not trajectories:
            return ([], [])
        edge_counts: dict[tuple[str, str], int] = defaultdict(int)
        edge_times: dict[tuple[str, str], list[float]] = defaultdict(list)
        node_counts: dict[str, int] = defaultdict(int)
        node_lats: dict[str, list[float]] = defaultdict(list)
        node_lons: dict[str, list[float]] = defaultdict(list)
        node_times: dict[str, list[float]] = defaultdict(list)
        tip_counts: dict[str, int] = defaultdict(int)
        internal_counts: dict[str, int] = defaultdict(int)

        for traj in trajectories:
            src_label, dst_label = self._local_label(traj, admin_level)
            if not src_label or not dst_label:
                continue
            edge_key = (src_label, dst_label)
            edge_counts[edge_key] += 1
            if traj.time_point is not None:
                edge_times[edge_key].append(traj.time_point)
                node_times[dst_label].append(traj.time_point)
            node_counts[src_label] += 1
            node_counts[dst_label] += 1
            node_lats[src_label].append(traj.src_coords[0])
            node_lons[src_label].append(traj.src_coords[1])
            node_lats[dst_label].append(traj.dst_coords[0])
            node_lons[dst_label].append(traj.dst_coords[1])
            if traj.src_is_tip:
                tip_counts[src_label] += 1
            else:
                internal_counts[src_label] += 1
            if traj.dst_is_tip:
                tip_counts[dst_label] += 1
            else:
                internal_counts[dst_label] += 1

        sorted_nodes = sorted(node_counts.items(), key=lambda item: item[1], reverse=True)
        keep_labels = {label for label, _ in sorted_nodes[:max_nodes]}

        nodes: list[LocalNetworkNode] = []
        for label in keep_labels:
            lats = node_lats.get(label, [])
            lons = node_lons.get(label, [])
            if not lats or not lons:
                continue
            lat = median(lats)
            lon = median(lons)
            times = node_times.get(label, [])
            time_median = median(times) if times else None
            nodes.append(
                LocalNetworkNode(
                    label=label,
                    latitude=float(lat),
                    longitude=float(lon),
                    count=int(node_counts.get(label, 0)),
                    time_median=time_median,
                    tip_count=int(tip_counts.get(label, 0)),
                    internal_count=int(internal_counts.get(label, 0)),
                )
            )

        node_lookup = {node.label: node for node in nodes}
        edges: list[LocalNetworkEdge] = []
        for (src, dst), count in edge_counts.items():
            if src not in node_lookup or dst not in node_lookup:
                continue
            times = edge_times.get((src, dst), [])
            time_median = median(times) if times else None
            edges.append(
                LocalNetworkEdge(
                    src=src,
                    dst=dst,
                    count=int(count),
                    time_median=time_median,
                    is_minor=False,
                )
            )
        return nodes, edges

    @staticmethod
    def _filter_local_trajectories(
        trajectories: list[BranchTrajectory], group: LocalGroup
    ) -> list[BranchTrajectory]:
        if group.mode == "label":
            return [
                traj
                for traj in trajectories
                if traj.src_label == group.label and traj.dst_label == group.label
            ]
        return [
            traj
            for traj in trajectories
            if traj.src_continent == group.label and traj.dst_continent == group.label
        ]

    def _resolve_time_color(
        self,
        timeline: Optional[PropagationTimeline],
        grouped_networks: list[tuple[LocalGroup, list[LocalNetworkNode], list[LocalNetworkEdge]]],
    ) -> tuple[Optional[mcolors.Normalize], Optional[mcolors.Colormap]]:
        times: list[float] = []
        for _, nodes, edges in grouped_networks:
            times.extend([node.time_median for node in nodes if node.time_median is not None])
            times.extend([edge.time_median for edge in edges if edge.time_median is not None])
        if timeline and timeline.min_time is not None and timeline.max_time is not None:
            vmin = timeline.min_time
            vmax = timeline.max_time
        elif times:
            vmin = min(times)
            vmax = max(times)
        else:
            return None, None
        if vmin == vmax:
            vmax = vmin + 1.0
        return mcolors.Normalize(vmin=vmin, vmax=vmax), cm.get_cmap(PUBLICATION_CMAP_NAME)

    @staticmethod
    def _resolve_time_color_value(
        value: Optional[float],
        norm: Optional[mcolors.Normalize],
        cmap: Optional[mcolors.Colormap],
        fallback: str = "#94a3b8",
    ) -> str:
        if value is None or norm is None or cmap is None:
            return fallback
        rgba = cmap(norm(value))
        return mcolors.to_hex(rgba, keep_alpha=False)

    @staticmethod
    def _build_linewidth_legend_handles(counts: list[int]) -> list[Line2D]:
        if not counts:
            return []
        max_count = max(counts) or 1
        values = {
            max_count,
            max(int(round(max_count * 0.6)), 1),
            max(int(round(max_count * 0.3)), 1),
        }
        handles: list[Line2D] = []
        for value in sorted(values, reverse=True):
            label = "1 event" if value == 1 else f"{value} events"
            handles.append(Line2D([0], [0], color="#0f172a", linewidth=0.6 + 3.0 * (value / max_count), label=label))
        return handles

    @staticmethod
    def _build_nodesize_legend_handles(counts: list[int]) -> list[Line2D]:
        if not counts:
            return []
        max_count = max(counts) or 1
        values = {
            max_count,
            max(int(round(max_count * 0.6)), 1),
            max(int(round(max_count * 0.3)), 1),
        }
        handles: list[Line2D] = []
        for value in sorted(values, reverse=True):
            size = 6 + 12 * (value / max_count)
            label = "1 sample" if value == 1 else f"{value} samples"
            handles.append(Line2D([0], [0], marker="o", color="none", markerfacecolor="#64748b",
                                  markeredgecolor="#ffffff", markersize=size, label=label))
        return handles

    def _write_local_network_geojson(
        self,
        directory: Path,
        slug: str,
        nodes: list[LocalNetworkNode],
        edges: list[LocalNetworkEdge],
    ) -> Optional[Path]:
        features: list[dict[str, object]] = []
        for node in nodes:
            features.append(
                {
                    "type": "Feature",
                    "geometry": {"type": "Point", "coordinates": [node.longitude, node.latitude]},
                    "properties": {
                        "label": node.label,
                        "count": node.count,
                        "time_median": node.time_median,
                        "feature_type": "node",
                    },
                }
            )
        node_lookup = {node.label: node for node in nodes}
        for edge in edges:
            src_node = node_lookup.get(edge.src)
            dst_node = node_lookup.get(edge.dst)
            if not src_node or not dst_node:
                continue
            features.append(
                {
                    "type": "Feature",
                    "geometry": {
                        "type": "LineString",
                        "coordinates": [
                            [src_node.longitude, src_node.latitude],
                            [dst_node.longitude, dst_node.latitude],
                        ],
                    },
                    "properties": {
                        "src": edge.src,
                        "dst": edge.dst,
                        "count": edge.count,
                        "time_median": edge.time_median,
                        "is_minor": edge.is_minor,
                        "feature_type": "edge",
                    },
                }
            )
        if not features:
            return None
        payload = {"type": "FeatureCollection", "features": features}
        target = directory / f"map_local_network_{slug}.geojson"
        target.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        return target

    def _continent_from_record(
        self, record: Optional[LocationResolution]
    ) -> Optional[str]:
        if not record:
            return None
        region = self._normalize_continent_label(record.region_name)
        if region:
            return region
        country = (record.admin0_name or record.admin1_name or "").strip().lower()
        if country:
            return COUNTRY_CONTINENT_HINTS.get(country)
        return None

    @staticmethod
    def _normalize_continent_label(value: Optional[str]) -> Optional[str]:
        if not value:
            return None
        key = value.strip().lower()
        resolved = CANONICAL_CONTINENT_LABELS.get(key)
        if resolved:
            return resolved
        capitalized = value.strip().title()
        if capitalized in CANONICAL_CONTINENT_LABELS.values():
            return capitalized
        return None

    @staticmethod
    def _safe_location_name(value: Optional[str], fallback: str = "Unknown") -> str:
        if not value:
            value = fallback
        text = str(value).strip()
        if not text:
            text = fallback
        cleaned = text.replace("+", "").replace("-", "", 1).replace(".", "", 1)
        if cleaned.isdigit():
            return f"loc_{text}"
        return text

    def _path_label(self, country: Optional[str], continent: Optional[str]) -> str:
        if country and country != "Unknown":
            return self._safe_location_name(country)
        return self._safe_location_name(continent or DEFAULT_CONTINENT, DEFAULT_CONTINENT)

    @staticmethod
    def _haversine_km(
        start: Optional[tuple[float, float]], end: Optional[tuple[float, float]]
    ) -> Optional[float]:
        if not start or not end:
            return None
        lat1, lon1 = start
        lat2, lon2 = end
        phi1 = math.radians(lat1)
        phi2 = math.radians(lat2)
        dphi = math.radians(lat2 - lat1)
        dlambda = math.radians(lon2 - lon1)
        a = math.sin(dphi / 2) ** 2 + math.cos(phi1) * math.cos(phi2) * math.sin(dlambda / 2) ** 2
        c = 2 * math.atan2(math.sqrt(a), math.sqrt(1 - a))
        return 6371.0 * c

    @staticmethod
    def _filter_paths_by_route_type(
        paths: list[PropagationPath], route_type: str, limit: int
    ) -> list[PropagationPath]:
        if not paths:
            return []
        filtered = [path for path in paths if path.route_type == route_type]
        if limit and limit > 0:
            return filtered[:limit]
        return filtered

    @staticmethod
    def _compute_timeline(paths: list[PropagationPath]) -> Optional[PropagationTimeline]:
        times = [path.time_median for path in paths if path.time_median is not None]
        if not times:
            return None
        return PropagationTimeline(min_time=min(times), max_time=max(times))

    def _build_readable_summary(
        self,
        focus: FocusContext,
        overall_paths: list[PropagationPath],
        local_paths: list[PropagationPath],
        export_paths: list[PropagationPath],
        diverse_paths: list[PropagationPath],
        posterior_samples: int,
        timeline: Optional[PropagationTimeline],
        diagnostics: Optional[PropagationDiagnostics],
    ) -> str:
        if not overall_paths:
            return f"No well-supported transitions were detected within {focus.description}."

        header = [f"Focus: {focus.description}."]
        if posterior_samples:
            header.append(f"Posterior samples scanned: {posterior_samples}.")
        if timeline and timeline.min_time is not None and timeline.max_time is not None:
            header.append(
                f"Inferred spread spans {timeline.min_time:.1f} – {timeline.max_time:.1f}."
            )
        summary_lines = [" ".join(header)]

        summary_lines.append("Overall highlights:")
        summary_lines.extend(self._format_overall_highlights(overall_paths))

        summary_lines.append("Local spread (same-continent):")
        summary_lines.extend(
            self._format_route_section(
                local_paths,
                fallback="- No confident local routes detected.",
            )
        )

        summary_lines.append("Export spread (cross-continent):")
        summary_lines.extend(
            self._format_route_section(
                export_paths,
                fallback="- No cross-continent exports detected.",
            )
        )

        summary_lines.append("Diverse destination coverage:")
        summary_lines.extend(
            self._format_route_section(
                diverse_paths,
                fallback="- No additional diverse destinations recovered.",
            )
        )

        if len(overall_paths) > 3:
            summary_lines.append(
                f"- {len(overall_paths)} total transitions retained in the tables below."
            )

        if diagnostics:
            summary_lines.append(
                f"- Diagnostics: resolved {diagnostics.resolved_branches}/{diagnostics.total_branches} branches"
                f" ({diagnostics.resolved_rate:.1%}); skipped {diagnostics.skipped_branches}."
            )
            if diagnostics.resolver:
                summary_lines.append(
                    f"- Resolver: {diagnostics.resolver.resolved_count} mapped,"
                    f" {diagnostics.resolver.unresolved_count} unresolved"
                    f" ({', '.join(diagnostics.resolver.unresolved_examples) if diagnostics.resolver.unresolved_examples else 'no samples'})."
                )

        return "\n".join(summary_lines)

    def _format_overall_highlights(self, paths: list[PropagationPath]) -> list[str]:
        highlights: list[PropagationPath] = []
        seen_destinations: set[str] = set()
        for path in paths:
            if path.dst not in seen_destinations:
                highlights.append(path)
                seen_destinations.add(path.dst)
            if len(highlights) >= 3:
                break
        if len(highlights) < 3:
            for path in paths:
                if path in highlights:
                    continue
                highlights.append(path)
                if len(highlights) >= 3:
                    break
        return [f"- {path.narrative or path.description}" for path in highlights]

    def _format_route_section(
        self,
        paths: list[PropagationPath],
        fallback: str,
        limit: int = 3,
    ) -> list[str]:
        if not paths:
            return [fallback]
        lines = []
        for path in paths[:limit]:
            descriptor = path.narrative or path.description or f"{path.src} → {path.dst}"
            tag = "local" if path.route_type == "local" else "export"
            lines.append(f"- ({tag}) {descriptor}")
        return lines

    def _build_caption_summaries(
        self,
        focus: FocusContext,
        export_paths: list[PropagationPath],
        local_paths: list[PropagationPath],
        timeline: Optional[PropagationTimeline],
    ) -> tuple[str, str]:
        export_total = sum(path.count for path in export_paths)
        time_range: Optional[str]
        if timeline and timeline.min_time is not None and timeline.max_time is not None:
            time_range = f"{timeline.min_time:.1f}–{timeline.max_time:.1f}"
        else:
            time_range = None

        if export_paths:
            strongest = export_paths[0]
            runners = ", ".join(
                f"{path.src}→{path.dst} ({path.count} events)"
                for path in export_paths[1:3]
            )
            export_parts = [
                f"Export routes from {focus.description} capture {export_total} resolved transitions",
            ]
            if time_range:
                export_parts.append(f"across {time_range} CE")
            export_sentence = " ".join(export_parts) + "."
            detail_sentence = (
                f"Strongest flow: {strongest.src}→{strongest.dst} ({strongest.count} events around "
                f"{strongest.time_median:.1f} CE)."
            )
            extras = f"Additional links: {runners}." if runners else ""
            export_caption = " ".join(filter(None, [export_sentence, detail_sentence, extras])).strip()
        else:
            export_caption = "No cross-continent routes met the publication threshold."

        local_caption_parts: list[str] = []
        local_by_continent: dict[str, list[PropagationPath]] = defaultdict(list)
        for path in local_paths:
            key = path.src_continent or path.dst_continent or DEFAULT_CONTINENT
            local_by_continent[key].append(path)
        if not local_by_continent:
            local_caption = "Local circulation was not detected within the analysed focus."
        else:
            for continent, routes in sorted(local_by_continent.items()):
                total = sum(path.count for path in routes)
                strongest = routes[0]
                local_caption_parts.append(
                    f"{continent}: {total} intra-region events led by {strongest.src}→{strongest.dst}"
                    f" ({strongest.count} events)."
                )
            local_caption = " ".join(local_caption_parts)

        return export_caption, local_caption

    def _build_llm_payload(
        self,
        focus: FocusContext,
        top_overall_paths: list[PropagationPath],
        top_local_paths: list[PropagationPath],
        top_export_paths: list[PropagationPath],
        top_diverse_paths: list[PropagationPath],
        locations: list[LocationResolution],
        timeline: Optional[PropagationTimeline],
        posterior_samples: int,
        context_paths: Optional[list[PropagationPath]] = None,
        location_context: Optional[dict[str, dict[str, object]]] = None,
        diagnostics: Optional[PropagationDiagnostics] = None,
    ) -> dict[str, object]:
        payload_overall = [path.dict() for path in top_overall_paths]
        payload_locations = [location.dict() for location in locations]
        payload: dict[str, object] = {
            "focus": focus.description,
            "posterior_samples": posterior_samples,
            "paths": payload_overall,
            "top_overall_paths": payload_overall,
            "top_local_paths": [path.dict() for path in top_local_paths],
            "top_export_paths": [path.dict() for path in top_export_paths],
            "top_diverse_paths": [path.dict() for path in top_diverse_paths],
            "locations": payload_locations,
        }
        if top_overall_paths:
            payload["leading_path"] = top_overall_paths[0].dict()
        if timeline:
            payload["timeline"] = timeline.dict()
        if context_paths:
            payload["context_paths"] = [path.dict() for path in context_paths]
        if location_context:
            payload["location_context"] = location_context
        if diagnostics:
            payload["diagnostics"] = diagnostics.dict()
        return payload

    def _write_paths_json(
        self,
        directory: Path,
        top_overall: list[PropagationPath],
        top_local: list[PropagationPath],
        top_export: list[PropagationPath],
        top_diverse: list[PropagationPath],
        locations: list[LocationResolution],
        diagnostics: Optional[PropagationDiagnostics],
    ) -> None:
        payload = {
            "paths": [path.dict() for path in top_overall],
            "top_overall_paths": [path.dict() for path in top_overall],
            "top_local_paths": [path.dict() for path in top_local],
            "top_export_paths": [path.dict() for path in top_export],
            "top_diverse_paths": [path.dict() for path in top_diverse],
            "locations": [loc.dict() for loc in locations],
        }
        if top_overall:
            payload["leading_path"] = top_overall[0].dict()
        if diagnostics:
            payload["diagnostics"] = diagnostics.dict()
        (directory / "paths.json").write_text(
            json.dumps(payload, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )

    def _write_paths_txt(
        self,
        directory: Path,
        focus: FocusContext,
        top_overall: list[PropagationPath],
        top_local: list[PropagationPath],
        top_export: list[PropagationPath],
        top_diverse: list[PropagationPath],
    ) -> None:
        lines = [f"Propagation focus: {focus.description}", ""]
        if top_overall:
            leader = top_overall[0]
            leader_support = f"{leader.support_score:.2f}" if leader.support_score is not None else ""
            leader_posterior = (
                f"{leader.posterior_event_frequency:.2f}"
                if leader.posterior_event_frequency is not None
                else ""
            )
            leader_distance = (
                f"{leader.distance_km:.1f}" if leader.distance_km is not None else ""
            )
            leader_time = f"{leader.time_median:.2f}" if leader.time_median is not None else ""
            leader_low = f"{leader.time_low:.2f}" if leader.time_low is not None else ""
            leader_high = f"{leader.time_high:.2f}" if leader.time_high is not None else ""
            lines.extend(
                [
                    "Leading path (ranked by support)",
                    "Path\tPriority\tSupport\tPosterior\tCount\tTimeMedian\tTimeLow\tTimeHigh\tDistance(km)",
                    (
                        f"{leader.src}→{leader.dst}\t{leader.priority_label}\t"
                        f"{leader_support}\t{leader_posterior}\t{leader.count}\t"
                        f"{leader_time}\t{leader_low}\t{leader_high}\t{leader_distance}"
                    ),
                    "",
                ]
            )
        sections = [
            ("Top Overall Paths", top_overall),
            ("Top Local Paths (same-continent)", top_local),
            ("Top Export Paths (cross-continent)", top_export),
            ("Top Diverse Paths (coverage-aware)", top_diverse),
        ]
        for title, entries in sections:
            lines.append(title)
            if not entries:
                lines.append("None available.")
                lines.append("")
                continue
            lines.append(
                "Rank\tPath\tType\tPriority\tSupport\tPosterior\tCount\tTimeMedian\tTimeLow\tTimeHigh\tDistance(km)\tDescription"
            )
            for path in entries:
                description = path.narrative or path.description or ""
                distance = f"{path.distance_km:.1f}" if path.distance_km is not None else ""
                time_median = f"{path.time_median:.2f}" if path.time_median is not None else ""
                time_low = f"{path.time_low:.2f}" if path.time_low is not None else ""
                time_high = f"{path.time_high:.2f}" if path.time_high is not None else ""
                support = f"{path.support_score:.2f}" if path.support_score is not None else ""
                posterior = (
                    f"{path.posterior_event_frequency:.2f}"
                    if path.posterior_event_frequency is not None
                    else ""
                )
                priority = path.priority_label or f"Rank {path.priority_rank}"
                lines.append(
                    f"{path.rank}\t{path.src}→{path.dst}\t{path.route_type}\t{priority}\t{support}\t{posterior}\t"
                    f"{path.count}\t{time_median}\t{time_low}\t{time_high}\t{distance}\t{description}"
                )
            lines.append("")
        (directory / "paths.txt").write_text("\n".join(lines), encoding="utf-8")

    def _write_summary_markdown(
        self,
        directory: Path,
        focus: FocusContext,
        timeline: Optional[PropagationTimeline],
        diagnostics: Optional[PropagationDiagnostics],
        publication_settings: dict[str, object],
        local_settings: dict[str, object],
        export_caption: str,
        local_caption: str,
    ) -> Optional[Path]:
        lines = ["# Propagation Summary", ""]
        lines.append(f"- Focus: {focus.description}")
        if timeline and timeline.min_time is not None and timeline.max_time is not None:
            lines.append(f"- Timeline: {timeline.min_time:.2f} – {timeline.max_time:.2f}")
        if diagnostics:
            lines.append(
                f"- Resolver success: {diagnostics.resolved_branches}/{diagnostics.total_branches} branches"
                f" ({diagnostics.resolved_rate:.1%})"
            )
        lines.append("")

        lines.append("## Publication map settings")
        if publication_settings:
            for key, value in publication_settings.items():
                if isinstance(value, bool):
                    rendered = "true" if value else "false"
                else:
                    rendered = str(value)
                lines.append(f"- {key}: {rendered}")
        else:
            lines.append("- publication_mode: false")
        if local_settings:
            for key, value in local_settings.items():
                rendered = ", ".join(value) if isinstance(value, list) else str(value)
                lines.append(f"- {key}: {rendered}")
        else:
            lines.append("- local_maps: not generated")
        lines.append("")

        reps = diagnostics.representative_points if diagnostics else []
        if reps:
            lines.append("## Representative points")
            lines.append("| Label | Scope | Method | Samples | Lat (median) | Lon (median) | Lat range | Lon range |")
            lines.append("| --- | --- | --- | ---: | ---: | ---: | ---: | ---: |")
            for entry in reps:
                lat_med = f"{entry.latitude_median:.2f}" if entry.latitude_median is not None else ""
                lon_med = f"{entry.longitude_median:.2f}" if entry.longitude_median is not None else ""
                if entry.latitude_min is not None and entry.latitude_max is not None:
                    lat_range = f"{entry.latitude_min:.2f} – {entry.latitude_max:.2f}"
                else:
                    lat_range = ""
                if entry.longitude_min is not None and entry.longitude_max is not None:
                    lon_range = f"{entry.longitude_min:.2f} – {entry.longitude_max:.2f}"
                else:
                    lon_range = ""
                lines.append(
                    f"| {entry.label} | {entry.scope} | {entry.method} | {entry.sample_count} | {lat_med} | {lon_med} | {lat_range} | {lon_range} |"
                )
            lines.append("")

        lines.append("## Caption-ready summaries")
        lines.append("### Export routes")
        lines.append(export_caption or "No export caption available.")
        lines.append("")
        lines.append("### Local circulation")
        lines.append(local_caption or "No local circulation detected.")
        lines.append("")

        target = directory / "summary.md"
        target.write_text("\n".join(lines), encoding="utf-8")
        return target

    def _write_geojson(
        self,
        directory: Path,
        paths: list[PropagationPath],
        location_lookup: dict[str, NodeAggregate],
    ) -> None:
        features = []
        for location, node in location_lookup.items():
            if node.latitude is None or node.longitude is None:
                continue
            features.append(
                {
                    "type": "Feature",
                    "geometry": {
                        "type": "Point",
                        "coordinates": [node.longitude, node.latitude],
                    },
                    "properties": {
                        "location": location,
                        "ancestral_weight": node.ancestral_weight,
                        "tip_weight": node.tip_weight,
                    },
                }
            )
        for path in paths:
            src_node = location_lookup.get(path.src)
            dst_node = location_lookup.get(path.dst)
            if not src_node or not dst_node:
                continue
            if src_node.latitude is None or src_node.longitude is None:
                continue
            if dst_node.latitude is None or dst_node.longitude is None:
                continue
            features.append(
                {
                    "type": "Feature",
                    "geometry": {
                        "type": "LineString",
                        "coordinates": [
                            [src_node.longitude, src_node.latitude],
                            [dst_node.longitude, dst_node.latitude],
                        ],
                    },
                    "properties": {
                        "src": path.src,
                        "dst": path.dst,
                        "count": path.count,
                        "weight": path.weight,
                        "support_score": path.support_score,
                        "priority_rank": path.priority_rank,
                        "priority_label": path.priority_label,
                        "priority_color": path.color,
                        "support_color": path.support_color,
                        "posterior_frequency": path.posterior_event_frequency,
                        "route_type": path.route_type,
                        "src_country": path.src_country,
                        "dst_country": path.dst_country,
                        "src_continent": path.src_continent or DEFAULT_CONTINENT,
                        "dst_continent": path.dst_continent or DEFAULT_CONTINENT,
                        "time_median": path.time_median,
                        "time_low": path.time_low,
                        "time_high": path.time_high,
                        "distance_km": path.distance_km,
                        "color": path.color,
                    },
                }
            )
        (directory / "map.geojson").write_text(
            json.dumps({"type": "FeatureCollection", "features": features}, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )

    def _write_publication_geojson(
        self,
        directory: Path,
        export_paths: list[PropagationPath],
        location_lookup: dict[str, NodeAggregate],
    ) -> Optional[Path]:
        if not export_paths:
            return None
        features = []
        has_lines = False
        for path in export_paths:
            src_node = location_lookup.get(path.src)
            dst_node = location_lookup.get(path.dst)
            if not src_node or not dst_node:
                continue
            if None in (src_node.latitude, src_node.longitude, dst_node.latitude, dst_node.longitude):
                continue
            coords = self._great_circle_coordinates(
                (src_node.latitude, src_node.longitude),
                (dst_node.latitude, dst_node.longitude),
            )
            segments = self._split_dateline_segments(coords)
            segments = [segment for segment in segments if len(segment) >= 2]
            if not segments:
                continue
            if len(segments) == 1:
                geometry = {"type": "LineString", "coordinates": segments[0]}
            else:
                geometry = {"type": "MultiLineString", "coordinates": segments}
            features.append(
                {
                    "type": "Feature",
                    "geometry": geometry,
                    "properties": {
                        "src": path.src,
                        "dst": path.dst,
                        "count": path.count,
                        "support_score": path.support_score,
                        "time_median": path.time_median,
                        "priority": path.priority_label,
                        "route_type": path.route_type,
                    },
                }
            )
        if not features:
            return None
        payload = {"type": "FeatureCollection", "features": features}
        target = directory / "map_publication.geojson"
        target.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        return target

    def _write_publication_map_artifacts(
        self,
        directory: Path,
        paths: list[PropagationPath],
        location_lookup: dict[str, NodeAggregate],
        timeline: Optional[PropagationTimeline],
    ) -> tuple[dict[str, Path], dict[str, object]]:
        export_paths = [path for path in paths if path.route_type == "export"]
        if not export_paths:
            return ({}, {"publication_mode": False})
        max_count = max((path.count for path in export_paths), default=0)
        min_count_for_world = 1 if max_count <= 3 else max(1, int(max_count * 0.05))
        filtered_paths = [path for path in export_paths if path.count >= min_count_for_world]
        if not filtered_paths:
            filtered_paths = export_paths

        fig = self._build_publication_map_figure(filtered_paths, location_lookup, timeline)
        if fig is None:
            return ({}, {})
        outputs = self._save_figure_outputs(fig, directory, stem="map_publication", dpi=300)
        geojson_path = self._write_publication_geojson(directory, filtered_paths, location_lookup)
        if geojson_path:
            outputs["geojson"] = geojson_path
        times = [path.time_median for path in filtered_paths if path.time_median is not None]
        time_range = None
        if times:
            if timeline and timeline.min_time is not None and timeline.max_time is not None:
                time_range = (float(timeline.min_time), float(timeline.max_time))
            else:
                time_range = (float(min(times)), float(max(times)))
        metadata = {
            "publication_mode": True,
            "min_count_for_world": min_count_for_world,
            "line_width_mapping": "0.6 + 3.4 * (count / max_count)",
            "time_color_enabled": any(path.time_median is not None for path in filtered_paths),
            "time_colormap": PUBLICATION_CMAP_NAME,
            "time_range": time_range,
            "projection": PUBLICATION_PROJECTION,
            "coordinate_method": "median lat/lon per label",
        }
        return outputs, metadata

    def _write_local_overview_artifacts(
        self,
        directory: Path,
        paths: list[PropagationPath],
        location_lookup: dict[str, NodeAggregate],
        branch_trajectories: list[BranchTrajectory],
        timeline: Optional[PropagationTimeline],
    ) -> tuple[dict[str, Path], dict[str, object], dict[str, dict[str, Path]]]:
        local_paths = [path for path in paths if path.route_type == "local"]
        if not local_paths or not branch_trajectories:
            return ({}, {"continents": []}, {})
        has_admin1 = any(traj.src_admin1 or traj.dst_admin1 for traj in branch_trajectories)
        effective_admin_level = 1 if self.local_admin_level >= 1 and has_admin1 else 0
        groups = self._build_local_groups(local_paths)
        if not groups:
            return ({}, {"continents": []}, {})
        grouped_networks: list[tuple[LocalGroup, list[LocalNetworkNode], list[LocalNetworkEdge]]] = []
        for group in groups:
            items = self._filter_local_trajectories(branch_trajectories, group)
            if not items:
                continue
            nodes, edges = self._build_local_circulation_summary(
                items,
                admin_level=effective_admin_level,
                max_nodes=self.local_max_nodes,
            )
            if not nodes:
                continue
            grouped_networks.append((group, nodes, edges))
        if not grouped_networks:
            return ({}, {"continents": []}, {})
        time_norm, _ = self._resolve_time_color(timeline, grouped_networks)
        time_color_enabled = time_norm is not None
        time_range = None
        if time_norm is not None:
            time_range = (float(time_norm.vmin), float(time_norm.vmax))
        fig, group_labels = self._build_local_overview_figure(
            grouped_networks,
            timeline=timeline,
        )
        if fig is None:
            return ({}, {}, {})
        outputs = self._save_figure_outputs(fig, directory, stem="map_local_overview", dpi=300)
        per_continent_outputs: dict[str, dict[str, Path]] = {}
        for group, nodes, edges in grouped_networks:
            source_items = self._filter_local_trajectories(branch_trajectories, group)
            circ_nodes, circ_edges = self._build_local_circulation_summary(
                source_items,
                admin_level=effective_admin_level,
                max_nodes=self.local_max_nodes,
            )
            single_fig = self._build_local_circulation_figure(
                group,
                circ_nodes,
                circ_edges,
                timeline=timeline,
            )
            if single_fig is None:
                continue
            slug = self._slugify_label(group.label)
            per_continent_outputs[group.label] = self._save_figure_outputs(
                single_fig,
                directory,
                stem=f"map_local_network_{slug}",
                dpi=300,
            )
            geojson_path = self._write_local_network_geojson(directory, slug, nodes, edges)
            if geojson_path:
                per_continent_outputs[group.label]["geojson"] = geojson_path
        metadata = {
            "continents": group_labels,
            "line_width_mapping": "0.6 + 3.0 * (count / max_count)",
            "coordinate_method": "aggregated median coordinates",
            "description": "Aggregated local network (nodes + directed flows)",
            "local_admin_level": effective_admin_level,
            "min_local_count": self.min_local_count,
            "max_nodes": self.local_max_nodes,
            "label_top_n": self.local_label_top_n,
            "arrow_top_n": self.local_arrow_top_n,
            "time_color_enabled": time_color_enabled,
            "time_colormap": PUBLICATION_CMAP_NAME if time_color_enabled else None,
            "time_range": time_range,
            "per_continent_files": sorted(per_continent_outputs.keys()),
        }
        return outputs, metadata, per_continent_outputs

    def _write_map_artifacts(
        self,
        directory: Path,
        paths: list[PropagationPath],
        location_lookup: dict[str, NodeAggregate],
    ) -> dict[str, Path]:
        if not paths:
            return {}
        fig = self._build_map_figure(paths, location_lookup)
        if fig is None:
            return {}
        return self._save_figure_outputs(fig, directory, stem="map", dpi=200)

    def _save_figure_outputs(
        self,
        fig: matplotlib.figure.Figure,
        directory: Path,
        stem: str,
        dpi: int = 200,
    ) -> dict[str, Path]:
        outputs: dict[str, Path] = {}
        try:
            png_path = directory / f"{stem}.png"
            fig.savefig(png_path, bbox_inches="tight", pad_inches=0.2, dpi=dpi)
            outputs["png"] = png_path

            svg_path = directory / f"{stem}.svg"
            fig.savefig(svg_path, bbox_inches="tight", pad_inches=0.2)
            outputs["svg"] = svg_path

            pdf_path = directory / f"{stem}.pdf"
            fig.savefig(pdf_path, bbox_inches="tight", pad_inches=0.2)
            outputs["pdf"] = pdf_path
        finally:
            plt.close(fig)
        return outputs

    def _build_map_figure(
        self,
        paths: list[PropagationPath],
        location_lookup: dict[str, NodeAggregate],
    ) -> Optional[matplotlib.figure.Figure]:
        if not paths:
            return None
        world = self._load_world_background()
        fig, ax = plt.subplots(figsize=(10, 5), dpi=200)
        world.plot(ax=ax, color="#f8fafc", edgecolor="#cbd5f5", linewidth=0.4)
        ax.set_axis_off()
        for label, node in location_lookup.items():
            if node.latitude is None or node.longitude is None:
                continue
            magnitude = max(node.tip_weight, node.ancestral_weight, 1.0)
            size = 25 + 15 * math.log10(magnitude + 1)
            ax.scatter(
                node.longitude,
                node.latitude,
                s=size,
                facecolor="#ffffff",
                edgecolor="#0f172a",
                linewidth=0.6,
                alpha=0.9,
                zorder=5,
            )
            ax.text(
                node.longitude + 0.8,
                node.latitude + 0.5,
                label,
                fontsize=5.5,
                color="#0f172a",
                alpha=0.85,
                zorder=6,
            )
        for path in paths:
            src_node = location_lookup.get(path.src)
            dst_node = location_lookup.get(path.dst)
            if not src_node or not dst_node:
                continue
            if src_node.latitude is None or src_node.longitude is None:
                continue
            if dst_node.latitude is None or dst_node.longitude is None:
                continue
            lw = 0.5 + 3 * path.normalized_weight
            ax.annotate(
                "",
                xy=(dst_node.longitude, dst_node.latitude),
                xytext=(src_node.longitude, src_node.latitude),
                arrowprops=dict(
                    arrowstyle="-|>",
                    color=path.color,
                    lw=lw,
                    alpha=0.85,
                    mutation_scale=10 + (25 * path.normalized_weight),
                ),
            )
        ax.set_xlim(-180, 180)
        ax.set_ylim(-90, 90)
        return fig

    def _build_publication_map_figure(
        self,
        export_paths: list[PropagationPath],
        location_lookup: dict[str, NodeAggregate],
        timeline: Optional[PropagationTimeline],
    ) -> Optional[matplotlib.figure.Figure]:
        if not export_paths:
            return None
        import geopandas as gpd

        world = self._load_world_background()
        world_proj = world.to_crs(PUBLICATION_PROJECTION)
        fig, ax = plt.subplots(figsize=(11, 6), dpi=300)
        world_proj.plot(ax=ax, color="#f8fafc", edgecolor="#cbd5f5", linewidth=0.3)
        ax.set_axis_off()

        max_count = max((path.count for path in export_paths), default=1) or 1
        linewidth = lambda count: 0.6 + 3.4 * (count / max_count)
        times = [path.time_median for path in export_paths if path.time_median is not None]
        has_time = bool(times)
        time_norm = None
        cmap = None
        if has_time:
            if timeline and timeline.min_time is not None and timeline.max_time is not None:
                vmin = timeline.min_time
                vmax = timeline.max_time
            else:
                vmin = min(times)
                vmax = max(times)
            if vmin == vmax:
                vmax = vmin + 1.0
            time_norm = mcolors.Normalize(vmin=vmin, vmax=vmax)
            cmap = cm.get_cmap(PUBLICATION_CMAP_NAME)

        pairings: dict[tuple[str, str], list[PropagationPath]] = defaultdict(list)
        for path in export_paths:
            key = tuple(sorted((path.src, path.dst)))
            pairings[key].append(path)

        bias_lookup: dict[int, float] = {}
        for key, items in pairings.items():
            if len(items) <= 1:
                continue
            sorted_items = sorted(items, key=lambda p: (p.src, p.dst, p.rank))
            span = len(sorted_items)
            for idx, path in enumerate(sorted_items):
                center = (span - 1) / 2
                bias_lookup[id(path)] = (idx - center) * 2.5

        for path in export_paths:
            src_node = location_lookup.get(path.src)
            dst_node = location_lookup.get(path.dst)
            if not src_node or not dst_node:
                continue
            if None in (src_node.latitude, src_node.longitude, dst_node.latitude, dst_node.longitude):
                continue
            coords = self._great_circle_coordinates(
                (src_node.latitude, src_node.longitude),
                (dst_node.latitude, dst_node.longitude),
                segments=80,
            )
            if len(coords) < 2:
                continue
            bias = bias_lookup.get(id(path), 0.0)
            if bias:
                biased = self._apply_latitudinal_bias(coords, bias)
            else:
                biased = coords
            segments = self._split_dateline_segments(biased)
            if not segments:
                continue
            color = path.color
            if has_time and path.time_median is not None and cmap and time_norm:
                rgba = cmap(time_norm(path.time_median))
                color = mcolors.to_hex(rgba, keep_alpha=False)
            style_lw = linewidth(path.count)
            last_segment_xy = None
            for segment in segments:
                if len(segment) < 2:
                    continue
                geom = LineString([(lon, lat) for lon, lat in segment])
                projected = gpd.GeoSeries([geom], crs="EPSG:4326").to_crs(PUBLICATION_PROJECTION)[0]
                xs, ys = projected.xy
                ax.plot(xs, ys, color=color, linewidth=style_lw, alpha=0.93, solid_capstyle="round")
                last_segment_xy = (xs, ys)
                has_lines = True
            if last_segment_xy and len(last_segment_xy[0]) >= 2:
                xs, ys = last_segment_xy
                arrow_style = dict(
                    arrowstyle="-|>",
                    lw=style_lw,
                    color=color,
                    mutation_scale=9 + (style_lw * 6),
                    shrinkA=0,
                    shrinkB=0,
                )
                ax.annotate("", xy=(xs[-1], ys[-1]), xytext=(xs[-2], ys[-2]), arrowprops=arrow_style)

        if not has_lines:
            plt.close(fig)
            return None

        # Annotate key continents when possible
        highlight_labels = [
            "North America",
            "South America",
            "Europe",
            "Africa",
            "Asia",
            "Oceania",
        ]
        span_x = world_proj.total_bounds[2] - world_proj.total_bounds[0]
        offset = span_x * 0.01
        for label in highlight_labels:
            node = location_lookup.get(label)
            if not node or node.latitude is None or node.longitude is None:
                continue
            point = gpd.GeoSeries(
                [Point(node.longitude, node.latitude)], crs="EPSG:4326"
            ).to_crs(PUBLICATION_PROJECTION)[0]
            ax.scatter(point.x, point.y, s=25, color="#0f172a", edgecolor="#ffffff", linewidth=0.8, zorder=5)
            ax.text(
                point.x + offset,
                point.y + offset,
                label,
                fontsize=8,
                color="#0f172a",
                weight="bold",
                alpha=0.85,
            )

        # Axis bounds and guides
        x_min, y_min, x_max, y_max = world_proj.total_bounds
        ax.set_xlim(x_min, x_max)
        clip_points = gpd.GeoSeries(
            [Point(0, -60), Point(0, 85)], crs="EPSG:4326"
        ).to_crs(PUBLICATION_PROJECTION)
        ax.set_ylim(clip_points.iloc[0].y, clip_points.iloc[1].y)

        # Line width legend
        sample_values = {
            max_count,
            max(int(round(max_count * 0.6)), 1),
            max(int(round(max_count * 0.3)), 1),
        }
        handles = []
        for value in sorted(sample_values, reverse=True):
            label = "1 event" if value == 1 else f"{value} events"
            handles.append(
                Line2D(
                    [0],
                    [0],
                    color="#0f172a",
                    linewidth=linewidth(value),
                    label=label,
                )
            )
        legend = ax.legend(
            handles=handles,
            title="Line width = events",
            loc="lower left",
            frameon=False,
        )
        legend._legend_box.align = "left"

        if has_time and cmap and time_norm:
            sm = cm.ScalarMappable(norm=time_norm, cmap=cmap)
            sm.set_array([])
            cbar = fig.colorbar(sm, ax=ax, orientation="horizontal", fraction=0.046, pad=0.04)
            cbar.set_label("Median calendar year")

        ax.set_title("Export routes", pad=12, fontsize=13, weight="bold")
        return fig

    def _build_local_overview_figure(
        self,
        grouped_networks: list[tuple[LocalGroup, list[LocalNetworkNode], list[LocalNetworkEdge]]],
        timeline: Optional[PropagationTimeline],
    ) -> tuple[Optional[matplotlib.figure.Figure], list[str]]:
        if not grouped_networks:
            return (None, [])
        cols = 2
        rows = math.ceil(len(grouped_networks) / cols)
        fig, axes = plt.subplots(rows, cols, figsize=(9, 4 * rows), dpi=250)
        axes_iter = axes.flat if hasattr(axes, "flat") else (axes if isinstance(axes, (list, tuple)) else [axes])
        axes_list = list(axes_iter)
        world = self._load_local_background()

        time_norm, cmap = self._resolve_time_color(timeline, grouped_networks)
        for axis, (group, nodes, edges) in zip(axes_list, grouped_networks):
            axis.set_title(group.label, fontsize=11, loc="left", pad=4)
            axis.set_facecolor("#f8fafc")
            axis.grid(False)
            axis.set_xticks([])
            axis.set_yticks([])
            world.plot(ax=axis, color="#f8fafc", edgecolor="#cbd5f5", linewidth=0.4)

            extent_lons: list[float] = []
            extent_lats: list[float] = []
            max_edge = max((edge.count for edge in edges), default=1) or 1
            max_node = max((node.count for node in nodes), default=1) or 1

            node_lookup = {node.label: node for node in nodes}
            sorted_edges = sorted(edges, key=lambda edge: edge.count, reverse=True)
            arrow_edges = {id(edge) for edge in sorted_edges[: self.local_arrow_top_n]}
            for edge in sorted_edges:
                src_node = node_lookup.get(edge.src)
                dst_node = node_lookup.get(edge.dst)
                if not src_node or not dst_node:
                    continue
                coords = self._great_circle_coordinates(
                    (src_node.latitude, src_node.longitude),
                    (dst_node.latitude, dst_node.longitude),
                    segments=32,
                )
                segments = self._split_dateline_segments(coords)
                color = self._resolve_time_color_value(edge.time_median, time_norm, cmap)
                ratio = min(edge.count / max_edge, 1.0)
                linewidth = 0.6 + 3.0 * ratio
                alpha = 0.15 if edge.is_minor else (0.35 + 0.5 * ratio)
                for segment in segments:
                    lons = [lon for lon, _ in segment]
                    lats = [lat for _, lat in segment]
                    extent_lons.extend(lons)
                    extent_lats.extend(lats)
                    axis.plot(
                        lons,
                        lats,
                        color=color,
                        linewidth=linewidth,
                        alpha=alpha,
                        solid_capstyle="round",
                    )
                if id(edge) in arrow_edges and segments:
                    last = segments[-1]
                    if len(last) >= 2:
                        axis.annotate(
                            "",
                            xy=(last[-1][0], last[-1][1]),
                            xytext=(last[-2][0], last[-2][1]),
                            arrowprops=dict(
                                arrowstyle="-|>",
                                lw=linewidth,
                                color=color,
                                mutation_scale=9 + (linewidth * 5),
                                shrinkA=0,
                                shrinkB=0,
                                alpha=alpha + 0.1,
                            ),
                        )

            label_nodes = sorted(nodes, key=lambda node: node.count, reverse=True)[: self.local_label_top_n]
            for node in nodes:
                extent_lons.append(node.longitude)
                extent_lats.append(node.latitude)
                ratio = min(node.count / max_node, 1.0)
                size = 18 + 70 * ratio
                color = self._resolve_time_color_value(node.time_median, time_norm, cmap, fallback="#64748b")
                axis.scatter(
                    [node.longitude],
                    [node.latitude],
                    s=size,
                    color=color,
                    edgecolor="#ffffff",
                    linewidth=0.8,
                    alpha=0.9,
                    zorder=5,
                )
            for node in label_nodes:
                axis.text(
                    node.longitude + 0.5,
                    node.latitude + 0.4,
                    node.label,
                    fontsize=7,
                    color="#0f172a",
                    alpha=0.85,
                    zorder=6,
                )

            if extent_lons and extent_lats:
                min_lon = min(extent_lons)
                max_lon = max(extent_lons)
                min_lat = min(extent_lats)
                max_lat = max(extent_lats)
                lon_margin = max(5.0, (max_lon - min_lon) * 0.2)
                lat_margin = max(3.0, (max_lat - min_lat) * 0.2)
                bounds = self._square_bounds(
                    min_lon - lon_margin,
                    max_lon + lon_margin,
                    min_lat - lat_margin,
                    max_lat + lat_margin,
                )
                axis.set_xlim(bounds[0], bounds[1])
                axis.set_ylim(bounds[2], bounds[3])
            else:
                axis.set_xlim(-180, 180)
                axis.set_ylim(-60, 85)

        # Remove unused axes
        for axis in axes_list[len(grouped_networks):]:
            axis.remove()

        line_handles = self._build_linewidth_legend_handles(
            [edge.count for _, _, edges in grouped_networks for edge in edges]
        )
        node_handles = self._build_nodesize_legend_handles(
            [node.count for _, nodes, _ in grouped_networks for node in nodes]
        )
        fig.legend(
            handles=[*line_handles, *node_handles],
            title="Line width = events, node size = samples",
            loc="lower center",
            ncol=min(3, len(line_handles) + len(node_handles)),
            frameon=False,
        )
        if time_norm and cmap:
            sm = cm.ScalarMappable(norm=time_norm, cmap=cmap)
            sm.set_array([])
            colorbar_axes = [axis for axis in axes_list if axis.figure is fig]
            if colorbar_axes:
                cbar = fig.colorbar(
                    sm,
                    ax=colorbar_axes,
                    orientation="horizontal",
                    fraction=0.05,
                    pad=0.05,
                )
                cbar.set_label("Median calendar year")
        fig.suptitle("Local circulation (network view)", fontsize=14, weight="bold")
        fig.tight_layout(rect=(0, 0.05, 1, 0.97))
        return fig, [group.label for group, _, _ in grouped_networks]

    def _build_local_single_group_figure(
        self,
        group: LocalGroup,
        nodes: list[LocalNetworkNode],
        edges: list[LocalNetworkEdge],
        timeline: Optional[PropagationTimeline],
    ) -> Optional[matplotlib.figure.Figure]:
        if not nodes:
            return None
        world = self._load_local_background()
        fig = plt.figure(figsize=(6.2, 6.9), dpi=300)
        gs = fig.add_gridspec(3, 1, height_ratios=[1.0, 0.12, 0.18], hspace=0.12)
        ax = fig.add_subplot(gs[0])
        legend_ax = fig.add_subplot(gs[1])
        legend_ax.axis("off")
        cbar_ax = fig.add_subplot(gs[2])
        cbar_ax.axis("off")
        world.plot(ax=ax, color="#f8fafc", edgecolor="#cbd5f5", linewidth=0.4)
        ax.set_title(f"Local circulation: {group.label}", loc="left", fontsize=12, pad=8)
        ax.set_facecolor("#f8fafc")
        ax.set_xticks([])
        ax.set_yticks([])
        ax.set_aspect("equal", adjustable="box")
        subset_extents_lons: list[float] = []
        subset_extents_lats: list[float] = []
        max_edge = max((edge.count for edge in edges), default=1) or 1
        max_node = max((node.count for node in nodes), default=1) or 1
        time_norm, cmap = self._resolve_time_color(timeline, [(group, nodes, edges)])

        sorted_edges = sorted(edges, key=lambda edge: edge.count, reverse=True)
        arrow_edges = {id(edge) for edge in sorted_edges[: self.local_arrow_top_n]}
        node_lookup = {node.label: node for node in nodes}
        for edge in sorted_edges:
            src_node = node_lookup.get(edge.src)
            dst_node = node_lookup.get(edge.dst)
            if not src_node or not dst_node:
                continue
            coords = self._great_circle_coordinates(
                (src_node.latitude, src_node.longitude),
                (dst_node.latitude, dst_node.longitude),
                segments=48,
            )
            segments = self._split_dateline_segments(coords)
            color = self._resolve_time_color_value(edge.time_median, time_norm, cmap)
            ratio = min(edge.count / max_edge, 1.0)
            linewidth = 0.6 + 3.0 * ratio
            alpha = 0.15 if edge.is_minor else (0.35 + 0.5 * ratio)
            for segment in segments:
                lons = [lon for lon, _ in segment]
                lats = [lat for _, lat in segment]
                subset_extents_lons.extend(lons)
                subset_extents_lats.extend(lats)
                ax.plot(
                    lons,
                    lats,
                    color=color,
                    linewidth=linewidth,
                    alpha=alpha,
                    solid_capstyle="round",
                )
            if id(edge) in arrow_edges and segments:
                last = segments[-1]
                if len(last) >= 2:
                    ax.annotate(
                        "",
                        xy=(last[-1][0], last[-1][1]),
                        xytext=(last[-2][0], last[-2][1]),
                        arrowprops=dict(
                            arrowstyle="-|>",
                            lw=linewidth,
                            color=color,
                            mutation_scale=9 + (linewidth * 5),
                            shrinkA=0,
                            shrinkB=0,
                            alpha=alpha + 0.1,
                        ),
                    )

        label_nodes = sorted(nodes, key=lambda node: node.count, reverse=True)[: self.local_label_top_n]
        for node in nodes:
            subset_extents_lons.append(node.longitude)
            subset_extents_lats.append(node.latitude)
            ratio = min(node.count / max_node, 1.0)
            size = 22 + 80 * ratio
            color = self._resolve_time_color_value(node.time_median, time_norm, cmap, fallback="#64748b")
            ax.scatter(
                [node.longitude],
                [node.latitude],
                s=size,
                color=color,
                edgecolor="#ffffff",
                linewidth=0.8,
                alpha=0.95,
                zorder=5,
            )
        for node in label_nodes:
            ax.text(
                node.longitude + 0.5,
                node.latitude + 0.4,
                node.label,
                fontsize=7.5,
                color="#0f172a",
                alpha=0.85,
                zorder=6,
            )

        if subset_extents_lons and subset_extents_lats:
            min_lon = min(subset_extents_lons)
            max_lon = max(subset_extents_lons)
            min_lat = min(subset_extents_lats)
            max_lat = max(subset_extents_lats)
            lon_margin = max(5.0, (max_lon - min_lon) * 0.2)
            lat_margin = max(3.0, (max_lat - min_lat) * 0.2)
            bounds = self._square_bounds(
                min_lon - lon_margin,
                max_lon + lon_margin,
                min_lat - lat_margin,
                max_lat + lat_margin,
            )
            ax.set_xlim(bounds[0], bounds[1])
            ax.set_ylim(bounds[2], bounds[3])
        else:
            ax.set_xlim(-30, 30)
            ax.set_ylim(-30, 30)
        line_handles = self._build_linewidth_legend_handles([edge.count for edge in edges])
        node_handles = self._build_nodesize_legend_handles([node.count for node in nodes])
        if line_handles or node_handles:
            legend = legend_ax.legend(
                handles=[*line_handles, *node_handles],
                title="Line width = events, node size = samples",
                loc="center",
                frameon=False,
                ncol=2,
            )
            legend._legend_box.align = "left"
        if time_norm and cmap:
            sm = cm.ScalarMappable(norm=time_norm, cmap=cmap)
            sm.set_array([])
            cbar = fig.colorbar(sm, cax=cbar_ax, orientation="horizontal")
            cbar.set_label("Median calendar year")
        fig.tight_layout()
        return fig

    def _build_local_circulation_figure(
        self,
        group: LocalGroup,
        nodes: list[LocalNetworkNode],
        edges: list[LocalNetworkEdge],
        timeline: Optional[PropagationTimeline],
    ) -> Optional[matplotlib.figure.Figure]:
        if not nodes or not edges:
            return None
        world = self._load_local_background()
        fig = plt.figure(figsize=(6.6, 7.2), dpi=400)
        gs = fig.add_gridspec(3, 1, height_ratios=[1.0, 0.12, 0.18], hspace=0.12)
        ax = fig.add_subplot(gs[0])
        legend_ax = fig.add_subplot(gs[1])
        legend_ax.axis("off")
        cbar_ax = fig.add_subplot(gs[2])
        cbar_ax.axis("off")
        world.plot(ax=ax, color="#f8fafc", edgecolor="#b6c8ff", linewidth=0.5)
        ax.set_title(f"Local circulation: {group.label}", loc="left", fontsize=12, pad=8)
        ax.set_facecolor("#f8fafc")
        ax.set_xticks([])
        ax.set_yticks([])
        ax.set_aspect("equal", adjustable="box")

        time_norm, cmap = self._resolve_time_color(timeline, [(group, nodes, edges)])
        node_lookup = {node.label: node for node in nodes}
        extent_lons: list[float] = []
        extent_lats: list[float] = []
        max_edge = max((edge.count for edge in edges), default=1) or 1
        max_node = max((node.count for node in nodes), default=1) or 1

        sorted_edges = sorted(edges, key=lambda edge: edge.count, reverse=True)
        for edge in sorted_edges:
            src_node = node_lookup.get(edge.src)
            dst_node = node_lookup.get(edge.dst)
            if not src_node or not dst_node:
                continue
            coords = self._great_circle_coordinates(
                (src_node.latitude, src_node.longitude),
                (dst_node.latitude, dst_node.longitude),
                segments=40,
            )
            segments = self._split_dateline_segments(coords)
            color = self._resolve_time_color_value(edge.time_median, time_norm, cmap, fallback="#94a3b8")
            ratio = min(edge.count / max_edge, 1.0)
            linewidth = 0.7 + 2.8 * ratio
            alpha = 0.4 + 0.45 * ratio
            for segment in segments:
                lons = [lon for lon, _ in segment]
                lats = [lat for _, lat in segment]
                extent_lons.extend(lons)
                extent_lats.extend(lats)
                ax.plot(
                    lons,
                    lats,
                    color=color,
                    linewidth=linewidth,
                    alpha=alpha,
                    solid_capstyle="round",
                )

        label_nodes = sorted(nodes, key=lambda node: node.count, reverse=True)[: self.local_label_top_n]
        for node in nodes:
            extent_lons.append(node.longitude)
            extent_lats.append(node.latitude)
            ratio = min(node.count / max_node, 1.0)
            size = 26 + 90 * ratio
            fill_color = self._resolve_time_color_value(node.time_median, time_norm, cmap, fallback="#64748b")
            if node.tip_count > 0:
                ax.scatter(
                    [node.longitude],
                    [node.latitude],
                    s=size,
                    color=fill_color,
                    edgecolor="#ffffff",
                    linewidth=0.9,
                    alpha=0.95,
                    zorder=5,
                )
            if node.internal_count > 0:
                circle = plt.Circle(
                    (node.longitude, node.latitude),
                    radius=(size ** 0.5) / 12,
                    fill=False,
                    linestyle="--",
                    linewidth=1.0,
                    edgecolor="#0f172a",
                    alpha=0.6,
                    zorder=6,
                )
                ax.add_patch(circle)
        for node in label_nodes:
            ax.text(
                node.longitude + 0.6,
                node.latitude + 0.4,
                node.label,
                fontsize=7.5,
                color="#0f172a",
                alpha=0.85,
                zorder=7,
            )

        if extent_lons and extent_lats:
            min_lon = min(extent_lons)
            max_lon = max(extent_lons)
            min_lat = min(extent_lats)
            max_lat = max(extent_lats)
            lon_margin = max(5.0, (max_lon - min_lon) * 0.2)
            lat_margin = max(3.0, (max_lat - min_lat) * 0.2)
            bounds = self._square_bounds(
                min_lon - lon_margin,
                max_lon + lon_margin,
                min_lat - lat_margin,
                max_lat + lat_margin,
            )
            ax.set_xlim(bounds[0], bounds[1])
            ax.set_ylim(bounds[2], bounds[3])

        line_handles = self._build_linewidth_legend_handles([edge.count for edge in edges])
        node_handles = self._build_nodesize_legend_handles([node.count for node in nodes])
        tip_handle = Line2D([0], [0], marker="o", color="none", markerfacecolor="#94a3b8",
                            markeredgecolor="#ffffff", markersize=7, label="Tip")
        ancestor_handle = Line2D([0], [0], marker="o", color="#0f172a", linestyle="--",
                                 markerfacecolor="none", markersize=7, label="Inferred ancestor")
        if line_handles or node_handles:
            legend = legend_ax.legend(
                handles=[*line_handles, *node_handles, tip_handle, ancestor_handle],
                title="Line width = events, node size = samples",
                loc="center",
                frameon=False,
                ncol=2,
            )
            legend._legend_box.align = "left"
        if time_norm and cmap:
            sm = cm.ScalarMappable(norm=time_norm, cmap=cmap)
            sm.set_array([])
            cbar = fig.colorbar(sm, cax=cbar_ax, orientation="horizontal")
            cbar.set_label("Median calendar year")
        fig.tight_layout()
        return fig

    def _load_world_background(self):
        if self.world_background is None:
            import geopandas as gpd

            dataset = gpd.datasets.get_path("naturalearth_lowres")
            self.world_background = gpd.read_file(dataset).to_crs("EPSG:4326")
        return self.world_background

    def _load_local_background(self):
        if self.local_background is not None:
            return self.local_background
        admin1_dataset = getattr(self.location_resolver, "_admin1_dataset", None)
        if admin1_dataset is not None and getattr(admin1_dataset, "frame", None) is not None:
            self.local_background = admin1_dataset.frame.to_crs("EPSG:4326")
            return self.local_background
        self.local_background = self._load_world_background()
        return self.local_background

    @staticmethod
    def _square_bounds(
        min_lon: float, max_lon: float, min_lat: float, max_lat: float
    ) -> tuple[float, float, float, float]:
        span_lon = max(max_lon - min_lon, 1e-6)
        span_lat = max(max_lat - min_lat, 1e-6)
        span = max(span_lon, span_lat)
        cx = (min_lon + max_lon) / 2
        cy = (min_lat + max_lat) / 2
        half = span / 2
        return (cx - half, cx + half, cy - half, cy + half)

    def _great_circle_coordinates(
        self,
        start: tuple[float, float],
        end: tuple[float, float],
        segments: int = 64,
    ) -> list[list[float]]:
        lat1, lon1 = map(math.radians, start)
        lat2, lon2 = map(math.radians, end)
        x1 = math.cos(lat1) * math.cos(lon1)
        y1 = math.cos(lat1) * math.sin(lon1)
        z1 = math.sin(lat1)
        x2 = math.cos(lat2) * math.cos(lon2)
        y2 = math.cos(lat2) * math.sin(lon2)
        z2 = math.sin(lat2)
        dot = max(min(x1 * x2 + y1 * y2 + z1 * z2, 1.0), -1.0)
        angle = math.acos(dot)
        if angle == 0:
            return [[math.degrees(lon1), math.degrees(lat1)], [math.degrees(lon2), math.degrees(lat2)]]
        coords: list[list[float]] = []
        for step in range(segments + 1):
            t = step / segments
            sin_total = math.sin(angle)
            factor_a = math.sin((1 - t) * angle) / sin_total
            factor_b = math.sin(t * angle) / sin_total
            x = factor_a * x1 + factor_b * x2
            y = factor_a * y1 + factor_b * y2
            z = factor_a * z1 + factor_b * z2
            norm = math.sqrt(x * x + y * y + z * z) or 1.0
            x /= norm
            y /= norm
            z /= norm
            lat = math.degrees(math.asin(z))
            lon = math.degrees(math.atan2(y, x))
            coords.append([lon, lat])
        return coords

    @staticmethod
    def _unwrap_longitudes(coords: list[list[float]]) -> list[list[float]]:
        if not coords:
            return coords
        unwrapped: list[list[float]] = [coords[0][:]]
        prev_lon = coords[0][0]
        for lon, lat in coords[1:]:
            adj_lon = lon
            while adj_lon - prev_lon > 180:
                adj_lon -= 360
            while adj_lon - prev_lon < -180:
                adj_lon += 360
            unwrapped.append([adj_lon, lat])
            prev_lon = adj_lon
        return unwrapped

    @staticmethod
    def _split_dateline_segments(coords: list[list[float]]) -> list[list[list[float]]]:
        if not coords:
            return []
        segments: list[list[list[float]]] = [[coords[0][:]]]
        prev_lon = coords[0][0]
        for lon, lat in coords[1:]:
            if abs(lon - prev_lon) > 180:
                segments.append([[lon, lat]])
            else:
                segments[-1].append([lon, lat])
            prev_lon = lon
        return segments

    @staticmethod
    def _apply_latitudinal_bias(coords: list[list[float]], bias: float) -> list[list[float]]:
        if not coords:
            return []
        adjusted: list[list[float]] = []
        total = max(len(coords) - 1, 1)
        for idx, (lon, lat) in enumerate(coords):
            t = idx / total if total else 0
            offset = math.sin(math.pi * t) * bias
            adjusted.append([lon, lat + offset])
        return adjusted

    @staticmethod
    def _slugify_label(value: str) -> str:
        text = value.lower().strip().replace('&', 'and')
        cleaned = [
            ch if ch.isalnum() else '_' if ch in {' ', '-', '/'} else ''
            for ch in text
        ]
        slug = ''.join(cleaned)
        slug = '_'.join(part for part in slug.split('_') if part)
        return slug or 'region'

@lru_cache(maxsize=1)
def get_propagation_analysis_service() -> PropagationAnalysisService:
    return PropagationAnalysisService()
