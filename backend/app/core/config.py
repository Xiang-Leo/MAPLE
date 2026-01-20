from __future__ import annotations

from functools import lru_cache
from pathlib import Path
from typing import Optional

from pydantic import BaseSettings, Field


class Settings(BaseSettings):
    """Application configuration loaded from environment variables when available."""

    data_dir: Path = Field(default=Path("data"), env="LOCALPHYLOGEO_DATA_DIR")
    default_tree_path: Optional[Path] = Field(
        default=None,
        env="LOCALPHYLOGEO_TREE_PATH",
        description="Path to the default MCC tree file to load on startup.",
    )
    propagation_workers: int = Field(
        default=4,
        env="MAPLE_PROPAGATION_WORKERS",
        description="Number of worker threads used when parsing posterior trees.",
    )
    local_admin_level: int = Field(
        default=0,
        env="MAPLE_LOCAL_ADMIN_LEVEL",
        description="Admin level for local circulation aggregation (0=admin0, 1=admin1).",
    )
    min_local_count: int = Field(
        default=2,
        env="MAPLE_LOCAL_MIN_COUNT",
        description="Minimum local edge count before rendering at full opacity.",
    )
    local_max_nodes: int = Field(
        default=30,
        env="MAPLE_LOCAL_MAX_NODES",
        description="Maximum nodes to keep in local network plots.",
    )
    local_label_top_n: int = Field(
        default=6,
        env="MAPLE_LOCAL_LABEL_TOP_N",
        description="Top-N nodes to annotate in local network plots.",
    )
    local_arrow_top_n: int = Field(
        default=10,
        env="MAPLE_LOCAL_ARROW_TOP_N",
        description="Top-N edges to draw with arrows in local network plots.",
    )

    class Config:
        env_file = ".env"
        env_file_encoding = "utf-8"


@lru_cache()
def get_settings() -> Settings:
    settings = Settings()
    settings.data_dir.mkdir(parents=True, exist_ok=True)
    return settings
