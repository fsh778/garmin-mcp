"""Minimal, read-only client for the Garmin Connect Personal API.

Security properties (see README "Security"):
- Talks to one hard-coded HTTPS host; there is no setting that changes it.
- TLS certificates are always verified (Python's default SSL context).
- Redirects are refused, so a token is never forwarded to another URL.
- The API key is read from disk only when a token is needed and is not kept.
- The access token lives in memory only and is never logged or returned.
- Only GET requests are made for data; the token exchange is the only POST.
"""

from __future__ import annotations

import base64
import json
import logging
import os
import re
import ssl
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any, Callable, Mapping, Optional

BASE_URL = "https://personal.connectapi.garmin.com"
TOKEN_PATH = "/personalapitoken-service/personal-api/personal-api-key/token"
DEFAULT_KEY_FILE = "~/.config/garmin/connect-personal-api-key"
TIMEOUT_SECONDS = 30
MAX_RESPONSE_BYTES = 5 * 1024 * 1024
TOKEN_REFRESH_MARGIN_SECONDS = 60 * 60  # renew when less than an hour is left

_SAFE_PATH = re.compile(r"^/[A-Za-z0-9_\-./]+$")
_LOG = logging.getLogger(__name__)


class GarminError(Exception):
    """An error that is safe to show to the user (never contains secrets)."""


class _RefuseRedirects(urllib.request.HTTPRedirectHandler):
    """Turn every 3xx into an error instead of following it."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):  # noqa: D102
        return None


def load_api_key(env: Mapping[str, str] = os.environ) -> str:
    """Read the Personal API key from a private file (preferred) or the environment."""
    from_env = env.get("GARMIN_PERSONAL_API_KEY", "").strip()
    if from_env:
        return from_env

    path = Path(env.get("GARMIN_PERSONAL_API_KEY_FILE", DEFAULT_KEY_FILE)).expanduser()
    try:
        mode = path.stat().st_mode
    except FileNotFoundError:
        raise GarminError(
            f"No Garmin API key found. Save your key to {path} and run: chmod 600 {path}"
        ) from None
    if os.name == "posix" and mode & 0o077:
        raise GarminError(
            f"Refusing to use {path} because other users can read it. Run: chmod 600 {path}"
        )
    key = path.read_text(encoding="utf-8").strip()
    if not key:
        raise GarminError(f"The key file {path} is empty.")
    return key


def _jwt_expiry(token: str) -> float:
    """Read the `exp` claim from a JWT (no signature check; Garmin checks it)."""
    try:
        payload = token.split(".")[1]
        claims = json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))
        return float(claims["exp"])
    except (IndexError, KeyError, TypeError, ValueError):
        raise GarminError("Garmin's token endpoint returned an unexpected response.") from None


class GarminClient:
    """Exchanges the API key for a short-lived token and makes GET requests."""

    def __init__(
        self,
        key_loader: Callable[[], str] = load_api_key,
        opener: Optional[urllib.request.OpenerDirector] = None,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self._load_key = key_loader
        self._clock = clock
        self._token: Optional[str] = None
        self._token_expiry = 0.0
        self._opener = opener or urllib.request.build_opener(
            urllib.request.HTTPSHandler(context=ssl.create_default_context()),
            _RefuseRedirects(),
        )

    def __repr__(self) -> str:  # never show the token
        return f"GarminClient(base_url={BASE_URL!r})"

    # -- public -------------------------------------------------------------

    def get(self, path: str, params: Optional[Mapping[str, Any]] = None) -> Any:
        """GET a Personal API path and return parsed JSON (or None if empty)."""
        try:
            body = self._send("GET", path, params, self._bearer_headers())
        except _Unauthorized:
            # The token may have been revoked early; get a fresh one once.
            self._token = None
            try:
                body = self._send("GET", path, params, self._bearer_headers())
            except _Unauthorized:
                raise GarminError(
                    "Garmin rejected the request (401). Your API key may have expired "
                    "or been deleted; create a new one in Garmin Connect."
                ) from None
        if not body:
            return None
        try:
            return json.loads(body)
        except ValueError:
            raise GarminError(f"Garmin returned data that is not JSON for {path}.") from None

    # -- internals ----------------------------------------------------------

    def _bearer_headers(self) -> dict:
        if self._token is None or self._token_expiry - self._clock() < TOKEN_REFRESH_MARGIN_SECONDS:
            self._refresh_token()
        return {"Authorization": f"Bearer {self._token}", "Accept": "application/json"}

    def _refresh_token(self) -> None:
        key = self._load_key()
        try:
            body = self._send("POST", TOKEN_PATH, None, {"Authorization": f"ApiKey {key}", "Accept": "*/*"})
        except _Unauthorized:
            raise GarminError(
                "Garmin did not accept your API key. It may have expired or been deleted; "
                "create a new one in Garmin Connect."
            ) from None
        finally:
            del key
        token = body.decode("utf-8", "replace").strip()
        self._token_expiry = _jwt_expiry(token)
        self._token = token
        _LOG.info("Obtained a new Garmin access token")

    def _send(self, method: str, path: str, params: Optional[Mapping[str, Any]], headers: dict) -> bytes:
        if not _SAFE_PATH.match(path) or ".." in path or "//" in path:
            raise GarminError("Refusing to request an unsafe path.")
        url = BASE_URL + path
        if params:
            url += "?" + urllib.parse.urlencode(params, doseq=True)
        request = urllib.request.Request(
            url,
            method=method,
            headers={**headers, "User-Agent": "garmin-mcp/0.1"},
            data=b"" if method == "POST" else None,
        )
        _LOG.info("%s %s", method, path)
        try:
            with self._opener.open(request, timeout=TIMEOUT_SECONDS) as response:
                body = response.read(MAX_RESPONSE_BYTES + 1)
        except urllib.error.HTTPError as error:
            if error.code == 401:
                raise _Unauthorized() from None
            if 300 <= error.code < 400:
                raise GarminError(f"Garmin tried to redirect {path}; refused for safety.") from None
            if error.code == 403:
                raise GarminError(f"Garmin denied access to {path} (403).") from None
            if error.code == 429:
                raise GarminError("Garmin's rate limit was hit (429). Try again later.") from None
            # Response bodies are deliberately not included in the message.
            raise GarminError(f"Garmin returned HTTP {error.code} for {path}.") from None
        except urllib.error.URLError as error:
            raise GarminError(f"Could not reach Garmin: {error.reason}") from None
        if len(body) > MAX_RESPONSE_BYTES:
            raise GarminError(f"Garmin's response for {path} was too large; narrow the date range.")
        return body


class _Unauthorized(Exception):
    pass
