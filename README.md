# immich-exif

Writes metadata from your [Immich](https://immich.app) library — albums, favorites, descriptions, GPS coordinates, capture dates, and (optionally) faces — directly into the EXIF / XMP / QuickTime tags of the underlying image and video files.

Forked from [jmathai/immich-exif](https://github.com/jmathai/immich-exif) and substantially rewritten. The original dev has reappeared — please [support his work](https://github.com/jmathai).

**AI Disclosure.** I am not a real programmer. I vibe-coded the crap out of this to fix bugs, add multi-account support, rework logging, and add env-var configuration. I've run it extensively on my own setup, but **take a backup before you run this** — just in case.

## Table of Contents

- [What & Why](#what--why)
- [Data Sources](#data-sources)
- [Features](#features)
- [Requirements](#requirements)
- [Quick Start](#quick-start)
- [Volume Setup](#volume-setup)
- [First Run](#first-run)
- [Configuration — Core Variables](#configuration--core-variables)
- [Configuration — Database Variables](#config-db)
- [Multi-User Sync](#multi-user-sync)
- [Face Data](#face-data)
- [Safety](#safety--dry-run)
- [Checksum Repair](#checksums)
- [Verifying a File After a Run](#verifying-a-file-after-a-run)
- [Troubleshooting](#troubleshooting)
- [Building the Image](#building-the-image)
- [Running Locally (Without Docker)](#running-locally-without-docker)

## What & Why

Immich stores metadata — album memberships, ratings, descriptions, GPS — in its database, not in the files themselves. When you add a photo to an album in Immich, the `.jpg` on disk is unchanged, so external tools (Lightroom, digiKam, PhotoPrism, plain `exiftool`) see none of it. This service bridges that gap: it reads from the Immich API and writes to the files via ExifTool.

**File hashes after a write.** Modifying embedded EXIF/IPTC/XMP tags changes the file's bytes and therefore its SHA-1 checksum. Immich tracks assets by asset ID and file path rather than checksum, so in-place metadata updates do _not_ cause assets to be lost or duplicated — Immich uses SHA-1 primarily for duplicate detection on initial upload. The stored checksum would go stale, though, and Immich would flag the asset as a checksum mismatch. `immich-exif` prevents that by updating Immich's stored checksum right after each write, and can fix mismatches left by older versions. See [Checksum Repair](#checksums).

## Data Sources

### Immich API — read only

Used to retrieve asset metadata, including:

- Album memberships
- Favorites
- Descriptions (including AI-generated descriptions)
- GPS coordinates
- Capture dates
- Face data (only when `ENCODE_FACES=1`)

This project does **not** modify assets through the Immich API.

### Filesystem (Upload & External Libraries)

Provides direct read/write access to the original media files on disk — both Immich-managed uploads and External Libraries. ExifTool writes metadata in place. The container must have **read/write access** to every volume containing assets you want updated. The container runs as an unprivileged user (UID/GID `1000` by default), so that user must be able to write to those files — see [Volume Setup](#volume-setup).

### Postgres Database

After each EXIF write that changes a file, the new SHA-1 checksum is computed from the modified file and written to Immich's asset table (`asset`, or `assets` on Immich versions before July 2025) via `psycopg` (Postgres v3 driver). Any matching checksum-mismatch entry in Immich's integrity report is cleared at the same time. This is the only thing `immich-exif` writes to the database. See [Database Variables](#config-db) and [Checksum Repair](#checksums).

## Features

| Feature | What it does |
|---|---|
| Incremental sync | Only touches changed assets |
| Multi-user / multi-account | One API key per user, with isolated state per account |
| Upload and External Library support | Zero config when container paths match `immich-server` |
| Per-file diff | Only writes tags that actually changed |
| Non-destructive keywords | Never removes keywords you added yourself |
| Correct GPS handling | Absolute values plus explicit N/S/E/W reference tags |
| Date conversion | ISO 8601 → EXIF dates in the photo's own time zone (local time + `OffsetTime*`; videos in UTC per the QuickTime spec); refuses garbage dates |
| JPEG-in-HEIC detection | Atomic staged writes |
| Dry-run and backup modes | Safe first runs |
| Atomic state writes | Corrupt state is quarantined, not discarded |
| Graceful shutdown | Clean SIGTERM/SIGINT handling via `tini` |
| Checksums kept in sync | Updates Immich's stored checksum after each file write |
| One-time checksum repair | `CHECKSUM_REPAIR=1` fixes mismatches left by older versions |
| Optional face names | Writes recognised people to `XMP:PersonInImage` when `ENCODE_FACES=1` |
| Non-destructive face names | Never removes names added by other tools; a failed face lookup never erases names |
| Multi-arch image | Published for `linux/amd64` and `linux/arm64` |
| Hardened container | Runs as a non-root user; works with a read-only root filesystem and `cap_drop: ALL` |
| Current, pinned ExifTool | Upstream ExifTool pinned by version and SHA-256; a weekly workflow opens a PR for each new release |

## Requirements

- A running Immich instance with one or more API keys from **User Settings → API Keys**. You likely only need `asset.read`, `album.read` and `user.read` permissions, plus `face.read` if you enable `ENCODE_FACES`. `user.read` is required: it identifies which Immich user owns the key, so each key only writes that user's own files (and the logs show the account's name). An account whose key lacks it is skipped with an error. Open an issue if you discover otherwise.
- The Immich upload directory and any External Library directories bind-mounted into the container with read/write access.
- Network access from the container to `immich-server` (API) and `immich-postgres` (checksum repair) — normally by sharing Immich's container network.
- ExifTool ≥ 12.57 (tested through 13.68 — the provided Dockerfile downloads the newest release at build time).
- Python 3.10 or newer when running outside Docker (the image uses Python 3.15).
- `psycopg[binary]` ≥ 3.3 — included in `requirements.txt`; required for checksum updates.

## Quick Start

### Pre-built image

A multi-arch image (`linux/amd64`, `linux/arm64`) is published to GitHub Container Registry:

```text
ghcr.io/upmcplanetracker/immich-exif:latest
```

Or build it yourself — see [Building the Image](#building-the-image).

### 1. Minimum .env

Two variables are always required:

```bash
IMMICH_URL=http://immich-server:2283
IMMICH_API_KEYS=your-api-key-here
```

`IMMICH_URL` is the plain server URL (no `/api` needed). `IMMICH_API_KEY` works exactly the same as `IMMICH_API_KEYS`; use whichever you prefer.

By default, `immich-exif` resolves the `originalPath` reported by Immich directly on disk. Mounting volumes at the **exact same container paths** used by `immich-server` (e.g. `/usr/src/app/upload`) requires zero path configuration. If your paths differ, map them with `PATH_MAPPINGS`:

```bash
PATH_MAPPINGS=/usr/src/app/upload=/data/upload,/usr/src/app/external/photos=/data/external/photos
```

### 2. Create the host folders

The container runs as UID/GID `1000`. Create the log and state folders yourself so they are owned by you, not by root:

```bash
mkdir -p ~/immich-exif/logs ~/immich-exif/state
```

## Volume Setup

### Option A — Mirror immich-server paths (recommended)

Zero path configuration needed when container mount targets match `immich-server` exactly.

**docker-compose.yml**

```yaml
services:
  immich-exif:
    image: ghcr.io/upmcplanetracker/immich-exif:latest   # or: build: .
    container_name: immich-exif
    restart: unless-stopped
    user: "1000:1000"            # must own your photo files on the host
    env_file: .env
    volumes:
      - /path/to/immich/upload:/usr/src/app/upload:rw
      - /path/to/external/photos:/usr/src/app/external/photos:rw
      - /path/to/external/videos:/usr/src/app/external/videos:rw
      - ./state:/app/state:rw
      - ./logs:/app/logs:rw
    networks:
      - immich                   # reach immich-server and immich-postgres
    read_only: true              # optional hardening
    tmpfs:
      - /tmp
    security_opt:
      - no-new-privileges:true
    cap_drop:
      - ALL

networks:
  immich:
    external: true
    name: immich_default         # check with: docker network ls / podman network ls
```

If you paste this service into Immich's own compose file instead, delete both `networks:` blocks — it already shares Immich's network.

**Podman Quadlet (.container)**

```ini
[Container]
Image=ghcr.io/upmcplanetracker/immich-exif:latest
Network=immich.network
User=1000
# Rootless Podman: map your host UID into the container so writes to your photos work
UserNS=keep-id
ReadOnly=true
Tmpfs=/tmp
NoNewPrivileges=true
DropCapability=ALL
Volume=%h/Pictures:/usr/src/app/upload:rw
Volume=/mnt/external_pictures:/usr/src/app/external/external_pictures:rw
Volume=/mnt/external_videos:/usr/src/app/external/external_videos:rw
Volume=%h/immich-exif/state:/app/state:rw
Volume=%h/immich-exif/logs:/app/logs:rw
# Immich's database, for checksum updates (same values as immich-server)
Environment=DB_HOSTNAME=immich-postgres
Environment=DB_USERNAME=postgres
Environment=DB_DATABASE_NAME=immich
Secret=immich-db-password,type=env,target=DB_PASSWORD
```

**Never** mount multiple different host volumes to the same container target path. Give each volume its own non-overlapping path.

### File ownership and rootless Podman

The image runs as user `app` (UID/GID `1000`). To write to your photos, that UID must have write access to them:

| Setup | What to do |
|---|---|
| Docker | Set `user:` to the UID/GID that owns the files |
| Rootless Podman | Add `userns_mode: keep-id` (compose) or `UserNS=keep-id` (Quadlet); without it container UID 1000 maps to a different host UID and writes fail with "Permission denied" |
| Different UID | Set `user:` to match, or build with `--build-arg APP_UID=… --build-arg APP_GID=…` |

### Option B — Custom paths with PATH_MAPPINGS

```bash
PATH_MAPPINGS=/usr/src/app/upload=/mnt/upload,/usr/src/app/external/photos=/mnt/external_photos
```

## First Run

Always start with `EXIF_DRY_RUN=1`:

**Docker**

```bash
docker compose up -d
docker compose logs -f immich-exif
```

Review the `[DRY RUN]` entries in the logs. No media files, sync state, or database rows are changed in dry-run mode. When the log looks right:

```bash
# .env or compose environment
EXIF_DRY_RUN=0
```

```bash
docker compose up -d --force-recreate
```

**Keep backups on for the first real run.** The first run after a dry-run may recheck the full library if the state file was created by an older version.

## Configuration — Core Variables

All configuration is via environment variables or a `.env` file. Real environment variables always override `.env`. Startup fails fast with a clear `ValueError` if a required variable is missing, a key is still the placeholder `YOUR_API_KEY_HERE`, `PATH_MAPPINGS` contains a malformed entry, `SYNC_INTERVAL` is not a positive integer, or `LOG_LEVEL` is unknown.

| Variable | Required | Default | Description |
|---|---|---|---|
| `IMMICH_URL` | **Yes** | — | Immich base URL, e.g. `http://immich-server:2283`. Must start with `http://` or `https://`. A trailing `/api` is optional. |
| `IMMICH_API_KEYS` | **Yes †** | — | One Immich API key, or a comma-separated list (one per user account). Each key runs an independent sync cycle with its own state file and only touches files owned by that key's user. |
| `IMMICH_API_KEY` | **Yes †** | — | Alias of `IMMICH_API_KEYS` — accepts one key or a comma-separated list, exactly the same way. |
| `PATH_MAPPINGS` | No | — | Comma- or newline-separated `immich_prefix=local_prefix` pairs. Not needed if mount paths match `immich-server`. |
| `SYNC_INTERVAL` | No | `900` | Seconds between sync cycles. `900` = 15 minutes. |
| `LOG_LEVEL` | No | `INFO` | `DEBUG`, `INFO`, `WARNING`, `ERROR`, or `CRITICAL`. |
| `LOG_FILE` | No | `/app/logs/exif-writer.log` | Log file path. Logs grow indefinitely — delete as needed. |
| `LOG_TO_FILE` | No | `1` | If `1`, writes logs to `LOG_FILE` and the console. If `0`, console only; no log directory required. |
| `STATE_FILE` | No | `/app/state/sync_state.json` | Base path for sync state. Additional accounts write to `<name>.account-2.json`, `.account-3.json`, etc. |
| `EXIF_DRY_RUN` | No | `0` | If `1`, log all intended writes and modify nothing — files, state, and database are all left untouched. |
| `EXIF_KEEP_BACKUPS` | No | `1` | If `1`, ExifTool saves a `<file>_original` sibling before each edit. Set `0` only after you trust the tool. |
| `ENCODE_FACES` | No | `0` | If `1`, fetches faces from Immich and writes the names of recognised people to `XMP:PersonInImage`. Face boxes are not written. The API key needs the `face.read` permission. See [Face Data](#face-data). |
| `CHECKSUM_REPAIR` | No | `0` | If `1`, fixes Immich checksum mismatches left by older versions, once per account at container start. Set back to `0` afterwards. See [Checksum Repair](#checksums). |

† At least one key is required, in `IMMICH_API_KEYS`, `IMMICH_API_KEY`, or both. The two names are interchangeable: if both are set, their keys are combined (`IMMICH_API_KEYS` first) and duplicates are ignored.

<a id="config-db"></a>

## Configuration — Database Variables

After writing EXIF data to a file, `immich-exif` recomputes the file's SHA-1 and updates the checksum column in Immich's Postgres database directly. This prevents the checksum mismatches Immich would otherwise report.

These variables mirror the ones already declared in `immich-server`'s own Quadlet unit or `docker-compose.yml` — no new secrets to manage. One connection is opened per account per sync run and reused. If the database can't be used (`DB_PASSWORD` missing, `psycopg` not installed, `immich-postgres` unreachable), the reason is logged once, checksum updates are skipped for that run, and EXIF writes carry on. The run summary counts them as `Checksums not updated after writes`.

**Podman Quadlet — reuse immich-server's existing stanzas**

```ini
Environment=DB_USERNAME=postgres
Secret=immich-db-password,type=env,target=DB_PASSWORD
Environment=DB_DATABASE_NAME=immich
Environment=DB_HOSTNAME=immich-postgres
# DB_PORT defaults to 5432 — only set if yours differs
```

**Docker Compose — keep secrets out of the compose file**

```yaml
environment:
  # Either name works; pass both so whichever one is in .env reaches the container.
  IMMICH_API_KEYS: ${IMMICH_API_KEYS:-}
  IMMICH_API_KEY: ${IMMICH_API_KEY:-}
  DB_PASSWORD: ${DB_PASSWORD:?set DB_PASSWORD in .env}
```

Put the real values in a `.env` file next to `compose.yml` (see `.env.example`) and restrict it with `chmod 600 .env`. Never commit it.

| Variable | Required | Default | Description |
|---|---|---|---|
| `DB_USERNAME` | No | `postgres` | Postgres username. Same value as `immich-server`'s `DB_USERNAME`. |
| `DB_PASSWORD` | **Yes \*** | — | Postgres password. Use the same `Secret=` stanza as `immich-server` so there is one source of truth. If absent, checksum updates are skipped and the reason is logged once. |
| `DB_HOSTNAME` | No | `immich-postgres` | Postgres host. Same value as `immich-server`'s `DB_HOSTNAME`. The container must be on the same container network as `immich-postgres`. |
| `DB_DATABASE_NAME` | No | `immich` | Postgres database name. Same value as `immich-server`'s `DB_DATABASE_NAME`. |
| `DB_PORT` | No | `5432` | Postgres port. `immich-server` does not set this explicitly (it relies on the libpq default); only add it if your setup uses a non-standard port. |

\* Required for checksum updates. EXIF writes proceed regardless, but Immich will then report checksum mismatches.

**Network access.** The `immich-exif` container must be able to reach both `immich-server` and `immich-postgres` over the container network. In a Quadlet setup, add `Network=immich.network` (or whatever your shared network is named) to the `[Container]` section — the same network `immich-server` and `immich-postgres` share. In compose, join Immich's network as shown in [Volume Setup](#volume-setup).

## Multi-User Sync

Provide one API key per Immich user account as a comma-separated list:

```bash
IMMICH_API_KEYS=key_user1,key_user2
```

- **Independent account sync** — each key is a distinct Immich user identity; a full incremental sync runs for each account in sequence every cycle.
- **Owner-scoped writes** — each key only writes files owned by its own Immich user. Immich's search also returns a partner's photos when partner sharing has *Show in timeline* on, and shared albums contain other users' photos; those are skipped (the run summary counts them under *Skipped (owned by another user)*). Your own photos in someone else's shared album still get that album's name as a keyword. To cover a partner's library, add their own API key.
- **Per-account state isolation** — Account 1 uses `STATE_FILE`; subsequent accounts write to `sync_state.account-2.json`, `.account-3.json`, etc. Each state file records which Immich user it belongs to; if keys are reordered so a state file now maps to a different user, its cache is cleared and that account does a full re-sync. Keep the key order stable to avoid this.
- **Fault isolation** — if one account errors, it is logged and skipped; remaining accounts sync normally.
- **Transient retries** — 5xx and connection errors retry with exponential backoff and jitter.

Whitespace around keys is trimmed. Newlines are accepted as separators in addition to commas.

## Face Data

Face writing is **off by default**. To enable it:

1. Give the API key the `face.read` permission (**User Settings → API Keys**).
2. Set `ENCODE_FACES=1`.
3. Run one [full scan](#full-scan) so photos `immich-exif` has already synced get their names.

Faces are fetched per asset from Immich's `/api/faces` endpoint. The names of recognised people are written to `XMP:PersonInImage`, which Apple Photos, Lightroom, digiKam and most photo managers read. Unnamed faces are skipped. `IMMICH_URL` can be the plain server URL or the `/api` URL — `/api` is added if it is missing.

How names are handled:

- **Names from other tools are kept.** Like [album keywords](#safety--keyword-handling), only names `immich-exif` wrote before can be removed.
- **A failed face lookup changes nothing.** If Immich times out, restarts, or the key lacks `face.read`, the asset keeps the names it already had and the file is not rewritten.
- **Only names count as a change.** Immich adjusting a face box or finding an unnamed face does not rewrite the file.
- **Face boxes are not written.** Immich's own metadata extraction crashes on files with an incomplete face region block, so `immich-exif` never writes or clears MWG face regions (`XMP-mwg-rs:RegionInfo`). Regions already in a file, from a camera or another tool, are left untouched.

**Naming people later.** Naming a person in Immich doesn't mark their photos as changed, so an incremental sync won't pick those photos up. Run a [full scan](#full-scan) after a round of naming.

| Symptom in the log | Cause |
|---|---|
| `fetch_asset_faces: HTTP error … 406 Not Acceptable for url …/faces?id=…` | Old build requesting `/faces` without `/api`, which hits Immich's web interface instead of the API. Update to the current image. |
| `fetch_asset_faces: HTTP error … 401` / `403` | The API key is missing the `face.read` permission. Assets keep any names they already had. |
| No face data written | `ENCODE_FACES` is not `1`, or the photos were synced before it was enabled — run a [full scan](#full-scan). |

<a id="full-scan"></a>

### Forcing a full scan

Each account's state file records when it last synced, and later runs only check assets changed since then. To recheck everything, clear that time in each account's state file and restart:

```bash
cd ~/immich-exif/state
for f in sync_state.json sync_state.account-*.json; do
  [ -f "$f" ] || continue
  python3 -c "
import json, sys
p = sys.argv[1]; s = json.load(open(p)); s['last_sync_time'] = None
json.dump(s, open(p, 'w'), indent=2); print(p, 'cleared')" "$f"
done
```

Then restart the container. A full scan makes one API call per asset (two with `ENCODE_FACES=1`), so it takes a while on a large library; unchanged assets are not rewritten.

## Safety — Dry Run

Set `EXIF_DRY_RUN=1` and every intended ExifTool command is logged at `INFO` with a `[DRY RUN]` prefix. Media files are not modified, asset metadata is not committed to the sync cache, the sync timestamp is not advanced, the state file is not saved, and **no database rows are updated**. You can inspect the output, disable dry-run, and re-run without losing any work.

## Safety — Backups

With the default `EXIF_KEEP_BACKUPS=1`, ExifTool saves a sibling `<original-name>_original` before each modification:

```text
/photo/2023/IMG_1234.jpg           ← modified
/photo/2023/IMG_1234.jpg_original  ← byte-for-byte original
```

After confirming things look right, remove backups with:

```bash
find /path/to/immich/upload -name '*_original' -delete
```

## Safety — Keyword Handling

Keyword writes are surgical, not destructive:

- Reads current keywords from the file via ExifTool `get_tags`
- Removes only keywords that (a) are on disk _and_ (b) were recorded as written by us on the previous run (from `STATE_FILE`)
- Adds any new albums as keywords
- Keywords added manually in Lightroom, digiKam, etc. are **never** removed

## Safety — State & Error Handling

- The sync engine does not prune cached assets from an incremental search, since that search is not a complete inventory.
- The sync timestamp is not advanced when a run is interrupted or any asset fails — those assets are retried on the next cycle.
- If Immich returns an error reading any album, the album-map scan aborts the sync entirely rather than continuing with incomplete data.
- Corrupt state files are renamed to `sync_state.json.corrupt-<timestamp>` and logged at `ERROR`.

## Safety — Container Hardening

The image and example compose file are set up to need as little privilege as possible:

| Setting | Effect |
|---|---|
| Non-root user (`app`, UID/GID `1000`) | The process never runs as root |
| `cap_drop: ALL` | No Linux capabilities |
| `no-new-privileges:true` | Child processes cannot gain privileges |
| `read_only: true` + `tmpfs: /tmp` | Root filesystem is immutable; only the mounted folders and `/tmp` are writable |
| `tini` as entrypoint | Clean signal handling; no orphaned ExifTool processes |

If something fails with "Read-only file system", remove `read_only: true` and open an issue with the path it complained about.

<a id="checksums"></a>

## Checksum Repair

### After every write

When an EXIF write changes a file's bytes, `immich-exif` hashes the file (SHA-1, as Immich does) and updates that asset's checksum in Immich's database. This includes a write that only partly succeeded, since the file still changed. It also:

- **only touches content-hashed assets.** External-library assets whose Immich checksum is path-based are left alone.
- **skips matching checksums.** A checksum that already matches is not rewritten, so the asset is not marked as changed for Immich's mobile sync.
- **clears the matching report entry.** Any `checksum_mismatch` entry for the asset in Immich's integrity report is removed in the same transaction.

The run summary reports the results:

```text
Checksum repair (startup): not run
Checksums updated after writes: 12
Checksums not updated after writes: 0
Checksums left unchanged (duplicate files): 0
```

In dry-run mode the intended change is logged and nothing in the database is touched.

### Fixing existing mismatches

Versions before this feature, or runs without the DB variables, leave stale checksums behind. To fix them:

1. Set `CHECKSUM_REPAIR=1` and restart the container.
2. On the first cycle, before each account's sync, `immich-exif` reads Immich's checksum-mismatch report, re-hashes those files and updates their checksums. Older Immich versions without an integrity report get every asset in the state file re-hashed instead.
3. Check the run summary for each account:
   ```text
   Checksum repair (startup): 1834 now match, 0 not fixed, 0 duplicate files
   ```
4. Set `CHECKSUM_REPAIR=0`. New writes keep checksums current by themselves.

Only assets in that account's state file — ones `immich-exif` has handled — are repaired. A file changed or damaged by something else is never given a fresh checksum that would hide the problem. Restarting with `CHECKSUM_REPAIR=1` still set is harmless, but rereads the report every time.

Assets reported as `not fixed` are usually ones whose file is missing (check your volume mounts).

### Duplicate files

Immich allows each checksum only once per user. Sometimes two of a user's assets are copies of the same photo (often named `IMG_1234.jpg` and `IMG_1234+1.jpg`) that differed only in metadata. After `immich-exif` writes the same metadata into both, they can become byte-identical. The checksum update for the second copy is then refused, and that asset keeps its old checksum. The files themselves are fine.

These assets are counted as `duplicate files`, not as failures. They are listed only at `LOG_LEVEL=DEBUG`, and one warning per run gives the total:

```text
WARNING - Checksum repair: 183 assets are byte-identical duplicates of another asset owned by the same user, ...
```

To clear them, remove the extra copies in Immich under **Utilities → Review duplicates**. Run the **Duplicate Detection** job first if that list is empty.

## Verifying a File After a Run

**Photo**

```bash
exiftool -Keywords -Subject -Rating -Description \
         -GPSLatitude -GPSLatitudeRef \
         -GPSLongitude -GPSLongitudeRef \
         -DateTimeOriginal -PersonInImage \
         /path/to/photo.jpg
```

**Video**

```bash
exiftool -Subject -Rating -Description -CreateDate -PersonInImage \
         /path/to/video.mp4
```

**Diff against backup**

```bash
exiftool -diff photo.jpg photo.jpg_original
```

## Troubleshooting

### Assets log "File missing"

The `WARNING` line shows both `originalPath` (inside `immich-server`) and `resolved` (inside `immich-exif`). Compare them:

1. **Missing volume mount** — every upload and external library volume in `immich-server` must also be mounted read/write in `immich-exif`.
2. **Mismatched container paths** — update the mount target so it matches `originalPath`, or add a `PATH_MAPPINGS` rule.
3. **Colliding mounts** — two different host directories mounted to the same container path will shadow each other.

### "Permission denied" when writing a file

The container user cannot write to the file. Check, in order:

1. The `user:` (compose) or `User=` (Quadlet) value matches the UID that owns the files on the host.
2. **Rootless Podman:** add `userns_mode: keep-id` (compose) or `UserNS=keep-id` (Quadlet). Without it, container UID 1000 is a different host UID.
3. The volume is mounted `:rw`, not `:ro`.
4. On SELinux hosts (Fedora, RHEL), the volume may need the `:z` or `:Z` option.

### "Read-only file system"

You enabled `read_only: true` and something wrote outside the mounted folders. Mount that path, or remove `read_only: true`. `/app/logs` and `/app/state` must always be mounted writable.

### Cannot reach immich-server or immich-postgres

Hostnames such as `immich-server` only resolve when `immich-exif` is on the same container network. Join Immich's network (see [Volume Setup](#volume-setup)) and confirm its name with `docker network ls` or `podman network ls`.

### 401 / 403 authentication errors

The API key is wrong, expired, or belongs to a user without access to those assets. Regenerate the key in **User Settings → API Keys** and update `IMMICH_API_KEYS`. If only face requests fail, the key is missing the `face.read` permission.

### `406 Not Acceptable` on `/faces`

Fixed in the current version: older builds requested `/faces` instead of `/api/faces`, which reached Immich's web interface (HTML) instead of its API. Pull the latest image. See [Face Data](#face-data).

### Videos not getting keywords

Videos are tagged with `XMP:Subject`. Some tools only read `QuickTime:Keywords`. Run `exiftool -XMP:Subject -a video.mp4` to confirm the tag is present — if it is, the issue is your tool's reader, not the writer.

### Photos suddenly have fewer keywords

Keywords were removed because they matched both the on-disk state and the previous album list in the state file. If a user-added keyword happens to match an album name you've since removed in Immich, it will be removed — that is the inherent trade-off of surgical diffing. For "add only, never remove" behaviour, remove the `to_remove` block from `_keyword_params` in `exif_writer.py`.

### Checksum mismatches still appear after a write

Look near the top of the log for the reason checksum updates were skipped: `DB_PASSWORD is not set`, `psycopg (v3) is not installed`, or `Cannot connect to the Immich database`. Check that the DB variables match `immich-server` and that the container shares a network with `immich-postgres`. Per-asset problems appear as `update_immich_checksum` lines — a `WARNING` means the row wasn't found or another asset already has that checksum; an `ERROR` means the database update failed. For mismatches from earlier runs, use [`CHECKSUM_REPAIR=1`](#checksums).

### Immich logs `TypeError: Cannot read properties of undefined (reading 'length')` in `hasTaggedFaces`

Immich's metadata extraction crashes on a file whose face region block has image dimensions but no list of regions. Older `immich-exif` builds could leave files that way; current builds never write or clear face regions. If the failing job's source is `upload`, the file most likely arrived like that. To list affected files:

```bash
exiftool -r -q -if 'defined $RegionAppliedToDimensionsW and not defined $RegionAreaX' \
  -p '$Directory/$FileName' /path/to/library
```

Removing the empty block (`exiftool -XMP-mwg-rs:RegionInfo= file.jpg`) fixes the crash, but changes the file's checksum. Run [`CHECKSUM_REPAIR=1`](#checksums) afterwards, or open an issue if many files are affected.

### Face names missing from photos

Check `ENCODE_FACES=1` and the `face.read` permission first. Photos synced before faces were enabled, or whose people you named in Immich afterwards, need a [full scan](#full-scan).

### Logs show [DRY RUN] but you didn't set EXIF_DRY_RUN

Check your shell environment, `docker-compose.yml` `environment:` block, or Quadlet unit for a stale `EXIF_DRY_RUN=1`. Run `printenv | grep EXIF` to see what's in scope.

### Container takes a long time to shut down

With `tini` in the Dockerfile, SIGTERM should flush in-flight work and exit within a few seconds. If it takes longer than ~10 seconds, the image was probably built without `tini`. Without it, Python's SIGTERM handler still fires, but ExifTool child processes can be orphaned.

## Building the Image

### Locally

```bash
docker build -t immich-exif .
```

Multi-arch (needs QEMU/binfmt on an x86 host):

```bash
docker buildx build --platform linux/amd64,linux/arm64 -t immich-exif .
```

### Build arguments

| Argument | Default | Purpose |
|---|---|---|
| `PYTHON_IMAGE` | `python:3.15-slim` | Base image for both build stages |
| `APP_UID` | `1000` | UID of the unprivileged `app` user |
| `APP_GID` | `1000` | GID of the unprivileged `app` group |
| `EXIFTOOL_VERSION` | pinned, e.g. `13.65` | ExifTool release to install |
| `EXIFTOOL_SHA256` | checksum of that release | SHA-256 of `Image-ExifTool-<version>.tar.gz`; the build fails if the download doesn't match |

### ExifTool version

The `Dockerfile` installs a **pinned** upstream ExifTool release (`EXIFTOOL_VERSION`), in a separate first stage so `curl` is not in the final image. The tarball comes from SourceForge, with CPAN as the fallback; both keep every past release. It is checked against `EXIFTOOL_SHA256` before it is unpacked. ExifTool is pure Perl, so nothing is compiled — the release is unpacked to `/opt/exiftool` and linked onto `PATH`. Debian's packaged ExifTool lags well behind upstream, which is why it is not used.

**Updates.** Dependabot can't track ExifTool, so the **Update ExifTool** workflow (`.github/workflows/update-exiftool.yml`) does it instead. It runs every Monday and can also be started by hand from the Actions tab. When https://exiftool.org/ver.txt lists a newer release, it downloads the tarball and verifies it against the official `checksums-<version>.txt`. Then it opens a PR that bumps `EXIFTOOL_VERSION` and `EXIFTOOL_SHA256`. Merge it and tag a release to ship the new ExifTool. The workflow needs **Settings → Actions → General → Allow GitHub Actions to create and approve pull requests** turned on.

Because the version is pinned, the build cache reuses the ExifTool layer until the pin changes. To build with another version, pass both values: `--build-arg EXIFTOOL_VERSION=13.64 --build-arg EXIFTOOL_SHA256=<sha256>`.

To confirm what's in a built image:

```bash
docker run --rm <your-image> exiftool -ver
```

The build also fails early if `psycopg`'s precompiled `binary` build is unavailable for the target platform, instead of failing at runtime.

### Publishing (GitHub Actions)

The workflow **Build and Publish Immich EXIF** is manual only: **Actions → Build and Publish Immich EXIF → Run workflow**.

| Run it on | Tags published |
|---|---|
| Default branch | `latest` |
| A `v*` tag (e.g. `v1.2.3`) | `1.2.3` and `1.2` |

Both are built for `linux/amd64` and `linux/arm64` and pushed to `ghcr.io/<owner>/<repo>`.

## Running Locally (Without Docker)

```bash
python -m venv .venv && . .venv/bin/activate
pip install -r requirements.txt
# Requires exiftool on PATH: https://exiftool.org/install.html

cp .env.example .env
$EDITOR .env

EXIF_DRY_RUN=1 python -m src.main
```

Requires `src/__init__.py` to exist for the package import to work (it should already be in the repo).
