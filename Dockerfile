# Recura gate - the contract check as a service.
#
#   docker build -t recura-gate .
#   docker run --rm -p 127.0.0.1:8000:8000 -e RECURA_API_KEY="$(openssl rand -hex 32)" recura-gate
#   docker compose up            # the same, with PostgreSQL 16 keeping the record
#
# Serves POST /policy/check, contacts, holds and operator records (`recura serve
# --gate-only`). It never loads the decision engine, a language model or shadow mode, and
# never sends a message or moves money. Every route needs RECURA_API_KEY and fails closed,
# and the health check stays unhealthy until the key is set.
# The routes are described in docs/openapi-gate.json.
#
# The benchmark image is Dockerfile.bench.

FROM python:3.13-slim AS wheel

ENV PIP_NO_CACHE_DIR=1 PIP_DISABLE_PIP_VERSION_CHECK=1
WORKDIR /build
# Only what the wheel is built from (setup.py bundles the contract and code lists).
COPY pyproject.toml setup.py README.md LICENSE NOTICE policy.yaml ./
COPY src/ src/
COPY config/ config/
COPY data/razorpay_error_reasons.csv data/stripe_decline_codes.csv data/
COPY data/psp_codes/ data/psp_codes/
COPY data/samples/ data/samples/
RUN pip wheel --no-deps --wheel-dir /wheels .

FROM python:3.13-slim

# The record is SQLite on the volume unless a PostgreSQL or MySQL URL is given (compose.yaml).
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    RECURA_SHADOW_DB=sqlite:////data/recura.db

COPY --from=wheel /wheels /wheels
RUN pip install "$(ls /wheels/recura-*.whl)[api,postgres,mysql]" && rm -rf /wheels

# A fixed, unprivileged user. /data holds the SQLite record when no database URL is set.
RUN groupadd --system --gid 10001 recura \
 && useradd --system --uid 10001 --gid recura --home-dir /home/recura --create-home recura \
 && mkdir /data && chown recura:recura /data
VOLUME ["/data"]
USER 10001:10001
WORKDIR /home/recura

EXPOSE 8000
HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
  CMD ["python", "-c", "import json, urllib.request; h = json.load(urllib.request.urlopen('http://127.0.0.1:8000/health', timeout=4)); assert h['api_key_configured'], 'RECURA_API_KEY is not set'"]

CMD ["recura", "serve", "--gate-only", "--host", "0.0.0.0", "--port", "8000"]
