# immich-exif

Writes metadata from your [Immich](https://immich.app) library (albums, favorites, descriptions, GPS, capture dates and, optionally, faces) directly into the EXIF / XMP / QuickTime tags of the underlying photo and video files.

> Forked from [jmathai/immich-exif](https://github.com/jmathai/immich-exif) and substantially rewritten. Thanks to jmathai for the original project. He has since returned to it, so please [support his work](https://github.com/jmathai).

> [!WARNING]
> **AI-written code.** I am not a real programmer. I vibe-coded this fork with AI (Claude) to fix bugs, add multi-account support, rework logging and add env-var configuration. I've run it extensively on my own setup, but **take a backup before you run it**.

> [!CAUTION]
> **By default, `immich-exif` edits your original files, which permanently changes the checksums Immich uses for phone backup and its integrity check. `XMP_SIDECAR=1` avoids this: it writes [`.xmp` sidecar files](docs/CONFIGURATION.md#xmp-sidecars) and never touches the originals.** Without it, before your first run, back up your library and Immich's database, turn off **Administration → Settings → Integrity checks → Checksum files**, and read [The checksum problem](docs/CONFIGURATION.md#checksums). If phones back up to the account you point this at, run it only on External Libraries.

## Quick start

Image: `ghcr.io/upmcplanetracker/immich-exif:latest` (`linux/amd64`, `linux/arm64`).

1. Create a `.env` with your Immich URL and API key (needs `asset.read`, `album.read`, `user.read`):

   ```bash
   IMMICH_URL=http://immich-server:2283
   IMMICH_API_KEYS=your-api-key-here
   ```

2. Create the host folders (the container runs as UID/GID `1000`):

   ```bash
   mkdir -p ~/immich-exif/logs ~/immich-exif/state
   ```

3. Mount your Immich upload and External Library folders read-write at the **same container paths as `immich-server`**, plus `./state` and `./logs`. Use [`compose.yml`](compose.yml), or the rootless Podman Quadlet [`podman/immich-exif.container`](podman/immich-exif.container) (same settings). Details in [Volume Setup](docs/CONFIGURATION.md#volume-setup).

4. Start with a dry run (`EXIF_DRY_RUN=1`), check the `[DRY RUN]` lines in the log, then set it to `0`:

   ```bash
   docker compose up -d
   docker compose logs -f immich-exif
   ```

## Documentation

Everything else is in **[docs/CONFIGURATION.md](docs/CONFIGURATION.md)**:

- [All configuration variables](docs/CONFIGURATION.md#configuration--core-variables)
- [Volume setup and file ownership](docs/CONFIGURATION.md#volume-setup)
- [First run](docs/CONFIGURATION.md#first-run), [multi-user sync](docs/CONFIGURATION.md#multi-user-sync) and [face data](docs/CONFIGURATION.md#face-data)
- [The checksum problem](docs/CONFIGURATION.md#checksums), [recovering from the upload loop](docs/CONFIGURATION.md#recovering) and [stopping immich-exif](docs/CONFIGURATION.md#stopping)
- [Troubleshooting](docs/CONFIGURATION.md#troubleshooting)
- [Building the image](docs/CONFIGURATION.md#building-the-image) and [running locally](docs/CONFIGURATION.md#running-locally-without-docker)

## Hobby project

I'm a hobbyist. This isn't meant for sale, and I never intend to make money from this fork. No thanks needed: I'm not doing this for attention.
