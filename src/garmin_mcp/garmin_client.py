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

T = TypeVar("T")

logger = logging.getLogger(__name__)


class GarminClient:
    """Wrapper around garminconnect.Garmin with automatic session persistence."""

    def __init__(self, settings: Settings | None = None) -> None:
        self._settings = settings or Settings.load()
        self._client: Garmin | None = None

    @property
    def api(self) -> Garmin:
        """Return an authenticated Garmin instance, creating one if needed."""
        if self._client is None:
            self._client = self._authenticate()
        return self._client

    def invalidate(self) -> None:
        """Clear cached client so the next access re-authenticates."""
        self._client = None

    def call_with_retry(self, fn: Callable[[Garmin], T]) -> T:
        """Call fn(api) with one automatic re-auth retry on auth failure."""
        try:
            return fn(self.api)
        except CredentialsNotConfiguredError:
            raise
        except GarminConnectAuthenticationError:
            logger.warning("Auth error during call, re-authenticating")
            self.invalidate()
            return fn(self.api)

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

        # login() reuses saved tokens, falls back to the credentials, and saves new tokens itself.
        try:
            client.login(tokenstore=token_path)
        except (
            GarminConnectAuthenticationError,
            GarminConnectConnectionError,
        ) as exc:
            raise GarminConnectAuthenticationError("Failed to authenticate with Garmin Connect") from exc
        logger.info("Authenticated with Garmin Connect")
        return client
