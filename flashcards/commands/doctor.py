"""Read-only health report: workspace, tools, study budget and a data census."""

import importlib.metadata
import json
import shutil
import sqlite3
import subprocess
from contextlib import closing

from .. import paths
from ..db import SCHEMA_VERSION
from ..lists import load, validate, load_plan
from ..runtime import atomic_json
from ..settings import settings


def report(database=None):
    database = (database or paths.DB_PATH).resolve()
    config = load_plan()
    result = {
        "workspace": str(paths.PROJECT_ROOT),
        "database": str(database),
        "configuration_errors": validate(load()),
        "tools": {},
        "dependencies": {},
        "daily_card_budget": config.new_cards_per_day,
        "assets_per_run": {"images": settings.run.image_limit, "audio": settings.run.audio_limit},
    }
    for name in ("claude", "codex", "ffmpeg"):
        path = shutil.which(name)
        if not path:
            result["tools"][name] = "missing"
            continue
        try:
            proc = subprocess.run(
                [path, "-version" if name == "ffmpeg" else "--version"],
                capture_output=True,
                text=True,
                timeout=10,
            )
            result["tools"][name] = (proc.stdout or proc.stderr).splitlines()[0][:150]
        except (OSError, subprocess.TimeoutExpired, IndexError):
            result["tools"][name] = "version unavailable"
    for name in ("genanki", "Pillow", "elevenlabs"):
        try:
            result["dependencies"][name] = importlib.metadata.version(name)
        except importlib.metadata.PackageNotFoundError:
            result["dependencies"][name] = "missing"
    if not database.exists():
        result["database_status"] = "missing; initialize with lexicon"
        return result
    with closing(sqlite3.connect(database.as_uri() + "?mode=ro", uri=True)) as conn:
        version = conn.execute("PRAGMA user_version").fetchone()[0]
        result["schema"] = version
        result["supported_schema"] = SCHEMA_VERSION
        result["database_status"] = conn.execute("PRAGMA quick_check").fetchone()[0]
        result["foreign_key_violations"] = len(list(conn.execute("PRAGMA foreign_key_check")))
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if "ai_jobs" in tables:
            result["jobs"] = [
                list(r) for r in conn.execute("SELECT kind,status,count(*) FROM ai_jobs GROUP BY kind,status")
            ]
        if "v4_notes" in tables:
            result["notes"] = [
                list(r)
                for r in conn.execute(
                    "SELECT card_type,ready,count(*) FROM v4_notes GROUP BY card_type,ready"
                )
            ]
            result["blocked"] = [
                list(r)
                for r in conn.execute(
                    "SELECT blocked_by,count(*) FROM v4_notes WHERE ready=0 GROUP BY blocked_by"
                )
            ]
        if "metadata" in tables:
            from .data_review import readable_checkpoints

            result["checkpoints"] = readable_checkpoints(dict(conn.execute("SELECT key,value FROM metadata")))
        if "lexemes" in tables:
            result["flagged_by_claude"] = conn.execute(
                "SELECT count(*) FROM lexemes WHERE coalesce(issues,'[]') NOT IN ('[]','')"
            ).fetchone()[0]
    return result


def run(out=None, *, database=None, check_media=True, anki=False):
    """Workspace health plus the data census. ``database`` reviews a snapshot
    instead of the live database (and must exist); ``anki`` also asks AnkiConnect
    which of the actions used here it supports."""
    from . import data_review

    result = report(database)
    if anki:
        from ..anki import capabilities

        result["anki"] = capabilities()
        if result["anki"].get("reachable"):
            from ..anki import new_card_queue

            try:
                result["anki"]["new_cards"] = new_card_queue()
            except RuntimeError as exc:
                result["anki"]["new_cards"] = {"error": str(exc)}
    if database is not None or paths.DB_PATH.exists():
        result["data"] = data_review.collect(database, check_media=check_media)
    print(json.dumps(result, ensure_ascii=False, indent=2))
    if out:
        atomic_json(out, result)
    return int(
        bool(
            result["configuration_errors"]
            or result.get("foreign_key_violations")
            or result.get("schema", 0) > SCHEMA_VERSION
            or result.get("database_status", "ok") not in ("ok", "missing; initialize with lexicon")
            or result.get("data", {}).get("status") == "error"
            or result.get("anki", {}).get("unsupported_actions")
            or result.get("anki", {}).get("reachable") is False
        )
    )
