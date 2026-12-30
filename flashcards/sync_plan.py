"""Per-note Anki diff. No database or network operations."""

from __future__ import annotations

import json
import re
from typing import TYPE_CHECKING
from .model import FIELDS, MODEL_NAME
from .ownership import OWNER_TAG, tags_for

if TYPE_CHECKING:
    from .reconcile import Plan, AnkiNote

_IMG = re.compile(r'<img src="([^"]+)"')
_SND = re.compile(r"\[sound:([^\]]+)\]")


def _media_names(fields: dict) -> set[str]:
    text = " ".join(fields.values())
    return set(_IMG.findall(text)) | set(_SND.findall(text))


def _plan_note(plan: Plan, row: dict, existing: AnkiNote | None, anki_media: set[str]) -> None:
    """What one ready note needs in Anki: added, or updated, moved and suspended."""
    fields = json.loads(row["fields_json"])
    tags = row["tags"].split() + [OWNER_TAG]
    plan.media |= _media_names(fields) - anki_media
    if existing is None:
        if fields["Recognition"] or fields["Production"]:
            plan.add.append(
                {
                    "deckName": row["deck"],
                    "modelName": MODEL_NAME,
                    "fields": fields,
                    "tags": tags,
                    "options": {"allowDuplicate": True},
                    "_sort": row["sort_order"],
                }
            )
        return
    # AnkiConnect cannot delete one template's card without deleting
    # its whole note. Disable/suspend that direction, regardless of history.
    for cid, template in existing.templates.items():
        if not fields[template] and existing.cards_info.get(cid, {}).get("queue") != -1:
            plan.suspend.append(cid)
    wanted_tags = tags_for(existing.tags, tags)
    if any(existing.fields.get(f, "") != fields.get(f, "") for f in FIELDS) or set(existing.tags) != set(
        wanted_tags
    ):
        plan.update.append((existing, {"fields": fields, "tags": wanted_tags}))
    if existing.decks != {row["deck"]}:
        plan.move.append((existing.cards, row["deck"]))
