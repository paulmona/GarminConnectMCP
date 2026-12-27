"""Serves garminconnect-style calls from Garmin's official Personal API.

Methods defined here use the official API and return the shapes the tools already
read. Everything else (readiness, race predictions, workouts, laps, GPS traces and
so on) has no official endpoint and goes to the unofficial library.
"""

import functools
import logging
import time
from collections.abc import Callable
from datetime import date, timedelta
from typing import Any

from garminconnect import Garmin

from .config import CredentialsNotConfiguredError
from .personal_api import PersonalApiClient, PersonalApiError

logger = logging.getLogger(__name__)

_CHUNK_DAYS = 28  # Smallest documented range limit across the daily endpoints
_CACHE_TTL_SECONDS = 60
_PAGE_SIZE = 100
_VO2_LOOKBACK_CHUNKS = 4


def _official(method: Callable[..., Any]) -> Callable[..., Any]:
    """Fall back to the unofficial library when the official API fails."""

    @functools.wraps(method)
    def wrapper(self: "HybridApi", *args: Any, **kwargs: Any) -> Any:
        try:
            result = method(self, *args, **kwargs)
        except PersonalApiError as exc:
            if self._legacy_factory is None:
                self._failures.append(exc)
                raise
            logger.warning("Official API failed for %s (%s), using garminconnect", method.__name__, exc)
            try:
                result = getattr(self._legacy(), method.__name__)(*args, **kwargs)
            except Exception:
                self._failures.append(exc)
                raise
        self._served = True
        return result

    return wrapper


