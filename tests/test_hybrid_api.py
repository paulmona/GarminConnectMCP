"""Tests for the official Personal API client and the hybrid layer over it."""

import base64
import json
import stat
import time
from datetime import date, timedelta
from unittest.mock import MagicMock

import httpx
import pytest

from garmin_mcp.config import CredentialsNotConfiguredError, Settings
from garmin_mcp.garmin_client import GarminClient
from garmin_mcp.hybrid_api import HybridApi
from garmin_mcp.personal_api import BASE_URL, TOKEN_PATH, PersonalApiAuthError, PersonalApiClient, PersonalApiError
from garmin_mcp.tools import activities, body, health, training

TODAY = date.today().isoformat()


def _jwt(expires_in: float = 86400) -> str:
    payload = base64.urlsafe_b64encode(json.dumps({"exp": time.time() + expires_in}).encode()).decode().rstrip("=")
    return f"h.{payload}.s"


class FakeGarmin:
    """Answers requests from a dict of path prefix to JSON body, callable or status code."""

    def __init__(self, routes=None, token_status=200):
        self.routes = routes or {}
        self.token_status = token_status
        self.requests: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if request.url.path == TOKEN_PATH:
            return httpx.Response(self.token_status, text=_jwt())
        for prefix, body_ in self.routes.items():
            if request.url.path.startswith(prefix):
                if callable(body_):
                    body_ = body_(request)
                return httpx.Response(body_) if isinstance(body_, int) else httpx.Response(200, json=body_)
        return httpx.Response(404)

    def count(self, prefix: str) -> int:
        return sum(r.url.path.startswith(prefix) for r in self.requests)


def _personal(fake, tmp_path, key="key-1"):
    http = httpx.Client(base_url=BASE_URL, transport=httpx.MockTransport(fake))
    return PersonalApiClient(key, tmp_path / "token.json", http=http)


def _hybrid(tmp_path, routes, legacy=None):
    fake = FakeGarmin(routes)
    return HybridApi(_personal(fake, tmp_path), (lambda: legacy) if legacy else None), fake


def _client(tmp_path, api):
    client = GarminClient(Settings("", "", tmp_path, "key-1"))
    client._client = api
    return client


class TestPersonalApiClient:
    def test_exchanges_key_then_uses_bearer(self, tmp_path):
        fake = FakeGarmin({"/x": {"ok": 1}})
        client = _personal(fake, tmp_path)
        assert client.get("/x") == {"ok": 1}
        assert client.get("/x") == {"ok": 1}
        assert fake.requests[0].headers["Authorization"] == "ApiKey key-1"
        assert fake.requests[1].headers["Authorization"].startswith("Bearer h.")
        assert fake.count(TOKEN_PATH) == 1

    def test_token_cache_is_private_and_reused(self, tmp_path):
        _personal(FakeGarmin({"/x": {}}), tmp_path).get("/x")
        token_file = tmp_path / "token.json"
        assert stat.S_IMODE(token_file.stat().st_mode) == 0o600
        assert "key-1" not in token_file.read_text()
        second = FakeGarmin({"/x": {}})
        _personal(second, tmp_path).get("/x")
        assert second.count(TOKEN_PATH) == 0

    def test_rotated_key_ignores_cached_token(self, tmp_path):
        _personal(FakeGarmin({"/x": {}}), tmp_path).get("/x")
        second = FakeGarmin({"/x": {}})
        _personal(second, tmp_path, key="key-2").get("/x")
        assert second.count(TOKEN_PATH) == 1

    def test_401_refreshes_token_once(self, tmp_path):
        replies = iter([401, {"ok": 1}])
        fake = FakeGarmin({"/x": lambda _: next(replies)})
        assert _personal(fake, tmp_path).get("/x") == {"ok": 1}
        assert fake.count(TOKEN_PATH) == 2

    def test_rejected_key_names_the_setting_not_the_key(self, tmp_path):
        with pytest.raises(PersonalApiAuthError) as err:
            _personal(FakeGarmin(token_status=401), tmp_path).get("/x")
        assert "GARMIN_PERSONAL_API_KEY" in str(err.value)
        assert "key-1" not in str(err.value)

    @pytest.mark.parametrize("status", [204, 404])
    def test_no_data_is_none(self, tmp_path, status):
        assert _personal(FakeGarmin({"/x": status}), tmp_path).get("/x") is None

    @pytest.mark.parametrize("status", [400, 429, 500])
    def test_errors_raise(self, tmp_path, status):
        with pytest.raises(PersonalApiError):
            _personal(FakeGarmin({"/x": status}), tmp_path).get("/x")


