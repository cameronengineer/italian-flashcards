"""Images through Codex CLI on your ChatGPT plan (no API key, no per-image bill).

``codex exec`` runs non-interactively in a scratch directory with its
built-in image generation; we ask it to save one PNG there, then copy it
into ``media/images/<md5(image_key)>.png``. Text AI is unaffected by its
limits and outages. Existing images are never overwritten or deleted.

A run makes as many images as the plan allows. When Codex says it can't make
more (usage limit, credits used up, logged out), image work stops for the rest
of the run (:func:`stopped`) instead of waiting; the remaining images are made
by a later run. Before the time Codex gave (:func:`reset_time`) a run tries one
image and makes the rest only if that works: limits are sometimes lifted early.
After a network or server error the queue does other work and tries again every
few minutes, as it does for Claude (:class:`flashcards.ai.Gate`).
"""

from __future__ import annotations

import shutil
import subprocess
import tempfile
import time
import json
import re
from datetime import datetime, timedelta
from pathlib import Path

from PIL import Image

from .ai import AIError, AIUnavailable, Gate, classify
from .paths import IMAGE_DIR
from .settings import settings
from .util import md5_hex
from .assets import valid_image
from .runtime import run_process
from .pool import STOP

CODEX = "codex"
gate = Gate("Codex")


class ImagesStopped(AIError):
    """Codex can't make more images in this run (usage limit, credits, login)."""


#: Codex's ways of saying "no more now". Matched against its output with the
#: prompt removed, so a word's own meaning ("credit", "limit") can't trigger it.
_STOP = re.compile(
    r"usage[ _-]?limit|limit (?:reached|exceeded)|hit (?:your|the) [\w ]{0,30}limit|rate[ _-]?limit"
    r"|too many requests|quota|out of credits|insufficient credits|credits? (?:exhausted|used up|depleted)"
    r"|purchase (?:more )?credits|not logged in|logged out|log in again|please log ?in|unauthori[sz]ed",
    re.IGNORECASE,
)

#: Why images stopped in this run, once they have (a process is one run).
_stopped: list[str] = []


def stopped() -> str | None:
    """Why Codex won't be asked for more images in this run, or None."""
    return _stopped[0] if _stopped else None


#: Codex was logged out at the last check. Unlike a stop, it is checked again every
#: round: the check also fails when the Mac is only busy, and you may log in meanwhile.
logged_out = False
LOGGED_OUT = "Codex is not logged in (run `codex login` once)"


def stop(reason: str) -> None:
    if not _stopped:
        _stopped.append(reason)


def _stop_reason(text: str) -> str | None:
    """The line of Codex's output that says it can't make more images, or None."""
    for line in reversed(text.splitlines()):
        if _STOP.search(line):
            return " ".join(line.split())[:300]
    return None


#: "try again at 5:10 PM" (today) or "try again at Dec 25th, 2026 3:10 AM" (another
#: day), in this Mac's time; or how long to wait: "try again in 4 days 2 hours".
_RESETS_AT = re.compile(
    r"try again at (?:([a-z]{3}) (\d{1,2})(?:st|nd|rd|th), (\d{4}) )?(\d{1,2}:\d{2} [ap]m)\b", re.IGNORECASE
)
_RESETS_IN = re.compile(r"try again in ((?:\d{1,3} (?:day|hour|minute)s?\b[, ]*)+)", re.IGNORECASE)
#: ChatGPT's longest limit is weekly: a time further away was misread.
_LONGEST_WAIT = timedelta(days=7)


def reset_time(message: str) -> datetime | None:
    """When a usage-limit message says to try again, or None: no time in it, one that
    has passed already, or one that can't be right."""
    now = datetime.now()
    if at := _RESETS_AT.search(message):
        month, day, year, clock = at.groups()
        date = f"{month} {day} {year}" if month else f"{now:%b %d %Y}"
        try:
            until = datetime.strptime(f"{date} {clock}", "%b %d %Y %I:%M %p")
        except ValueError:
            return None
    elif span := _RESETS_IN.search(message):
        parts = re.findall(r"(\d+) (day|hour|minute)", span[1].lower())
        until = now + timedelta(**{unit + "s": int(n) for n, unit in parts})
    else:
        return None
    return until.astimezone() if now < until <= now + _LONGEST_WAIT else None


STYLE = (
    "Flat design, minimalist, icon-like illustration with soft colours on a plain light "
    "background, square format. Original artwork only: no text, letters, numbers, captions, "
    "logos, brands, flags with writing, or recognisable copyrighted characters."
)


def logged_in() -> bool:
    if not shutil.which(CODEX):
        return False
    try:
        out = subprocess.run([CODEX, "login", "status"], capture_output=True, text=True, timeout=30)
    except (OSError, subprocess.TimeoutExpired):
        return False
    text = (out.stdout + out.stderr).lower()
    return out.returncode == 0 and "not logged in" not in text


