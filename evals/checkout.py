"""Shallow checkout of a public repository at one pinned commit."""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path
from typing import Dict


class CheckoutError(RuntimeError):
    pass


def ensure_checkout(repo: Dict[str, str], cache_root: Path) -> Path:
    """Clone ``repo['commit']`` under ``cache_root`` and return the work tree."""
    cache_root = cache_root.resolve()
    dest = (cache_root / repo["id"] / repo["commit"]).resolve()
    if cache_root not in dest.parents:
        raise CheckoutError(f"Refusing to use a checkout outside {cache_root}")

    if _head_matches(dest, repo["commit"]):
        return dest

    if dest.exists():
        shutil.rmtree(dest)
    dest.mkdir(parents=True)
    env = os.environ.copy()
    env["GIT_TERMINAL_PROMPT"] = "0"
    commands = [
        ["git", "init", "-q"],
        ["git", "remote", "add", "origin", repo["url"]],
        ["git", "fetch", "--depth", "1", "--quiet", "origin", repo["commit"]],
        ["git", "checkout", "--detach", "--quiet", "FETCH_HEAD"],
    ]
    for command in commands:
        try:
            subprocess.run(
                command,
                cwd=dest,
                check=True,
                capture_output=True,
                text=True,
                timeout=180,
                env=env,
            )
        except (OSError, subprocess.SubprocessError) as exc:
            detail = ""
            if isinstance(exc, subprocess.CalledProcessError):
                detail = (exc.stderr or exc.stdout or "").strip()[-400:]
            shutil.rmtree(dest, ignore_errors=True)
            raise CheckoutError(f"Checkout failed for {repo['id']} @ {repo['commit']}: {detail or exc}") from exc

    if not _head_matches(dest, repo["commit"]):
        shutil.rmtree(dest, ignore_errors=True)
        raise CheckoutError(f"Checkout {repo['id']} is not at {repo['commit']}")
    return dest


def _head_matches(dest: Path, commit: str) -> bool:
    if not (dest / ".git").exists():
        return False
    try:
        head = subprocess.check_output(["git", "-C", str(dest), "rev-parse", "HEAD"], text=True, timeout=30).strip()
    except (OSError, subprocess.SubprocessError):
        return False
    return head == commit
