"""Garmin Connect client with session caching."""

import logging
import os
import stat
from collections.abc import Callable
from typing import TypeVar

from garminconnect import (
    Garmin,
    GarminConnectAuthenticationError,
    GarminConnectConnectionError,
)

from .config import CredentialsNotConfiguredError, Settings
from .hybrid_api import HybridApi
from .personal_api import PersonalApiClient

T = TypeVar("T")

logger = logging.getLogger(__name__)


class GarminClient:
    """Provides the Garmin API: official where a Personal API key is set, garminconnect otherwise."""

    def __init__(self, settings: Settings | None = None) -> None:
        self._settings = settings or Settings.load()
        self._client: Garmin | HybridApi | None = None

    @property
    def api(self) -> Garmin | HybridApi:
        """Return the API the tools call, creating it if needed."""
        if self._client is None:
            key = self._settings.personal_api_key
            if key:
                personal = PersonalApiClient(key, self._settings.session_dir / "personal_api_token.json")
                self._client = HybridApi(personal, self._authenticate if self._settings.has_login else None)
            else:
                self._client = self._authenticate()
        return self._client

    def invalidate(self) -> None:
        """Clear cached client so the next access re-authenticates."""
        self._client = None

    def call_with_retry(self, fn: Callable[[Garmin], T]) -> T:
        """Call fn(api) with one automatic re-auth retry on auth failure."""
        try:
            return self._call(fn)
        except CredentialsNotConfiguredError:
            raise
        except GarminConnectAuthenticationError:
            logger.warning("Auth error during call, re-authenticating")
            self.invalidate()
            return self._call(fn)

    def _call(self, fn: Callable[[Garmin], T]) -> T:
        api = self.api
        if not isinstance(api, HybridApi):
            return fn(api)
        api.begin_call()
        result = fn(api)
        api.raise_if_unserved()
        return result

    def _authenticate(self) -> Garmin:
        """Authenticate with Garmin Connect, using cached tokens if available."""
        client = Garmin(
            email=self._settings.garmin_email,
            password=self._settings.garmin_password,
        )
        token_dir = self._settings.session_dir
        token_dir.mkdir(parents=True, exist_ok=True)
        # Restrict session directory to owner-only access
        os.chmod(token_dir, stat.S_IRWXU)
        token_path = str(token_dir / "tokens")

        try:
            client.login(tokenstore=token_path)
            logger.info("Authenticated with Garmin Connect")
            self._save_tokens(client, token_path)
            return client
        except Exception:
            logger.warning("Cached token login failed, attempting fresh login")

        # Retry with fresh credentials (no tokenstore)
        try:
            client.login()
            logger.info("Fresh login succeeded")
            self._save_tokens(client, token_path)
            return client
        except (
            GarminConnectAuthenticationError,
            GarminConnectConnectionError,
        ) as exc:
            raise GarminConnectAuthenticationError("Failed to authenticate with Garmin Connect after retry") from exc

    @staticmethod
    def _save_tokens(client: Garmin, token_path: str) -> None:
        """Persist garth tokens to disk."""
        try:
            client.garth.dump(token_path)
            logger.debug("Tokens saved to %s", token_path)
        except Exception:
            logger.warning("Failed to save tokens", exc_info=True)
