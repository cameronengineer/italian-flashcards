#!/bin/bash
# Use --format to format first. Otherwise run every test and the linter in Docker, at the same time.
# Only the code goes into the container: never the database, the media or the decks.
# The code and the tests' files are kept in memory, so a full Docker disk can't fail them.
set -eu
cd "$(dirname "$0")/.."
image=flashcards-checks
docker="docker --context desktop-linux"
work=$(mktemp -d)
trap 'rm -rf "$work"' EXIT

$docker build -q -t "$image" -f tools/Dockerfile . >/dev/null
if [ "${1:-}" = --format ]; then
    $docker run --rm -v "$PWD/flashcards:/app/flashcards" -v "$PWD/tests:/app/tests" \
        -v "$PWD/tools:/app/tools" "$image" ruff format -q flashcards tests tools
fi

# git's view of the working tree: tracked files plus new ones that aren't ignored.
git ls-files -z --cached --others --exclude-standard | while IFS= read -r -d '' f; do
    if [ -e "$f" ]; then printf '%s\0' "$f"; fi
done >"$work/files"
COPYFILE_DISABLE=1 tar --no-xattrs --null -T "$work/files" -cf "$work/code.tar"

run() {
    $docker run --rm --tmpfs /app:exec,size=256m --tmpfs /tmp:exec,size=1g \
        -v "$work/code.tar:/code.tar:ro" "$image" sh -c "tar -xf /code.tar && $1"
}
run "python -m unittest discover -s tests -t ." >"$work/tests" 2>&1 &
tests=$!
run "ruff check . && ruff format --check flashcards tests tools" >"$work/lint" 2>&1 &
lint=$!
code=0
wait $tests || code=1
wait $lint || code=1
cat "$work/tests" "$work/lint"
exit $code
