# syntax=docker/dockerfile:1

# Base image for both stages. Every runtime dependency (requests, PyExifTool,
# python-dotenv, psycopg[binary]) supports this version on amd64 and arm64.
ARG PYTHON_IMAGE=python:3.15-slim

# -----------------------------------------------------------------------------
# Stage 1: fetch the latest ExifTool release.
#
# ExifTool is pure Perl: the release tarball already contains the `exiftool`
# script plus its `lib/` directory, so nothing needs compiling (no `make`).
# Doing the download in its own stage keeps curl out of the final image.
# -----------------------------------------------------------------------------
FROM ${PYTHON_IMAGE} AS exiftool

# Where ver.txt and the tarball are published. Only overridden for testing.
ARG EXIFTOOL_BASE_URL=https://exiftool.org

RUN apt-get update \
 && apt-get install -y --no-install-recommends ca-certificates curl \
 && rm -rf /var/lib/apt/lists/*

# Cache buster: BuildKit re-fetches a remote ADD on every build and only reuses
# the cached layers below if the file's content is unchanged. A new ExifTool
# release changes ver.txt, which forces a fresh download. (A plain
# `RUN curl .../ver.txt` would be cached forever by the GHA build cache.)
ADD ${EXIFTOOL_BASE_URL}/ver.txt /tmp/exiftool-ver.txt

# exiftool.org only hosts the current tarball; SourceForge is the fallback
# mirror. Extracted to /opt/exiftool as-is (script + lib/ side by side).
RUN set -eu; \
    version="$(tr -d '[:space:]' < /tmp/exiftool-ver.txt)"; \
    tarball="Image-ExifTool-${version}.tar.gz"; \
    echo "Fetching ExifTool ${version}"; \
    curl -fsSL --retry 3 "${EXIFTOOL_BASE_URL}/${tarball}" -o /tmp/et.tgz \
      || curl -fsSL --retry 3 "https://sourceforge.net/projects/exiftool/files/${tarball}/download" -o /tmp/et.tgz; \
    mkdir -p /opt/exiftool; \
    tar -xzf /tmp/et.tgz -C /opt/exiftool --strip-components=1; \
    rm -f /tmp/et.tgz; \
    test -x /opt/exiftool/exiftool

# -----------------------------------------------------------------------------
# Stage 2: runtime image.
# -----------------------------------------------------------------------------
FROM ${PYTHON_IMAGE}

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    PIP_ROOT_USER_ACTION=ignore

# tini: forwards SIGTERM so the exiftool child process shuts down cleanly.
# perl: the slim image only ships perl-base, which lacks modules ExifTool uses.
RUN apt-get update \
 && apt-get install -y --no-install-recommends tini perl \
 && rm -rf /var/lib/apt/lists/*

# ExifTool follows its own symlink to find lib/, so a symlink on PATH works.
COPY --from=exiftool /opt/exiftool /opt/exiftool
RUN ln -s /opt/exiftool/exiftool /usr/local/bin/exiftool \
 && echo "ExifTool $(exiftool -ver)"

# Unprivileged user. UID/GID 1000 matches `user: "1000:1000"` in compose.yml,
# and a real passwd entry stops libpq from failing to look up the local user.
ARG APP_UID=1000
ARG APP_GID=1000
RUN groupadd --gid "${APP_GID}" app \
 && useradd --uid "${APP_UID}" --gid "${APP_GID}" --no-create-home \
        --home-dir /app --shell /usr/sbin/nologin app

WORKDIR /app

# Install dependencies before copying the source so code edits don't
# invalidate this layer. The import check fails the build early if a wheel is
# missing for the target platform (e.g. arm64).
COPY requirements.txt .
RUN pip install -r requirements.txt \
 && python -c "import exiftool, dotenv, requests, psycopg; assert psycopg.pq.__impl__ == 'binary', psycopg.pq.__impl__"

COPY src/ ./src/

RUN mkdir -p /app/logs /app/state \
 && chown app:app /app/logs /app/state

USER app

ENTRYPOINT ["/usr/bin/tini", "--"]
CMD ["python", "-u", "-m", "src.main"]