SUMMARY_ROW = {
    "calendarDate": TODAY,
    "wellnessChronology": {"startTimestampGmt": "s", "endTimestampGmt": "e"},
    "heartRate": {"restingValue": 54},
    "intensityMinutes": {"goal": 150, "moderate": 10, "vigorous": 20},
    "stress": {"avgLevel": 26, "restDurationInMillis": 3_600_000, "qualifier": "BALANCED"},
    "bodyBattery": {
        "minValue": 20,
        "maxValue": 80,
        "latestValue": 55,
        "chargedValue": 60,
        "drainedValue": 25,
        "activityEvents": [
            {"eventType": "ACTIVITY", "activityName": "Row", "bodyBatteryImpact": -12, "durationInMillis": 1_800_000}
        ],
    },
    "respiration": {"avgValue": 14, "minValue": 9, "maxValue": 20},
}
SUMMARIES = "/usersummary-service/v2/dailysummaries"


class TestDailyHealth:
    def test_days_share_one_request(self, tmp_path):
        api, fake = _hybrid(tmp_path, {SUMMARIES: {"data": [SUMMARY_ROW]}})
        trend = health.get_resting_hr_trend(api, days=14)
        assert trend[-1] == {"date": TODAY, "resting_hr": 54}
        assert len(trend) == 14
        assert fake.count(SUMMARIES) == 1

    def test_long_ranges_are_chunked(self, tmp_path):
        api, fake = _hybrid(tmp_path, {SUMMARIES: {"data": []}})
        health.get_resting_hr_trend(api, days=90)
        spans = [r.url.params for r in fake.requests if r.url.path == SUMMARIES]
        assert len(spans) == 4
        for p in spans:
            assert (date.fromisoformat(p["endDate"]) - date.fromisoformat(p["startDate"])).days < 28

    def test_body_battery_stress_and_minutes(self, tmp_path):
        api, _ = _hybrid(tmp_path, {SUMMARIES: {"data": [SUMMARY_ROW]}})
        battery = health.get_body_battery(api, days=1)[0]
        assert (battery["date"], battery["highest"], battery["lowest"], battery["most_recent"]) == (TODAY, 80, 20, 55)
        event = health.get_body_battery_events(api, TODAY)["events"][0]
        assert (event["title"], event["duration_seconds"], event["body_battery_change"]) == ("Row", 1800, -12)
        stress = health.get_stress_data(api, days=1)[0]
        assert (stress["overall_stress_level"], stress["rest_stress_duration"]) == (26, 3600)
        assert health.get_intensity_minutes(api, TODAY)["total_intensity_minutes"] == 50

    def test_hrv_baseline_is_flattened(self, tmp_path):
        row = {
            "calendarDate": TODAY,
            "lastNightAvg": 37,
            "baseline": {"lowUpper": 30, "balancedLow": 33, "balancedUpper": 45},
        }
        api, _ = _hybrid(tmp_path, {"/hrv-service/hrv/daily": {"hrvSummaries": [row]}})
        day = health.get_hrv_trend(api, days=1)["daily"][0]
        assert (day["baseline_low"], day["baseline_balanced_low"], day["baseline_balanced_upper"]) == (30, 33, 45)

    def test_sleep(self, tmp_path):
        row = {"calendarDate": TODAY, "sleepTimeSeconds": 27000, "sleepScores": {"overall": {"value": 81}}}
        api, _ = _hybrid(tmp_path, {"/sleep-service/sleep/dailySleepSummariesByDate": [row]})
        nights = health.get_sleep_history(api, days=2)
        assert nights[0]["sleep_score"] is None
        assert (nights[1]["sleep_score"], nights[1]["total_sleep_seconds"]) == (81, 27000)

    def test_weekly_totals_use_rolling_windows(self, tmp_path):
        def steps(request):
            start, end = (date.fromisoformat(p) for p in request.url.path.split("/")[-2:])
            days = [(start + timedelta(days=i)).isoformat() for i in range((end - start).days + 1)]
            return [{"calendarDate": d, "totalSteps": 1000, "totalDistance": 800} for d in days]

        def summaries(request):
            start, end = (date.fromisoformat(request.url.params[k]) for k in ("startDate", "endDate"))
            days = [(start + timedelta(days=i)).isoformat() for i in range((end - start).days + 1)]
            return {"data": [{**SUMMARY_ROW, "calendarDate": d} for d in days]}

        api, _ = _hybrid(tmp_path, {"/usersummary-service/stats/steps/daily": steps, SUMMARIES: summaries})
        weeks = health.get_weekly_steps(api, "2026-12-23", 2)
        assert [w["calendarDate"] for w in weeks] == ["2026-12-10", "2026-12-17"]
        assert weeks[0]["values"]["totalSteps"] == 7000
        assert health.get_weekly_stress(api, "2026-12-23", 1) == [{"calendarDate": "2026-12-17", "value": 26}]
        assert health.get_weekly_intensity_minutes(api, "2026-12-23", 1)[0]["vigorousValue"] == 140


