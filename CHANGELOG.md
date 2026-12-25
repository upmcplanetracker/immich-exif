# Changelog

Breaking changes and security fixes, newest first. For everything else, see the [releases](https://github.com/upmcplanetracker/immich-exif/releases).

## v1.2.6

**Breaking**

- **Redirects from Immich to another host are refused.** If `IMMICH_URL` redirects to a different host name, or from https to http, the sync stops and the log names the address to use. Set `IMMICH_URL` to that address. A redirect on the same host, such as http to https, still works if it keeps the request method (307 or 308).
- **The example compose file and Quadlet make the root filesystem read-only.** Only matters if you copy them: anything you write outside the mounted folders and `/tmp` fails.

**Security**

- The Immich API key was sent along to whatever host `IMMICH_URL` redirected to.
- API keys and a login in `IMMICH_URL` (`http://user:password@host`) are masked in the logs. Such a login was logged at every start; if you use one and have shared logs, change that password.
