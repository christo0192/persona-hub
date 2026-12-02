# Worker image: the hub_worker package with its BigQuery and name-detection extras, the small
# English name model, and the model CLI (@openai/codex) at a pinned version, run as its own OS
# user behind the model gate (deploy/worker/hub_model_gate.py).
#
# Build from the repository root (the context is filtered by .dockerignore to worker/ and
# deploy/worker/ only; the private content and env files never enter it):
#   docker build -f deploy/worker/Dockerfile --build-arg CODEX_VERSION=0.169.1 -t hub-worker .
#
# Pins: base images by digest, Python packages by hash (requirements.lock), the CLI by its npm
# lockfile (codex/package-lock.json); CODEX_VERSION must equal the version in that lockfile and
# becomes HUB_CODEX_VERSION_PIN, so the worker's health check fails if another CLI runs.
# No compiler or build tool reaches the final image: Python packages are wheels only (the base
# image has no compiler; setuptools stays in the environment only because spaCy and thinc list
# it as a runtime dependency), the CLI is copied in already installed, and only the node
# runtime binary is taken from the node image (no npm).

ARG PYTHON_IMAGE=python:3.12-slim-bookworm@sha256:44cf1793efa7c7a476bb0f2cff81443f4a072c90c1cb127e2924933daa3e8c64
ARG NODE_IMAGE=node:22-bookworm-slim@sha256:be979e5523c76fa4d5ca4ebd3099078f220aa47ec39c48ad5b5df9314debd6eb

# --- the model CLI, installed from its lockfile ---------------------------------------------
FROM ${NODE_IMAGE} AS cli
ARG CODEX_VERSION=0.169.1
WORKDIR /opt/hub-model-cli
COPY deploy/worker/codex/package.json deploy/worker/codex/package-lock.json ./
RUN npm ci --omit=dev --ignore-scripts --no-audit --no-fund \
 && installed="$(node -p 'require("./node_modules/@openai/codex/package.json").version')" \
 && if [ "$installed" != "$CODEX_VERSION" ]; then \
      echo "CODEX_VERSION=$CODEX_VERSION but the lockfile installs $installed" >&2; exit 1; fi \
 && rm -rf /root/.npm

# --- the worker and its Python packages, in a virtual environment -------------------------------
FROM ${PYTHON_IMAGE} AS build
ENV PIP_NO_CACHE_DIR=1 PIP_DISABLE_PIP_VERSION_CHECK=1 PYTHONDONTWRITEBYTECODE=1
RUN python -m venv /opt/venv
COPY deploy/worker/requirements.lock /tmp/requirements.lock
RUN /opt/venv/bin/pip install --require-hashes --only-binary :all: --no-deps -r /tmp/requirements.lock
COPY worker/pyproject.toml /src/worker/pyproject.toml
COPY worker/src /src/worker/src
RUN /opt/venv/bin/pip install --no-deps --no-build-isolation /src/worker \
 && /opt/venv/bin/pip check \
 && /opt/venv/bin/python -c "import hub_worker, spacy; spacy.load('en_core_web_sm')" \
 && /opt/venv/bin/python -c "import google.cloud.bigquery, hub_worker.__main__, hub_worker.sources.bigquery" \
 && /opt/venv/bin/python -m compileall -q /opt/venv/lib

# --- the image that runs ----------------------------------------------------------------------
FROM ${PYTHON_IMAGE}
ARG CODEX_VERSION=0.169.1
LABEL org.opencontainers.image.title="persona-hub-worker" \
      org.opencontainers.image.description="Persona Hub worker with the model CLI behind its own OS user"

# Two unprivileged users with fixed ids (the entrypoint and the selftest rely on them), no
# login shell, no home in the image. setuid and setgid bits are removed from every program, so
# nothing in the image can raise a process's rights.
RUN groupadd --system --gid 10001 hub \
 && useradd --system --uid 10001 --gid hub --no-create-home --home-dir /nonexistent --shell /usr/sbin/nologin hub \
 && groupadd --system --gid 10002 codexrun \
 && useradd --system --uid 10002 --gid codexrun --no-create-home --home-dir /data/codex --shell /usr/sbin/nologin codexrun \
 && find / -xdev \( -perm -4000 -o -perm -2000 \) -type f -exec chmod ug-s {} + \
 && mkdir -p /data /usr/local/lib/hub-model

COPY --from=cli /usr/local/bin/node /usr/local/bin/node
COPY --from=cli /opt/hub-model-cli /opt/hub-model-cli
COPY --from=build /opt/venv /opt/venv
COPY deploy/worker/hub_model_gate.py deploy/worker/hub_watchdog.py deploy/worker/selftest.sh /usr/local/lib/hub-model/
COPY deploy/worker/entrypoint.sh /usr/local/bin/hub-entrypoint
COPY deploy/worker/hub-model deploy/worker/hub-codex-login deploy/worker/hub-run /usr/local/bin/
RUN ln -s /opt/hub-model-cli/node_modules/@openai/codex/bin/codex.js /usr/local/bin/codex \
 && chmod 0755 /usr/local/bin/hub-entrypoint /usr/local/bin/hub-model /usr/local/bin/hub-codex-login \
      /usr/local/bin/hub-run \
      /usr/local/lib/hub-model/selftest.sh \
 && chmod 0644 /usr/local/lib/hub-model/hub_model_gate.py /usr/local/lib/hub-model/hub_watchdog.py \
 && chmod -R a-w,a+rX /opt/venv /opt/hub-model-cli /usr/local/lib/hub-model \
 && /usr/local/bin/codex --version

ENV PATH=/opt/venv/bin:/usr/local/bin:/usr/bin:/bin \
    PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    HUB_CODEX_BIN=/usr/local/bin/hub-model \
    HUB_CODEX_BIN_ARGS= \
    HUB_CODEX_VERSION_PIN=${CODEX_VERSION} \
    HUB_PRIVATE_DIR=/data/private \
    HUB_HEALTH_HOST=0.0.0.0 \
    HUB_HEALTH_PORT=8080

# Starts as root only to prepare the volume and drop privileges (see entrypoint.sh); the worker
# runs as hub and the model CLI as codexrun. The file system is written only under /data (the
# volume), /run and /tmp; the image's own files belong to root and cannot be changed by either user.
WORKDIR /tmp
ENTRYPOINT ["/usr/local/bin/hub-entrypoint"]
