"""qBittorrent WebAPI v2 client (qBittorrent 4.1+ including 5.x).

Only four operations are needed: log in, read the version, list torrents, and
delete a torrent with its files.  That last one is the only destructive call in
the whole project and the pipeline gates it hard.

The password is read from disk at call time and handed straight to urllib.  It
is never stored on this object, never put in a URL, and never logged.
"""

import http.cookiejar
import json
import logging
import threading
import urllib.error
import urllib.parse
import urllib.request

from .log import register_secret

log = logging.getLogger("qbt")

TIMEOUT = 15

# Torrent states that mean "all data is on disk".
COMPLETE_STATES = {
    "uploading", "stalledUP", "queuedUP", "pausedUP", "stoppedUP",
    "forcedUP", "checkingUP",
}


class QbtError(Exception):
    pass


class QbtAuthError(QbtError):
    pass


class QbtClient:
    def __init__(self, base_url, username, password_provider):
        self.base_url = base_url.rstrip("/")
        self.username = username
        self._password_provider = password_provider
        self._jar = http.cookiejar.CookieJar()
        self._opener = urllib.request.build_opener(
            urllib.request.HTTPCookieProcessor(self._jar)
        )
        self._lock = threading.Lock()
        self._logged_in = False
        self.app_version = None
        self.api_version = None

    # -- plumbing ---------------------------------------------------------
    def _request(self, path, data=None, timeout=TIMEOUT):
        url = f"{self.base_url}/api/v2/{path.lstrip('/')}"
        body = urllib.parse.urlencode(data).encode("utf-8") if data else None
        headers = {
            "User-Agent": "stream-server/1.0",
            # qBittorrent rejects cross-origin requests; sending a Referer that
            # matches its own host keeps it happy behind any configuration.
            "Referer": self.base_url,
            "Origin": self.base_url,
        }
        if body is not None:
            headers["Content-Type"] = "application/x-www-form-urlencoded"
        request = urllib.request.Request(url, data=body, headers=headers)
        try:
            with self._opener.open(request, timeout=timeout) as response:
                return response.status, response.read()
        except urllib.error.HTTPError as exc:
            return exc.code, exc.read() if exc.fp else b""
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            raise QbtError(f"cannot reach qBittorrent at {self.base_url}: {exc}") from exc

    def login(self):
        password = self._password_provider() or ""
        if not password:
            raise QbtAuthError("qBittorrent password file is empty or unreadable")
        # Registered so that even an unexpected traceback cannot leak it.
        register_secret(password)
        status, payload = self._request("auth/login", {
            "username": self.username, "password": password,
        })
        text = payload.decode("utf-8", "replace").strip()
        if status == 403:
            raise QbtAuthError("qBittorrent refused the login (banned IP or bad host header)")
        if status != 200 or text.lower() != "ok.":
            raise QbtAuthError(f"qBittorrent login failed (HTTP {status})")
        self._logged_in = True
        log.info("authenticated to qBittorrent as %s", self.username)
        return True

    def _call(self, path, data=None, retry=True):
        with self._lock:
            if not self._logged_in:
                self.login()
            status, payload = self._request(path, data)
            if status in (401, 403) and retry:
                log.info("session expired, logging in again")
                self._logged_in = False
                self.login()
                status, payload = self._request(path, data)
            if status != 200:
                raise QbtError(f"{path} returned HTTP {status}")
            return payload

    def _call_json(self, path, data=None):
        payload = self._call(path, data)
        try:
            return json.loads(payload.decode("utf-8", "replace"))
        except ValueError as exc:
            raise QbtError(f"{path} returned invalid JSON") from exc

    # -- operations --------------------------------------------------------
    def versions(self):
        self.app_version = self._call("app/version").decode("utf-8", "replace").strip()
        self.api_version = self._call("app/webapiVersion").decode("utf-8", "replace").strip()
        log.info("qBittorrent %s, WebAPI %s", self.app_version, self.api_version)
        return self.app_version, self.api_version

    def torrents(self, filter_name=None):
        """All torrents, or those matching a qBittorrent filter name."""
        data = {"filter": filter_name} if filter_name else None
        result = self._call_json("torrents/info", data)
        return result if isinstance(result, list) else []

    def completed_torrents(self):
        """Torrents whose data is fully on disk.

        ``progress == 1`` is checked in addition to the state name, because the
        state alone can lag behind on a slow filesystem.
        """
        out = []
        for torrent in self.torrents():
            progress = torrent.get("progress", 0)
            state = torrent.get("state", "")
            if progress >= 1.0 or state in COMPLETE_STATES:
                if progress >= 1.0:
                    out.append(torrent)
        return out

    def files(self, torrent_hash):
        result = self._call_json("torrents/files", {"hash": torrent_hash})
        return result if isinstance(result, list) else []

    def delete(self, torrent_hash, delete_files=True):
        """Remove a torrent, optionally with its data.  Destructive."""
        log.warning("removing torrent %s from qBittorrent (deleteFiles=%s)",
                    torrent_hash[:12], delete_files)
        self._call("torrents/delete", {
            "hashes": torrent_hash,
            "deleteFiles": "true" if delete_files else "false",
        })
        return True


class NullClient:
    """Stand-in used when qBittorrent integration is switched off."""

    app_version = None
    api_version = None

    def versions(self):
        return None, None

    def torrents(self, filter_name=None):
        return []

    def completed_torrents(self):
        return []

    def files(self, torrent_hash):
        return []

    def delete(self, torrent_hash, delete_files=True):
        raise QbtError("qBittorrent integration is disabled")


def build(cfg):
    if not cfg.qbt_enabled:
        log.info("qBittorrent integration disabled in config")
        return NullClient()
    return QbtClient(cfg.qbt_url, cfg.qbt_username, cfg.read_qbt_password)
