FROM python:3.12-slim AS base

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1

WORKDIR /app

RUN adduser --disabled-password --gecos "" botuser

COPY pyproject.toml ./
RUN mkdir -p src/hbot && touch src/hbot/__init__.py \
    && pip install --upgrade pip setuptools wheel \
    && pip install . \
    && rm -rf src/hbot

COPY src ./src
COPY scripts ./scripts

RUN pip install --no-deps --no-build-isolation . \
    && mkdir -p /app/data/cache /app/reports \
    && chown -R botuser:botuser /app

USER botuser

CMD ["python", "-u", "-m", "hbot.runner", "--poll-sec", "60"]
