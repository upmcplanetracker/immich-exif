# Changelog

Breaking changes and security fixes, newest first. For everything else, see the [releases](https://github.com/upmcplanetracker/immich-exif/releases).

## v1.3.2

No breaking changes, and the app works as before.

- The base images are pinned to a digest, so a new build can't pick up a changed one unnoticed. Dependabot proposes the updates.
- Dependabot waits a week before it proposes a new version, because hijacked releases are usually found within days. Security updates do not wait.
- If you build the image yourself: the build argument `PYTHON_IMAGE` is gone. Dependabot can't update an image named in an argument, so the two `FROM` lines name it now.

## v1.3.1

No breaking changes, and the app works as before.

- The weekly issue "The original has changed" no longer comes back after you closed it, just because a bot committed something to the original.
- The tests use made-up names and addresses.

## v1.3.0

No breaking changes.

**New**

- `KEEP_KEYWORDS=1` only adds album names as keywords and never removes them. Off by default. [Details](docs/CONFIGURATION.md#safety--keyword-handling)

## v1.2.10

No breaking changes for the image.

**Fixed**

- Outside the image, ExifTool older than 13.00 was accepted, and the docs said 12.57 was enough. With one of those, album names that look like numbers (`2024`) were read back wrongly and never removed again. The sync now stops at startup and names the version it found, or says that ExifTool is missing.

## v1.2.9

No breaking changes, and the app works as before.

- A weekly Trivy scan of the dependencies and the image now runs on GitHub, so new vulnerabilities are noticed between releases.

## v1.2.8

No breaking changes.

**New**

- The first log line names the version, such as `Immich EXIF Writer v1.2.8 starting`.

**Security**

- User, album and file names from Immich can no longer fake log lines or send control codes to the terminal of whoever reads the log.
- When ExifTool fails, the log names the tags but not their values, which held coordinates and people's names.

**Fixed**

- With `XMP_SIDECAR=1`, files with names of more than about 210 bytes (70 Chinese or Japanese characters) failed in every cycle. They are written now, as are JPEGs with a `.heic` name of that length.
- Names too long for ExifTool are skipped with one warning instead of failing in every cycle.

## v1.2.7

No breaking changes, but the first run rechecks every JPEG XL file and writes to those that older versions missed.

**Fixed**

- **JPEG XL files with compressed metadata were recorded as written, but nothing was.** That is what `cjxl` and many programs make. ExifTool needs a Perl module for them, which the image now has. Outside the image, the log says which package to install.
- For a JPEG XL made from a JPEG, the second write mistook the `_original` backup for one of another photo. It was renamed to `_original.1`, and a new backup made from the already edited photo. The true original is the one ending in `.1`.

## v1.2.6

**Breaking**

- **Redirects from Immich to another host are refused.** If `IMMICH_URL` redirects to a different host name, or from https to http, the sync stops and the log names the address to use. Set `IMMICH_URL` to that address. A redirect on the same host, such as http to https, still works if it keeps the request method (307 or 308).
- **The example compose file and Quadlet make the root filesystem read-only.** Only matters if you copy them: anything you write outside the mounted folders and `/tmp` fails.

**Security**

- The Immich API key was sent along to whatever host `IMMICH_URL` redirected to.
- API keys and a login in `IMMICH_URL` (`http://user:password@host`) are masked in the logs. Such a login was logged at every start; if you use one and have shared logs, change that password.
