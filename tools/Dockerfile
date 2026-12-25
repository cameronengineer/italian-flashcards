# The toolchain tools/check.sh runs in: Python and the pinned dependencies, no code.
FROM python:3.13-slim
WORKDIR /app
COPY pyproject.toml .
RUN mkdir -p flashcards/commands && touch README.md flashcards/__init__.py flashcards/commands/__init__.py \
    && pip install -q -e ".[dev]"
