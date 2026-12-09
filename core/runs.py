"""SQLite trace store for agent and deterministic runs.

Traces record latency, tool steps, token counts, and cost when a price is
known. Secret values are not a column. ``cost_usd`` is NULL when the price
is not configured; that is different from a measured zero.
"""

from __future__ import annotations

import json
import logging
import os
import sqlite3
import tempfile
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional


def _get_cache_dir() -> Path:
    if os.environ.get("VERCEL") or os.environ.get("AWS_LAMBDA_FUNCTION_NAME") or not os.access(".", os.W_OK):
        return Path(tempfile.gettempdir()) / ".smartonboard_cache"
    return Path(".smartonboard_cache")


def _get_db_path() -> Path:
    return _get_cache_dir() / "runs.db"


def _ensure_column(conn: sqlite3.Connection, name: str, declaration: str) -> None:
    columns = {row[1] for row in conn.execute("PRAGMA table_info(agent_runs)")}
    if name not in columns:
        conn.execute(f"ALTER TABLE agent_runs ADD COLUMN {name} {declaration}")


def _init_runs_db() -> None:
    cache_dir = _get_cache_dir()
    cache_dir.mkdir(parents=True, exist_ok=True)
    with sqlite3.connect(_get_db_path()) as conn:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS agent_runs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                timestamp TEXT,
                repo_url TEXT,
                question TEXT,
                mode TEXT,
                steps INTEGER,
                tools_used TEXT,
                citations TEXT,
                latency_ms INTEGER,
                tokens_in INTEGER,
                tokens_out INTEGER,
                error TEXT,
                cost_usd REAL,
                model TEXT,
                step_trace TEXT
            )
            """
        )
        _ensure_column(conn, "cost_usd", "REAL")
        _ensure_column(conn, "model", "TEXT")
        _ensure_column(conn, "step_trace", "TEXT")
        try:
            conn.execute("PRAGMA journal_mode=WAL")
        except sqlite3.DatabaseError:
            pass


def log_run(data: Dict[str, Any]) -> int:
    """Log an agent or deterministic execution run. Failures are logged and swallowed."""
    try:
        _init_runs_db()
        timestamp = data.get("ts") or datetime.now().isoformat()
        cost = data.get("cost_usd")
        if cost is not None:
            cost = float(cost)
        with sqlite3.connect(_get_db_path()) as conn:
            cursor = conn.execute(
                """
                INSERT INTO agent_runs (
                    timestamp, repo_url, question, mode, steps,
                    tools_used, citations, latency_ms, tokens_in, tokens_out, error,
                    cost_usd, model, step_trace
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    timestamp,
                    data.get("repo_url") or "",
                    data.get("question") or "",
                    data.get("mode") or "deterministic",
                    int(data.get("steps") or 0),
                    json.dumps(data.get("tools_used") or []),
                    json.dumps(data.get("citations") or []),
                    int(data.get("latency_ms") or 0),
                    int(data.get("tokens_in") or 0),
                    int(data.get("tokens_out") or 0),
                    data.get("error"),
                    cost,
                    data.get("model"),
                    json.dumps(data.get("step_trace") or []),
                ),
            )
            return cursor.lastrowid or 0
    except Exception as exc:
        logging.getLogger("smartonboard").warning("run trace was not stored (%s)", type(exc).__name__)
        return 0


def recent_runs(n: int = 20) -> List[Dict[str, Any]]:
    """Fetch the latest n execution traces."""
    try:
        _init_runs_db()
        with sqlite3.connect(_get_db_path()) as conn:
            conn.row_factory = sqlite3.Row
            rows = conn.execute(
                """
                SELECT id, timestamp, repo_url, question, mode, steps,
                       tools_used, citations, latency_ms, tokens_in, tokens_out, error,
                       cost_usd, model, step_trace
                FROM agent_runs
                ORDER BY id DESC
                LIMIT ?
                """,
                (n,),
            ).fetchall()
        runs = []
        for row in rows:
            item = dict(row)
            item["tools_used"] = json.loads(item.get("tools_used") or "[]")
            item["citations"] = json.loads(item.get("citations") or "[]")
            item["step_trace"] = json.loads(item.get("step_trace") or "[]")
            runs.append(item)
        return runs
    except Exception:
        return []
