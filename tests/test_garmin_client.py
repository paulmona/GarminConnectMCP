"""Tests for garmin_mcp.garmin_client.GarminClient."""

import re
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
from garminconnect import Garmin, GarminConnectAuthenticationError

import garmin_mcp.tools
from garmin_mcp.config import CredentialsNotConfiguredError, Settings
from garmin_mcp.garmin_client import GarminClient


def _make_settings(tmp_path: Path) -> Settings:
    return Settings(
        garmin_email="user@example.com",
        garmin_password="secret",
        session_dir=tmp_path / "sessions",
    )


class TestGarminClientInit:
    """Test GarminClient construction."""

    def test_accepts_explicit_settings(self, tmp_path):
        settings = _make_settings(tmp_path)
        client = GarminClient(settings=settings)
        assert client._settings is settings

    @patch("garmin_mcp.garmin_client.Settings.load")
    def test_defaults_to_settings_load(self, mock_load):
        mock_load.return_value = Settings(garmin_email="e", garmin_password="p", session_dir=Path("/tmp"))
        client = GarminClient()
        mock_load.assert_called_once()
        assert client._settings is mock_load.return_value


class TestApiProperty:
    """Test the lazy-authenticated api property."""

    @patch("garmin_mcp.garmin_client.Garmin")
    def test_api_returns_authenticated_client(self, MockGarmin, tmp_path):
        settings = _make_settings(tmp_path)
        mock_instance = MockGarmin.return_value

        gc = GarminClient(settings=settings)
        api = gc.api

        assert api is mock_instance
        mock_instance.login.assert_called_once()

    @patch("garmin_mcp.garmin_client.Garmin")
    def test_api_caches_client_across_calls(self, MockGarmin, tmp_path):
        settings = _make_settings(tmp_path)

        gc = GarminClient(settings=settings)
        first = gc.api
        second = gc.api

        assert first is second
        # Garmin() constructor called only once
        assert MockGarmin.call_count == 1


class TestAuthenticate:
    """Test _authenticate login flow."""

    @patch("garmin_mcp.garmin_client.Garmin")
    def test_token_login_succeeds(self, MockGarmin, tmp_path):
        settings = _make_settings(tmp_path)
        mock_instance = MockGarmin.return_value

        gc = GarminClient(settings=settings)
        result = gc._authenticate()

        assert result is mock_instance
        token_path = str(settings.session_dir / "tokens")
        mock_instance.login.assert_called_once_with(tokenstore=token_path)

    @patch("garmin_mcp.garmin_client.Garmin")
    def test_raises_when_login_fails(self, MockGarmin, tmp_path):
        settings = _make_settings(tmp_path)
        mock_instance = MockGarmin.return_value

        mock_instance.login.side_effect = GarminConnectAuthenticationError("invalid")

        gc = GarminClient(settings=settings)
        with pytest.raises(GarminConnectAuthenticationError, match="Failed to authenticate"):
            gc._authenticate()

    @patch("garmin_mcp.garmin_client.Garmin")
    def test_creates_session_dir(self, MockGarmin, tmp_path):
        session_dir = tmp_path / "deep" / "nested" / "sessions"
        settings = Settings(
            garmin_email="u@e.com",
            garmin_password="pw",
            session_dir=session_dir,
        )

        gc = GarminClient(settings=settings)
        gc._authenticate()

        assert session_dir.exists()

    @patch("garmin_mcp.garmin_client.Garmin")
    def test_passes_credentials_to_garmin(self, MockGarmin, tmp_path):
        settings = _make_settings(tmp_path)

        gc = GarminClient(settings=settings)
        gc._authenticate()

        MockGarmin.assert_called_once_with(
            email="user@example.com",
            password="secret",
        )


class TestCallWithRetry:
    """Test call_with_retry mid-session re-auth."""

    @patch("garmin_mcp.garmin_client.Garmin")
    def test_succeeds_on_first_attempt(self, MockGarmin, tmp_path):
        settings = _make_settings(tmp_path)
        mock_instance = MockGarmin.return_value

        gc = GarminClient(settings=settings)
        fn = MagicMock(return_value={"data": 42})

        result = gc.call_with_retry(fn)

        assert result == {"data": 42}
        fn.assert_called_once_with(mock_instance)

    @patch("garmin_mcp.garmin_client.Garmin")
    def test_retries_after_auth_error(self, MockGarmin, tmp_path):
        settings = _make_settings(tmp_path)

        gc = GarminClient(settings=settings)
        fn = MagicMock(
            side_effect=[
                GarminConnectAuthenticationError("expired"),
                {"data": 99},
            ]
        )

        result = gc.call_with_retry(fn)

        assert result == {"data": 99}
        assert fn.call_count == 2
        # Garmin constructor called twice (initial + re-auth)
        assert MockGarmin.call_count == 2

    @patch("garmin_mcp.garmin_client.Garmin")
    def test_raises_if_retry_also_fails(self, MockGarmin, tmp_path):
        settings = _make_settings(tmp_path)

        gc = GarminClient(settings=settings)
        fn = MagicMock(side_effect=GarminConnectAuthenticationError("permanent"))

        with pytest.raises(GarminConnectAuthenticationError):
            gc.call_with_retry(fn)

        assert fn.call_count == 2

    @patch("garmin_mcp.garmin_client.Garmin")
    def test_credentials_not_configured_not_retried(self, MockGarmin, tmp_path):
        settings = _make_settings(tmp_path)

        gc = GarminClient(settings=settings)
        fn = MagicMock(side_effect=CredentialsNotConfiguredError("not configured"))

        with pytest.raises(CredentialsNotConfiguredError):
            gc.call_with_retry(fn)

        # Should NOT retry - only called once
        fn.assert_called_once()


class TestRealLibrary:
    """Exercise the installed garminconnect, since mocks hide API changes."""

    def test_saved_tokens_are_reused_without_credentials_login(self, tmp_path):
        settings = _make_settings(tmp_path)
        saved = Garmin()
        saved.client.di_token = "header.e30.signature"
        saved.client.dump(str(settings.session_dir / "tokens"))

        with (
            patch.object(Garmin, "_load_profile_and_settings"),
            patch("garminconnect.client.Client.login") as credentials_login,
        ):
            api = GarminClient(settings=settings).api

        assert api.client.di_token == "header.e30.signature"
        credentials_login.assert_not_called()

    def test_every_method_the_tools_call_exists(self):
        tools = Path(garmin_mcp.tools.__file__).parent
        called = {m for f in tools.glob("*.py") for m in re.findall(r"\bapi\.(\w+)\(", f.read_text())}
        assert called
        assert [m for m in sorted(called) if not hasattr(Garmin, m)] == []
