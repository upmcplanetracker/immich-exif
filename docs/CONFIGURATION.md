# immich-exif: configuration and reference

Everything beyond the quick start. [Back to the README](../README.md).

## Table of Contents

- [What & Why](#what--why)
- [Changes from original repo](#changes-from-original-repo)
- [Data Sources](#data-sources)
- [Features](#features)
- [Requirements](#requirements)
- [Quick Start](#quick-start)
- [Volume Setup](#volume-setup)
- [First Run](#first-run)
- [Configuration — Core Variables](#configuration--core-variables)
- [Multi-User Sync](#multi-user-sync)
- [Face Data](#face-data)
- [XMP Sidecars](#xmp-sidecars)
- [Health Check](#health-check)
- [Safety](#safety--dry-run)
- [The checksum problem](#checksums)
  - [What Immich uses the checksum for](#checksum-uses)
  - [Why there's no good way around it](#no-way-around)
  - [Upload library vs External Libraries](#upload-vs-external)
  - [What turning off "Checksum files" does and doesn't do](#checksum-check-off)
  - [The upload loop](#upload-loop)
  - [Recovering from the upload loop](#recovering)
- [Working with description tools](#description-tools)
- [Stopping immich-exif](#stopping)
- [Verifying a File After a Run](#verifying-a-file-after-a-run)
- [Troubleshooting](#troubleshooting)
- [Building the Image](#building-the-image)
- [Running Locally (Without Docker)](#running-locally-without-docker)

## What & Why

Immich stores metadata — album memberships, ratings, descriptions, GPS — in its database, not in the files themselves. When you add a photo to an album in Immich, the `.jpg` on disk is unchanged, so external tools (Lightroom, digiKam, PhotoPrism, plain `exiftool`) see none of it. This service bridges that gap: it reads from the Immich API and writes to the files via ExifTool.

**The cost.** Writing tags into a file changes its bytes and therefore its SHA-1 checksum, and Immich depends on that checksum for phone backups and integrity checks. That cost can't be engineered away, but it is only paid for files that gain something: a photo whose date, location and description already match Immich is left untouched. See [The checksum problem](#checksums) before your first run.

**To avoid that cost,** set `XMP_SIDECAR=1`. The same metadata goes to `.xmp` files next to the originals, which are never touched. See [XMP Sidecars](#xmp-sidecars).

## Changes from original repo

Compared on **December 30, 2026** with [jmathai/immich-exif](https://github.com/jmathai/immich-exif) at `2c82bd2` (January 26, 2026, the latest commit on its `main` branch). The fork's version is **v1.3.1**; the original has no version numbers. The idea and the overall structure are the original's; most of the code has been rewritten.

| | Original | This fork |
|---|---|---|
| License | None, so the author keeps all rights ([asked about it](https://github.com/jmathai/immich-exif/issues/24)) | MIT, for the fork's own changes only |
| Immich versions | Searches by page number and reads album members from the album itself, which Immich 3 removed, so album names are no longer found. On Immich 4 a search ends after its first page (250 assets) | Picks the API by Immich's version (1.135 and later) |
| Users | One API key | One key per user, each with its own state; only that user's own files are written |
| Settings | YAML file, some environment variables | Environment variables or `.env` only |
| Library paths | One media folder | Upload library and External Libraries, optional path mappings |
| JPEG XL | Album names are lost: they go to a tag the format can't hold | Written, also when the file's metadata is compressed |
| Keywords | All existing keywords are replaced by the album names | Only its own keywords are added or removed; optionally only added |
| GPS | Coordinates without N/S/E/W | With direction, so places in the south and west are right |
| Dates | Written as Immich sends them | Converted to the photo's own time zone |
| Faces | No | Optional names in `XMP:PersonInImage` |
| `.xmp` sidecars instead of edited originals | No | Optional |
| Dry run, backups | No | Yes |
| State | JSON; after a failed search page or file, the assets are usually not tried again until they change | SQLite; retry queue and a weekly full scan |
| Secrets | API key printed at startup | Keys and URL passwords are kept out of the logs; the key isn't sent on when the Immich address redirects to another host |
| Names from Immich in the log | As they are, so a line break in one can fake a log line | Kept on one line, without terminal control characters |
| Container | Runs as root, ExifTool from Debian | Non-root, read-only root filesystem, health check, current ExifTool pinned by checksum |
| Tests | None | Unit tests and tests in the finished image on every pull request |

Both edit the original files by default, with the same [checksum problem](#checksums).

Every Monday, [a workflow](../.github/workflows/upstream.yml) opens an issue here if the original has changed since. After comparing, update this section and `COMPARED` in that file.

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

### Immich's database — not used

`immich-exif` does not connect to Immich's database and never changes Immich's stored checksums. See [The checksum problem](#checksums).

## Features

| Feature | What it does |
|---|---|
| Incremental sync | Only touches changed assets; failed or missing-file assets are queued and retried individually |
| Multi-user / multi-account | One API key per user, with isolated state per account |
| Upload and External Library support | Zero config when container paths match `immich-server` |
| Per-file diff | Only writes tags that changed and that the file doesn't already hold; a file with nothing to add is never touched |
| Survives edits elsewhere | Adds its tags back when another program replaced the file without them |
| Non-destructive keywords | Never removes keywords you added yourself |
| Correct GPS handling | Absolute values plus explicit N/S/E/W reference tags; `QuickTime:GPSCoordinates` for videos |
| Date conversion | ISO 8601 → EXIF dates in the photo's own time zone (local time + `OffsetTime*`; videos in UTC per the QuickTime spec); refuses garbage dates |
| JPEG-in-HEIC detection | Atomic staged writes |
| Dry-run and backup modes | Safe first runs |
| Optional XMP sidecars | Writes `<file>.xmp` instead of editing originals when `XMP_SIDECAR=1` |
| Scheduled full scans | Rechecks every asset weekly, catching people named later |
| Health check | The container reports itself unhealthy when stuck or when accounts keep failing |
| Atomic state writes | SQLite, one transaction per save. Corrupt state is quarantined, not discarded; an unreadable state file is never overwritten |
| Graceful shutdown | Clean SIGTERM/SIGINT handling via `tini`; a 2-minute stop timeout lets a large write finish |
| Leaves Immich's checksums alone | Never changes Immich's stored checksum, so phones don't re-upload edited photos (but see [The checksum problem](#checksums)) |
| Optional face names | Writes recognised people to `XMP:PersonInImage` when `ENCODE_FACES=1` |
| Non-destructive face names | Never removes names added by other tools; a failed face lookup never erases names |
| Multi-arch image | Published for `linux/amd64` and `linux/arm64` |
| Hardened container | Runs as a non-root user; works with a read-only root filesystem and `cap_drop: ALL` |
| Current, pinned ExifTool | Upstream ExifTool pinned by version and SHA-256; a weekly workflow opens a PR for each new release |

## Requirements

- A running Immich instance (v1.135 or later) with one or more API keys from **User Settings → API Keys**. You likely only need `asset.read`, `album.read` and `user.read` permissions, plus `face.read` if you enable `ENCODE_FACES`. `user.read` is required: it identifies which Immich user owns the key, so each key only writes that user's own files (and the logs show the account's name). An account whose key lacks it is skipped with an error. Open an issue if you discover otherwise.
- The Immich upload directory and any External Library directories bind-mounted into the container with read/write access.
- Network access from the container to `immich-server` (API) — normally by sharing Immich's container network.
- ExifTool 13.00 or newer; the sync stops at startup with an older one, such as those in Debian 12 and Ubuntu 24.04. The provided Dockerfile installs the release pinned in `EXIFTOOL_VERSION` (see [ExifTool version](#exiftool-version)).
- Python 3.10 or newer when running outside Docker (the image uses Python 3.15).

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
      - immich                   # reach immich-server
    read_only: true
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

**Podman Quadlet (rootless)**

[`podman/immich-exif.container`](../podman/immich-exif.container) has the same settings as `compose.yml`, with install steps at the top. The parts that differ from compose:

| Quadlet | Why |
|---|---|
| `UserNS=keep-id:uid=1000,gid=1000` | Maps your host user onto the image's UID 1000, so writes to your photos work and stay owned by you |
| `EnvironmentFile=%h/immich-exif/.env` | API keys stay out of the unit file |
| `Network=immich_default` (or `immich.network`) | Joins Immich's network; use the `.network` unit name if Immich itself runs as Quadlets |
| `PodmanArgs=--stop-timeout=120`, `TimeoutStopSec=150` | Same as compose's `stop_grace_period: 2m` (works on Podman 4.x and 5.x) |
| `Restart=always` | Same as compose's `restart: unless-stopped` |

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

**Before anything else:**

1. Read [The checksum problem](#checksums).
2. Back up your library and Immich's database.
3. Turn off Immich's **Checksum files** integrity check under **Administration → Settings → Integrity checks**. It runs every night by default and would list every file `immich-exif` writes; deleting entries from that list trashes the photos.
4. Decide which libraries to mount. Mounting only [External Libraries](#upload-vs-external) keeps the tool away from the files phones back up.

Then always start with `EXIF_DRY_RUN=1`:

**Docker**

```bash
docker compose up -d
docker compose logs -f immich-exif
```

Review the `[DRY RUN]` entries in the logs. No media files or sync state are changed in dry-run mode. When the log looks right:

```bash
# .env or compose environment
EXIF_DRY_RUN=0
```

```bash
docker compose up -d --force-recreate
```

**Keep backups on for the first real run.** The first run after a dry-run may recheck the full library if the state file was created by an older version.

## Configuration — Core Variables

All configuration is via environment variables or a `.env` file. Real environment variables always override `.env`. Startup fails fast with a clear `ValueError` (and exit code 1) if a required variable is missing, a key is still the placeholder `YOUR_API_KEY_HERE`, `PATH_MAPPINGS` contains a malformed entry, `SYNC_INTERVAL` is not a positive integer, `FULL_SCAN_INTERVAL` is negative or not an integer, `LOG_LEVEL` is unknown, or an on/off setting has a value other than `1`/`0`, `true`/`false`, `yes`/`no` or `on`/`off` (an empty value means the default).

| Variable | Required | Default | Description |
|---|---|---|---|
| `IMMICH_URL` | **Yes** | — | Immich base URL, e.g. `http://immich-server:2283`. Must start with `http://` or `https://`. A trailing `/api` is optional. If it redirects to another host, the sync stops and the log names the address to use, so the API key goes nowhere else. |
| `IMMICH_API_KEYS` | **Yes †** | — | One Immich API key, or a comma-separated list (one per user account). Each key runs an independent sync cycle with its own state file and only touches files owned by that key's user. |
| `IMMICH_API_KEY` | **Yes †** | — | Alias of `IMMICH_API_KEYS` — accepts one key or a comma-separated list, exactly the same way. |
| `PATH_MAPPINGS` | No | — | Comma- or newline-separated `immich_prefix=local_prefix` pairs. Not needed if mount paths match `immich-server`. |
| `SYNC_INTERVAL` | No | `900` | Seconds between sync cycles. `900` = 15 minutes. |
| `FULL_SCAN_INTERVAL` | No | `604800` | Seconds between checks of every asset instead of only changed ones. `604800` = 7 days, `0` = never. See [Full scans](#full-scan). |
| `LOG_LEVEL` | No | `INFO` | `DEBUG`, `INFO`, `WARNING`, `ERROR`, or `CRITICAL`. |
| `LOG_FILE` | No | `/app/logs/exif-writer.log` | Log file path. Rotated at 10 MB, keeping 5 old files (`.1` … `.5`). |
| `LOG_TO_FILE` | No | `1` | If `1`, writes logs to `LOG_FILE` and the console. If `0`, console only; no log directory required. |
| `STATE_FILE` | No | `/app/state/sync_state.json` | Base path for sync state. Each Immich user gets their own SQLite database, `<name>.user-<user id>.sqlite3`. Keep it on a local disk: SQLite locking is unreliable on some network shares. See [Multi-User Sync](#multi-user-sync). |
| `EXIF_DRY_RUN` | No | `0` | If `1`, log all intended writes and modify nothing — files and state are left untouched. |
| `EXIF_KEEP_BACKUPS` | No | `1` | If `1`, keep the file as it was before the first edit as `<file>_original`. Set `0` only after you trust the tool. |
| `XMP_SIDECAR` | No | `0` | If `1`, write `<file>.xmp` next to each file and never modify the originals. See [XMP Sidecars](#xmp-sidecars). |
| `KEEP_KEYWORDS` | No | `0` | If `1`, album names are only added as keywords, never removed. See [Keyword Handling](#safety--keyword-handling). |
| `HEALTH_FILE` | No | `/tmp/immich-exif-health.json` | Status file for the [health check](#health-check). |
| `ENCODE_FACES` | No | `0` | If `1`, fetches faces from Immich and writes the names of recognised people to `XMP:PersonInImage`. Face boxes are not written. The API key needs the `face.read` permission. See [Face Data](#face-data). |
| ~~`CHECKSUM_REPAIR`~~ | — | — | Removed. If still set to `1`, a warning is logged and it is ignored. See [The checksum problem](#checksums). |
| ~~`DB_*`~~ | — | — | Removed (`DB_USERNAME`, `DB_PASSWORD`, `DB_HOSTNAME`, `DB_DATABASE_NAME`, `DB_PORT`). A leftover `DB_PASSWORD` logs a reminder that they can be deleted. |

† At least one key is required, in `IMMICH_API_KEYS`, `IMMICH_API_KEY`, or both. The two names are interchangeable: if both are set, their keys are combined (`IMMICH_API_KEYS` first) and duplicates are ignored.

**Heartbeat.** After an hour with nothing logged, an `INFO` line reports that the service is still active, with the date and time, and either the next run time and time left or the number of the cycle in progress. `LOG_LEVEL=WARNING` or higher hides it.

**Network access.** The `immich-exif` container must be able to reach `immich-server`. In a Quadlet setup, add `Network=immich.network` (or whatever your shared network is named) to the `[Container]` section. In compose, join Immich's network as shown in [Volume Setup](#volume-setup).

## Multi-User Sync

Provide one API key per Immich user account as a comma-separated list:

```bash
IMMICH_API_KEYS=key_user1,key_user2
```

- **Independent account sync** — each key is a distinct Immich user identity; a full incremental sync runs for each account in sequence every cycle.
- **Owner-scoped writes** — each key only writes files owned by its own Immich user. Immich's search also returns a partner's photos when partner sharing has *Show in timeline* on, and shared albums contain other users' photos; those are skipped (the run summary counts them under *Skipped (owned by another user)*). Your own photos in someone else's shared album still get that album's name as a keyword. To cover a partner's library, add their own API key.
- **Per-user state files** — each account's state is `sync_state.user-<Immich user id>.sqlite3`, so reordering, adding or removing keys never mixes up state. State files from older versions (`sync_state.json`, `sync_state.account-N.json`) are renamed to the new name on first start; the file is matched by the user it records, or by position if it predates owner tracking. Their contents are then imported into the database once, and the JSON file is kept as `….json.migrated`. To roll back to v1.2.0 or earlier, remove that suffix; the old version continues from the point of the import.
- **Fault isolation** — if one account errors (including a key without `user.read`, or a state file that can't be read), it is logged and skipped; remaining accounts sync normally.
- **Transient retries** — 5xx and connection errors retry with exponential backoff and jitter.

Whitespace around keys is trimmed. Newlines are accepted as separators in addition to commas.

## Face Data

Face writing is **off by default**. To enable it:

1. Give the API key the `face.read` permission (**User Settings → API Keys**).
2. Set `ENCODE_FACES=1`.
3. Photos `immich-exif` has already synced get their names at the next [full scan](#full-scan) (weekly by default).

Faces are fetched per asset from Immich's `/api/faces` endpoint. The names of recognised people are written to `XMP:PersonInImage`, which Apple Photos, Lightroom, digiKam and most photo managers read. Unnamed faces are skipped. `IMMICH_URL` can be the plain server URL or the `/api` URL — `/api` is added if it is missing.

How names are handled:

- **Names from other tools are kept.** Like [album keywords](#safety--keyword-handling), only names `immich-exif` wrote before can be removed.
- **A failed face lookup changes nothing.** If Immich times out, restarts, or the key lacks `face.read`, the asset keeps the names it already had and the file is not rewritten.
- **Only names count as a change.** Immich adjusting a face box or finding an unnamed face does not rewrite the file.
- **Face boxes are not written.** Immich's own metadata extraction crashes on files with an incomplete face region block, so `immich-exif` never writes or clears MWG face regions (`XMP-mwg-rs:RegionInfo`). Regions already in a file, from a camera or another tool, are left untouched.

**Naming people later.** Naming a person in Immich doesn't mark their photos as changed, so an incremental sync won't pick those photos up. The next [full scan](#full-scan) does.

| Symptom in the log | Cause |
|---|---|
| `fetch_asset_faces: HTTP error … 406 Not Acceptable for url …/faces?id=…` | Old build requesting `/faces` without `/api`, which hits Immich's web interface instead of the API. Update to the current image. |
| `fetch_asset_faces: HTTP error … 401` / `403` | The API key is missing the `face.read` permission. Assets keep any names they already had. |
| No face data written | `ENCODE_FACES` is not `1`, or the photos were synced before it was enabled — run a [full scan](#full-scan). |

<a id="full-scan"></a>

### Full scans

Most cycles only check assets that Immich reports as changed. Every `FULL_SCAN_INTERVAL` seconds (7 days by default) a cycle checks all of them instead, which picks up people you named and anything an incremental search missed. The first cycle after updating from v1.2.0 is a full scan too.

A full scan makes one API call per asset (two with `ENCODE_FACES=1`), so it takes a while on a large library. Unchanged assets are not rewritten.

To force one, stop the container, clear the last sync time in each account's database, and start it again:

```bash
cd ~/immich-exif/state
for f in sync_state*.sqlite3; do
  [ -f "$f" ] || continue
  python3 -c "
import sqlite3, sys
db = sqlite3.connect(sys.argv[1])
db.execute(\"DELETE FROM meta WHERE key = 'last_sync_time'\"); db.commit()
print(sys.argv[1], 'cleared')" "$f"
done
```

<a id="xmp-sidecars"></a>

## XMP Sidecars

With `XMP_SIDECAR=1`, metadata is written to `<file>.xmp` (for example `IMG_1234.HEIC.xmp`) and the originals are never modified. Their checksums stay valid, so phone backup and Immich's **Checksum files** check keep working. Mounts must still be writable, because the sidecars go next to the originals.

- **Same tags for every format:** `XMP:Subject` (albums), `Rating`, `Description`, `GPSLatitude`/`GPSLongitude`, `DateTimeOriginal` and, with `ENCODE_FACES=1`, `PersonInImage`. Formats that can't be written directly (MKV, AVI, BMP…) work too.
- **Immich uses the same file.** It writes `<file>.xmp` itself when you edit a description, date, location, rating or tags. `immich-exif` adds to an existing sidecar and keeps everything it didn't write. A sidecar made or edited by another program is backed up to `<file>.xmp_original` first, unless `EXIF_KEEP_BACKUPS=0`.
- **Immich reads it back** once it has discovered the sidecar (the **Sidecar Metadata** job, or a library scan). It sees the values it already has, except that a favorite also gets a 5-star rating. Until discovery, the **Untracked files** integrity check may list new sidecars.
- **Your photo software must read sidecars.** digiKam and darktable use this file name. Lightroom expects `IMG_1234.xmp` and only for raw files.
- **Deleting a photo** in Immich removes its sidecar only if Immich has discovered it.

**Switching.** Sidecars have their own sync state, so turning this on writes sidecars for the whole library. It does not undo edits already made to originals: to do that, see [Stopping immich-exif](#stopping), and restore before you switch. Turning it off again continues where the originals were left.

<a id="health-check"></a>

## Health Check

The image has a `HEALTHCHECK` (every 5 minutes; `docker ps` or `podman ps` shows the result). The container is unhealthy when:

- the next cycle is more than 10 minutes late,
- a running cycle has finished no asset for 2.5 hours, or
- three cycles in a row could not sync every account (Immich down, bad API key, unusable state). Single assets that fail don't count.

`podman exec immich-exif python -m src.health` prints the reason. The status file is in `/tmp`, so with a read-only root filesystem keep the `/tmp` tmpfs.

## Safety — Dry Run

Set `EXIF_DRY_RUN=1` and every intended ExifTool command is logged at `INFO` with a `[DRY RUN]` prefix. Media files are not modified, asset metadata is not committed to the sync cache, the sync timestamp is not advanced, and the state file is not saved, renamed or moved aside (even if it is corrupt). You can inspect the output, disable dry-run, and re-run without losing any work.

Dry-run lines, and `LOG_LEVEL=DEBUG`, show the values themselves: album and person names, descriptions and coordinates. Take them out before you share such a log. When a write fails, the log names the file and the tags, but not the values.

## Safety — Backups

With the default `EXIF_KEEP_BACKUPS=1`, a sibling `<original-name>_original` is saved before the first modification:

```text
/photo/2023/IMG_1234.jpg           ← modified
/photo/2023/IMG_1234.jpg_original  ← byte-for-byte original
```

The backup is made once, before the first write, and never replaced by later writes. It starts as a hard link to the photo (a copy where the filesystem has no hard links), so the photo is never missing from its own path, even if the container is killed mid-write. It is the file exactly as Immich received it, so its bytes still match Immich's stored checksum. That is what lets you undo every write later (see [Stopping immich-exif](#stopping)). Backups take as much space as the photos themselves.

When Immich moves a photo (its storage template does, for example after you correct a date), the backup moves with it. If a new photo gets the path of a deleted one, the deleted one's backup is renamed to `<file>_original.1` and the new photo gets its own. ExifTool can't compare GIFs and a few other formats this way; for those an existing backup is kept as is.

Immich's **Untracked files** integrity check lists these backups, because they are files in the upload folder that Immich doesn't know about. Deleting those entries in Immich deletes the backups. Leave them alone unless you mean to remove the backups.

After confirming things look right, remove backups with:

```bash
find /path/to/immich/upload -name '*_original' -delete
```

Without backups, the writes can't be undone, and Immich's checksum check can't be turned back on cleanly if you stop using `immich-exif`.

## Safety — Keyword Handling

Keyword writes are surgical, not destructive:

- Reads current keywords from the file via ExifTool `get_tags`
- Removes only keywords that (a) are on disk _and_ (b) were recorded as written by us on the previous run (from `STATE_FILE`)
- Adds any new albums as keywords
- Keywords added manually in Lightroom, digiKam, etc. are **never** removed, unless one has the same name as an album: taking the photo out of that album removes it

**Only add, never remove:** with `KEEP_KEYWORDS=1`, a photo keeps the keyword of an album it was taken out of, or that was deleted. A renamed album leaves both names. Files that would only lose a keyword aren't written at all.

- Keywords kept this way stay for good: after going back to `0`, `immich-exif` no longer counts them as its own.
- Only album keywords are kept. Names of people (`ENCODE_FACES=1`) are still corrected when you correct them in Immich.

Where album names go depends on what the format can hold:

| Files | Tag |
|---|---|
| JPEG, PNG, TIFF, PSD, most raw formats | `IPTC:Keywords` |
| HEIC/HEIF, AVIF, WebP, GIF, JPEG XL, CR3, videos | `XMP:Subject` |

Favorites are written as `XMP:Rating=5`. Unfavoriting removes the rating only if it is still 5.

**JPEG XL made from a JPEG.** Such a file can normally be turned back into exactly the same JPEG, byte for byte. Writing metadata to it ends that: ExifTool drops the data for it and logs `Deleting 'jbrd' box`. The picture itself doesn't change. The backup (`EXIF_KEEP_BACKUPS=1`, the default) can still be turned back. If that matters to you, use [`XMP_SIDECAR=1`](#xmp-sidecars), which never touches the photos.

## Safety — State & Error Handling

- **Retry queue.** An asset that fails (ExifTool error, API error), whose file is missing, or that wasn't reached before a stop is recorded in its account's state file and retried on the next run. Successful work is kept; only the unfinished assets are redone.
- **Sync timestamp.** After every run whose asset search completed, the timestamp moves forward, even if some assets failed (they are in the retry queue). It is taken from the Immich server's clock (the HTTP `Date` header), or the container's clock if that is earlier, minus a 2-minute overlap. A container clock running ahead of the server therefore can't skip updates; a difference of more than a minute is logged as a warning.
- **Missing files.** "File missing" is not counted as an error. The asset is rechecked on later runs with a local file check only (no API call), and fully processed as soon as the file appears or the asset changes in Immich.
- **Incomplete or odd API data aborts the run instead of guessing:** an album that can't be read, a search page with an invalid `nextPage`, a search result without `ownerId`, or an asset response that is empty or for a different asset. Untitled albums are skipped (they have no name to write).
- The sync engine does not prune cached assets from an incremental search, since that search is not a complete inventory.
- **Files still being copied.** A file changed less than a minute ago is left for the next run, because writing to a half-copied file would lose the rest of it.
- **Trash.** Photos in Immich's trash are not written, and keep their album names.
- **Immich's search API.** Each run reads Immich's version. From 3.2 on, the new `filter` search is used, because Immich 5 is to drop the old one; older servers get the old one. The log names the version and the search in use (`Immich 4.0.1: using the new API …`), and suggests an update if Immich is older than version 4. If the version can't be read, a small test search tells which one the server knows. Each run first checks that Immich really filters searches by album. If it doesn't (servers before v1.135), the run stops with a message instead of tagging every photo with every album.
- **Files replaced or edited by other programs.** If you export an edited photo over the original, the tags `immich-exif` wrote are added back where they are missing. That waits until Immich has read the new file, so newer captions, dates or locations in it are never overwritten. External Libraries: after the next library scan. Uploaded files: after **Refresh metadata** on the photo. The check runs when Immich reports the photo as changed, or in the next [full scan](#full-scan). A rating other than 5 is kept.
- **Line breaks in file names.** ExifTool can't be given such a name safely, so those files are skipped with a warning.
- **Very long file names.** ExifTool adds 13 characters to the name while it works. Most filesystems allow 255 bytes (about 85 Chinese or Japanese characters), encrypted folders only 143. Files with no room left are skipped with a warning. With `XMP_SIDECAR=1` the limit is 4 lower, for `.xmp`.
- **Files that can't take metadata** (damaged, mislabeled, read-only video formats) are skipped until the file itself changes, then written in full.
- **Immich or storage failing mid-run.** After five failed assets in a row, a test request decides whether Immich is down; if so the run ends and the rest are queued. A state folder that can't be written stops the account before any photo is touched.
- **ExifTool dying or hanging.** The file is queued for retry and ExifTool is restarted. It counts as hung after an hour without output.
- **One instance per state folder.** A second container using the same `STATE_FILE` exits with an error (dry runs excepted).
- **State.** One SQLite database per account; each save is one transaction. State that can't be *read* (permissions, I/O error) skips that account rather than starting empty and overwriting it. One that reads but isn't valid state is renamed to `….corrupt-<timestamp>` and logged at `ERROR`; single malformed entries are dropped and rechecked. When an older schema is reset, a copy is kept as `….json.v<N>.bak`.
- **Interrupted writes.** A leftover `<file>_exiftool_tmp` older than 10 minutes (from a killed run) is removed so the retry can write. JPEG-in-HEIC files are staged under a fixed hidden name (`.<name>.immich-exif-staging.jpg`) that the retry replaces, and their `_original` backup is written atomically, so a crash never leaves a truncated backup. Everything for one file goes in a single ExifTool command, so a file is either fully updated or unchanged.
- **Existing keywords and names are read before writing.** If that read fails, the asset is not written and is retried; adds use ExifTool's `-TAG-=value -TAG+=value` form, so a value is never stored twice.

## Safety — Container Hardening

The image and example compose file are set up to need as little privilege as possible:

| Setting | Effect |
|---|---|
| Non-root user (`app`, UID/GID `1000`) | The process never runs as root |
| `cap_drop: ALL` | No Linux capabilities |
| `no-new-privileges:true` | Child processes cannot gain privileges |
| `read_only: true` + `tmpfs: /tmp` | Root filesystem is immutable; only the mounted folders and `/tmp` are writable |
| `tini` as entrypoint | Clean signal handling; no orphaned ExifTool processes |
| `stop_grace_period: 2m` / `--stop-timeout=120` | A write in progress (large videos) finishes before the container is killed |

If something fails with "Read-only file system", remove `read_only: true` and open an issue with the path it complained about.

<a id="checksums"></a>

## The checksum problem

This is the single most important thing to understand about `immich-exif`. Nothing in this section is a bug that a future version will fix. It follows from how Immich is built.

<a id="checksum-uses"></a>

### What Immich uses the checksum for

When a file arrives, Immich stores the SHA-1 checksum of its bytes and treats that value as the file's identity from then on:

- **Phone backup.** The Immich mobile app hashes each photo on the phone and checks the hash against the checksums the server has stored for that user. A photo whose hash the server doesn't know is uploaded. The server also refuses a second upload of a checksum the user already has. That check is the *only* way Immich knows a photo on the phone is already backed up. It doesn't go by file name, date, or what the photo looks like.
- **Integrity.** Immich's nightly **Checksum files** job re-hashes files on disk and reports any whose bytes no longer match the stored checksum, because to Immich that means the file was damaged.

<a id="no-way-around"></a>

### Why there's no good way around it

Writing a tag into a file changes its bytes, so its SHA-1 changes. That leaves Immich holding one stored checksum for a file that now exists in two versions: the edited file on the server, and the untouched original still on the phone. The stored value can match one of them, never both.

| What happens to Immich's stored checksum | Checksum files integrity check | Phone backup |
|---|---|---|
| **Left as it was at upload** (this version) | Every edited file reports a mismatch, every night, forever. You have to turn the check off. | The phone's original still matches, so it isn't uploaded again |
| **Updated to match the edited file** (versions before 1.1.4, `CHECKSUM_REPAIR=1`, or any script that "fixes" checksums) | Clean | The phone's original no longer matches anything. It is uploaded again, which [starts the upload loop](#upload-loop) |
| **Original file restored** from its `_original` backup | Clean | Clean, but the metadata is gone from the file, which defeats the point |

There is no fourth row:

- **Sidecars** don't change the original, so they don't have this problem. That is what [`XMP_SIDECAR=1`](#xmp-sidecars) does; the rest of this section is about the default mode, which writes into the file itself.
- **Turning off the integrity check** only hides the first row's symptom. See [below](#checksum-check-off).
- **Any other copy of an edited file** is a stranger to Immich, even with the checksums left alone: a photo downloaded from Immich to a phone, a folder synced back by Syncthing, or an export re-imported with the Immich CLI. Its hash isn't on file, so if a phone or the CLI meets it, it is uploaded as a new asset.
- **Anything that later sets the checksums to match the files on disk** moves you from the first row to the second: a repair script, a database restore, or a future Immich feature. Any phone that still holds the originals will start uploading them again.

<a id="upload-vs-external"></a>

### Upload library vs External Libraries

Immich keeps photos in two very different kinds of folder, and the risk is not the same for both.

| | Upload library | External Library |
|---|---|---|
| What it is | Immich's own storage (`UPLOAD_LOCATION` on the host, `/usr/src/app/upload` or `/data` inside `immich-server`) | Folders you add under **Administration → External Libraries** |
| Who puts files there | Immich: phone app backups, web uploads, CLI uploads | You. Immich only reads them and picks up changes when it rescans |
| Does the phone app back up into it? | **Yes.** These are the files phones compare their photos against | **No.** Phone backups never go into an External Library |
| Risk of editing the files | Upload loop as soon as stored checksums are changed to match; permanent integrity-check failures otherwise | No upload loop from phone backups. Immich re-reads the changed files on its next library scan |

**Lowest-risk setup:** use [`XMP_SIDECAR=1`](#xmp-sidecars). If the metadata must be inside the files, mount only your External Library folders into `immich-exif`, and leave the upload library out. Assets in the upload library then log `File missing` and are skipped. That is noisy, but it is the whole point. Photos backed up from a phone are never edited.

If you do mount the upload library, assume every phone backing up to that account is exposed to the loop the moment anything changes a stored checksum.

<a id="checksum-check-off"></a>

### What turning off "Checksum files" does and doesn't do

Immich's integrity checks include a nightly **Checksum files** job (on by default, 3 AM). With `immich-exif` running, it lists every file the tool has written. Nothing happens to those photos automatically, but on Immich's integrity report page, **deleting a checksum-mismatch entry moves that photo to the trash, and "delete all" trashes every listed photo**. Turn it off under **Administration → Settings → Integrity checks → Checksum files**.

**What turning it off does:**

- Stops the nightly re-hash, and with it the thousands of `File failed checksum` warnings.
- Keeps the integrity report empty, so there is nothing to trash by accident.

**What turning it off does *not* do:**

- **It doesn't change any stored checksum.** Every edited file still disagrees with Immich. You just stop being told.
- **It doesn't prevent or stop the upload loop.** Phone backups compare against the stored checksums whatever this setting says.
- **It doesn't make the files match again.** If you turn the check back on later, every edited file is flagged again, unless you [restore the originals](#stopping).
- **It doesn't protect your files.** Immich can no longer detect real corruption, such as a failing disk or a bad copy, so keep independent backups.
- **It doesn't affect the "Untracked files" check.** That check lists the `_original` backups, and deleting those entries deletes the backups.

If you leave it on, never use delete on checksum-mismatch entries for files `immich-exif` has written.

<a id="upload-loop"></a>

### The upload loop

This happened to my own library. Before 1.1.4, `immich-exif` updated Immich's stored checksum after every write so the integrity check stayed clean. On an account that a phone backs up to, that sets off a loop:

1. A photo is backed up from the phone. Immich stores the checksum of the phone's original.
2. `immich-exif` writes metadata into the server's copy and updates the stored checksum to match the edited file.
3. The phone app hashes its original and asks the server about it. That checksum is no longer on file, so the app concludes the photo was never backed up and **uploads it again as a new asset**.
4. `immich-exif` sees a new asset, edits it, and updates *its* checksum too. The phone's original is a stranger again.
5. The next backup uploads it again. Repeat for every photo still on the phone, on every backup.

How to recognise it:

- **Numbered file names in the upload library.** Immich adds `+1`, `+2`, … when a file name already exists in a folder, so you'll see names like `PXL_20261128_202045681+13.jpg`. That one was the fourteenth copy of a single photo.
- **The phone's backup count never reaches zero**, however many times it finishes.
- **The same photo appears in the timeline again and again**, and storage use keeps climbing.
- **Motion photos duplicate twice over.** Each copy of a Pixel or iPhone motion photo brings its own hidden video clip.

**Stop it straight away:** turn off backup in the Immich app on every affected phone, then stop `immich-exif`. Then choose a recovery below.

This version no longer updates stored checksums, so it doesn't start the loop by itself. But as the [table above](#no-way-around) shows, the loop is only ever one checksum change away while phones still hold the originals.

<a id="recovering"></a>

### Recovering from the upload loop

Both routes start with phone backups off and `immich-exif` stopped. Take a backup of Immich's database first. Then remove `CHECKSUM_REPAIR` and any `DB_*` settings from your configuration.

**Option B (recommended): keep the edited files and make the phone forget its originals.** I used this route. It is the only one that ends with the stored checksums matching the files on disk, so it leaves no permanent integrity-check failures and no loop waiting to restart.

1. Delete the extra copies, keeping one per photo. Keep the oldest, because that's the one with your albums, faces and descriptions attached.
2. With `immich-server` stopped and Postgres running, set each asset's stored checksum to the SHA-1 of its file on disk. Immich allows only one asset per checksum per user, so any two assets whose files are now byte-identical will collide. Delete one of each such pair, through Immich's API or web UI rather than the database. Collisions on hidden `-MP.mp4` motion clips go away when you delete the photo that owns them.
3. On each phone, delete the local originals of the affected photos. Their hashes will never match the server again. Make sure they're safe on the Immich server, or wherever else you keep them, before you do.
4. Turn phone backup back on. Photos taken from now on upload once, as normal.
5. Stop using `immich-exif` on that account. The stored checksums now match the files, so **Checksum files** can be turned back on, as long as nothing edits the files again.

Option B doesn't need the `_original` backups.

**Option A (fallback): keep the copies the phone uploaded.** Use this only if you can't delete the originals from the phone. Every file `immich-exif` has written stays a checksum mismatch for good.

1. Deduplicate in Immich (**Utilities → Review duplicates**; run the **Duplicate Detection** job first if the list is empty). In each group, **keep the copy the phone uploaded**: its stored checksum matches the phone, so it won't be uploaded again. Check which albums, favorites, descriptions and people your Immich version carries over when resolving duplicates before deleting in bulk.
2. Turn phone backup back on. The count should settle at zero.
3. If you keep running `immich-exif`, it writes the metadata into the copies you kept without touching their stored checksums. Leave **Checksum files** off.

<a id="description-tools"></a>

## Working with description tools

Tools that generate descriptions (for example [immich-analyze](https://github.com/upmcplanetracker/immich-analyze)) write through Immich's API, and Immich keeps the description in its database (and in its own XMP sidecar, if sidecar writing is enabled). `immich-exif` only ever copies from Immich to the file, so the two never write to the same place:

1. A photo is uploaded. Immich generates thumbnails, faces and so on.
2. Whichever runs first:
   - `immich-exif` writes albums, favorite, GPS, date (and names) into the file, with no description yet.
   - The description tool writes a description into Immich. That marks the asset as updated.
3. On its next cycle, `immich-exif` sees the updated asset, compares it with what it wrote last time, and writes only the description (or only what else changed).

A photo may be written twice; that is expected and harmless. Nothing flows from the file back into Immich unless you run Immich's **Refresh metadata** job, which would read back the same values.

<a id="stopping"></a>

## Stopping immich-exif

Stopping the container leaves every file it wrote edited, so those files keep failing Immich's checksum check. You have two options.

**Keep the metadata in the files.** Leave the **Checksum files** check off. Nothing else needs to change. Don't update Immich's stored checksums to match the edited files while any phone still holds the originals: that [starts the upload loop](#upload-loop). [Option B](#recovering) covers doing it safely.

**Undo the writes, then turn the check back on.** This needs the `_original` backups (`EXIF_KEEP_BACKUPS=1`, the default, and backups never deleted).

1. Stop `immich-exif` so it doesn't write again.
2. Put every backup back over its edited file. For each library folder mounted into `immich-exif`, on the host:
   ```bash
   exiftool -r -restore_original /path/to/immich/upload
   ```
   Each `<file>_original` replaces its edited file and the backup is removed. Files without a backup are not changed.
3. In Immich, turn **Checksum files** back on and run it once by hand (**Administration → Jobs**, or wait for 3 AM). It checks up to an hour's worth of files per run and continues the next night, so a large library takes several nights.
4. Check the integrity report. Ideally it is empty. Anything still listed is one of these:
   - A file with no backup (written with `EXIF_KEEP_BACKUPS=0`, or backup deleted). It keeps the metadata and stays a mismatch.
   - A file written by a version before 1.1.4, which changed Immich's stored checksum to match the edited file. After the restore, the stored checksum no longer matches. If a phone uploaded the same photo again, that newer copy matches the phone; consider keeping that one (see [Recovering from the upload loop](#recovering)).
   - A file that really is damaged. Restore it from your own backups.

   Deleting an entry from the report trashes the photo, so only delete ones you mean to remove.

Immich keeps all the metadata in its own database either way. Restoring the files only removes the copy that `immich-exif` wrote into them.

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

### "Rechecking N assets once" after an update

v1.2.0 and earlier recorded some values as written that ExifTool had dropped: album names in HEIC, AVIF, WebP, GIF, JPEG XL and CR3 files, and favorites on videos. The first run after updating writes them, so expect those files to change. GPS on videos, and GPS and dates on GIFs, are filled in by the same [full scan](#full-scan). Videos that already hold the same location, as most phone videos do, are not rewritten for it.

### "Rechecking N JPEG XL files once" after an update

v1.2.6 and earlier could not write to JPEG XL files whose metadata is compressed, as most are, but recorded them as written. The first run after updating to v1.2.7 writes them. Files that already hold the right values aren't touched.

### Assets log "File missing"

The `WARNING` line shows both `originalPath` (inside `immich-server`) and `resolved` (inside `immich-exif`). These assets are queued and rechecked every run (a local file check, no API call), and are not counted as errors. If you left a library out on purpose (for example the upload library, see [Upload library vs External Libraries](#upload-vs-external)), that is expected. Otherwise compare the two paths:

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

The examples set `read_only: true` (`ReadOnly=true` in the Quadlet), and something wrote outside the mounted folders. Mount that path, or remove the setting. `/app/logs` and `/app/state` must always be mounted writable.

### Cannot reach immich-server

Hostnames such as `immich-server` only resolve when `immich-exif` is on the same container network. Join Immich's network (see [Volume Setup](#volume-setup)) and confirm its name with `docker network ls` or `podman network ls`.

### 401 / 403 authentication errors

The API key is wrong, expired, or belongs to a user without access to those assets. Regenerate the key in **User Settings → API Keys** and update `IMMICH_API_KEYS`. If only face requests fail, the key is missing the `face.read` permission.

### `406 Not Acceptable` on `/faces`

Fixed in the current version: older builds requested `/faces` instead of `/api/faces`, which reached Immich's web interface (HTML) instead of its API. Pull the latest image. See [Face Data](#face-data).

### Videos not getting keywords

Videos are tagged with `XMP:Subject`. Some tools only read `QuickTime:Keywords`. Run `exiftool -XMP:Subject -a video.mp4` to confirm the tag is present — if it is, the issue is your tool's reader, not the writer.

### Photos suddenly have fewer keywords

Keywords were removed because they matched both the on-disk state and the previous album list in the state file. If a user-added keyword happens to match an album name you've since removed in Immich, it will be removed — that is the inherent trade-off of surgical diffing. To only add and never remove, set [`KEEP_KEYWORDS=1`](#safety--keyword-handling).

### Immich reports checksum mismatches

Expected: every file `immich-exif` writes no longer matches the checksum Immich stored at upload, and that is what keeps phone backups from uploading it again. Turn off Immich's **Checksum files** integrity check, and never delete checksum-mismatch entries for these files: that trashes the photos. See [The checksum problem](#checksums).

### Phones upload photos Immich already has

This is [the upload loop](#upload-loop). Turn off backup on the phone straight away. The usual causes are photos written by an older `immich-exif` that updated Immich's checksums, or a script that later set the checksums to match the edited files. A phone that holds an *edited* copy (for example, one downloaded from Immich) also uploads it as new. See [Recovering from the upload loop](#recovering).

### Immich logs `TypeError: Cannot read properties of undefined (reading 'length')` in `hasTaggedFaces`

Immich's metadata extraction crashes on a file whose face region block has image dimensions but no list of regions. Older `immich-exif` builds could leave files that way; current builds never write or clear face regions. If the failing job's source is `upload`, the file most likely arrived like that. To list affected files:

```bash
exiftool -r -q -if 'defined $RegionAppliedToDimensionsW and not defined $RegionAreaX' \
  -p '$Directory/$FileName' /path/to/library
```

Removing the empty block (`exiftool -XMP-mwg-rs:RegionInfo= file.jpg`) fixes the crash. Leave Immich's stored checksum as it is (see [The checksum problem](#checksums)).

### Face names missing from photos

Check `ENCODE_FACES=1` and the `face.read` permission first. Photos synced before faces were enabled, or whose people you named in Immich afterwards, get theirs at the next [full scan](#full-scan).

### Startup fails with "must be 1/0, true/false, yes/no or on/off"

An on/off setting (`EXIF_DRY_RUN`, `EXIF_KEEP_BACKUPS`, `XMP_SIDECAR`, `KEEP_KEYWORDS`, `ENCODE_FACES`, `LOG_TO_FILE`) has a value that isn't one of those. Older versions guessed; now startup stops so a typo can't silently turn dry-run or backups off.

### "Could not read state file … Skipping this account"

The state file exists but couldn't be read, usually because of its owner or permissions (`ls -ln ~/immich-exif/state`; it must be readable by UID 1000, or by you with `keep-id`). The account is skipped instead of starting empty and saving over it.

### "Container clock differs from the Immich server"

The two hosts' clocks disagree by more than a minute. Syncing still works (the earlier clock is used), but fix NTP on both.

### Logs show [DRY RUN] but you didn't set EXIF_DRY_RUN

Check your shell environment, `docker-compose.yml` `environment:` block, or Quadlet unit for a stale `EXIF_DRY_RUN=1`. Run `printenv | grep EXIF` to see what's in scope.

### Container takes a long time to shut down

On SIGTERM the current asset finishes, the rest are queued for the next run, and state is saved, usually within seconds. A single large video can take longer, which is why the example compose file and Quadlet allow 2 minutes before the container is killed. If shutdown always takes about 10 seconds and progress is lost, your stop timeout is still the default 10 s. If it hangs, the image was probably built without `tini`.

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
| `APP_VERSION` | `development version` | Version named in the first log line; the published images set it to the release tag |
| `EXIFTOOL_VERSION` | pinned in the `Dockerfile` | ExifTool release to install |
| `EXIFTOOL_SHA256` | checksum of that release | SHA-256 of `Image-ExifTool-<version>.tar.gz`; the build fails if the download doesn't match |

### ExifTool version

The `Dockerfile` installs a **pinned** upstream ExifTool release (`EXIFTOOL_VERSION`), in a separate first stage so `curl` is not in the final image. The tarball comes from SourceForge, with CPAN as the fallback; both keep every past release. It is checked against `EXIFTOOL_SHA256` before it is unpacked. ExifTool is pure Perl, so nothing is compiled — the release is unpacked to `/opt/exiftool` and linked onto `PATH`. Debian's packaged ExifTool lags well behind upstream, which is why it is not used.

**Updates.** Dependabot can't track ExifTool, so the **Update ExifTool** workflow (`.github/workflows/update-exiftool.yml`) does it instead. It runs every Monday and can also be started by hand from the Actions tab. When https://exiftool.org/ver.txt lists a newer release, it downloads the tarball and verifies it against the official `checksums-<version>.txt`. Then it opens a PR that bumps `EXIFTOOL_VERSION` and `EXIFTOOL_SHA256`. Merge it and tag a release to ship the new ExifTool. The workflow needs **Settings → Actions → General → Allow GitHub Actions to create and approve pull requests** turned on.

Because the version is pinned, the build cache reuses the ExifTool layer until the pin changes. To build with another version, pass both values: `--build-arg EXIFTOOL_VERSION=13.64 --build-arg EXIFTOOL_SHA256=<sha256>`.

To confirm what's in a built image:

```bash
docker run --rm <your-image> exiftool -ver
```

### Publishing (GitHub Actions)

The workflow **Build and Publish Immich EXIF** runs when a `vX.Y.Z` tag is pushed (for example by publishing a GitHub release), and can be run by hand from **Actions → Build and Publish Immich EXIF → Run workflow**.

| Trigger | Tags published |
|---|---|
| A `vX.Y.Z` tag (pushed, or picked when running by hand) | `X.Y.Z`, `X.Y` and `latest` |
| Run by hand on the default branch | `latest` |

Tests run first (the **CI** workflow, which also runs on every pull request, inside the image with its pinned ExifTool); nothing is published if they fail. Both are built for `linux/amd64` and `linux/arm64` and pushed to `ghcr.io/<owner>/<repo>`.

## Running Locally (Without Docker)

```bash
python -m venv .venv && . .venv/bin/activate
pip install -r requirements.txt
# Requires exiftool 13.00 or newer on PATH (Debian 12 and Ubuntu 24.04 have older ones):
# https://exiftool.org/install.html

cp .env.example .env
$EDITOR .env

EXIF_DRY_RUN=1 python -m src.main
```

Requires `src/__init__.py` to exist for the package import to work (it should already be in the repo).
