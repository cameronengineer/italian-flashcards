"""One publication policy for generated notes, sync, audits, and exports."""

import html
import re
from .tasks import AUDIT_RULES_VERSION
from .util import md5_hex
from .settings import settings

#: The fields a card's review covers. Caution isn't one: one new word can change the
#: warning boxes of many cards, so warnings are checked apart (card_audit.check_warnings).
AUDITED = (
    "Italian",
    "English",
    "Hint",
    "Labels",
    "Details",
    "Forms",
    "IPA",
    "Example",
    "Note",
    "Fact",
    "Recognition",
    "Production",
)


def text(value):
    return html.unescape(re.sub(r"<[^>]+>", " ", value or "")).strip()


def note_hash(fields):
    return md5_hex("\x1f".join(text(fields.get(f, "")) for f in AUDITED) + "\x1f" + fields.get("Image", ""))


def audit_outcome(conn, fields) -> str | None:
    """How the audit's review of this very content ended (``audit_reviews.outcome``);
    None if it has none under the current rules."""
    row = conn.execute(
        "SELECT outcome FROM audit_reviews WHERE card_hash=? AND rules=?",
        (note_hash(fields), AUDIT_RULES_VERSION),
    ).fetchone()
    return row[0] if row else None


def reasons(conn, key, lexeme_id, fields, *, context=None):
    from .semantics import note_hold

    result = []
    if note_hold(conn, key, context):
        result.append("grammar review")
    if not text(fields.get("Italian")) or not text(fields.get("English")):
        result.append("missing content")
    if lexeme_id:
        lx = (
            context.roots.get(lexeme_id)
            if context
            else conn.execute("SELECT status,pos FROM lexemes WHERE id=?", (lexeme_id,)).fetchone()
        )
        if not lx:
            result.append("missing root")
        elif lx["status"] != "ready" and lx["pos"] not in {"num", "letter"}:
            result.append("awaiting verification")
    if settings.audit.block_failures and audit_outcome(conn, fields) == "unresolved":
        result.append("failed audit")
    return result


def renderer_version():
    from .paths import PROJECT_ROOT
    import hashlib
    from pathlib import Path

    h = hashlib.sha256()
    for name in ("notes", "cards", "semantics", "planning", "confusables", "italian"):
        path = Path(__file__).with_name(name + ".py")
        if path.exists():
            h.update(path.read_bytes())
    for name in ("lists.toml", "plan.toml", "settings.toml"):
        path = PROJECT_ROOT / name
        if path.exists():
            h.update(path.read_bytes())
    return h.hexdigest()


def notes_current(conn) -> bool:
    """False when something the notes are built from changed since the last build."""
    checkpoints = dict(conn.execute("SELECT key,value FROM metadata"))
    source = checkpoints.get("source_generation")
    if not source and "notes_generation" not in checkpoints:
        return True
    return (not source or checkpoints.get("notes_generation") == source) and checkpoints.get(
        "renderer_version"
    ) == renderer_version()


def require_current_notes(conn):
    """Refuse to publish a materialized view invalidated by upstream writes."""
    if not notes_current(conn):
        raise ValueError(
            "Notes are stale; rebuild with `flashcards notes` before publishing or generating audio"
        )
