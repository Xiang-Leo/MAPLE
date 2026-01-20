from __future__ import annotations

from typing import Optional

from pydantic import BaseModel, Field


class LocationCandidate(BaseModel):
    label: Optional[str] = Field(default=None, description="Node or location identifier.")
    latitude: float = Field(..., ge=-90.0, le=90.0)
    longitude: float = Field(..., ge=-180.0, le=180.0)


class LocationResolutionDetailDiagnostics(BaseModel):
    resolved_admin1: bool = False
    resolved_admin0: bool = False
    fallback_to_admin0: bool = False
    unresolved_reason: Optional[str] = None
    epsilon_used: Optional[float] = None


class LocationResolution(BaseModel):
    label: str = Field(..., description="Identifier used in the MCC tree.")
    latitude: Optional[float] = Field(default=None)
    longitude: Optional[float] = Field(default=None)
    admin0_name: Optional[str] = Field(
        default=None,
        description="Admin-0 (country-level) label emitted by the resolver.",
    )
    admin1_name: Optional[str] = Field(
        default=None,
        description="Optional Admin-1 (state/province) label emitted by the resolver.",
    )
    region_name: Optional[str] = Field(
        default=None,
        description="Neutral continent/region grouping derived from the dataset.",
    )
    source: Optional[str] = Field(
        default=None,
        description="Identifier for the spatial dataset that yielded this match.",
    )
    inferred_name: Optional[str] = Field(
        default=None,
        description="Best-effort human-readable place inferred from coordinates.",
    )
    confidence: float = Field(
        default=0.0,
        ge=0.0,
        le=1.0,
        description="Resolver confidence that the mapping is accurate.",
    )
    notes: Optional[str] = Field(default=None)
    diagnostics: LocationResolutionDetailDiagnostics = Field(
        default_factory=LocationResolutionDetailDiagnostics,
        description="Per-point diagnostics indicating which admin levels resolved the coordinate.",
    )


class RepresentativePointDiagnostics(BaseModel):
    label: str
    method: str = Field(default="median", description="Aggregation method used for the representative coordinate.")
    scope: str = Field(default="region", description="Context for the representative point (e.g., region or country).")
    sample_count: int = Field(default=0, ge=0)
    latitude_median: Optional[float] = None
    longitude_median: Optional[float] = None
    latitude_min: Optional[float] = None
    latitude_max: Optional[float] = None
    longitude_min: Optional[float] = None
    longitude_max: Optional[float] = None


class PropagationPath(BaseModel):
    rank: int = Field(..., ge=1)
    src: str
    dst: str
    weight: float = Field(..., ge=0.0)
    normalized_weight: float = Field(..., ge=0.0, le=1.0)
    support_score: float = Field(..., ge=0.0, le=1.0)
    priority_rank: int = Field(
        default=1,
        ge=1,
        description="Priority band derived from leading rank/support (1 = highest).",
    )
    priority_label: str = Field(
        default="Critical",
        description="Human-readable label describing the priority band.",
    )
    count: int = Field(default=0, ge=0, description="Number of parent→child events contributing to this path.")
    count_hpd_low: Optional[float] = Field(default=None)
    count_hpd_high: Optional[float] = Field(default=None)
    src_country: Optional[str] = Field(default=None, description="Country inferred for the source location.")
    dst_country: Optional[str] = Field(default=None, description="Country inferred for the destination location.")
    src_continent: Optional[str] = Field(default=None, description="Continent assigned to the source location.")
    dst_continent: Optional[str] = Field(default=None, description="Continent assigned to the destination location.")
    route_type: str = Field(
        default="local",
        description="'local' when both endpoints share a continent, otherwise 'export'.",
    )
    posterior_frequency: Optional[float] = Field(
        default=None,
        ge=0.0,
        le=1.0,
        description="Fraction of posterior trees where this path appears.",
    )
    posterior_mean_weight: Optional[float] = Field(
        default=None,
        ge=0.0,
        description="Average aggregated weight across posterior trees.",
    )
    posterior_event_frequency: Optional[float] = Field(
        default=None,
        ge=0.0,
        le=1.0,
        description="Fraction of posterior trees where this path was recovered.",
    )
    posterior_count_median: Optional[float] = Field(default=None)
    posterior_count_low: Optional[float] = Field(default=None)
    posterior_count_high: Optional[float] = Field(default=None)
    posterior_time_median: Optional[float] = Field(default=None)
    posterior_time_low: Optional[float] = Field(default=None)
    posterior_time_high: Optional[float] = Field(default=None)
    bayes_factor: Optional[float] = Field(default=None)
    posterior_support: Optional[float] = Field(default=None)
    jumps_mean: Optional[float] = Field(default=None)
    time_median: Optional[float] = Field(default=None)
    time_hpd_low: Optional[float] = Field(default=None)
    time_hpd_high: Optional[float] = Field(default=None)
    time_low: Optional[float] = Field(default=None)
    time_high: Optional[float] = Field(default=None)
    distance_km: Optional[float] = Field(default=None)
    color: str = Field(..., description="Hex color encoding the priority band.")
    support_color: Optional[str] = Field(
        default=None,
        description="Legacy support-gradient colour retained for compatibility.",
    )
    description: Optional[str] = Field(default=None)
    narrative: Optional[str] = Field(
        default=None,
        description="Human-friendly explanation for this path.",
    )


