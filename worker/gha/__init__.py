"""Stateless GitHub Actions collector/enricher and workflow dispatch trigger."""

from __future__ import annotations

from .trigger import get_gha_dispatch_config, trigger_gha_collector, trigger_gha_enricher

__all__ = [
    "get_gha_dispatch_config",
    "trigger_gha_collector",
    "trigger_gha_enricher",
]
