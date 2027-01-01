# syntax=docker/dockerfile:1

# Base image for both stages. Every runtime dependency (requests, PyExifTool,
# python-dotenv) supports this version on amd64 and arm64. It is pinned to a
# digest, which Dependabot keeps current: not in an ARG, which it doesn't
# update. Both FROM lines must name the same one.

# -----------------------------------------------------------------------------
# Stage 1: fetch the pinned ExifTool release.
#
# ExifTool is pure Perl: the release tarball already contains the `exiftool`
# script plus its `lib/` directory, so nothing needs compiling (no `make`).
# Doing the download in its own stage keeps curl out of the final image.
# -----------------------------------------------------------------------------
FROM python:3.15-slim@sha256:0f67aa500f18586fe4e9bb124c4431661e28e5254fddab76027fc8b8fc751b8a AS exiftool

# Pinned ExifTool version and the SHA-256 of its tarball, as published in
# https://exiftool.org/checksums-<version>.txt. Bumped by the "Update
# ExifTool" workflow (.github/workflows/update-exiftool.yml), which opens a
# PR when a new release appears. Keep both lines in this exact form; that
# workflow edits them with sed.
ARG EXIFTOOL_VERSION=13.69
ARG EXIFTOOL_SHA256=6426f72d4c1e4f5893f0d00da7b4131512c31722bed07fc15f189f50b2c9af36

RUN apt-get update \
 && apt-get install -y --no-install-recommends ca-certificates curl \
 && rm -rf /var/lib/apt/lists/*

# exiftool.org no longer serves tarballs itself. SourceForge (the official
# download link) and CPAN both keep every past release, so a pinned version
# stays downloadable. Each candidate must match the pinned checksum; that
# also rejects an HTML error page served with a 200 status. Because the
# inputs are pinned, BuildKit caches this layer until the version changes.
# Extracted to /opt/exiftool as-is (script + lib/ side by side).
RUN set -eu; \
    tarball="Image-ExifTool-${EXIFTOOL_VERSION}.tar.gz"; \
    echo "Fetching ExifTool ${EXIFTOOL_VERSION}"; \
    ok=""; \
    for url in \
        "https://sourceforge.net/projects/exiftool/files/${tarball}/download" \
        "https://cpan.metacpan.org/authors/id/E/EX/EXIFTOOL/${tarball}"; do \
      if curl -fsSL --retry 3 --connect-timeout 20 --max-time 300 "$url" -o /tmp/et.tgz \
         && echo "${EXIFTOOL_SHA256}  /tmp/et.tgz" | sha256sum -c -; then \
        ok=1; echo "Downloaded from ${url}"; break; \
      fi; \
      echo "Download or checksum failed: ${url}" >&2; \
    done; \
    test -n "$ok" || { echo "Could not fetch a verified ${tarball}" >&2; exit 1; }; \
    mkdir -p /opt/exiftool; \
    tar -xzf /tmp/et.tgz -C /opt/exiftool --strip-components=1; \
    rm -f /tmp/et.tgz; \
    test -x /opt/exiftool/exiftool

# -----------------------------------------------------------------------------
# Stage 2: runtime image.
# -----------------------------------------------------------------------------
FROM python:3.15-slim@sha256:0f67aa500f18586fe4e9bb124c4431661e28e5254fddab76027fc8b8fc751b8a

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    PIP_ROOT_USER_ACTION=ignore

# tini: forwards SIGTERM so the exiftool child process shuts down cleanly.
# perl: the slim image only ships perl-base, which lacks modules ExifTool uses.
# libio-compress-brotli-perl: JPEG XL files usually hold compressed metadata,
# which ExifTool can neither read nor write without it.
RUN apt-get update \
 && apt-get install -y --no-install-recommends tini perl libio-compress-brotli-perl \
 && rm -rf /var/lib/apt/lists/*

# ExifTool follows its own symlink to find lib/, so a symlink on PATH works.
COPY --from=exiftool /opt/exiftool /opt/exiftool
RUN ln -s /opt/exiftool/exiftool /usr/local/bin/exiftool \
 && perl -MIO::Compress::Brotli -MIO::Uncompress::Brotli -e 1 \
 && echo "ExifTool $(exiftool -ver)"

# Unprivileged user. UID/GID 1000 matches `user: "1000:1000"` in compose.yml.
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
 && python -c "import exiftool, dotenv, requests"

COPY src/ ./src/
# MIT requires the notice to ship with every copy.
COPY LICENSE ./

RUN mkdir -p /app/logs /app/state \
 && chown app:app /app/logs /app/state

# Logged at startup. Late, because every build has another value.
ARG APP_VERSION=
ENV APP_VERSION=${APP_VERSION}

USER app

# Reports a stuck loop, and accounts that keep failing. See src/health.py.
HEALTHCHECK --interval=5m --timeout=15s --start-period=2m --retries=2 \
    CMD ["python", "-m", "src.health"]

ENTRYPOINT ["/usr/bin/tini", "--"]
CMD ["python", "-u", "-m", "src.main"]