SEARCH = "/activitylist-service/activities/search/activities"
TYPES = "/activity-service/activity/activityTypes/simple"
ACTIVITY = {
    "activityId": 7,
    "activityName": "Row",
    "activityType": {"typeKey": "indoor_rowing"},
    "startTimeLocal": "2026-12-22 18:00:00",
    "distance": 5000.0,
    "duration": 1200.0,
    "hrTimeInZone_1": 60.0,
    "hrTimeInZone_2": 600.0,
    "powerTimeInZone_1": 30.0,
}


    def test_weekly_stress_rounds_down_like_garmin(self, tmp_path):
        levels = {"2026-12-22": 26, "2026-12-23": 27}
        rows = [{"calendarDate": d, "stress": {"avgLevel": v}} for d, v in levels.items()]
        api, _ = _hybrid(tmp_path, {SUMMARIES: {"data": rows}})
        assert health.get_weekly_stress(api, "2026-12-23", 1)[0]["value"] == 26


class TestActivities:
    def test_for_date(self, tmp_path):
        api, fake = _hybrid(tmp_path, {SEARCH: [ACTIVITY]})
        assert activities.get_activities_for_date(api, "2026-12-22")[0]["distance_km"] == 5.0
        assert fake.requests[-1].url.params["startDate"] == "2026-12-22"

    def test_range_pages_until_short_page(self, tmp_path):
        def search(request):
            start, limit = int(request.url.params["start"]), int(request.url.params["limit"])
            return [ACTIVITY] * max(0, min(limit, 130 - start))

        api, fake = _hybrid(tmp_path, {SEARCH: search})
        assert len(activities.get_activities_in_range(api, "2026-01-01", "2026-12-01")) == 130
        assert fake.count(SEARCH) == 2

    @pytest.mark.parametrize(("wanted", "param"), [("running", "activityType"), ("trail_running", "activitySubType")])
    def test_type_filter_picks_parent_or_subtype(self, tmp_path, wanted, param):
        types = [{"key": "running", "parent": None}, {"key": "trail_running", "parent": "running"}]
        api, fake = _hybrid(tmp_path, {TYPES: types, SEARCH: [ACTIVITY]})
        activities.get_recent_activities(api, limit=1, activity_type=wanted)
        assert fake.requests[-1].url.params[param] == wanted

    def test_detail_combines_official_summary_with_legacy_laps(self, tmp_path):
        legacy = MagicMock()
        legacy.get_activity_splits.return_value = {"lapDTOs": [{"lapIndex": 1, "distance": 1000}]}
        detail = {
            "activityId": 7,
            "activityName": "Row",
            "activityTypeDTO": {"typeKey": "indoor_rowing"},
            "summaryDTO": {"startTimeLocal": "2026-12-22T18:00:00.0", "distance": 5000.0},
        }
        api, _ = _hybrid(tmp_path, {"/activity-service/activity/7": detail, SEARCH: [ACTIVITY]}, legacy)
        result = activities.get_activity_detail(api, "7")
        assert (result["type"], result["distance_km"]) == ("indoor_rowing", 5.0)
        assert result["laps"][0]["lap_number"] == 1
        assert [z["seconds_in_zone"] for z in result["hr_zones"]] == [60.0, 600.0]
        assert activities.get_activity_power_zones(api, "7") == [{"zoneNumber": 1, "secsInZone": 30.0}]
        legacy.get_activity.assert_not_called()

    def test_progress_summary(self, tmp_path):
        api, _ = _hybrid(tmp_path, {SEARCH: [ACTIVITY, ACTIVITY]})
        result = training.get_progress_summary(api, "2026-12-01", "2026-12-26")
        assert result["stats"]["indoor_rowing"]["distance_meters"]["sum"] == 10000.0


