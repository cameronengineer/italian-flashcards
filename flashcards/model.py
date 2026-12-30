"""Stable v4 Anki field order and card templates."""

import json

from . import decks

MODEL_NAME = "Italian Flashcard v4"
FIELDS = [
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
    "FactTitle",
    "Image",
    "Audio",
    "Recognition",
    "Production",
    "Source",  # no longer filled or shown; kept so Anki's notetype keeps its fields
    "Key",
    # Red / orange boxes for Italian that is easy to mix up (confusables.py).
    # Last, so fields read by position (tools/build_site.py) keep their places.
    "Caution",
]
# ── v4 notetype (created and kept in sync by the reconciler) ───────────────

CSS = """
.card { font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, Helvetica, Arial, sans-serif;
  font-size: 18px; text-align: center; color: #333; background-color: #f4f4f9; padding: 10px; }
.card-container { background-color: white; border-radius: 15px; padding: 20px;
  box-shadow: 0 2px 5px rgba(0,0,0,0.1); max-width: 90%; margin: 0 auto; }
.meta-row { display: flex; justify-content: center; flex-wrap: wrap; gap: 8px; margin-bottom: 16px; }
.pill { display: inline-block; padding: 4px 12px; border-radius: 999px; font-size: 0.75em;
  font-weight: 600; text-transform: uppercase; letter-spacing: 0.05em; }
.pill.type { background-color: #f3e8ff; color: #6b21a8; }
.pill.tense { background-color: #ede9fe; color: #5b21b6; }
.pill.subject { background-color: #fce7f3; color: #9d174d; }
.pill.phrase { background-color: #fef3c7; color: #92400e; }
.pill.preposition { background-color: #fef9c3; color: #713f12; }
.pill.number { background-color: #e0f2fe; color: #075985; }
.pill.register { background-color: #fee2e2; color: #991b1b; }
.pill.practice, .pill.source { background-color: #dcfce7; color: #166534; }
.front-text { font-size: 2em; font-weight: 700; color: #2c3e50; line-height: 1.3; }
.hint { margin-top: 6px; color: #6b7280; font-size: 0.9em; font-style: italic; }
.back-highlight { font-size: 2em; font-weight: 700; color: #e74c3c; margin-bottom: 8px; }
.ipa { color: #6b7280; font-size: 0.95em; margin-top: 4px; }
.details, .forms { font-size: 1.05em; color: #6b7280; font-style: italic; line-height: 1.5; margin-top: 6px; }
.forms { font-style: normal; color: #374151; }
.example { margin: 14px auto 0; max-width: 34em; color: #374151; font-size: 0.95em; line-height: 1.5; }
.example .src { color: #9ca3af; font-size: 0.85em; }
.example .literal { color: #6b7280; font-size: 0.88em; }
.note { margin-top: 10px; color: #4b5563; font-size: 0.9em; }
.fact { margin: 16px auto 0; max-width: 34em; padding: 10px 14px; border-left: 4px solid #f59e0b;
  border-radius: 8px; background-color: #fffbeb; color: #78350f; font-size: 0.85em; line-height: 1.5; text-align: left; }
.fact-title { display: block; font-size: 0.75em; font-weight: 700; text-transform: uppercase;
  letter-spacing: 0.06em; color: #b45309; margin-bottom: 2px; }
.caution { margin: 12px auto 0; max-width: 34em; padding: 8px 12px; border: 2px solid; border-radius: 8px;
  font-size: 0.85em; line-height: 1.5; text-align: left; }
.caution-title { display: block; font-size: 0.75em; font-weight: 700; text-transform: uppercase;
  letter-spacing: 0.06em; margin-bottom: 2px; }
.caution.same { border-color: #dc2626; background-color: #fef2f2; color: #991b1b; }
.caution.lookalike { border-color: #ea580c; background-color: #fff7ed; color: #9a3412; }
.card-image { margin: 12px 0; }
.card-image img { max-height: 420px; max-width: 100%; border-radius: 10px; }
hr#answer { border: 0; border-top: 1px solid #ddd; margin: 20px 0; }
.nightMode .card, .night_mode .card { background-color: #1f2937; color: #e5e7eb; }
.nightMode .card-container, .night_mode .card-container { background-color: #111827; }
.nightMode .front-text, .night_mode .front-text { color: #f3f4f6; }
.nightMode .forms, .night_mode .forms, .nightMode .example, .night_mode .example { color: #d1d5db; }
.nightMode .example .literal, .night_mode .example .literal { color: #9ca3af; }
.nightMode .fact, .night_mode .fact { background-color: #3b2a12; color: #fde68a; }
.nightMode .fact-title, .night_mode .fact-title { color: #fbbf24; }
.nightMode .caution.same, .night_mode .caution.same { background-color: #3f1416; color: #fecaca; border-color: #f87171; }
.nightMode .caution.lookalike, .night_mode .caution.lookalike { background-color: #3b1d0b; color: #fed7aa; border-color: #fb923c; }
"""

