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
)
from ..models.tree import TreeEdge, TreeNode, TreePayload
from ..models.discrete import NodeAggregate
from .discrete_analysis import (
    DiscreteAnalysisService,
    LocationAccumulator,
    get_discrete_analysis_service,
)
from .location_resolver import LocationCandidateRecord, get_location_resolver_service
from .tree_parser import iter_posterior_trees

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
    "You are an evolutionary dynamics assistant. Use the JSON payload to describe "
    "transmission in two parts: first summarise local (same-continent) spread, then "
    "summarise export (cross-continent) routes. Mention high-confidence origins, "
    "destinations, and timing where available. Close with up to three bullet "
    "points highlighting notable flows or uncertainties."
)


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
class EventExtractionResult:
    aggregates: list[PathEventAggregate]
    location_lookup: dict[str, NodeAggregate]
    locations: list[LocationResolution]
    diagnostics: PropagationDiagnostics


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
        self.max_workers = max(1, settings.propagation_workers)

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
        self._write_geojson(output_dir, top_overall_paths, location_lookup)
        map_outputs = self._write_map_artifacts(output_dir, top_overall_paths, location_lookup)

        timeline = self._compute_timeline(context_paths or top_overall_paths)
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
        total_branches = 0
        resolved_branches = 0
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
            src_continent = self._continent_from_record(parent_resolution) or DEFAULT_CONTINENT
            dst_continent = self._continent_from_record(child_resolution) or DEFAULT_CONTINENT
            key = (src_country, dst_country, src_continent, dst_continent)
            aggregate = aggregates.get(key)
            if aggregate is None:
                aggregate = PathEventAggregate(
                    key=key,
                    src_label=self._path_label(src_country, src_continent),
                    dst_label=self._path_label(dst_country, dst_continent),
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
            resolved_branches += 1

        location_lookup, resolved_locations = self._build_location_nodes(
            resolution_map=resolution_map,
            focus_node_ids=focus.node_ids,
        )

        diagnostics = PropagationDiagnostics(
            total_branches=total_branches,
            resolved_branches=resolved_branches,
            skipped_branches=max(total_branches - resolved_branches, 0),
            resolved_rate=(resolved_branches / total_branches) if total_branches else 0.0,
            resolver=resolver_diag,
        )

        return EventExtractionResult(
            aggregates=list(aggregates.values()),
            location_lookup=location_lookup,
            locations=resolved_locations,
            diagnostics=diagnostics,
        )

    def _build_location_nodes(
        self,
        resolution_map: dict[str, LocationResolution],
        focus_node_ids: set[str],
    ) -> tuple[dict[str, NodeAggregate], list[LocationResolution]]:
        stats: dict[str, LocationAccumulator] = defaultdict(LocationAccumulator)
        exemplars: dict[str, LocationResolution] = {}
        for node_id in focus_node_ids:
            record = resolution_map.get(node_id)
            if not record:
                continue
            if record.latitude is None or record.longitude is None:
                continue
            label = self._safe_location_name(
                record.region_name
                or record.admin0_name
                or record.admin1_name
                or record.inferred_name
                or record.label
            )
            stats[label].add(float(record.latitude), float(record.longitude), 1.0)
            exemplars[label] = record

        location_lookup: dict[str, NodeAggregate] = {}
        resolved_locations: list[LocationResolution] = []
        for label, accumulator in stats.items():
            latitude, longitude = accumulator.mean()
            exemplar = exemplars[label]
            resolved = LocationResolution(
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
            resolved_locations.append(resolved)
            location_lookup[label] = NodeAggregate(
                location=label,
                ancestral_weight=accumulator.weight_sum,
                tip_weight=accumulator.weight_sum,
                latitude=latitude,
                longitude=longitude,
            )
        resolved_locations.sort(key=lambda record: record.label)
        return location_lookup, resolved_locations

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
        color = self._support_color(support_score)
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
            color=color,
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

    def _support_color(self, score: float) -> str:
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
                "Rank\tPath\tType\tCount\tTimeMedian\tTimeLow\tTimeHigh\tDistance(km)\tDescription"
            )
            for path in entries:
                description = path.narrative or path.description or ""
                distance = f"{path.distance_km:.1f}" if path.distance_km is not None else ""
                time_median = f"{path.time_median:.2f}" if path.time_median is not None else ""
                time_low = f"{path.time_low:.2f}" if path.time_low is not None else ""
                time_high = f"{path.time_high:.2f}" if path.time_high is not None else ""
                lines.append(
                    f"{path.rank}\t{path.src}→{path.dst}\t{path.route_type}\t{path.count}\t{time_median}\t{time_low}\t{time_high}\t{distance}\t{description}"
                )
            lines.append("")
        (directory / "paths.txt").write_text("\n".join(lines), encoding="utf-8")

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
        outputs: dict[str, Path] = {}
        try:
            png_path = directory / "map.png"
            fig.savefig(png_path, bbox_inches="tight", pad_inches=0.2, dpi=200)
            outputs["png"] = png_path

            svg_path = directory / "map.svg"
            fig.savefig(svg_path, bbox_inches="tight", pad_inches=0.2)
            outputs["svg"] = svg_path

            pdf_path = directory / "map.pdf"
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
                arrowprops=dict(arrowstyle="->", color=path.color, lw=lw, alpha=0.8),
            )
        ax.set_xlim(-180, 180)
        ax.set_ylim(-90, 90)
        return fig

    def _load_world_background(self):
        if self.world_background is None:
            import geopandas as gpd

            dataset = gpd.datasets.get_path("naturalearth_lowres")
            self.world_background = gpd.read_file(dataset).to_crs("EPSG:4326")
        return self.world_background

@lru_cache(maxsize=1)
def get_propagation_analysis_service() -> PropagationAnalysisService:
    return PropagationAnalysisService()