class TestBodyAndPerformance:
    @pytest.mark.parametrize("weight", [82.5, 82500])
    def test_weight_in_kg_or_grams(self, tmp_path, weight):
        entry = {"calendarDate": TODAY, "weight": weight, "bmi": 24.1, "bodyFat": 18.0}
        day = {"summaryDate": TODAY, "latestWeight": entry, "allWeightMetrics": [entry]}
        api, _ = _hybrid(tmp_path, {"/weight-service/weight/range": {"dailyWeightSummaries": [day]}})
        assert body.get_weight_trend(api, days=7)["summary"]["latest_kg"] == 82.5
        assert body.get_body_composition(api, days=7)["entries"][0]["weight_kg"] == 82.5

    def test_max_metrics_looks_back_to_last_measurement(self, tmp_path):
        replies = iter([[], [{"generic": {"calendarDate": "2026-11-20", "vo2MaxPreciseValue": 47.2}}]])
        api, _ = _hybrid(
            tmp_path,
            {
                "/metrics-service/metrics/maxmet/daily": lambda _: next(replies),
                "/fitnessage-service/fitnessage/v2": [{"fitnessAge": 41.0}],
            },
        )
        assert training.get_max_metrics(api) == {
            "vo2_max_running": 47.2,
            "fitness_age": 41.0,
            "updated": "2026-11-20",
        }


class TestSourceSelection:
    def test_login_only_never_uses_hybrid(self, tmp_path, monkeypatch):
        garmin = MagicMock()
        monkeypatch.setattr("garmin_mcp.garmin_client.Garmin", garmin)
        assert GarminClient(Settings("e", "p", tmp_path)).api is garmin.return_value

    def test_key_only_does_not_log_in(self, tmp_path, monkeypatch):
        garmin = MagicMock()
        monkeypatch.setattr("garmin_mcp.garmin_client.Garmin", garmin)
        assert isinstance(GarminClient(Settings("", "", tmp_path, "k")).api, HybridApi)
        garmin.assert_not_called()

    def test_settings_accept_key_without_login(self, monkeypatch):
        monkeypatch.delenv("GARMIN_EMAIL", raising=False)
        monkeypatch.delenv("GARMIN_PASSWORD", raising=False)
        monkeypatch.setenv("GARMIN_PERSONAL_API_KEY", " secret-key ")
        settings = Settings.load()
        assert settings.personal_api_key == "secret-key"
        assert not settings.has_login
        assert "secret-key" not in repr(settings)

    def test_unofficial_only_tool_uses_legacy(self, tmp_path):
        legacy = MagicMock()
        legacy.get_activity_gear.return_value = [{"displayName": "Shoes"}]
        api, fake = _hybrid(tmp_path, {}, legacy)
        assert activities.get_activity_gear(api, "7") == [{"displayName": "Shoes"}]
        assert fake.requests == []

    def test_official_failure_falls_back(self, tmp_path):
        legacy = MagicMock()
        legacy.get_stats.return_value = {"totalSteps": 5}
        api, _ = _hybrid(tmp_path, {"/usersummary-service/usersummary/daily": 500}, legacy)
        result = _client(tmp_path, api).call_with_retry(lambda a: health.get_daily_stats(a, TODAY))
        assert result == {"totalSteps": 5}

    def test_missing_login_is_reported_not_blank(self, tmp_path):
        api, _ = _hybrid(tmp_path, {})
        with pytest.raises(CredentialsNotConfiguredError):
            _client(tmp_path, api).call_with_retry(lambda a: training.get_morning_readiness(a, days=2))

    def test_official_error_without_login_is_reported_not_blank(self, tmp_path):
        api, _ = _hybrid(tmp_path, {SUMMARIES: 429})
        with pytest.raises(PersonalApiError, match="rate limit"):
            _client(tmp_path, api).call_with_retry(lambda a: health.get_stress_data(a, days=2))

    def test_error_state_does_not_leak_into_next_call(self, tmp_path):
        api, _ = _hybrid(tmp_path, {SUMMARIES: 500, SEARCH: [ACTIVITY]})
        client = _client(tmp_path, api)
        with pytest.raises(PersonalApiError):
            client.call_with_retry(lambda a: health.get_stress_data(a, days=1))
        assert client.call_with_retry(activities.get_last_activity)["activity_id"] == 7

    def test_partial_data_still_returned_without_login(self, tmp_path):
        api, _ = _hybrid(tmp_path, {SUMMARIES: {"data": [SUMMARY_ROW]}})
        result = _client(tmp_path, api).call_with_retry(training.get_recovery_snapshot)
        assert result["body_battery_current"] == 55
        assert result["readiness_score"] is None
