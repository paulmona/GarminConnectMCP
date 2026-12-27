"""HTTP client for Garmin's official Connect Personal API (read-only)."""

import base64
import hashlib
import json
import logging
import os
import time
from pathlib import Path
from typing import Any

import httpx

logger = logging.getLogger(__name__)

BASE_URL = "https://personal.connectapi.garmin.com"
TOKEN_PATH = "/personalapitoken-service/personal-api/personal-api-key/token"  # nosec B105
_TIMEOUT_SECONDS = 30.0
_REFRESH_WINDOW_SECONDS = 3600
_DEFAULT_TOKEN_LIFETIME_SECONDS = 24 * 3600


class PersonalApiError(Exception):
    """A Personal API request failed. Messages never contain the key or token."""


class PersonalApiAuthError(PersonalApiError):
    """Garmin rejected the Personal API key."""


class PersonalApiClient:
    """Exchanges the API key for a 24-hour bearer token and performs GETs."""

    def __init__(self, api_key: str, token_file: Path, http: httpx.Client | None = None) -> None:
        self._api_key = api_key
        self._token_file = token_file
        self._http = http or httpx.Client(base_url=BASE_URL, timeout=_TIMEOUT_SECONDS)
        # Ties the cached token to this key, so rotating the key never reuses an old token.
        self._fingerprint = hashlib.sha256(api_key.encode()).hexdigest()
        self._token: str | None = None
        self._expires_at = 0.0

    def get(self, path: str, params: dict[str, Any] | None = None) -> Any:
        """GET a path and return decoded JSON, or None when Garmin has no data."""
        response = self._send("GET", path, params=params, headers=self._bearer())
        if response.status_code == 401:
            response = self._send("GET", path, params=params, headers=self._bearer(force=True))
        if response.status_code == 401:
            raise PersonalApiAuthError("Garmin rejected the Personal API access token.")
        if response.status_code == 429:
            raise PersonalApiError("Garmin Personal API rate limit reached (HTTP 429). Try again later.")
        if response.status_code in (204, 404):
            return None
        if not response.is_success:
            raise PersonalApiError(f"Garmin Personal API returned HTTP {response.status_code} for {path}")
        if not response.content:
            return None
        try:
            return response.json()
        except ValueError as exc:
            raise PersonalApiError(f"Garmin Personal API returned invalid JSON for {path}") from exc

    def _send(self, method: str, path: str, **kwargs: Any) -> httpx.Response:
        try:
            return self._http.request(method, path, **kwargs)
        except httpx.HTTPError as exc:
            raise PersonalApiError(f"Garmin Personal API request failed: {type(exc).__name__}") from exc

    def _bearer(self, force: bool = False) -> dict[str, str]:
        if not force and self._token is None:
            self._load_token()
        if force or self._token is None or self._expires_at - time.time() < _REFRESH_WINDOW_SECONDS:
            self._exchange_key()
        return {"Accept": "application/json", "Authorization": f"Bearer {self._token}"}

    def _exchange_key(self) -> None:
        response = self._send("POST", TOKEN_PATH, headers={"Accept": "*/*", "Authorization": f"ApiKey {self._api_key}"})
        if response.status_code in (400, 401, 403):
            raise PersonalApiAuthError(
                "Garmin rejected the Personal API key. It may have expired or been deleted: "
                "create a new one in Garmin Connect and update GARMIN_PERSONAL_API_KEY."
            )
        if not response.is_success:
            raise PersonalApiError(f"Garmin Personal API token request returned HTTP {response.status_code}")
        token = _parse_token(response.text)
        if not token:
            raise PersonalApiError("Garmin Personal API returned an empty access token")
        self._token = token
        self._expires_at = _jwt_expiry(token)
        self._save_token()

    def _load_token(self) -> None:
        try:
            cached = json.loads(self._token_file.read_text())
            if cached["fingerprint"] == self._fingerprint:
                self._token, self._expires_at = cached["token"], float(cached["expires_at"])
        except FileNotFoundError:
            pass
        except (OSError, KeyError, TypeError, ValueError):
            logger.warning("Ignoring unreadable Personal API token cache")

    def _save_token(self) -> None:
        payload = {"fingerprint": self._fingerprint, "token": self._token, "expires_at": self._expires_at}
        try:
            self._token_file.parent.mkdir(parents=True, exist_ok=True)
            fd = os.open(self._token_file, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd, "w") as f:
                json.dump(payload, f)
        except OSError:
            logger.warning("Failed to cache Personal API token", exc_info=True)


def _parse_token(body: str) -> str:
    """Garmin returns the token as plain text; accept a JSON wrapper as well."""
    body = body.strip()
    try:
        data = json.loads(body)
    except ValueError:
        return body
    if isinstance(data, dict):
        return str(data.get("access_token") or data.get("accessToken") or data.get("token") or "")
    return data if isinstance(data, str) else ""


def _jwt_expiry(token: str) -> float:
    try:
        payload = token.split(".")[1]
        return float(json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))["exp"])
    except (IndexError, KeyError, TypeError, ValueError):
        return time.time() + _DEFAULT_TOKEN_LIFETIME_SECONDS
