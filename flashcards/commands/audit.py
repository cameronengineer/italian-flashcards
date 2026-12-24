"""``audit`` command — every card through levels of review, on your Claude subscription.

See :mod:`flashcards.card_audit` for the levels. Each pass reviews the cards no
review covers yet, fixes what the reviewers, fixer and checker agree on, and
rebuilds the cards; the next pass reviews the cards that changed. A run that
stops at the usage limit carries on where it stopped next time (answers are
cached and every finished card is remembered). The fixes reach Anki at the
next ``./run.sh``.
"""

from __future__ import annotations

import csv
import json
import time
from contextlib import closing
from datetime import datetime
from pathlib import Path

from .. import ai as ai_mod
from .. import card_audit, lexicon, report
from ..ai import AI
from ..db import connect
from ..paths import PROJECT_ROOT
from ..settings import settings
from ..tasks import AUDIT_CHECK, AUDIT_FIX, AUDIT_ITALIAN, AUDIT_MEANING, AUDIT_RULES_VERSION
from ..util import print_banner
from .. import notes as notes_mod

REPORTS_DIR = PROJECT_ROOT / "audit_reports"
LEVELS = (
    (AUDIT_MEANING.name, "meaning reviewer"),
    (AUDIT_ITALIAN.name, "Italian reviewer"),
    (AUDIT_FIX.name, "fixer"),
    (AUDIT_CHECK.name, "checker"),
)


def _usage_lines() -> list[str]:
    out = []
    for name, label in LEVELS:
        u = ai_mod.USAGE.get(name)
        if not u or not u["calls"]:
            continue
        tokens_in = u["input_tokens"] + u["cache_read_input_tokens"] + u["cache_creation_input_tokens"]
        out.append(
            f"{label:<17} {int(u['calls']):>4} calls · {int(tokens_in):>9,} tokens in "
            f"({int(u['cache_read_input_tokens']):,} cached) · {int(u['output_tokens']):>8,} out · "
            f"{u['seconds'] / 60:.1f} min of Claude time"
        )
    return out


def _write_report(path: Path, rows: list) -> None:
    with open(path, "w", newline="", encoding="utf-8") as fh:
        w = csv.writer(fh)
        w.writerow(["deck", "key", "italian", "english", "outcome", "problems", "changes"])
        for card, outcome, found, changes in rows:
            w.writerow(
                [
                    card.deck,
                    card.keys[0],
                    card.text.get("italian", ""),
                    card.text.get("english", ""),
                    outcome,
                    " | ".join(
                        f"{f['by']} · {f['field']}: {f['issue']} → {f['decision']}"
                        + (f" ({f['reason']})" if f["reason"] else "")
                        + ("" if f["checker"] in ("ok", "") else f" · checker: {f['checker']}")
                        for f in found
                    ),
                    " | ".join(
                        f"{ch['change']}"
                        + (f" {ch['tense']} {ch['subject']}" if ch["tense"] else "")
                        + f" = {ch['value']!r}"
                        for ch in changes
                    ),
                ]
            )


def run(
    *,
    decks: list[str] | None = None,
    limit: int | None = None,
    workers: int | None = None,
    out: Path | None = None,
) -> int:
    """Audit the cards; ``limit`` caps the words reviewed in this run (e.g. 3 for a pilot)."""
    print_banner("audit — every card through levels of review (Claude subscription)")
    workers = workers or min(settings.audit.workers, settings.ai.concurrency)
    started = time.monotonic()
    totals: dict[str, int] = {}
    rows: list = []
    media: dict = {}
    changed: set[str] = set()
    errors = 0
    stopped = None
    budget = limit
    with closing(connect()) as conn:
        if lexicon.import_human_edits(conn):  # your edits come first, and are never overwritten
            notes_mod.build(conn)
        ai = AI(conn)
        try:
            for number in range(1, settings.audit.passes + 1):
                groups = card_audit.load_groups(conn, decks=decks)
                if budget is not None:
                    groups = groups[:budget]
                if not groups:
                    if number == 1:
                        print(
                            "  Every card has a review for these rules (version " + AUDIT_RULES_VERSION + ")."
                        )
                    break
                cards = sum(len(g.cards) for g in groups)
                todo = card_audit.units(groups, settings.audit.cards_per_call)
                report.item(
                    f"pass {number}",
                    f"{len(groups):,} words · {cards:,} cards · {len(todo):,} reviewer calls each "
                    f"(models: review {AUDIT_MEANING.task({}).model}/{AUDIT_ITALIAN.task({}).model}, "
                    f"fix {AUDIT_FIX.task({}).model}, check {AUDIT_CHECK.task({}).model})",
                )
                rep = card_audit.run_pass(conn, ai, todo, workers=workers, label=f"pass {number} groups")
                for k, v in rep.outcomes.items():
                    totals[k] = totals.get(k, 0) + v
                rows += rep.rows
                media.update(rep.media)
                errors += rep.errors
                changed |= rep.changed
                if rep.changed:
                    notes_mod.build(conn)  # rebuilt cards with new content go back to level 1
                if rep.stopped:
                    stopped = rep.stopped
                    break
                if not rep.changed or budget is not None:
                    break  # nothing changed, so nothing to re-review (a pilot does one pass)
        finally:
            # Even when interrupted: ./run.sh reads this file back in, and an old copy
            # would undo the fixes just made.
            lexicon.export_jsonl(conn)
    REPORTS_DIR.mkdir(parents=True, exist_ok=True)
    path = out or REPORTS_DIR / f"audit_{datetime.now():%Y%m%d_%H%M%S}.csv"
    _write_report(path, rows)
    print()
    report.item(
        "cards",
        ", ".join(f"{totals.get(k, 0):,} {k}" for k in ("passed", "dismissed", "fixed", "unresolved")),
    )
    report.item("words", f"{len(changed):,} words changed (the next ./run.sh puts them into Anki)")
    if media:
        report.item(
            "media",
            f"{len(media):,} cards miss a picture or recording: " + json.dumps(dict(list(media.items())[:5])),
        )
    if errors:
        report.item("errors", f"{errors} groups got no valid answer; the next run tries them again")
    if stopped:
        report.item("stopped", f"{stopped} → run ./run.sh audit again to carry on")
    for line in _usage_lines():
        report.item("Claude", line)
    report.item("time", report.duration(time.monotonic() - started))
    report.item("report", str(path.relative_to(PROJECT_ROOT) if path.is_relative_to(PROJECT_ROOT) else path))
    return 1 if errors else 0