class PropagationFocus(BaseModel):
    type: str = Field(..., description="Either 'full' or 'clade'.")
    node_id: Optional[str] = Field(default=None)
    label: Optional[str] = Field(default=None)
    size: int = Field(..., ge=1)
    description: Optional[str] = Field(default=None)


class PropagationTimeline(BaseModel):
    min_time: Optional[float] = None
    max_time: Optional[float] = None


class PropagationExports(BaseModel):
    paths_json: Optional[str] = None
    paths_txt: Optional[str] = None
    map_geojson: Optional[str] = None
    map_png: Optional[str] = None
    map_svg: Optional[str] = None
    map_pdf: Optional[str] = None
    map_publication_png: Optional[str] = None
    map_publication_svg: Optional[str] = None
    map_publication_pdf: Optional[str] = None
    map_publication_geojson: Optional[str] = None
    map_local_png: Optional[str] = None
    map_local_svg: Optional[str] = None
    map_local_pdf: Optional[str] = None
    summary_md: Optional[str] = None
    map_local_exports: dict[str, dict[str, Optional[str]]] = Field(
        default_factory=dict,
        description="Per-continent local circulation exports (e.g. Europe→{png, pdf}).",
    )


class LocationResolveDiagnostics(BaseModel):
    resolved_count: int = 0
    unresolved_count: int = 0
    resolved_admin0_count: int = 0
    resolved_admin1_count: int = 0
    fallback_count: int = 0
    cache_hits: int = 0
    cache_misses: int = 0
    unresolved_examples: list[str] = Field(default_factory=list)


class PropagationDiagnostics(BaseModel):
    total_branches: int = 0
    resolved_branches: int = 0
    skipped_branches: int = 0
    resolved_rate: float = 0.0
    resolver: Optional[LocationResolveDiagnostics] = None
    representative_points: list[RepresentativePointDiagnostics] = Field(
        default_factory=list,
        description="Per-label diagnostics for representative point calculations.",
    )


class PropagationAnalysisResult(BaseModel):
    analysis_id: str
    focus: PropagationFocus
    path_count: int
    summary_text: Optional[str] = None
    llm_prompt: Optional[str] = None
    llm_payload: Optional[dict[str, object]] = None
    posterior_samples: int = 0
    reference_year: Optional[float] = None
    exports: PropagationExports
    paths: list[PropagationPath] = Field(
        default_factory=list,
        description="Top overall paths (kept for backwards compatibility).",
    )
    leading_path: Optional[PropagationPath] = Field(
        default=None,
        description="Highest-priority path derived from the leading transition ranking.",
    )
    top_overall_paths: list[PropagationPath] = Field(
        default_factory=list,
        description="Top paths ranked by support regardless of route type.",
    )
    top_local_paths: list[PropagationPath] = Field(
        default_factory=list,
        description="Top within-continent routes ranked by overall support.",
    )
    top_export_paths: list[PropagationPath] = Field(
        default_factory=list,
        description="Top cross-continent routes ranked by overall support.",
    )
    top_diverse_paths: list[PropagationPath] = Field(
        default_factory=list,
        description="Coverage-aware mix of destinations emphasising continent diversity.",
    )
    locations: list[LocationResolution]
    timeline: Optional[PropagationTimeline] = None
    diagnostics: Optional[PropagationDiagnostics] = None


class LocationResolveRequest(BaseModel):
    locations: list[LocationCandidate]


class LocationResolveResponse(BaseModel):
    resolved: list[LocationResolution]
    diagnostics: Optional[LocationResolveDiagnostics] = None
