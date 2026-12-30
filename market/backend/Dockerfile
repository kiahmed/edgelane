# EdgeLane backends — one Dockerfile, two images (docs/simmer_path_a_spec.md §12.5).
#
#   BACKEND=core     Matrix + Torque + the Level Engine   → edgelane-backend
#   BACKEND=simmer   Simmer only                          → facades-simmer-engine
#
# Each image holds only the files its own start-up can reach: the first stage reads the
# imports (tools/image_closure.py) and deletes the rest, so no layer ever contains the
# other product's code. The base, the dependencies and the security pins are shared.
#
# Config + Tradier tokens are NOT baked in: they are bind-mounted at runtime (see
# deploy/docker-compose.yml) so secrets never live in an image.
#
# Build context = market/backend/.  Built/run via deploy/docker-compose.yml, which passes
# BACKEND. There is no default: a build that does not say which image it wants fails.

FROM python:3.11-slim AS source
ARG BACKEND
WORKDIR /src
COPY pyproject.toml ./
COPY app ./app
COPY ui ./ui
COPY tools ./tools
COPY level_engine ./level_engine
RUN set -eu; \
    python tools/image_closure.py "${BACKEND:?pass --build-arg BACKEND=core or simmer}" --check; \
    python tools/image_closure.py "$BACKEND" --prune /src; \
    case "$BACKEND" in \
      core)   rm -rf tools ;; \
      simmer) rm -rf ui level_engine ;; \
    esac

FROM python:3.11-slim
ARG BACKEND

# Faster, quieter pip + unbuffered logs for `docker logs`.
ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

WORKDIR /srv

# curl is used by the compose healthcheck.
RUN apt-get update \
 && apt-get install -y --no-install-recommends curl \
 && rm -rf /var/lib/apt/lists/*

# Editable install: keeps the source tree in /srv so the Torque route can resolve
# ui/torque.html relative to app/ (it walks parents[2] → /srv/ui). pyproject's
# [tool.setuptools.packages.find] scopes packaging to app* + level_engine*, so ui/ and
# tools/ don't trip setuptools' flat-layout "multiple top-level packages" guard.
# core: the Level Engine (docs/matrix_spec.md) runs from this image with its own entrypoint
# (`python -m level_engine.main`). simmer: tools/ holds its admin scripts, run by path.
COPY --from=source /src ./
RUN pip install -e . \
 # The Webull SDK declares cryptography<42, but only its UNUSED RSA private-key
 # signer imports cryptography — our app-key auth path (and PyJWT's Supabase
 # JWT verification) use HMAC/stdlib + a modern cryptography. Override the SDK's
 # dead-weight pin so the auth backend ships current crypto, not a 2-yr-old one.
 # (Verified: SDK + option preview + ES256 JWT all work on cryptography>=43.)
 && pip install --upgrade 'cryptography>=43' \
 # Simmer live trading (SnapTrade), Simmer's image only. Its own step: it needs
 # cryptography>=43, which the Webull SDK's pin above would make unresolvable in one
 # install (see pyproject.toml).
 && if [ "$BACKEND" = simmer ]; then pip install 'snaptrade-python-sdk==13.4.22'; fi

# DuckDB lives under ~/.edgelane (DB_PATH in the config) — persisted by a
# named volume in compose. CORS origins, tokens, market-hours gating all come
# from the mounted config file via EDGELANE_MARKET_CONFIG.
# The role is the image's own: the other role's code is not in here.
ENV EDGELANE_MARKET_CONFIG=/config/edgelane_market.config \
    EDGELANE_ROLE=${BACKEND}

EXPOSE 8789

# Host/port are CLI-driven (override the config's 127.0.0.1) so the tunnel
# sidecar can reach the app across the container network.
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8789"]
