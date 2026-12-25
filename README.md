# immich-exif

Writes metadata from your [Immich](https://immich.app) library (albums, favorites, descriptions, GPS, capture dates and, optionally, faces) directly into the EXIF / XMP / QuickTime tags of the underlying photo and video files.

> Forked from [jmathai/immich-exif](https://github.com/jmathai/immich-exif) and substantially rewritten. Thanks to jmathai for the original project. He has since returned to it, so please [support his work](https://github.com/jmathai).

> [!WARNING]
> **AI-written code.** I am not a real programmer. I vibe-coded this fork with AI (Claude) to fix bugs, add multi-account support, rework logging and add env-var configuration. I've run it extensively on my own setup, but **take a backup before you run it**.

> [!CAUTION]
> **By default, `immich-exif` edits your original files, which permanently changes the checksums Immich uses for phone backup and its integrity check. `XMP_SIDECAR=1` avoids this: it writes [`.xmp` sidecar files](docs/CONFIGURATION.md#xmp-sidecars) and never touches the originals.** Without it, before your first run, back up your library and Immich's database, turn off **Administration → Settings → Integrity checks → Checksum files**, and read [The checksum problem](docs/CONFIGURATION.md#checksums). If phones back up to the account you point this at, run it only on External Libraries.

## Do you need this?

Immich's Postgres database is always the source of truth. Immich also writes `.xmp` sidecars by itself, but only for the fields you edit, and never for albums, favorites or people. `immich-exif` copies from Immich outwards; it never writes to the database.

**File** = inside the photo or video. **XMP** = in `<file>.xmp` next to it. **DB only** = nowhere but Immich's database. **?** = unknown or untested.

| | `immich-exif` (default) | `immich-exif` with `XMP_SIDECAR=1` | No `immich-exif` (Immich alone) |
|---|---|---|---|
| **What gets saved where** | | | |
| Albums | File | XMP | DB only |
| Favorites (as 5 stars) | File | XMP ¹ | DB only |
| People's names (`ENCODE_FACES=1`) | File | XMP | DB only |
| Face boxes | DB only | DB only | DB only |
| Descriptions, including AI ones | File | XMP | XMP, once edited ² |
| GPS, capture date | File | XMP | XMP, once edited ² |
| Immich tags, star ratings | XMP, by Immich ² | XMP, by Immich ² | XMP, once edited ² |
| Smart search data, OCR text, place names | DB only | DB only | DB only |
| MKV, AVI, BMP and other formats it can't edit | Skipped | XMP | XMP, once edited ² |
| **Matching the database** | | | |
| Kept in step with Immich | Every cycle, for the fields it writes (newly named people: weekly) | Same as default | Only the field you edit, when you edit it |
| Covers what was in Immich before you started | Yes | Yes | No |
| Can rebuild Immich without a database backup | No | No | No |
| **Side effects** | | | |
| Changes your originals and their checksums | **Yes** | No | No |
| Immich's **Checksum files** check | Must be off | Works | Works |
| Phones can re-upload photos as duplicates | [Yes, if stored checksums ever change](docs/CONFIGURATION.md#upload-loop) | No | No |
| **Using the files elsewhere** | | | |
| Metadata stays with a photo copied on its own | Yes | No, copy the `.xmp` too | No, copy the `.xmp` too |
| digiKam, darktable | Yes | Yes | Yes, for what Immich wrote |
| Lightroom | Yes | [Not with this file name](docs/CONFIGURATION.md#xmp-sidecars) | Not with this file name |
| Apple Photos, Google Photos import | ? | ? | ? |

¹ Replaces a lower star rating already in the `.xmp`, and Immich picks up the 5 stars when it next reads the sidecar.<br>
² Immich does this itself in all three setups. It writes only the fields that were edited, by you or through its API. Checked in Immich's source for v2.7, v3.0, v3.1 and v3.2; other versions: ?

**In short:** run it if you want albums, favorites or people's names readable outside Immich. Use `XMP_SIDECAR=1` unless the metadata has to be inside the files. If you don't need those fields, Immich alone is enough. Back up Immich's database either way.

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

Breaking changes are in **[CHANGELOG.md](CHANGELOG.md)**, everything else is in **[docs/CONFIGURATION.md](docs/CONFIGURATION.md)**:

- [Changes from original repo](docs/CONFIGURATION.md#changes-from-original-repo)
- [All configuration variables](docs/CONFIGURATION.md#configuration--core-variables)
- [Volume setup and file ownership](docs/CONFIGURATION.md#volume-setup)
- [First run](docs/CONFIGURATION.md#first-run), [multi-user sync](docs/CONFIGURATION.md#multi-user-sync) and [face data](docs/CONFIGURATION.md#face-data)
- [The checksum problem](docs/CONFIGURATION.md#checksums), [recovering from the upload loop](docs/CONFIGURATION.md#recovering) and [stopping immich-exif](docs/CONFIGURATION.md#stopping)
- [Troubleshooting](docs/CONFIGURATION.md#troubleshooting)
- [Building the image](docs/CONFIGURATION.md#building-the-image) and [running locally](docs/CONFIGURATION.md#running-locally-without-docker)

## License

MIT for my own changes only. The original code from [jmathai/immich-exif](https://github.com/jmathai/immich-exif) has no license and isn't covered; I've [asked the author about adding one](https://github.com/jmathai/immich-exif/issues/24). See [LICENSE](LICENSE). The image also contains [ExifTool](https://exiftool.org) by Phil Harvey, unmodified and under its own license (the same as Perl's: GPL or Artistic).

## Hobby project

I'm a hobbyist. This isn't meant for sale, and I never intend to make money from this fork. No thanks needed: I'm not doing this for attention.
