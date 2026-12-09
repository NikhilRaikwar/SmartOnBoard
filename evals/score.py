"""Span scoring for cited file ranges.

A span contains the answer when the cited path matches a gold path, the cited
line range overlaps the gold range, and every ``must_contain`` string is in
the cited file slice. A precise hit is the same test with the cited range at
most ``PRECISE_MAX_LINES`` lines. A path with no line numbers is a file hit
only.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, Dict, List, Optional


PRECISE_MAX_LINES = 80


class DatasetError(Exception):
    """The gold span does not match the pinned file."""


def normalize_path(path: str) -> str:
    clean = (path or "").replace("\\", "/").strip()
    while clean.startswith("./"):
        clean = clean[2:]
    return clean.lstrip("/")


def overlaps(start_a: int, end_a: int, start_b: int, end_b: int) -> bool:
    return start_a <= end_b and start_b <= end_a


def file_slice(root: Path, path: str, start_line: int, end_line: int) -> str:
    target = root / path
    if not target.is_file():
        return ""
    lines = target.read_text(encoding="utf-8", errors="replace").splitlines()
    start = max(1, start_line)
    end = min(len(lines), end_line)
    if start > end or start > len(lines):
        return ""
    return "\n".join(lines[start - 1 : end])


def verify_gold(root: Path, case: Dict[str, Any]) -> None:
    """Fail the run if a gold span is not actually in the pinned checkout."""
    for evidence in case.get("evidence") or []:
        path = normalize_path(evidence["path"])
        snippet = file_slice(root, path, int(evidence["start_line"]), int(evidence["end_line"]))
        if not snippet:
            raise DatasetError(f"{case['id']}: {path} has no lines {evidence['start_line']}-{evidence['end_line']}")
        for needle in evidence.get("must_contain") or []:
            if needle not in snippet:
                raise DatasetError(f"{case['id']}: {path} does not contain {needle!r}")


def score_prediction(
    root: Path,
    evidence: List[Dict[str, Any]],
    predictions: List[Dict[str, Any]],
    precise_max_lines: int = PRECISE_MAX_LINES,
) -> Dict[str, bool]:
    """Score one system output. ``predictions`` are ``path`` plus optional lines."""
    file_hit = False
    span_hit = False
    precise_hit = False
    for prediction in predictions:
        path = normalize_path(str(prediction.get("path") or ""))
        if not path:
            continue
        start = prediction.get("start_line")
        end = prediction.get("end_line")
        for item in evidence:
            if path != normalize_path(item["path"]):
                continue
            file_hit = True
            if start is None:
                continue
            start_line = int(start)
            end_line = int(end if end is not None else start_line)
            if end_line < start_line:
                start_line, end_line = end_line, start_line
            if not overlaps(start_line, end_line, int(item["start_line"]), int(item["end_line"])):
                continue
            snippet = file_slice(root, path, start_line, end_line)
            needles = item.get("must_contain") or []
            if needles and all(needle in snippet for needle in needles):
                span_hit = True
                if (end_line - start_line + 1) <= precise_max_lines:
                    precise_hit = True
    return {"file_hit": file_hit, "span_hit": span_hit, "precise_hit": precise_hit}
