"""``audit`` command — every card through levels of review, on your Claude subscription.

See :mod:`flashcards.card_audit` for the levels. Each pass reviews the cards no
review covers yet, fixes what the reviewers, fixer and checker agree on, and
rebuilds the cards; the next pass reviews the cards that changed. A run that
stops at the usage limit carries on where it stopped next time (answers are
cached and every finished card is remembered). Last, the warning boxes no
check covers yet get one. The fixes reach Anki at the next ``./run.sh``.
"""

from __future__ import annotations

import csv
import json
import time
from collections import Counter
from contextlib import closing
from datetime import datetime
from pathlib import Path

from .. import ai as ai_mod
from .. import card_audit, lexicon, report
from ..ai import AI
from ..db import connect
from ..paths import PROJECT_ROOT
from ..settings import settings
from ..tasks import (
    AUDIT_CHECK,
    AUDIT_FIX,
    AUDIT_ITALIAN,
    AUDIT_MEANING,
    AUDIT_RULES_VERSION,
    AUDIT_WARNINGS,
)
from ..util import print_banner
from .. import notes as notes_mod

REPORTS_DIR = PROJECT_ROOT / "audit_reports"
LEVELS = (
    (AUDIT_MEANING.name, "meaning reviewer"),
    (AUDIT_ITALIAN.name, "Italian reviewer"),
    (AUDIT_FIX.name, "fixer"),
    (AUDIT_CHECK.name, "checker"),
    (AUDIT_WARNINGS.name, "warning check"),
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


def _rebuild(conn) -> dict[str, str]:
    """Rebuild the cards; returns the "fixed" ones that still read the same, with
    their true outcome."""
    notes_mod.build(conn)
    return card_audit.settle_fixes(conn)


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
    reports: list[card_audit.PassReport] = []
    stopped = None
    warnings = card_audit.WarningReport()
    budget = limit
    with closing(connect()) as conn:
        # Your edits come first, and are never overwritten. A fix that no card shows yet
        # means that the last audit stopped before it rebuilt them.
        if lexicon.import_human_edits(conn) or card_audit.unconfirmed_fixes(conn):
            _rebuild(conn)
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
                reports.append(rep)
                if rep.changed or rep.outcomes.get("fixed"):
                    # Rebuilt cards with new content go back to level 1.
                    settled = _rebuild(conn)
                    for r in reports:
                        r.settle(settled)
                if rep.stopped:
                    stopped = rep.stopped
                    break
                if not rep.changed or budget is not None:
                    break  # nothing changed, so nothing to re-review (a pilot does one pass)
            if limit is None and not stopped:
                warnings = card_audit.check_warnings(conn, ai, workers=workers, decks=decks)
                stopped = warnings.stopped
                if warnings.dropped:
                    _rebuild(conn)
        finally:
            # Even when interrupted: ./run.sh reads this file back in, and an old copy
            # would undo the fixes just made.
            lexicon.export_jsonl(conn)
    rows = [row for rep in reports for row in rep.rows]
    media = {key: names for rep in reports for key, names in rep.media.items()}
    changed = {lid for rep in reports for lid in rep.changed}
    errors = sum(rep.errors for rep in reports) + warnings.errors
    totals = sum((Counter(rep.outcomes) for rep in reports), Counter())
    REPORTS_DIR.mkdir(parents=True, exist_ok=True)
    path = out or REPORTS_DIR / f"audit_{datetime.now():%Y%m%d_%H%M%S}.csv"
    _write_report(path, rows)
    print()
    report.item(
        "cards",
        ", ".join(
            f"{totals[k]:,} {k}"
            for k in ("passed", "dismissed", "fixed", "unchanged", "unresolved")
            if totals[k] or k != "unchanged"
        ),
    )
    if warnings.checked:
        report.item(
            "warnings", f"{warnings.checked:,} warning lines checked, {len(warnings.dropped):,} taken off"
        )
        for w, why in warnings.dropped:
            report.detail(f"  {w.italian}: {w.other} ({why})")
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