def image_prompt(italian: str, meaning: str, pos: str | None, hint: str | None = None) -> str:
    """What Codex is asked to draw: the English meaning, narrowed by the card's hint
    (iron: metal; second: unit of time). Italian words that look English or have
    other meanings (il water, la spina) must not decide the picture, nor the hint's
    own words (language: specific tongue)."""
    style = STYLE
    if pos == "num":
        subject = f"the number {meaning}"
        style = STYLE.replace(
            "no text, letters, numbers, captions,",
            f"the numeral {meaning} drawn as a friendly graphic is the only text allowed; no words, captions,",
        )
    elif pos == "letter":
        subject = f"the letter {meaning} of the alphabet"
        style = STYLE.replace(
            "no text, letters, numbers, captions,",
            f"the single letter {meaning} drawn as a friendly graphic is the only text allowed; no words, captions,",
        )
    else:
        word = {"meaning": meaning, "hint": hint, "italian": italian, "pos": pos}
        data = json.dumps({k: v for k, v in word.items() if v}, ensure_ascii=False)
        subject = (
            f"the English meaning in this JSON data: {data}. Draw that meaning only. "
            + ("The hint only tells which sense of it is meant: don't draw the hint. " if hint else "")
            + "The Italian word is there for reference: never read it as an English word it looks like, "
            "and ignore any other meanings it has"
        )
        if pos in ("conj", "prep", "pron", "article", "adv", "intj", "phrase"):
            subject += " (an abstract idea: show a simple scene or symbol that suggests it)"
    return (
        "Use your image generation tool to create exactly one image for a language-learning "
        f"flashcard. Subject: {subject}. {style} Save the image as card.png in the current "
        "directory (copy the generated file there if your tool saved it elsewhere). Do not "
        "create or modify any other files."
    )


_PATH = re.compile(r"(/[^\s\"'`<>|]+\.(?:png|jpe?g|webp))", re.I)


def _reported_image(output: str, since: float) -> Path | None:
    """The image this run reported saving (its own output names the file), so
    concurrent runs sharing ~/.codex/generated_images never swap images."""
    for raw in reversed(_PATH.findall(output)):
        p = Path(raw)
        try:
            if p.is_file() and p.stat().st_mtime >= since and valid_image(p):
                return p
        except OSError:
            continue
    return None


def _run(prompt: str, dest: Path, timeout: int) -> bool:
    started = time.time() - 1
    with tempfile.TemporaryDirectory(prefix="codex-img-") as tmp:
        cmd = [
            CODEX,
            "exec",
            "--skip-git-repo-check",
            "--ephemeral",
            "--color",
            "never",
            "-C",
            tmp,
            "--sandbox",
            "workspace-write",
            prompt,
        ]
        try:
            proc = run_process(cmd, timeout=timeout, stop=STOP)
        except FileNotFoundError as exc:
            raise AIError("Codex CLI not installed (npm i -g @openai/codex)") from exc
        except subprocess.TimeoutExpired as exc:
            raise AIError(f"codex exec: no image within {exc.timeout}s") from exc
        out = (proc.stdout or "") + (proc.stderr or "")
        # Codex echoes the prompt: the word and its meaning must not read as an error.
        said = out.replace(prompt, "")
        img = Path(tmp) / "card.png"
        if proc.returncode == 0 and not valid_image(img):
            img = _reported_image(out, started) or img
        if proc.returncode != 0 or not valid_image(img):
            reason = _stop_reason(said)
            if reason:  # with or without an exit code: Codex sometimes just says it
                raise ImagesStopped(reason)
            if proc.returncode != 0 or "error" in said.lower():
                raise classify(f"codex exec: {said.strip()[-400:]}")
            raise AIError(f"codex exec produced no image: {said.strip()[-200:]}")
        dest.parent.mkdir(parents=True, exist_ok=True)
        tmp_dest = dest.with_suffix(".tmp.png")
        with Image.open(img) as im:
            im.convert("RGB").save(tmp_dest, "PNG")
        if dest.exists():  # never overwrite an existing image
            tmp_dest.unlink(missing_ok=True)
            return True
        tmp_dest.replace(dest)
        return True


def generate(
    image_key: str,
    italian: str,
    meaning: str,
    pos: str | None,
    hint: str | None = None,
    *,
    timeout: int | None = None,
) -> Path:
    """Generate the image for ``image_key`` (skips if it already exists)."""
    dest = IMAGE_DIR / f"{md5_hex(image_key.strip())}.png"
    if dest.exists():
        if not valid_image(dest):
            raise AIError(f"Existing image is invalid; preserved for recovery: {dest}")
        return dest
    if stopped():
        raise ImagesStopped(stopped())
    prompt = image_prompt(italian, meaning, pos, hint)
    try:
        gate.call(lambda: _run(prompt, dest, timeout or settings.images.codex_timeout))
    except ImagesStopped as exc:
        stop(str(exc))
        raise
    return dest


__all__ = [
    "generate",
    "logged_in",
    "image_prompt",
    "stopped",
    "stop",
    "reset_time",
    "ImagesStopped",
    "AIUnavailable",
]
