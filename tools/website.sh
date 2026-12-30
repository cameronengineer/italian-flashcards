#!/bin/bash
# Assemble the public release without provider keys or access to Anki.
set -euo pipefail
cd "$(dirname "$0")/.."
site="${CAMERONENGINEER_SITE:-$PWD/../cameronengineer-site}"
if [ ! -f "$site/build.py" ] || [ ! -f database.sqlite ]; then
    echo "Expected a generator database and the website checkout" >&2
    exit 1
fi
if [ -s database.sqlite-wal ]; then
    echo "The generator has uncheckpointed writes. Finish the running job before exporting." >&2
    exit 1
fi
docker --context desktop-linux build -q -f tools/Dockerfile -t flashcards-checks . >/dev/null
mkdir -p dist
docker --context desktop-linux run --rm --network none \
    -v "$PWD/flashcards:/app/flashcards:ro" -v "$PWD/tools:/app/tools:ro" \
    -v "$PWD/database.sqlite:/app/database.sqlite:ro" \
    -v "$PWD/lists.toml:/app/lists.toml:ro" -v "$PWD/plan.toml:/app/plan.toml:ro" \
    -v "$PWD/settings.toml:/app/settings.toml:ro" -v "$PWD/decks:/app/decks:ro" \
    -v "$PWD/media:/app/media:ro" -v "$PWD/dist:/app/dist" \
    -v "$site/build.py:/site/build.py:ro" -v "$site/content:/site/content" \
    -e PYTHONDONTWRITEBYTECODE=1 -e CAMERONENGINEER_SITE=/site \
    flashcards-checks python -m tools.build_site
