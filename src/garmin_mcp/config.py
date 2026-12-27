"""Configuration loaded from environment variables."""

import os
from dataclasses import dataclass, field
from pathlib import Path


class CredentialsNotConfiguredError(Exception):
    """Raised when Garmin credentials have not been configured yet."""


@dataclass(frozen=True)
class Settings:
    garmin_email: str
    garmin_password: str
    session_dir: Path
    personal_api_key: str = field(default="", repr=False)

    @property
    def has_login(self) -> bool:
        """Whether the unofficial library can log in."""
        return bool(self.garmin_email and self.garmin_password)

    @classmethod
    def load(cls) -> "Settings":
        email = os.environ.get("GARMIN_EMAIL", "").strip()
        password = os.environ.get("GARMIN_PASSWORD", "").strip()
        personal_api_key = os.environ.get("GARMIN_PERSONAL_API_KEY", "").strip()
        if not personal_api_key and not (email and password):
            raise CredentialsNotConfiguredError(
                "Set GARMIN_PERSONAL_API_KEY, or GARMIN_EMAIL and GARMIN_PASSWORD, or all three."
            )
        session_dir = Path(os.environ.get("GARMIN_SESSION_DIR", "config/.session")).resolve()
        return cls(
            garmin_email=email,
            garmin_password=password,
            session_dir=session_dir,
            personal_api_key=personal_api_key,
        )
