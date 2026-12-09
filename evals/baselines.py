"""Keyless baselines.

The grep baseline is a fixed lexical policy: it does not read gold paths.
It keeps identifier-like tokens from the question, prefers lines that look
like definitions, and cites the top lines. Keyword and hybrid retrieval use
the product index. Hybrid retrieval embeds passages and queries with the
local ONNX model. Hashing is not used on this path.
"""

from __future__ import annotations

import os
import re
from pathlib import Path
from typing import Any, Dict, List, Tuple

from core.rag import CODE_EXTENSIONS, IGNORE_DIRS


STOP_WORDS = {
    "where",
    "what",
    "which",
    "how",
    "does",
    "did",
    "the",
    "and",
    "with",
    "that",
    "this",
    "from",
    "into",
    "whether",
    "when",
    "who",
    "why",
    "for",
    "are",
    "was",
    "were",
    "not",
    "you",
    "your",
    "its",
    "via",
    "defined",
    "implemented",
    "implementation",
    "using",
    "used",
}
DEFINITION_RE = re.compile(
    r"(class\s|def\s|function\s|func\s|struct\s|typedef\s|macro_rules!|"
    r"pub\s+(?:struct|fn|trait|enum)\s|export\s+function\s|public\s+|"
    r"type\s+\w+\s+struct)"
)


def search_terms(question: str) -> List[str]:
    dotted = re.findall(r"[A-Za-z_][\w$]*(?:\.[A-Za-z_][\w$]*)+", question or "")
    idents = re.findall(r"[A-Za-z_][\w$]*", question or "")
    terms: List[str] = []
    seen = set()
    for raw in dotted + idents:
        if raw.lower() in STOP_WORDS or len(raw) < 3:
            continue
        key = raw.lower()
        if key in seen:
            continue
        seen.add(key)
        terms.append(raw)
    terms.sort(key=len, reverse=True)
    return terms[:8]


def iter_source_files(root: Path) -> List[Path]:
    files: List[Path] = []
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = sorted(name for name in dirnames if name not in IGNORE_DIRS and not name.startswith("."))
        for name in sorted(filenames):
            path = Path(dirpath) / name
            if path.suffix.lower() in CODE_EXTENSIONS and not name.endswith(".min.js"):
                files.append(path)
    files.sort()
    return files


def build_line_index(root: Path, max_bytes: int = 1_000_000) -> List[Tuple[str, int, str]]:
    rows: List[Tuple[str, int, str]] = []
    for path in iter_source_files(root):
        try:
            if path.stat().st_size > max_bytes:
                continue
            text = path.read_text(encoding="utf-8", errors="ignore")
        except OSError:
            continue
        relative = path.relative_to(root).as_posix()
        for lineno, line in enumerate(text.splitlines(), 1):
            if line.strip():
                rows.append((relative, lineno, line))
    return rows


def grep_citations(question: str, line_index: List[Tuple[str, int, str]], k: int = 5) -> List[Dict[str, Any]]:
    terms = search_terms(question)
    if not terms:
        return []
    scored: List[Tuple[float, str, int]] = []
    for path, lineno, line in line_index:
        score = 0.0
        lowered = line.lower()
        for term in terms:
            if term in line:
                score += 2.0 + min(len(term), 48) / 48.0
            elif term.lower() in lowered:
                score += 0.5
        if score <= 0:
            continue
        if DEFINITION_RE.search(line):
            score += 2.0
        stripped = line.strip()
        if stripped.endswith("{") or stripped.endswith(":"):
            score += 0.75
        scored.append((score, path, lineno))
    scored.sort(key=lambda item: (-item[0], item[1], item[2]))
    citations = []
    seen = set()
    for _score, path, lineno in scored:
        key = (path, lineno)
        if key in seen:
            continue
        seen.add(key)
        citations.append({"path": path, "start_line": lineno, "end_line": lineno})
        if len(citations) >= k:
            break
    return citations


def chunk_citations(chunks: List[Dict[str, Any]], k: int) -> List[Dict[str, Any]]:
    citations = []
    for item in chunks[:k]:
        citations.append(
            {
                "path": item.get("path"),
                "start_line": item.get("start_line"),
                "end_line": item.get("end_line"),
            }
        )
    return citations
