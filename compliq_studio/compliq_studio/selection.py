"""Which photos go through the model (selective inference).

Stored per inspection in <workspace>_qa/selection.json as the photos LEFT OUT, so every photo is selected unless
someone deselects it, and a photo added to the folder later is selected too:

    {"excluded": ["B1-SS-01", ...], "by": "SK", "at": "2026-11-19T16:40:00+00:00"}

A photo that is left out still has its clean WebP published, with analysis_status 'not_analysed' and no
findings: the dashboard shows it as "Not analysed", never as clean. Results of a photo that was analysed and is
then left out are kept in run.json's analysed_cache, so selecting it again needs no new model run.
"""
from __future__ import annotations

from datetime import datetime, timezone
from typing import Any, Iterable

from .scheme import parse_blade_code, parse_component_code
from .workspace import Workspace

ANALYSED, NOT_ANALYSED = "analysed", "not_analysed"


def excluded_codes(ws: Workspace) -> set[str]:
    return set((ws.read("selection") or {}).get("excluded") or [])


def save_selection(ws: Workspace, excluded: Iterable[str], by: str | None) -> dict[str, Any]:
    codes = sorted({str(c) for c in excluded})
    bad = [c for c in codes if not (parse_blade_code(c) or parse_component_code(c))]
    if bad:
        raise ValueError(f"unknown position codes: {', '.join(bad[:5])}")
    data = {"excluded": codes, "by": by, "at": datetime.now(timezone.utc).isoformat(timespec="seconds")}
    ws.write("selection", data)
    ws.log(f"photo selection saved by {by}: {len(codes)} photo(s) left out of the model run")
    return data


def analysis_status(item: dict | None) -> str | None:
    """'analysed' / 'not_analysed' for a run item with a photo; None otherwise. Runs from before selective
    inference count as analysed, unless the model was switched off for that group."""
    if not item or item.get("status") != "inspected":
        return None
    if item.get("analysis_status"):
        return item["analysis_status"]
    return ANALYSED if item.get("analysed", True) else NOT_ANALYSED


def is_analysed(item: dict | None) -> bool:
    return analysis_status(item) == ANALYSED


__all__ = ["excluded_codes", "save_selection", "analysis_status", "is_analysed", "ANALYSED", "NOT_ANALYSED"]
