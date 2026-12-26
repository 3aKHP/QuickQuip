# ── QuickQuip Docker Image ─────────────────────────────────────────────────
# Multi-purpose non-root image for bot.py, web_api.py, and env-agent.
# Switch via `command:` in docker-compose or `docker run ... python -u web_api.py`.
#
# Build:
#   docker build -t quickquip .
#
# Run services through docker-compose.example.yml, with the project-root .env
# and shared data/config mounts prepared per docs/admin/deployment.md.
# To use the local build, set the config-init, env-agent, quickquip and
# web-admin service images to quickquip in your Compose configuration.
# Its config-init service initializes or migrates LLM configuration before
# starting the bot and Web Admin. For production deployment, see
# prod.example/README.md.

ARG PLAYWRIGHT_BASE_IMAGE=mcr.microsoft.com/playwright/python:v1.58.0-noble

# ── Stage 1: Build frontend ────────────────────────────────────────────────
FROM node:24-slim AS frontend-builder
WORKDIR /build
RUN corepack enable
COPY frontend/package.json frontend/pnpm-lock.yaml ./
RUN pnpm install --frozen-lockfile
COPY frontend/ ./
# vite.config.ts reads the canonical app version from the repository root.
COPY pyproject.toml /pyproject.toml
RUN pnpm build

# ── Stage 2: Python + Playwright runtime ──────────────────────────────────
FROM ${PLAYWRIGHT_BASE_IMAGE}

# ── Mirror selection ──────────────────────────────────────────────────────
# Default: PyPI. Set PIP_INDEX_URL for mainland China mirrors, e.g.:
#   docker build --build-arg PIP_INDEX_URL=https://pypi.tuna.tsinghua.edu.cn/simple \
#                --build-arg PIP_TRUSTED_HOST=pypi.tuna.tsinghua.edu.cn \
#                -t quickquip .
ARG PIP_INDEX_URL
ARG PIP_TRUSTED_HOST
ARG QUICKQUIP_UID=10001
ARG QUICKQUIP_GID=10001

WORKDIR /app
ENV PYTHONUNBUFFERED=1

# ── System deps & non-root user ───────────────────────────────────────────
RUN set -eux; \
    apt-get update; \
    apt-get install -y --no-install-recommends curl; \
    rm -rf /var/lib/apt/lists/*; \
    groupadd -g "${QUICKQUIP_GID}" quickquip; \
    useradd -u "${QUICKQUIP_UID}" -g "${QUICKQUIP_GID}" -m -s /usr/sbin/nologin quickquip

# ── Python deps ───────────────────────────────────────────────────────────
COPY requirements.txt requirements-prod.txt ./
RUN set -eux; \
    if [ -n "${PIP_INDEX_URL:-}" ]; then \
        { \
            printf "[global]\nindex-url = %s\n" "${PIP_INDEX_URL}"; \
            if [ -n "${PIP_TRUSTED_HOST:-}" ]; then \
                printf "trusted-host = %s\n" "${PIP_TRUSTED_HOST}"; \
            fi; \
        } > /etc/pip.conf; \
    fi; \
    if python3 -m ensurepip --version >/dev/null 2>&1; then \
        python3 -m venv /opt/venv; \
    else \
        virtualenv --no-download --no-setuptools /opt/venv; \
    fi; \
    /opt/venv/bin/python -m pip install --no-cache-dir --require-hashes -r requirements-prod.txt; \
    printf '%s\n' \
        'setuptools==84.2.1 --hash=sha256:ca140b45d5325a9478f880e351484f62fef15f336462e449ca0c03c873d589c2' \
        'wheel==0.48.0 --hash=sha256:3217dcc807155e45db462d7ef2431f5ddda0d7273b700d05a67b271ceb1287ab' \
        > /tmp/build-deps.txt; \
    /opt/venv/bin/python -m pip install --no-cache-dir --require-hashes --no-deps -r /tmp/build-deps.txt; \
    for pkg in virtualenv filelock distlib platformdirs; do \
        if python3 -m pip show "$pkg" >/dev/null 2>&1; then \
            python3 -m pip uninstall -y --break-system-packages "$pkg"; \
        fi; \
    done; \
    rm -rf /root/.local/share/virtualenv /etc/pip.conf /tmp/build-deps.txt
ENV VIRTUAL_ENV=/opt/venv \
    PATH="/opt/venv/bin:$PATH"

# ── App source ────────────────────────────────────────────────────────────
COPY bot.py web_api.py ./
COPY LICENSE THIRD-PARTY-NOTICES.md ./
COPY pyproject.toml ./
COPY src/ src/
COPY scripts/maintenance/backfill_chat_archive.py scripts/maintenance/backfill_record_identities.py scripts/maintenance/sync_preset_skills.py scripts/maintenance/reset_niuniu_lengths.py scripts/maintenance/
# --no-deps --no-build-isolation: runtime and hash-pinned build deps already installed above.
# requirements.txt (COPY'd earlier, still present) is read by setuptools dynamic
# deps during metadata generation, so it must remain in the image at this point.
# Remove build-only setuptools/wheel immediately after installation.
RUN set -eux; \
    pip install --no-deps --no-build-isolation --no-cache-dir .; \
    pip uninstall -y setuptools wheel
# NoneBot derives plugin names relative to /app. Provide /app/plugins beside
# the installed package so load_plugins resolves the expected module names.
COPY src/plugins/ plugins/
COPY config/ config/
COPY llm_about/ llm_about/
COPY skills.example/ skills.example/
COPY --from=frontend-builder /build/dist/ frontend/dist/

RUN set -eux; \
    mkdir -p /app/data /home/quickquip \
        /var/lib/quickquip-web /var/lib/quickquip-env-agent \
        /run/quickquip-environment /run/quickquip-environment-write /run/quickquip-web; \
    chown -R quickquip:quickquip /app /home/quickquip \
        /var/lib/quickquip-web /var/lib/quickquip-env-agent \
        /run/quickquip-environment /run/quickquip-environment-write /run/quickquip-web; \
    chmod 2770 /var/lib/quickquip-web /var/lib/quickquip-env-agent \
        /run/quickquip-environment /run/quickquip-environment-write /run/quickquip-web; \
    if [ -d /ms-playwright ]; then \
        chmod -R a+rX /ms-playwright; \
    fi

USER quickquip

EXPOSE 8080 5104

# Default: start the QQ bot
CMD ["python", "-u", "bot.py"]