class HybridApi:
    """Drop-in for garminconnect.Garmin that prefers the official API."""

    def __init__(self, personal: PersonalApiClient, legacy_factory: Callable[[], Garmin] | None) -> None:
        self._personal = personal
        self._legacy_factory = legacy_factory
        self._legacy_client: Garmin | None = None
        self._cache: dict[str, tuple[float, dict[str, Any]]] = {}
        self._activity_parents: dict[str, str | None] | None = None
        self.begin_call()

    def begin_call(self) -> None:
        """Reset the per-tool-call outcome."""
        self._failures: list[Exception] = []
        self._served = False

    def raise_if_unserved(self) -> None:
        """Raise the first failure if nothing succeeded.

        The tools turn exceptions into empty results, which would make an expired
        key or missing login look like a day with no data.
        """
        if self._failures and not self._served:
            raise self._failures[0]

    def __getattr__(self, name: str) -> Any:
        if name.startswith("_"):
            raise AttributeError(name)
        return getattr(self._legacy(), name)

    def _legacy(self) -> Garmin:
        if self._legacy_client is None:
            if self._legacy_factory is None:
                exc = CredentialsNotConfiguredError(
                    "Garmin's official API does not offer this data. It needs GARMIN_EMAIL and GARMIN_PASSWORD."
                )
                self._failures.append(exc)
                raise exc
            self._legacy_client = self._legacy_factory()
        return self._legacy_client

    # --- Range helpers ---

    def _day(self, kind: str, fetch: Callable[[str, str], dict[str, Any]], cdate: str) -> Any:
        """Return one day's record, fetching a chunk forward from it.

        Tools walk days oldest first, so one request serves up to 28 of them.
        """
        fetched_at, days = self._cache.get(kind, (0.0, {}))
        if time.monotonic() - fetched_at > _CACHE_TTL_SECONDS:
            days = {}
        if cdate not in days:
            start = date.fromisoformat(cdate)
            end = max(start, min(start + timedelta(days=_CHUNK_DAYS - 1), date.today()))
            found = fetch(start.isoformat(), end.isoformat())
            span = [(start + timedelta(days=i)).isoformat() for i in range((end - start).days + 1)]
            if not days:
                fetched_at = time.monotonic()
            days = {**days, **{d: found.get(d) for d in span}}
            self._cache[kind] = (fetched_at, days)
        return days[cdate]

    def _summary_day(self, cdate: str) -> dict[str, Any]:
        def fetch(start: str, end: str) -> dict[str, Any]:
            params = {"startDate": start, "endDate": end}
            data = self._personal.get("/usersummary-service/v2/dailysummaries", params) or {}
            return {row["calendarDate"]: row for row in data.get("data") or []}

        return self._day("summary", fetch, cdate) or {}

    def _sleep_day(self, cdate: str) -> dict[str, Any]:
        def fetch(start: str, end: str) -> dict[str, Any]:
            params = {"startDate": start, "endDate": end}
            rows = self._personal.get("/sleep-service/sleep/dailySleepSummariesByDate", params) or []
            return {row["calendarDate"]: row for row in rows}

        return self._day("sleep", fetch, cdate) or {}

    # --- Activities ---

    def _type_params(self, activity_type: str | None) -> dict[str, str]:
        if not activity_type:
            return {}
        if self._activity_parents is None:
            rows = self._personal.get("/activity-service/activity/activityTypes/simple") or []
            self._activity_parents = {r["key"]: r.get("parent") for r in rows}
        parent = self._activity_parents.get(activity_type)
        if parent and parent not in ("all", activity_type):
            return {"activitySubType": activity_type}
        return {"activityType": activity_type}

    def _search(self, limit: int | None = None, **params: Any) -> list[dict[str, Any]]:
        found: list[dict[str, Any]] = []
        while limit is None or len(found) < limit:
            size = _PAGE_SIZE if limit is None else min(_PAGE_SIZE, limit - len(found))
            page = self._personal.get(
                "/activitylist-service/activities/search/activities",
                {**params, "start": len(found), "limit": size},
            )
            found.extend(page or [])
            if not page or len(page) < size:
                break
        return found

    def _find_activity(self, activity_id: str) -> dict[str, Any]:
        """Zone times only appear in search results, so look the activity up by its date."""
        started = (self.get_activity(activity_id).get("startTimeLocal") or "")[:10]
        if not started:
            return {}
        matches = self._search(startDate=started, endDate=started)
        return next((a for a in matches if str(a.get("activityId")) == str(activity_id)), {})

    @_official
    def get_activities(self, start: int = 0, limit: int = 20, activitytype: str | None = None) -> list[dict[str, Any]]:
        return self._search(limit=start + limit, **self._type_params(activitytype))[start:]

    @_official
    def get_activities_by_date(
        self, startdate: str, enddate: str, activitytype: str | None = None
    ) -> list[dict[str, Any]]:
        return self._search(startDate=startdate, endDate=enddate, **self._type_params(activitytype))

    @_official
    def get_activities_fordate(self, fordate: str) -> list[dict[str, Any]]:
        return self._search(startDate=fordate, endDate=fordate)

    @_official
    def get_last_activity(self) -> dict[str, Any] | None:
        found = self._search(limit=1)
        return found[0] if found else None

    @_official
    def get_activity(self, activity_id: str) -> dict[str, Any]:
        data = self._personal.get(f"/activity-service/activity/{activity_id}") or {}
        return {**data, **(data.get("summaryDTO") or {}), "activityType": data.get("activityTypeDTO") or {}}

    @_official
    def get_activity_split_summaries(self, activity_id: str) -> dict[str, Any]:
        splits = self.get_activity(activity_id).get("splitSummaries")
        return {"activityId": activity_id, "splitSummaries": splits} if splits else {}

    @_official
    def get_activity_hr_in_timezones(self, activity_id: str) -> list[dict[str, Any]]:
        zones = _zones(self._find_activity(activity_id), "hrTimeInZone", 5)
        return [{"zones": zones}] if zones else []

    @_official
    def get_activity_power_in_timezones(self, activity_id: str) -> list[dict[str, Any]]:
        return _zones(self._find_activity(activity_id), "powerTimeInZone", 7)

    # --- Daily health ---

    @_official
    def get_stats(self, cdate: str) -> dict[str, Any] | None:
        return self._personal.get("/usersummary-service/usersummary/daily", {"calendarDate": cdate})

    @_official
    def get_heart_rates(self, cdate: str) -> dict[str, Any] | None:
        return self._personal.get("/wellness-service/wellness/dailyHeartRate", {"date": cdate})

    @_official
    def get_spo2_data(self, cdate: str) -> dict[str, Any] | None:
        return self._personal.get(f"/wellness-service/wellness/daily/spo2acclimation/{cdate}")

    @_official
    def get_hrv_data(self, cdate: str) -> dict[str, Any] | None:
        def fetch(start: str, end: str) -> dict[str, Any]:
            data = self._personal.get(f"/hrv-service/hrv/daily/{start}/{end}") or {}
            return {row["calendarDate"]: row for row in data.get("hrvSummaries") or []}

        summary = self._day("hrv", fetch, cdate)
        if not summary:
            return None
        baseline = summary.get("baseline") or {}
        return {
            "hrvSummary": {
                **summary,
                "baselineLowUpper": baseline.get("lowUpper"),
                "baselineBalancedLow": baseline.get("balancedLow"),
                "baselineBalancedUpper": baseline.get("balancedUpper"),
            }
        }

    @_official
    def get_sleep_data(self, cdate: str) -> dict[str, Any] | None:
        sleep = self._sleep_day(cdate)
        return {"dailySleepDTO": {**sleep, "sleepScores": sleep.get("sleepScores") or {}}} if sleep else None

    @_official
    def get_rhr_day(self, cdate: str) -> dict[str, Any]:
        value = (self._summary_day(cdate).get("heartRate") or {}).get("restingValue")
        return {"allMetrics": {"metricsMap": {"WELLNESS_RESTING_HEART_RATE": [{"value": value}]}}}

    @_official
    def get_body_battery(self, startdate: str, enddate: str) -> list[dict[str, Any]]:
        results = []
        for d in _dates(startdate, enddate):
            day = self._summary_day(d)
            battery = day.get("bodyBattery")
            if not battery:
                continue
            window = day.get("wellnessChronology") or {}
            results.append(
                {
                    "calendarDate": d,
                    "charged": battery.get("chargedValue"),
                    "drained": battery.get("drainedValue"),
                    "startTimestampGMT": window.get("startTimestampGmt"),
                    "endTimestampGMT": window.get("endTimestampGmt"),
                    "bodyBatteryHighestValue": battery.get("maxValue"),
                    "bodyBatteryLowestValue": battery.get("minValue"),
                    "bodyBatteryMostRecentValue": battery.get("latestValue"),
                }
            )
        return results

    @_official
    def get_body_battery_events(self, cdate: str) -> list[dict[str, Any]]:
        events = (self._summary_day(cdate).get("bodyBattery") or {}).get("activityEvents") or []
        return [
            {
                "eventType": e.get("eventType"),
                "title": e.get("activityName") or _feedback(e.get("shortFeedback")),
                "impact": _feedback(e.get("feedbackType")),
                "durationInSeconds": _seconds(e.get("durationInMillis")),
                "bodyBatteryChange": e.get("bodyBatteryImpact"),
            }
            for e in events
        ]

    @_official
    def get_all_day_stress(self, cdate: str) -> dict[str, Any] | None:
        stress = self._summary_day(cdate).get("stress")
        if not stress:
            return None
        return {
            "overallStressLevel": stress.get("avgLevel"),
            "restStressDuration": _seconds(stress.get("restDurationInMillis")),
            "activityStressDuration": _seconds(stress.get("activityDurationInMillis")),
            "uncategorizedStressDuration": _seconds(stress.get("uncategorizedDurationInMillis")),
            "totalStressDuration": _seconds(stress.get("totalDurationInMillis")),
            "lowStressDuration": _seconds(stress.get("lowStressDurationInMillis")),
            "mediumStressDuration": _seconds(stress.get("mediumStressDurationInMillis")),
            "highStressDuration": _seconds(stress.get("highStressDurationInMillis")),
            "stressQualifier": stress.get("qualifier"),
        }

    @_official
    def get_respiration_data(self, cdate: str) -> dict[str, Any] | None:
        breathing = self._summary_day(cdate).get("respiration")
        if not breathing:
            return None
        return {
            "calendarDate": cdate,
            "avgWakingRespirationValue": breathing.get("avgValue"),
            "highestRespirationValue": breathing.get("maxValue"),
            "lowestRespirationValue": breathing.get("minValue"),
            "latestRespirationValue": breathing.get("latestValue"),
            "avgSleepRespirationValue": self._sleep_day(cdate).get("averageRespirationValue"),
        }

    @_official
    def get_intensity_minutes_data(self, cdate: str) -> dict[str, Any] | None:
        minutes = self._summary_day(cdate).get("intensityMinutes")
        if not minutes:
            return None
        moderate, vigorous = minutes.get("moderate") or 0, minutes.get("vigorous") or 0
        return {
            "weeklyGoal": minutes.get("goal"),
            "moderateIntensityMinutes": moderate,
            "vigorousIntensityMinutes": vigorous,
            # Garmin counts vigorous minutes double towards the goal.
            "intensityMinutesGoalReached": moderate + 2 * vigorous,
        }

    # --- Steps and weekly totals ---

    @_official
    def get_daily_steps(self, start: str, end: str) -> list[dict[str, Any]]:
        days = _dates(start, end)
        rows: list[dict[str, Any]] = []
        for i in range(0, len(days), _CHUNK_DAYS):
            chunk = days[i : i + _CHUNK_DAYS]
            rows.extend(self._personal.get(f"/usersummary-service/stats/steps/daily/{chunk[0]}/{chunk[-1]}") or [])
        return rows

    @_official
    def get_weekly_steps(self, end: str, weeks: int = 4) -> list[dict[str, Any]]:
        windows = _weeks(end, weeks)
        by_date = {r["calendarDate"]: r for r in self.get_daily_steps(windows[0][0], windows[-1][-1])}
        results = []
        for days in windows:
            rows = [by_date[d] for d in days if by_date.get(d, {}).get("totalSteps") is not None]
            if not rows:
                continue
            steps = sum(r["totalSteps"] for r in rows)
            distance = sum(r.get("totalDistance") or 0 for r in rows)
            results.append(
                {
                    "calendarDate": days[0],
                    "values": {
                        "totalSteps": steps,
                        "averageSteps": steps / len(rows),
                        "totalDistance": distance,
                        "averageDistance": distance / len(rows),
                        "wellnessDataDaysCount": len(rows),
                    },
                }
            )
        return results

    @_official
    def get_weekly_stress(self, end: str, weeks: int = 4) -> list[dict[str, Any]]:
        results = []
        for days in _weeks(end, weeks):
            levels = [(self._summary_day(d).get("stress") or {}).get("avgLevel") for d in days]
            # Garmin reports negative levels when there was too little data to measure.
            valid = [v for v in levels if v is not None and v >= 0]
            if valid:
                # Garmin rounds its own weekly figure down.
                results.append({"calendarDate": days[0], "value": sum(valid) // len(valid)})
        return results

    @_official
    def get_weekly_intensity_minutes(self, end: str, weeks: int = 4) -> list[dict[str, Any]]:
        results = []
        for days in _weeks(end, weeks):
            rows = [m for d in days if (m := self._summary_day(d).get("intensityMinutes"))]
            if rows:
                results.append(
                    {
                        "calendarDate": days[0],
                        "weeklyGoal": rows[-1].get("goal"),
                        "moderateValue": sum(r.get("moderate") or 0 for r in rows),
                        "vigorousValue": sum(r.get("vigorous") or 0 for r in rows),
                    }
                )
        return results

    @_official
    def get_progress_summary_between_dates(self, startdate: str, enddate: str) -> dict[str, Any]:
        activities = self._search(startDate=startdate, endDate=enddate)
        by_type: dict[str, list[dict[str, Any]]] = {}
        for a in activities:
            by_type.setdefault((a.get("activityType") or {}).get("typeKey") or "other", []).append(a)
        return {
            "startDate": startdate,
            "endDate": enddate,
            "countOfActivities": len(activities),
            "stats": {
                kind: {
                    "count": len(rows),
                    "distance_meters": _aggregate(rows, "distance"),
                    "duration_seconds": _aggregate(rows, "duration"),
                    "elevation_gain_meters": _aggregate(rows, "elevationGain"),
                    "calories": _aggregate(rows, "calories"),
                }
                for kind, rows in by_type.items()
            },
        }

    # --- Performance ---

    @_official
    def get_max_metrics(self, cdate: str) -> dict[str, Any] | None:
        """VO2 max is only recorded on days it was measured, so look back for the latest."""
        end = date.fromisoformat(cdate)
        latest: dict[str, dict[str, Any]] = {}
        for _ in range(_VO2_LOOKBACK_CHUNKS):
            start = end - timedelta(days=_CHUNK_DAYS - 1)
            for row in self._personal.get(f"/metrics-service/metrics/maxmet/daily/{start}/{end}") or []:
                for sport in ("generic", "cycling"):
                    entry = row.get(sport)
                    if entry and (entry.get("calendarDate") or "") >= latest.get(sport, {}).get("calendarDate", ""):
                        latest[sport] = entry
            if latest:
                break
            end = start - timedelta(days=1)
        if not latest:
            return None
        if "generic" in latest:
            fitness_age = (self.get_fitnessage_data(cdate) or {}).get("fitnessAge")
            latest["generic"] = {**latest["generic"], "fitnessAge": fitness_age}
        return {**latest, "calendarDate": max(e.get("calendarDate") or "" for e in latest.values())}

    @_official
    def get_fitnessage_data(self, cdate: str) -> dict[str, Any] | None:
        data = self._personal.get(f"/fitnessage-service/fitnessage/v2/{cdate}")
        if isinstance(data, list):
            return data[0] if data else None
        return data

    # --- Weight ---

    def _weight_range(self, startdate: str, enddate: str) -> dict[str, Any]:
        path = f"/weight-service/weight/range/{startdate}/{enddate}"
        return self._personal.get(path, {"includeAll": "true"}) or {}

    @_official
    def get_weigh_ins(self, startdate: str, enddate: str) -> dict[str, Any]:
        days = self._weight_range(startdate, enddate).get("dailyWeightSummaries") or []
        entries = [
            {**_in_grams(day["latestWeight"]), "calendarDate": day.get("summaryDate")}
            for day in days
            if day.get("latestWeight")
        ]
        return {"dailyWeightSummaries": sorted(entries, key=lambda e: e["calendarDate"] or "")}

    @_official
    def get_body_composition(self, startdate: str, enddate: str) -> dict[str, Any]:
        data = self._weight_range(startdate, enddate)
        entries = [
            _in_grams(m) for d in data.get("dailyWeightSummaries") or [] for m in d.get("allWeightMetrics") or []
        ]
        return {
            "dateWeightList": sorted(
                entries, key=lambda e: (e.get("calendarDate") or "", e.get("timestampGMT") or 0), reverse=True
            ),
            "totalAverage": _in_grams(data.get("totalAverage") or {}),
        }


def _dates(start: str, end: str) -> list[str]:
    first, last = date.fromisoformat(start), date.fromisoformat(end)
    return [(first + timedelta(days=i)).isoformat() for i in range((last - first).days + 1)]


def _weeks(end: str, weeks: int) -> list[list[str]]:
    """Garmin's weekly stats are rolling 7-day windows ending on the given date."""
    days = _dates((date.fromisoformat(end) - timedelta(days=7 * weeks - 1)).isoformat(), end)
    return [days[i : i + 7] for i in range(0, len(days), 7)]


def _seconds(millis: int | None) -> int | None:
    return None if millis is None else round(millis / 1000)


def _feedback(value: str | None) -> str | None:
    return None if value == "NONE" else value


def _zones(activity: dict[str, Any], prefix: str, count: int) -> list[dict[str, Any]]:
    times = [(n, activity.get(f"{prefix}_{n}")) for n in range(1, count + 1)]
    return [{"zoneNumber": n, "secsInZone": secs} for n, secs in times if secs is not None]


def _aggregate(rows: list[dict[str, Any]], field: str) -> dict[str, float] | None:
    values = [r[field] for r in rows if r.get(field) is not None]
    if not values:
        return None
    return {"min": min(values), "max": max(values), "avg": sum(values) / len(values), "sum": sum(values)}


def _in_grams(entry: dict[str, Any]) -> dict[str, Any]:
    """Garmin documents kilograms but the endpoint returns grams. Accept both."""
    masses = {k: entry[k] for k in ("weight", "boneMass", "muscleMass") if entry.get(k)}
    return {**entry, **{k: v * 1000 if v < 1000 else v for k, v in masses.items()}}
