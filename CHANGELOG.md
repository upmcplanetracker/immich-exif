# Changelog

Breaking changes and security fixes, newest first. For everything else, see the [releases](https://github.com/upmcplanetracker/immich-exif/releases).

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
