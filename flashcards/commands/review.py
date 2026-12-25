"""``review`` extra — what Claude flagged, for your information only.

Nothing here holds a card back; there is no human review step.

* words Claude judged not worth a card (``lexemes.ignored``);
* words where Claude doubted the dictionary data (``lexemes.issues``);
* cards the audit left with a doubt (a problem it could not fix), as they read now;
* fun facts generated but hidden for low confidence or dropped by Claude's fact check;
* AI jobs that exhausted their retries.

To change content yourself, edit ``lexicon/lexemes.jsonl`` and mark the
field ``"provenance": {"field": "human"}`` — human edits always win (a word
whose senses you edited is never ignored).
"""

from __future__ import annotations

import csv
import json
from contextlib import closing
from datetime import datetime

from ..db import connect
from ..settings import settings
from ..util import print_banner, table
from ..quality import note_hash
from ..tasks import AUDIT_RULES_VERSION
from .audit import REPORTS_DIR


def run(*, limit: int = 20) -> int:
    print_banner("review — ignored and flagged words, audits, hidden facts, failed jobs (information only)")
    items: list[dict] = []
    with closing(connect()) as conn:
        from ..content_review import grammar_holds

        items.extend(
            {"kind": "ignored drill", "italian": r["key"], "detail": r["reason"]} for r in grammar_holds(conn)
        )
        items.extend(
            {"kind": "ignored word", "italian": f"{r['lemma']} ({r['pos']})", "detail": r["ignored"]}
            for r in conn.execute(
                "SELECT lemma, pos, ignored FROM lexemes WHERE ignored IS NOT NULL "
                "AND id IN (SELECT lexeme_id FROM list_items) ORDER BY lemma"
            )
        )
        for r in conn.execute(
            "SELECT lemma, pos, issues FROM lexemes WHERE coalesce(issues,'[]') NOT IN ('[]','') "
            "AND id IN (SELECT lexeme_id FROM list_items) ORDER BY lemma"
        ):
            items.append(
                {
                    "kind": "flagged",
                    "italian": r["lemma"],
                    "detail": "; ".join(json.loads(r["issues"] or "[]")),
                }
            )
        italian = {}
        for r in conn.execute("SELECT fields_json FROM v4_notes"):
            f = json.loads(r["fields_json"])
            italian[note_hash(f)] = f["Italian"]
        for a in conn.execute(
            "SELECT card_hash, problems FROM audit_reviews WHERE outcome='unresolved' AND rules=?",
            (AUDIT_RULES_VERSION,),
        ):
            if a["card_hash"] in italian:
                problems = json.loads(a["problems"] or "[]")
                issues = "; ".join(f"{p['field']}: {p['issue']}" for p in problems)
                doubts = "; ".join(p["checker"] for p in problems if p["checker"] not in ("ok", ""))
                items.append(
                    {
                        "kind": "audit doubt",
                        "italian": italian[a["card_hash"]],
                        "detail": f"{issues} → {doubts}".strip(" →"),
                    }
                )
        # A fact kept under a word's own id (facts.row_key) is listed under the word.
        word = "coalesce((SELECT display FROM lexemes WHERE id = f.word), f.word)"
        for f in conn.execute(
            f"SELECT {word} AS word, fact, confidence FROM word_facts f WHERE has_fact = 1 AND confidence < ?",
            (settings.facts.min_confidence,),
        ):
            items.append(
                {"kind": "hidden fact", "italian": f["word"], "detail": f"{f['confidence']:.2f}: {f['fact']}"}
            )
        for f in conn.execute(
            f"SELECT {word} AS word, fact FROM word_facts f WHERE has_fact = 1 AND checked = 'drop'"
        ):
            items.append({"kind": "dropped fact", "italian": f["word"], "detail": f["fact"]})
        for j in conn.execute("SELECT kind, subject, error FROM ai_jobs WHERE status = 'failed'"):
            lx = conn.execute("SELECT lemma FROM lexemes WHERE id = ?", (j["subject"],)).fetchone()
            items.append(
                {
                    "kind": f"failed {j['kind']}",
                    "italian": lx[0] if lx else j["subject"][:12],
                    "detail": (j["error"] or "")[:200],
                }
            )
    if not items:
        print("  Nothing to review.")
        return 0
    REPORTS_DIR.mkdir(parents=True, exist_ok=True)
    out = REPORTS_DIR / f"review_{datetime.now():%Y%m%d_%H%M%S}.csv"
    with open(out, "w", newline="", encoding="utf-8") as fh:
        w = csv.DictWriter(fh, fieldnames=["kind", "italian", "detail"])
        w.writeheader()
        w.writerows(items)
    counts: dict[str, int] = {}
    for it in items:
        counts[it["kind"]] = counts.get(it["kind"], 0) + 1
    print(table(["Kind", "Count"], [[k, v] for k, v in counts.items()]))
    print()
    print(
        table(
            ["Kind", "Italian", "Detail"],
            [[i["kind"], i["italian"][:30], i["detail"][:90]] for i in items[:limit]],
        )
    )
    print(f"\n  {len(items)} item(s); full list: {out}")
    return 0