#: Red / orange look-alike boxes, on the answer side only so they never give the answer away.
_CAUTION = "\n  {{#Caution}}{{Caution}}{{/Caution}}"

#: AnkiWeb never autoplays recordings (the Anki apps do), so a small script plays
#: them there: on every card in the pipeline's decks, and only on AnkiWeb.
AUTOPLAY_PREFIX = decks.PREFIX


def _autoplay(side: str) -> str:
    """The AnkiWeb autoplay script for one side: "question" plays the front's
    recording (not again when the answer repeats the front), "answer" plays the
    first recording below the answer line."""
    return f"""
<div class="fc-autoplay" data-deck="{{{{Deck}}}}" data-side="{side}" hidden></div>
<script>
(function () {{
  var prefix = {json.dumps(AUTOPLAY_PREFIX)};
  if (!/(^|\\.)(ankiweb|ankiuser)\\.net$/.test(location.hostname)) return;
  var marks = document.querySelectorAll(".fc-autoplay");
  var mark = marks[marks.length - 1];
  if (!mark || (mark.getAttribute("data-deck") || "").indexOf(prefix) !== 0) return;
  var answer = document.getElementById("answer");
  if (mark.getAttribute("data-side") === "question" && answer) return;
  setTimeout(function () {{
    var sounds = Array.prototype.slice.call(document.querySelectorAll("audio")).filter(function (a) {{
      return !answer || (answer.compareDocumentPosition(a) & Node.DOCUMENT_POSITION_FOLLOWING);
    }});
    if (!sounds.length) return;
    var playing = sounds[0].play();
    if (playing && playing.catch) playing.catch(function () {{}});
  }}, 0);
}})();
</script>"""


_EXTRAS = """
  {{#Details}}<div class="details">{{Details}}</div>{{/Details}}
  {{#Forms}}<div class="forms">{{Forms}}</div>{{/Forms}}
  {{#Example}}<div class="example">{{Example}}</div>{{/Example}}
  {{#Note}}<div class="note">{{Note}}</div>{{/Note}}
  {{#Fact}}<div class="fact"><span class="fact-title">{{FactTitle}}</span>{{Fact}}</div>{{/Fact}}
"""

TEMPLATES = [
    {
        "Name": "Recognition",
        "Front": """{{#Recognition}}
<div class="card-container">
  {{Labels}}
  <div class="front-text">{{Italian}}</div>
  {{#IPA}}<div class="ipa">{{IPA}}</div>{{/IPA}}
  {{Audio}}
</div>"""
        + _autoplay("question")
        + """
{{/Recognition}}""",
        "Back": """{{FrontSide}}
<hr id="answer">
<div class="card-container">
  <div class="back-highlight">{{English}}</div>
  {{#Hint}}<div class="hint">{{Hint}}</div>{{/Hint}}"""
        + _CAUTION
        + """
  {{#Image}}<div class="card-image">{{Image}}</div>{{/Image}}"""
        + _EXTRAS
        + "</div>",
    },
    {
        "Name": "Production",
        "Front": """{{#Production}}
<div class="card-container">
  {{#Image}}<div class="card-image">{{Image}}</div>{{/Image}}
  {{Labels}}
  <div class="front-text">{{English}}</div>
  {{#Hint}}<div class="hint">{{Hint}}</div>{{/Hint}}
</div>
{{/Production}}""",
        "Back": """{{FrontSide}}
<hr id="answer">
<div class="card-container">
  <div class="back-highlight">{{Italian}}</div>
  {{#IPA}}<div class="ipa">{{IPA}}</div>{{/IPA}}
  {{Audio}}"""
        + _autoplay("answer")
        + _CAUTION
        + _EXTRAS
        + "</div>",
    },
]
