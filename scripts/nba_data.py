"""NBA data acquisition helpers for player-prop pipelines.

The public ESPN endpoints need no credentials. The Odds API v4 helpers require
an API key (pass ``api_key`` or set ``ODDS_API_KEY``). Dates supplied to this
module are interpreted as calendar dates in America/New_York. The public
interface consists of ``fetch_schedule``, ``fetch_boxscore``,
``fetch_injuries``, ``fetch_team_stats``, ``fetch_odds_events``,
``fetch_event_odds``, and ``acquire_nba_data``.

The individual fetch helpers return decoded provider JSON. The aggregate
``acquire_nba_data`` also provides normalized ``games``, ``player_stats``, and
``odds_offers`` rows. ESPN fetches try alternate endpoints and return ``None``
(or ``[]`` for a collection) if the provider is unavailable. Odds API errors are similarly
non-fatal when called through ``acquire_nba_data``; its ``errors`` entry
contains the failed data categories.
"""

from __future__ import annotations

import json
import os
import sqlite3
import time
import contextvars
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import urllib.error
import urllib.parse
import urllib.request
from datetime import date, datetime, timedelta, timezone
from typing import Any, Callable, Iterable, Mapping
from zoneinfo import ZoneInfo


ESPN_BASE_URL = "https://site.api.espn.com/apis/site/v2/sports/basketball/nba"
ODDS_API_BASE_URL = "https://api.the-odds-api.com/v4"
ODDS_SPORT = "basketball_nba"
NEW_YORK = ZoneInfo("America/New_York")
DEFAULT_PROP_MARKETS = (
    "player_points",
    "player_rebounds",
    "player_assists",
    "player_threes",
    "player_points_alternate",
    "player_rebounds_alternate",
    "player_assists_alternate",
    "player_threes_alternate",
)

JsonFetcher = Callable[[str, Mapping[str, str] | None, float], Any]
_REQUEST_AUDIT: contextvars.ContextVar[list[dict[str, Any]] | None] = contextvars.ContextVar(
    "nba_data_request_audit", default=None
)
_CACHE_TTL_OVERRIDE: contextvars.ContextVar[int | None] = contextvars.ContextVar(
    "nba_data_cache_ttl_override", default=None
)


def _summary_is_final(payload: Any) -> bool:
    if not isinstance(payload, Mapping):
        return False
    header = payload.get("header", {})
    if not isinstance(header, Mapping):
        return False
    competition = next(
        (item for item in header.get("competitions", []) if isinstance(item, Mapping)),
        {},
    )
    status = competition.get("status", {})
    if not isinstance(status, Mapping):
        return False
    status_type = status.get("type", {})
    if isinstance(status_type, Mapping) and status_type.get("completed") is True:
        return True
    state = str(status.get("state", "")).casefold()
    name = str(status_type.get("name", "")).casefold() if isinstance(status_type, Mapping) else ""
    description = (
        str(status_type.get("description", "")).casefold()
        if isinstance(status_type, Mapping)
        else ""
    )
    return state in {"post", "final"} or "final" in name or "final" in description


def _as_date(value: date | str) -> date:
    if isinstance(value, datetime):
        return value.astimezone(NEW_YORK).date() if value.tzinfo else value.date()
    if isinstance(value, date):
        return value
    try:
        return date.fromisoformat(value)
    except (TypeError, ValueError) as exc:
        raise ValueError("target_date must be a date or ISO YYYY-MM-DD string") from exc


def _event_local_datetime(event: Mapping[str, Any]) -> datetime | None:
    value = event.get("commence_time") or event.get("date")
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return parsed.astimezone(NEW_YORK)
    except ValueError:
        return None


def _team_record(team: Mapping[str, Any] | None) -> dict[str, Any] | None:
    if not isinstance(team, Mapping):
        return None
    return {
        "team_id": str(team.get("id")) if team.get("id") is not None else None,
        "abbreviation": team.get("abbreviation") or team.get("shortDisplayName"),
        "name": team.get("displayName") or team.get("name"),
    }


def _normalize_games(
    schedule: Mapping[str, Any] | None,
    target_date: date | None = None,
) -> list[dict[str, Any]]:
    games: list[dict[str, Any]] = []
    schedule_events = (schedule or {}).get("events", []) or []
    for event in schedule_events:
        if not isinstance(event, Mapping):
            continue
        local_time = _event_local_datetime(event)
        if local_time is None or (target_date is not None and local_time.date() != target_date):
            continue
        competition = next(
            (item for item in event.get("competitions", []) if isinstance(item, Mapping)),
            {},
        )
        teams: dict[str, dict[str, Any] | None] = {"home": None, "away": None}
        for competitor in competition.get("competitors", []) or []:
            if not isinstance(competitor, Mapping):
                continue
            side = competitor.get("homeAway")
            team = _team_record(competitor.get("team"))
            if side in teams:
                teams[side] = team
        status_data = event.get("status", {})
        status_type = status_data.get("type", {}) if isinstance(status_data, Mapping) else {}
        games.append(
            {
                "game_id": str(event.get("id")) if event.get("id") is not None else None,
                "game_date": local_time.date().isoformat(),
                "game_time": local_time.isoformat(),
                "home_team": teams["home"],
                "away_team": teams["away"],
                "status": (
                    status_type.get("name")
                    or status_type.get("description")
                    or (status_data.get("state") if isinstance(status_data, Mapping) else None)
                ),
            }
        )
    return games


def _matched_game_id(event: Mapping[str, Any], games: Iterable[Mapping[str, Any]]) -> str | None:
    event_time = _event_local_datetime(event)
    home = str(event.get("home_team", "")).casefold()
    away = str(event.get("away_team", "")).casefold()
    for game in games:
        if event_time is not None:
            game_time = _event_local_datetime({"date": game.get("game_time")})
            if game_time is None or game_time.date() != event_time.date():
                continue
            if abs((game_time - event_time).total_seconds()) > 20 * 60:
                continue
        home_team = game.get("home_team") or {}
        away_team = game.get("away_team") or {}
        home_names = {
            str(home_team.get("name", "")).casefold(),
            str(home_team.get("abbreviation", "")).casefold(),
        }
        away_names = {
            str(away_team.get("name", "")).casefold(),
            str(away_team.get("abbreviation", "")).casefold(),
        }
        if home and away and home in home_names and away in away_names:
            return game.get("game_id")
    return None


def _numeric_stat(value: Any) -> float | int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return value
    if isinstance(value, str):
        if ":" in value:
            try:
                minutes, seconds = value.split(":", 1)
                return round(int(minutes) + int(seconds) / 60, 2)
            except ValueError:
                return None
        try:
            number = float(value)
        except ValueError:
            return None
        return int(number) if number.is_integer() else number
    return None


def _normalize_player_stats(
    summary: Mapping[str, Any], game: Mapping[str, Any]
) -> list[dict[str, Any]]:
    """Extract ESPN boxscore player rows using their provided statistic keys."""
    records: list[dict[str, Any]] = []
    boxscore = summary.get("boxscore", {})
    groups = boxscore.get("players", []) if isinstance(boxscore, Mapping) else []
    for group in groups:
        if not isinstance(group, Mapping):
            continue
        team = _team_record(group.get("team"))
        opponent = None
        if team and team.get("team_id"):
            for other in (game.get("home_team"), game.get("away_team")):
                if other and other.get("team_id") != team["team_id"]:
                    opponent = other
                    break
        for category in group.get("statistics", []):
            if not isinstance(category, Mapping):
                continue
            keys = category.get("labels") or category.get("keys") or []
            for row in category.get("athletes", []):
                if not isinstance(row, Mapping):
                    continue
                athlete = row.get("athlete")
                if not isinstance(athlete, Mapping):
                    continue
                raw_values = row.get("stats") or row.get("statistics") or []
                stats: dict[str, int | float] = {}
                if isinstance(raw_values, Mapping):
                    items = raw_values.items()
                else:
                    items = zip(keys, raw_values)
                for key, value in items:
                    stats.update(_stat_entries(key, value))
                stats = _canonicalize_stats(stats)
                records.append(
                    {
                        "game_id": game.get("game_id"),
                        "game_date": game.get("game_date"),
                        "player_id": str(athlete.get("id")) if athlete.get("id") is not None else None,
                        "player": athlete.get("displayName") or athlete.get("fullName") or athlete.get("name"),
                        "team_id": team.get("team_id") if team else None,
                        "team": team.get("abbreviation") or team.get("name") if team else None,
                        "opponent": (
                            opponent.get("abbreviation") or opponent.get("name")
                            if opponent
                            else None
                        ),
                        "stats": stats,
                        "minutes": stats.get("min", stats.get("minutes")),
                        "game_status": game.get("status"),
                    }
                )
    return records


def _http_json(
    url: str,
    headers: Mapping[str, str] | None = None,
    timeout: float = 12.0,
) -> Any:
    cached = _read_cached_espn(url)
    if cached is not None:
        _record_audit(url, cached, "cached")
        return cached
    request = urllib.request.Request(
        url,
        headers={"User-Agent": "NBA-Player-Props/1.0", **(headers or {})},
    )
    with urllib.request.urlopen(request, timeout=timeout) as response:
        payload = json.loads(response.read().decode("utf-8"))
        _record_audit(url, payload, response.getcode(), response.headers)
        if _CACHE_TTL_OVERRIDE.get() is None or (
            _CACHE_TTL_OVERRIDE.get() < 0 and _summary_is_final(payload)
        ):
            _write_cached_espn(url, payload)
        return payload


_ESPN_CACHE_TTL = 6 * 60 * 60


def _cache_path() -> Path:
    base = Path(os.environ.get("XDG_CACHE_HOME", Path.home() / ".cache"))
    return base / "nba-player-props" / "espn-cache.sqlite3"


def _is_cacheable_espn(url: str) -> bool:
    parsed = urllib.parse.urlsplit(url)
    hostname = (parsed.hostname or "").lower()
    if hostname != "espn.com" and not hostname.endswith(".espn.com"):
        return False
    return (
        "/gamelog" in parsed.path
        or "/roster" in parsed.path
        or "/statistics" in parsed.path
        or ("/summary" in parsed.path and _CACHE_TTL_OVERRIDE.get() is not None)
    )


def _read_cached_espn(url: str) -> Any:
    if not _is_cacheable_espn(url):
        return None
    try:
        with sqlite3.connect(_cache_path()) as database:
            row = database.execute(
                "SELECT saved_at, payload FROM espn_cache WHERE url = ?",
                (url,),
            ).fetchone()
        ttl_override = _CACHE_TTL_OVERRIDE.get()
        ttl = _ESPN_CACHE_TTL if ttl_override is None else ttl_override
        if row and (ttl < 0 or time.time() - row[0] < ttl):
            return json.loads(row[1])
    except (OSError, sqlite3.Error, ValueError, TypeError):
        return None
    return None


def _write_cached_espn(url: str, payload: Any) -> None:
    if not _is_cacheable_espn(url):
        return
    path = _cache_path()
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with sqlite3.connect(path) as database:
            database.execute(
                "CREATE TABLE IF NOT EXISTS espn_cache "
                "(url TEXT PRIMARY KEY, saved_at REAL NOT NULL, payload TEXT NOT NULL)"
            )
            database.execute(
                "INSERT OR REPLACE INTO espn_cache(url, saved_at, payload) VALUES (?, ?, ?)",
                (url, time.time(), json.dumps(payload, separators=(",", ":"))),
            )
            ttl_override = _CACHE_TTL_OVERRIDE.get()
            if ttl_override is None or ttl_override >= 0:
                ttl_to_delete = max(_ESPN_CACHE_TTL, ttl_override or 0)
                database.execute(
                    "DELETE FROM espn_cache WHERE saved_at < ? AND url NOT LIKE '%/summary%'",
                    (time.time() - ttl_to_delete,),
                )
    except (OSError, sqlite3.Error, TypeError, ValueError):
        pass


def _record_audit(
    url: str,
    payload: Any = None,
    status: int | str | None = None,
    headers: Mapping[str, Any] | None = None,
) -> None:
    audit = _REQUEST_AUDIT.get()
    if audit is None:
        return
    hostname = (urllib.parse.urlsplit(url).hostname or "").lower()
    odds_host = hostname == "the-odds-api.com" or hostname.endswith(".the-odds-api.com")
    header_values = {str(key).lower(): value for key, value in (headers or {}).items()}
    if isinstance(payload, list):
        record_count = len(payload)
    elif isinstance(payload, Mapping):
        record_count = len(payload.get("events", [])) if isinstance(payload.get("events"), list) else 1
    else:
        record_count = 0
    audit.append(
        {
            "source": "odds_api" if odds_host else "espn",
            "endpoint": urllib.parse.urlsplit(url).path,
            "status": status,
            "records": record_count,
            "response_type": "list" if isinstance(payload, list) else (
                "object" if isinstance(payload, Mapping) else type(payload).__name__
            ),
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "requests_remaining": header_values.get("x-requests-remaining"),
            "remaining_credits": header_values.get("x-requests-remaining"),
            "requests_used": header_values.get("x-requests-used"),
            "requests_last": header_values.get("x-requests-last"),
        }
    )


def _get_json(
    urls: Iterable[str],
    *,
    headers: Mapping[str, str] | None = None,
    timeout: float = 12.0,
    retries: int = 1,
    fetcher: JsonFetcher | None = None,
) -> Any:
    """Try URLs in order, retrying transient failures before the next fallback."""
    get_json = fetcher or _http_json
    for url in urls:
        for attempt in range(max(0, retries) + 1):
            try:
                result = get_json(url, headers, timeout)
                if fetcher is not None:
                    _record_audit(url, result, 200)
                return result
            except urllib.error.HTTPError as exc:
                _record_audit(url, status=exc.code, headers=exc.headers)
                if attempt < retries:
                    time.sleep(min(0.25 * (2**attempt), 1.0))
            except (urllib.error.URLError, TimeoutError, OSError, ValueError, json.JSONDecodeError):
                _record_audit(url, status="error")
                if attempt < retries:
                    time.sleep(min(0.25 * (2**attempt), 1.0))
            except Exception:
                # Injected clients may raise their own transport exceptions.
                _record_audit(url, status="error")
                if attempt < retries:
                    time.sleep(min(0.25 * (2**attempt), 1.0))
    return None


def _espn_urls(path: str, params: Mapping[str, str]) -> list[str]:
    query = urllib.parse.urlencode(params)
    return [f"{ESPN_BASE_URL}/{path}?{query}"]


def fetch_schedule(
    target_date: date | str,
    *,
    timeout: float = 12.0,
    fetcher: JsonFetcher | None = None,
) -> dict[str, Any] | None:
    """Fetch ESPN's NBA scoreboard for the target New York calendar date."""
    day = _as_date(target_date).strftime("%Y%m%d")
    urls = _espn_urls("scoreboard", {"dates": day, "limit": "1000"})
    # ESPN's scoreboard is the preferred source; the alternate URL shape
    # avoids depending on its optional limit parameter.
    urls.extend(_espn_urls("scoreboard", {"dates": day}))
    urls.append(
        "https://site.web.api.espn.com/apis/site/v2/sports/basketball/nba/scoreboard?"
        + urllib.parse.urlencode({"dates": day})
    )
    result = _get_json(urls, timeout=timeout, fetcher=fetcher)
    return result if isinstance(result, dict) else None


def _season_start(season: int) -> date:
    """Translate ESPN's season ending-year label into its October start."""
    return date(season - 1, 10, 1)


def _nba_season_for(day: date) -> int:
    return day.year + 1 if day.month >= 7 else day.year


def fetch_season_schedule(
    season: int,
    through_date: date | str,
    *,
    timeout: float = 12.0,
    fetcher: JsonFetcher | None = None,
) -> dict[str, Any] | None:
    """Fetch a season's schedule through a date in monthly range requests."""
    end_date = _as_date(through_date)
    start_date = _season_start(season)
    if end_date < start_date:
        return {"events": []}
    events: dict[str, dict[str, Any]] = {}
    complete = True
    succeeded = 0
    cursor = start_date
    while cursor <= end_date:
        chunk_end = min(cursor + timedelta(days=30), end_date)
        params = {
            "dates": f"{cursor:%Y%m%d}-{chunk_end:%Y%m%d}",
            "limit": "1000",
            "seasontype": "2",
        }
        urls = _espn_urls("scoreboard", params)
        urls.append(
            "https://site.web.api.espn.com/apis/site/v2/sports/basketball/nba/scoreboard?"
            + urllib.parse.urlencode(params)
        )
        response = _get_json(urls, timeout=timeout, fetcher=fetcher)
        if isinstance(response, Mapping):
            succeeded += 1
            for event in response.get("events", []) or []:
                if isinstance(event, dict) and event.get("id") is not None:
                    events[str(event["id"])] = event
        else:
            complete = False
        cursor = chunk_end + timedelta(days=1)
    if complete:
        return {"events": list(events.values()), "_complete": True}
    if succeeded:
        return {"events": list(events.values()), "_complete": False}
    return None


def fetch_boxscore(
    event_id: str | int,
    *,
    historical: bool = False,
    timeout: float = 12.0,
    fetcher: JsonFetcher | None = None,
) -> dict[str, Any] | None:
    """Fetch ESPN's game summary, which includes boxscore data for the event."""
    token = _CACHE_TTL_OVERRIDE.set(-1 if historical else None)
    try:
        urls = [
            f"{ESPN_BASE_URL}/summary?{urllib.parse.urlencode({'event': event_id})}",
            f"{ESPN_BASE_URL}/summary?{urllib.parse.urlencode({'event': event_id, 'region': 'us', 'lang': 'en'})}",
        ]
        result = _get_json(urls, timeout=timeout, fetcher=fetcher)
        return result if isinstance(result, dict) else None
    finally:
        _CACHE_TTL_OVERRIDE.reset(token)


def fetch_injuries(
    team_id: str | int | None = None,
    *,
    timeout: float = 12.0,
    fetcher: JsonFetcher | None = None,
) -> dict[str, Any] | None:
    """Fetch ESPN injury data, optionally scoped to one ESPN team ID."""
    if team_id is None:
        urls = [
            f"{ESPN_BASE_URL}/injuries",
            f"{ESPN_BASE_URL}/injuries?{urllib.parse.urlencode({'limit': '1000'})}",
        ]
    else:
        team = urllib.parse.quote(str(team_id), safe="")
        urls = [
            f"{ESPN_BASE_URL}/teams/{team}/injuries",
            f"{ESPN_BASE_URL}/injuries?{urllib.parse.urlencode({'team': team_id})}",
        ]
    result = _get_json(urls, timeout=timeout, fetcher=fetcher)
    return result if isinstance(result, dict) else None


def fetch_team_stats(
    team_id: str | int,
    season: int | None = None,
    *,
    season_type: int = 2,
    timeout: float = 12.0,
    fetcher: JsonFetcher | None = None,
) -> dict[str, Any] | None:
    """Fetch ESPN team statistics, falling back to its team detail payload."""
    team = urllib.parse.quote(str(team_id), safe="")
    params: dict[str, str] = {"seasontype": str(season_type)}
    if season is not None:
        params["season"] = str(season)
    urls = [
        f"{ESPN_BASE_URL}/teams/{team}/statistics?{urllib.parse.urlencode(params)}",
        f"{ESPN_BASE_URL}/teams/{team}?{urllib.parse.urlencode({'enable': 'roster,stats'})}",
        f"{ESPN_BASE_URL}/teams/{team}",
    ]
    result = _get_json(urls, timeout=timeout, fetcher=fetcher)
    return result if isinstance(result, dict) else None


def fetch_team_roster(
    team_id: str | int,
    season: int | None = None,
    *,
    timeout: float = 12.0,
    fetcher: JsonFetcher | None = None,
) -> dict[str, Any] | None:
    """Fetch a team's ESPN roster for identifying current-season player logs."""
    team = urllib.parse.quote(str(team_id), safe="")
    params = {"season": str(season)} if season is not None else {}
    urls = [
        f"{ESPN_BASE_URL}/teams/{team}/roster?{urllib.parse.urlencode(params)}",
        f"{ESPN_BASE_URL}/teams/{team}?{urllib.parse.urlencode({'enable': 'roster'})}",
    ]
    result = _get_json(urls, timeout=timeout, fetcher=fetcher)
    return result if isinstance(result, dict) else None


def fetch_player_gamelog(
    player_id: str | int,
    season: int,
    *,
    season_type: int = 2,
    timeout: float = 12.0,
    fetcher: JsonFetcher | None = None,
) -> dict[str, Any] | None:
    """Fetch one player's season game log using ESPN's player-level endpoint."""
    player = urllib.parse.quote(str(player_id), safe="")
    params = urllib.parse.urlencode(
        {
            "region": "us",
            "lang": "en",
            "contentorigin": "espn",
            "limit": "100",
            "season": str(season),
            "seasontype": str(season_type),
        }
    )
    urls = [
        f"https://site.web.api.espn.com/apis/common/v3/sports/basketball/nba/athletes/{player}/gamelog?{params}",
        f"{ESPN_BASE_URL}/athletes/{player}/gamelog?{urllib.parse.urlencode({'season': season, 'seasontype': season_type})}",
    ]
    result = _get_json(urls, timeout=timeout, fetcher=fetcher)
    return result if isinstance(result, dict) else None


def select_slate_date(
    today: date | str,
    *,
    timeout: float = 12.0,
    fetcher: JsonFetcher | None = None,
) -> date:
    """Use today's slate if present, otherwise the next scheduled NBA game day.

    An unavailable ESPN schedule raises ``RuntimeError``; a successfully read
    empty 30-day window raises ``LookupError`` rather than pretending there is
    an empty slate.
    """
    current_day = _as_date(today)
    today_schedule = fetch_schedule(current_day, timeout=timeout, fetcher=fetcher)
    if today_schedule is None:
        raise RuntimeError(f"ESPN schedule unavailable for {current_day.isoformat()}")
    today_events = [
        event
        for event in today_schedule.get("events", []) or []
        if isinstance(event, Mapping)
        if (local := _event_local_datetime(event)) is not None
        and local.date() == current_day
    ]
    raw_today_events = today_schedule.get("events", []) or []
    if any(
        _event_local_datetime(event) is None
        for event in raw_today_events
        if isinstance(event, Mapping)
    ):
        raise RuntimeError(f"ESPN could not parse New York game dates for {current_day.isoformat()}")
    if today_events:
        return current_day
    cursor = current_day + timedelta(days=1)
    horizon = current_day + timedelta(days=400)
    while cursor <= horizon:
        chunk_end = min(cursor + timedelta(days=29), horizon)
        params = {"dates": f"{cursor:%Y%m%d}-{chunk_end:%Y%m%d}", "limit": "1000"}
        urls = _espn_urls("scoreboard", params)
        urls.append(
            "https://site.web.api.espn.com/apis/site/v2/sports/basketball/nba/scoreboard?"
            + urllib.parse.urlencode(params)
        )
        future = _get_json(urls, timeout=timeout, fetcher=fetcher)
        if not isinstance(future, Mapping):
            raise RuntimeError(
                f"ESPN schedule unavailable for {cursor.isoformat()} through {chunk_end.isoformat()}"
            )
        dates = [
            local.date()
            for event in future.get("events", []) or []
            if isinstance(event, Mapping)
            if (local := _event_local_datetime(event)) is not None
            and cursor <= local.date() <= chunk_end
            and not _game_is_completed(event)
            and not _game_is_cancelled(event)
        ]
        if dates:
            return min(dates)
        cursor = chunk_end + timedelta(days=1)
    raise LookupError(f"No NBA games scheduled within 400 days after {current_day.isoformat()}")


def _game_is_completed(event: Mapping[str, Any]) -> bool:
    status = event.get("status", {})
    if not isinstance(status, Mapping):
        return False
    status_type = status.get("type", {})
    if isinstance(status_type, Mapping) and status_type.get("completed") is True:
        return True
    state = str(status.get("state", "")).casefold()
    name = str(status_type.get("name", "")).casefold() if isinstance(status_type, Mapping) else ""
    description = (
        str(status_type.get("description", "")).casefold()
        if isinstance(status_type, Mapping)
        else ""
    )
    return state in {"post", "final"} or "final" in name or "final" in description


def _is_regular_season_event(event: Mapping[str, Any]) -> bool:
    event_season = event.get("season") or {}
    season_type = event.get("seasonType")
    if season_type is None and isinstance(event_season, Mapping):
        season_type = event_season.get("type")
    if isinstance(season_type, Mapping):
        season_type = season_type.get("id") or season_type.get("type")
    if season_type is not None:
        try:
            if int(season_type) != 2:
                return False
        except (TypeError, ValueError):
            pass
    labels = " ".join(
        str(value)
        for value in (event.get("name"), event.get("shortName"), event.get("description"))
    ).casefold()
    return not any(
        phrase in labels
        for phrase in (
            "all-star",
            "all star",
            "preseason",
            "exhibition",
            "nba cup championship",
            "in-season tournament championship",
            "in season tournament championship",
        )
    )


def _game_has_started(event: Mapping[str, Any]) -> bool:
    status = event.get("status", {})
    if not isinstance(status, Mapping):
        return False
    status_type = status.get("type", {})
    state = str(status.get("state", "")).casefold()
    name = str(status_type.get("name", "")).casefold() if isinstance(status_type, Mapping) else ""
    return _game_is_completed(event) or state in {"in", "live"} or "progress" in name


def _game_is_cancelled(event: Mapping[str, Any]) -> bool:
    status = event.get("status", {})
    if not isinstance(status, Mapping):
        return False
    status_type = status.get("type", {})
    labels = " ".join(
        str(value)
        for value in (
            status.get("state"),
            status_type.get("name") if isinstance(status_type, Mapping) else "",
            status_type.get("description") if isinstance(status_type, Mapping) else "",
        )
    ).casefold()
    return "cancel" in labels or "postpon" in labels


def _game_from_summary(summary: Mapping[str, Any], game_id: str) -> dict[str, Any] | None:
    header = summary.get("header", {})
    if not isinstance(header, Mapping):
        return None
    competition = next(
        (item for item in header.get("competitions", []) if isinstance(item, Mapping)),
        None,
    )
    if competition is None:
        return None
    event = {
        "id": game_id,
        "date": competition.get("date") or header.get("date"),
        "status": competition.get("status") or header.get("status"),
        "competitions": [competition],
    }
    games = _normalize_games({"events": [event]})
    return games[0] if games else None


def _stat_value(payload: Any, aliases: set[str]) -> float | None:
    if isinstance(payload, Mapping):
        name = str(
            payload.get("name")
            or payload.get("abbreviation")
            or payload.get("displayName")
            or payload.get("shortDisplayName")
            or ""
        ).casefold()
        normalized = "".join(character for character in name if character.isalnum())
        normalized_aliases = {
            "".join(character for character in alias.casefold() if character.isalnum())
            for alias in aliases
        }
        if normalized in normalized_aliases:
            for field in ("value", "displayValue", "description"):
                value = _numeric_stat(payload.get(field))
                if value is not None:
                    return float(value)
        for key, value in payload.items():
            normalized_key = "".join(character for character in str(key).casefold() if character.isalnum())
            if normalized_key in normalized_aliases:
                parsed = _numeric_stat(value)
                if parsed is not None:
                    return float(parsed)
        for value in payload.values():
            found = _stat_value(value, aliases)
            if found is not None:
                return found
    elif isinstance(payload, list):
        for value in payload:
            found = _stat_value(value, aliases)
            if found is not None:
                return found
    return None


def _injury_records(injuries: Any) -> list[dict[str, Any]]:
    """Flatten common ESPN injury response layouts to player/status records."""
    records: list[dict[str, Any]] = []

    def walk(value: Any, inherited_team: Mapping[str, Any] | None = None) -> None:
        if isinstance(value, list):
            for child in value:
                walk(child, inherited_team)
            return
        if not isinstance(value, Mapping):
            return
        team = _team_record(value.get("team")) or inherited_team
        athlete = value.get("athlete")
        if isinstance(athlete, Mapping):
            status_value = value.get("status") or value.get("type") or value.get("details")
            if isinstance(status_value, Mapping):
                status_value = (
                    status_value.get("name")
                    or status_value.get("description")
                    or status_value.get("detail")
                )
            records.append(
                {
                    "player_id": str(athlete.get("id")) if athlete.get("id") is not None else None,
                    "player": athlete.get("displayName") or athlete.get("fullName") or athlete.get("name"),
                    "team_id": team.get("team_id") if team else None,
                    "team": team.get("abbreviation") or team.get("name") if team else None,
                    "status": status_value,
                    "detail": value.get("shortComment") or value.get("longComment") or value.get("comment"),
                    "return_date": value.get("returnDate"),
                }
            )
        for key, child in value.items():
            if key in {"team", "athlete"}:
                continue
            walk(child, team)

    walk(injuries)
    unique: dict[tuple[str | None, str | None], dict[str, Any]] = {}
    for record in records:
        unique[(record["player_id"], record["player"])] = record
    return list(unique.values())


def _roster_players(payload: Mapping[str, Any], team_id: str) -> list[dict[str, Any]]:
    players: dict[str, dict[str, Any]] = {}

    def walk(value: Any) -> None:
        if isinstance(value, list):
            for child in value:
                walk(child)
        elif isinstance(value, Mapping):
            if value.get("id") is not None and (
                value.get("displayName") or value.get("fullName") or value.get("name")
            ):
                player_id = str(value["id"])
                players[player_id] = {
                    "player_id": player_id,
                    "player": value.get("displayName") or value.get("fullName") or value.get("name"),
                    "team_id": team_id,
                    "team": value.get("team", {}).get("abbreviation")
                    if isinstance(value.get("team"), Mapping)
                    else None,
                }
            for key, child in value.items():
                if key not in {"team"}:
                    walk(child)

    walk(payload.get("athletes", payload.get("roster", payload.get("items", []))))
    return list(players.values())


_STAT_ALIASES = {
    "points": {"pts", "points"},
    "rebounds": {"reb", "rebounds"},
    "assists": {"ast", "assists"},
    "threes": {"3pt", "3pt_made", "3pm", "three_pointers_made", "threes"},
    "steals": {"stl", "steals"},
    "blocks": {"blk", "blocks"},
    "turnovers": {"to", "turnovers"},
    "minutes": {"min", "minutes"},
    "fg_attempted": {"fga", "field_goals_attempted"},
    "ft_attempted": {"fta", "free_throws_attempted"},
    "oreb": {"oreb", "offensive_rebounds"},
}


def _stat_entries(key: Any, value: Any) -> dict[str, int | float]:
    if not key:
        return {}
    name = str(key).strip().lower().replace(" ", "_")
    compact_name = "".join(character for character in name if character.isalnum())
    if "threepointfieldgoalsmade" in compact_name:
        name = "3pt"
    elif "fieldgoalsmade" in compact_name:
        name = "fg"
    elif "freethrowsmade" in compact_name:
        name = "ft"
    numeric = _numeric_stat(value)
    if numeric is not None:
        return {name: numeric}
    if isinstance(value, str) and "-" in value:
        made, attempted = value.split("-", 1)
        try:
            made_value = int(made.strip())
            attempt_value = int(attempted.strip())
        except ValueError:
            return {}
        result = {name: made_value}
        if name in {"3pt", "3pm", "three_point_field_goals"}:
            result.update({"3pt_made": made_value, "3pt_attempted": attempt_value})
        elif name in {"fg", "field_goals"}:
            result.update({"fg_made": made_value, "fg_attempted": attempt_value})
        elif name in {"ft", "free_throws"}:
            result.update({"ft_made": made_value, "ft_attempted": attempt_value})
        return result
    return {}


def _canonicalize_stats(stats: dict[str, int | float]) -> dict[str, int | float]:
    result = dict(stats)
    for canonical, aliases in _STAT_ALIASES.items():
        for alias in aliases:
            if alias in stats:
                result[canonical] = stats[alias]
                break
    return result


def _normalize_gamelog(
    payload: Mapping[str, Any],
    player: Mapping[str, Any],
    season: int,
) -> list[dict[str, Any]]:
    """Parse ESPN's athlete game-log rows; ignore rows without real game dates."""
    labels = payload.get("labels") or payload.get("names") or []
    events = payload.get("events", {})
    if not isinstance(events, Mapping):
        events = {}
    records: dict[str, dict[str, Any]] = {}

    def visit(value: Any) -> None:
        if isinstance(value, list):
            for child in value:
                visit(child)
            return
        if not isinstance(value, Mapping):
            return
        raw_values = value.get("stats")
        if isinstance(raw_values, (list, Mapping)):
            event_id_value = (
                value.get("eventId")
                or value.get("gameId")
                or (value.get("event", {}).get("id") if isinstance(value.get("event"), Mapping) else None)
            )
            event = value.get("event") or value.get("game") or {}
            if not isinstance(event, Mapping):
                event = {}
            if event_id_value is None:
                event_id_value = event.get("id")
            event_metadata = events.get(str(event_id_value), {})
            if not isinstance(event_metadata, Mapping):
                event_metadata = {}
            game_date_value = (
                value.get("gameDate")
                or value.get("date")
                or event.get("date")
                or event_metadata.get("date")
                or event_metadata.get("gameDate")
                or value.get("startDate")
            )
            game_id_value = (
                event_id_value
                or event_metadata.get("id")
                or (value.get("id") if game_date_value else None)
            )
            if isinstance(game_date_value, str) and game_id_value is not None:
                local_time = _event_local_datetime({"date": game_date_value})
                if local_time is not None:
                    if isinstance(raw_values, Mapping):
                        items = raw_values.items()
                    else:
                        row_labels = value.get("labels") or value.get("names") or labels
                        items = zip(row_labels, raw_values)
                    stats: dict[str, int | float] = {}
                    for key, raw in items:
                        stats.update(_stat_entries(key, raw))
                    stats = _canonicalize_stats(stats)
                    if not stats or stats.get("minutes") == 0:
                        return
                    game_id = str(game_id_value)
                    records[game_id] = {
                        "game_id": game_id,
                        "game_date": local_time.date().isoformat(),
                        "game_status": "final",
                        "season": season,
                        "player_id": player.get("player_id"),
                        "player": player.get("player"),
                        "team_id": player.get("team_id"),
                        "team": player.get("team"),
                        "opponent": (
                            value.get("opponent")
                            or value.get("opponentAbbreviation")
                            or event_metadata.get("opponent")
                            or event_metadata.get("opponentAbbreviation")
                            or event_metadata.get("shortName")
                        ),
                        "stats": stats,
                        "minutes": stats.get("minutes"),
                    }
        for key, child in value.items():
            if key not in {"stats"}:
                visit(child)

    visit(payload)
    return sorted(records.values(), key=lambda row: (row["game_date"], row["game_id"]))


def _player_history(records: Iterable[Mapping[str, Any]]) -> dict[str, dict[str, Any]]:
    grouped: dict[str, list[dict[str, Any]]] = {}
    seen: set[tuple[str, str]] = set()
    for record in records:
        player_id = record.get("player_id")
        if player_id is None:
            continue
        key = (str(record.get("game_id")), str(player_id))
        if key in seen:
            continue
        seen.add(key)
        grouped.setdefault(str(player_id), []).append(dict(record))
    result: dict[str, dict[str, Any]] = {}
    for player_id, games in grouped.items():
        games.sort(key=lambda row: (row.get("game_date") or "", row.get("game_id") or ""))
        stat_totals: dict[str, float] = {}
        stat_counts: dict[str, int] = {}
        for row in games:
            for key, value in (row.get("stats") or {}).items():
                if isinstance(value, (int, float)):
                    stat_totals[key] = stat_totals.get(key, 0.0) + value
                    stat_counts[key] = stat_counts.get(key, 0) + 1
        averages = {
            key: stat_totals[key] / count
            for key, count in stat_counts.items()
        }
        result[player_id] = {
            "player_id": player_id,
            "player": games[-1].get("player"),
            "team_id": games[-1].get("team_id"),
            "team": games[-1].get("team"),
            "season_games": len(games),
            "season_stats": averages,
            "season_history": games,
            "last7": list(reversed(games[-7:])),
        }
    return result


def _odds_api_key(api_key: str | None) -> str | None:
    return api_key or os.environ.get("ODDS_API_KEY")


def _odds_events_request_failed(audit: Iterable[Mapping[str, Any]]) -> bool:
    event_requests = [
        row
        for row in audit
        if row.get("source") == "odds_api"
        and str(row.get("endpoint", "")).endswith("/events")
    ]
    if not event_requests:
        return False
    successful = [
        row for row in event_requests if row.get("status") in {200, "200", "cached"}
    ]
    return not successful or any(row.get("response_type") != "list" for row in successful)


def _season_boxscore_samples(
    events: Mapping[str, Mapping[str, Any]],
    games_by_id: Mapping[str, Mapping[str, Any]],
    existing: Mapping[str, Any],
    *,
    timeout: float,
    fetcher: JsonFetcher | None,
) -> tuple[dict[str, list[dict[str, Any]]], int, list[str]]:
    completed = [
        (game_id, event)
        for game_id, event in events.items()
        if _game_is_completed(event) and _is_regular_season_event(event)
    ]
    team_events: dict[str, list[tuple[str, Mapping[str, Any]]]] = {}
    for game_id, event in completed:
        game = _normalize_games({"events": [event]})
        if not game:
            continue
        for side in ("home_team", "away_team"):
            team = game[0].get(side)
            if team and team.get("team_id"):
                team_events.setdefault(team["team_id"], []).append((game_id, event))
    selected_ids: set[str] = set()
    for team_games in team_events.values():
        team_games.sort(
            key=lambda item: (
                _event_local_datetime(item[1]).date()
                if _event_local_datetime(item[1])
                else date.min,
                item[0],
            )
        )
        count = min(7, len(team_games))
        if count == 0:
            continue
        # Spread a bounded sample across the season to avoid loading every
        # league boxscore on every invocation; use even one available game.
        indices = {
            round(index * (len(team_games) - 1) / max(1, count - 1))
            for index in range(count)
        }
        selected_ids.update(team_games[index][0] for index in indices)
    selected = [(game_id, event) for game_id, event in completed if game_id in selected_ids]

    def retrieve(pair: tuple[str, Mapping[str, Any]]) -> tuple[str, Any]:
        game_id, _ = pair
        summary = existing.get(game_id)
        if summary is None:
            summary = fetch_boxscore(
                game_id,
                historical=True,
                timeout=timeout,
                fetcher=fetcher,
            )
        return game_id, summary

    results: list[tuple[str, Any]] = []
    with ThreadPoolExecutor(max_workers=8) as executor:
        results.extend(executor.map(retrieve, selected))
    samples: dict[str, list[dict[str, Any]]] = {}
    failures: list[str] = []
    for game_id, summary in results:
        if not isinstance(summary, Mapping) or not _summary_is_final(summary):
            failures.append(game_id)
            continue
        game = games_by_id.get(game_id)
        if game is None:
            game = _game_from_summary(summary, game_id)
        if game is None:
            failures.append(game_id)
            continue
        for team_id, values in _boxscore_team_game_metrics(summary, game).items():
            samples.setdefault(team_id, []).append(values)
    return samples, len(results) - len(failures), failures


_DEFENSIVE_ALIASES = {
    "points": {
        "avgPointsAgainst",
        "pointsAllowed",
        "avgOpponentPoints",
        "opponentPointsPerGame",
        "oppPts",
    },
    "rebounds": {
        "avgReboundsAgainst",
        "reboundsAllowed",
        "avgOpponentRebounds",
        "opponentReboundsPerGame",
        "oppReb",
    },
    "assists": {
        "avgAssistsAgainst",
        "assistsAllowed",
        "avgOpponentAssists",
        "opponentAssistsPerGame",
        "oppAst",
    },
    "threes": {
        "avg3ptMadeAgainst",
        "avg3ptFieldGoalsMadeAgainst",
        "avgThreePointFieldGoalsMadeAgainst",
        "threePointersAllowed",
        "opponentThreePointersMadePerGame",
        "opp3pm",
    },
}


def _team_metrics(payload: Mapping[str, Any]) -> dict[str, Any]:
    pace = _stat_value(
        payload,
        {"pace", "avgPace", "possessionsPerGame", "avgPossessions", "teamPace"},
    )
    defense = {
        category: _stat_value(payload, aliases)
        for category, aliases in _DEFENSIVE_ALIASES.items()
    }
    return {"pace": pace, "defensive_allowance": defense}


def _boxscore_team_game_metrics(
    summary: Mapping[str, Any], game: Mapping[str, Any]
) -> dict[str, dict[str, float]]:
    """Derive opponent allowed totals and possessions from a completed boxscore."""
    boxscore = summary.get("boxscore", {})
    groups = boxscore.get("players", []) if isinstance(boxscore, Mapping) else []
    team_totals: dict[str, dict[str, float]] = {}
    for group in groups:
        if not isinstance(group, Mapping):
            continue
        team = _team_record(group.get("team"))
        team_id = team.get("team_id") if team else None
        if not team_id:
            continue
        totals = team_totals.setdefault(team_id, {})
        for category in group.get("statistics", []) or []:
            if not isinstance(category, Mapping):
                continue
            keys = category.get("labels") or category.get("keys") or []
            for row in category.get("athletes", []) or []:
                if not isinstance(row, Mapping):
                    continue
                raw_values = row.get("stats") or []
                if isinstance(raw_values, Mapping):
                    items = raw_values.items()
                else:
                    items = zip(keys, raw_values)
                stats: dict[str, int | float] = {}
                for key, value in items:
                    stats.update(_stat_entries(key, value))
                stats = _canonicalize_stats(stats)
                for key, value in stats.items():
                    totals[key] = totals.get(key, 0.0) + float(value)

    metrics: dict[str, dict[str, float]] = {}
    for team_id, totals in team_totals.items():
        opponent = (
            game.get("away_team")
            if (game.get("home_team") or {}).get("team_id") == team_id
            else game.get("home_team")
        )
        opponent_id = opponent.get("team_id") if opponent else None
        allowed = team_totals.get(opponent_id or "", {})
        possessions = None
        opponent_possessions = None
        if {"fg_attempted", "ft_attempted", "oreb", "turnovers"} <= totals.keys():
            possessions = (
                totals["fg_attempted"]
                - totals.get("oreb", 0.0)
                + totals["turnovers"]
                + 0.44 * totals["ft_attempted"]
            )
        if opponent_id and {"fg_attempted", "ft_attempted", "oreb", "turnovers"} <= allowed.keys():
            opponent_possessions = (
                allowed["fg_attempted"]
                - allowed.get("oreb", 0.0)
                + allowed["turnovers"]
                + 0.44 * allowed["ft_attempted"]
            )
        combined_pace = (
            (possessions + opponent_possessions) / 2
            if possessions is not None and opponent_possessions is not None
            else possessions
        )
        metrics[team_id] = {
            "pace": combined_pace,
            "points": allowed["points"] if "points" in allowed else None,
            "rebounds": allowed["rebounds"] if "rebounds" in allowed else None,
            "assists": allowed["assists"] if "assists" in allowed else None,
            "threes": allowed["threes"] if "threes" in allowed else None,
        }
    return metrics


def fetch_odds_events(
    target_date: date | str,
    *,
    api_key: str | None = None,
    timeout: float = 12.0,
    fetcher: JsonFetcher | None = None,
) -> list[dict[str, Any]]:
    """Fetch Odds API NBA events beginning on the target New York date."""
    key = _odds_api_key(api_key)
    if not key:
        return []
    day = _as_date(target_date)
    if day < datetime.now(NEW_YORK).date():
        return []
    # The events endpoint contract accepts only the key. Restrict results
    # locally to avoid accidental scope changes or started-game odds lookups.
    params = urllib.parse.urlencode({"apiKey": key})
    url = f"{ODDS_API_BASE_URL}/sports/{ODDS_SPORT}/events?{params}"
    result = _get_json([url], timeout=timeout, fetcher=fetcher)
    if not isinstance(result, list):
        return []
    now = datetime.now(timezone.utc)
    upcoming: list[dict[str, Any]] = []
    for event in result:
        if not isinstance(event, dict):
            continue
        local_time = _event_local_datetime(event)
        if local_time is None or local_time.date() != day:
            continue
        if local_time.astimezone(timezone.utc) > now:
            upcoming.append(event)
    return upcoming


def fetch_event_odds(
    event_id: str,
    *,
    api_key: str | None = None,
    commence_time: str,
    regions: str = "us",
    markets: Iterable[str] = DEFAULT_PROP_MARKETS,
    timeout: float = 12.0,
    fetcher: JsonFetcher | None = None,
) -> dict[str, Any] | None:
    """Fetch player-prop odds for one exact Odds API event ID."""
    key = _odds_api_key(api_key)
    if not key:
        return None
    event_time = _event_local_datetime({"commence_time": commence_time})
    if event_time is None or event_time.astimezone(timezone.utc) <= datetime.now(timezone.utc):
        return None
    params = urllib.parse.urlencode(
        {
            "apiKey": key,
            "regions": regions,
            "bookmakers": "fanduel",
            "markets": ",".join(markets),
            "oddsFormat": "american",
        }
    )
    event = urllib.parse.quote(str(event_id), safe="")
    url = f"{ODDS_API_BASE_URL}/sports/{ODDS_SPORT}/events/{event}/odds?{params}"
    result = _get_json([url], timeout=timeout, fetcher=fetcher)
    return result if isinstance(result, dict) else None


def acquire_nba_data(
    target_date: date | str,
    *,
    team_ids: Iterable[str | int] = (),
    season: int | None = None,
    api_key: str | None = None,
    timeout: float = 12.0,
    fetcher: JsonFetcher | None = None,
    logged_game_ids: Iterable[str | int] = (),
) -> dict[str, Any]:
    """Acquire one ET slate plus current-season history and grading inputs.

    Player season logs are fetched from ESPN athlete gamelogs, not inferred or
    synthesized from partial boxscore samples. Status keys distinguish an
    unavailable endpoint from a successful empty result. Logged game IDs may be
    supplied by the reporting layer to fetch and grade past predictions.
    """
    day = _as_date(target_date)
    season_year = season or _nba_season_for(day)
    audit: list[dict[str, Any]] = []
    _REQUEST_AUDIT.set(audit)
    errors: list[str] = []
    schedule = fetch_schedule(day, timeout=timeout, fetcher=fetcher)
    events = (schedule or {}).get("events", []) or []
    games = _normalize_games(schedule, day)
    games_by_id = {game["game_id"]: game for game in games if game["game_id"]}
    historical_schedule = fetch_season_schedule(
        season_year,
        day - timedelta(days=1),
        timeout=timeout,
        fetcher=fetcher,
    )
    historical_schedule_complete = bool(
        historical_schedule and historical_schedule.get("_complete", True)
    )
    historical_events = {
        str(event.get("id")): event
        for event in (historical_schedule or {}).get("events", [])
        if isinstance(event, Mapping) and event.get("id") is not None
    } if historical_schedule_complete else {}
    historical_games = [
        game
        for game in _normalize_games(historical_schedule)
        if game["game_date"] < day.isoformat()
        and (event := historical_events.get(str(game.get("game_id")))) is not None
        and _game_is_completed(event)
        and _is_regular_season_event(event)
    ] if historical_schedule_complete else []
    odds_events = fetch_odds_events(day, api_key=api_key, timeout=timeout, fetcher=fetcher)
    event_odds: dict[str, Any] = {}
    odds_offers: list[dict[str, Any]] = []
    for event in odds_events:
        event_id = event.get("id")
        if event_id is None:
            continue
        odds = fetch_event_odds(
            str(event_id),
            api_key=api_key,
            commence_time=event.get("commence_time"),
            timeout=timeout,
            fetcher=fetcher,
        )
        if odds is None:
            errors.append(f"event_odds:{event_id}:unavailable")
            continue
        event_odds[str(event_id)] = odds
        odds_offers.extend(
            _normalize_odds_offers(
                event_id,
                odds,
                game_id=_matched_game_id(event, games),
            )
        )
    odds_request_failed = _odds_events_request_failed(audit)
    if day >= datetime.now(NEW_YORK).date() and not _odds_api_key(api_key):
        errors.append("odds_events:missing_api_key")
    elif odds_request_failed:
        errors.append("odds_events:unavailable")

    if schedule is None:
        errors.append("schedule:unavailable")
    if historical_schedule is None:
        errors.append("season_schedule:unavailable")
    elif not historical_schedule_complete:
        errors.append("season_schedule:partial")

    next_upcoming_date: str | None
    if games:
        next_upcoming_date = day.isoformat()
    else:
        try:
            next_upcoming_date = select_slate_date(
                day + timedelta(days=1),
                timeout=timeout,
                fetcher=fetcher,
            ).isoformat()
        except (RuntimeError, LookupError) as exc:
            next_upcoming_date = None
            errors.append(f"next_upcoming_date:{type(exc).__name__}")

    player_stats: list[dict[str, Any]] = []
    boxscores: dict[str, Any] = {}
    historical_boxscores: dict[str, Any] = {}
    boxscore_failures = False

    # Current target-day boxscores are used only when a game has started; the
    # future slate must never be treated as historical performance.
    for event in events:
        if not isinstance(event, Mapping):
            continue
        event_id = event.get("id")
        if event_id is None or str(event_id) not in games_by_id or not _game_has_started(event):
            continue
        summary = fetch_boxscore(event_id, timeout=timeout, fetcher=fetcher)
        if summary is None:
            errors.append(f"boxscore:{event_id}:unavailable")
            boxscore_failures = True
            continue
        key = str(event_id)
        boxscores[key] = summary
        player_stats.extend(_normalize_player_stats(summary, games_by_id[key]))

    # Fetch prior-day completed games for automatic grading, and any additional
    # logged games explicitly requested by the reporting layer.
    prior_day_ids = {
        str(event.get("id"))
        for event in historical_events.values()
        if isinstance(event, Mapping)
        and event.get("id") is not None
        and (_event_local_datetime(event) is not None)
        and _event_local_datetime(event).date() == day - timedelta(days=1)
        and _game_is_completed(event)
        and _is_regular_season_event(event)
    }
    requested_history_ids = prior_day_ids | {str(game_id) for game_id in logged_game_ids}
    historical_games_by_id = {
        game["game_id"]: game for game in historical_games if game.get("game_id")
    }
    historical_failures = False
    for game_id in sorted(requested_history_ids):
        if game_id in boxscores:
            continue
        scheduled_event = historical_events.get(game_id)
        summary = fetch_boxscore(
            game_id,
            historical=bool(scheduled_event and _game_is_completed(scheduled_event)),
            timeout=timeout,
            fetcher=fetcher,
        )
        if summary is None:
            errors.append(f"historical_boxscore:{game_id}:unavailable")
            historical_failures = True
            continue
        boxscores[game_id] = summary
        historical_boxscores[game_id] = summary
        game = historical_games_by_id.get(game_id) or _game_from_summary(summary, game_id)
        if game:
            game["status"] = game.get("status") or "STATUS_FINAL"
    for game_id in sorted({str(game_id) for game_id in logged_game_ids}):
        summary = boxscores.get(game_id)
        status_data = summary.get("header", {}) if isinstance(summary, Mapping) else {}
        competition = (
            next(
                (item for item in status_data.get("competitions", []) if isinstance(item, Mapping)),
                {},
            )
            if isinstance(status_data, Mapping)
            else {}
        )
        status = competition.get("status", {}) if isinstance(competition, Mapping) else {}
        if isinstance(status, Mapping):
            status_type = status.get("type", {})
            status_label = (
                status_type.get("name") or status_type.get("description")
                if isinstance(status_type, Mapping)
                else status.get("state")
            )
        else:
            status_label = None
        game = historical_games_by_id.get(game_id) or _game_from_summary(summary or {}, game_id)
        if game:
            game["status"] = status_label or "STATUS_UNKNOWN"
            games_by_id.setdefault(game_id, game)

    if not odds_offers:
        season_schedule_status = (
            "unavailable"
            if historical_schedule is None
            else "success"
            if historical_schedule_complete
            else "partial"
        )
        historical_boxscores_status = (
            "unavailable"
            if historical_schedule is None and historical_failures
            else "unavailable"
            if historical_failures and not historical_boxscores
            else "partial"
            if historical_failures or not historical_schedule_complete
            else "success"
        )
        if day >= datetime.now(NEW_YORK).date() and not _odds_api_key(api_key):
            errors.append("odds_events:missing_api_key")
        return {
            "target_date": day.isoformat(),
            "season": season_year,
            "next_upcoming_date": next_upcoming_date,
            "schedule": schedule,
            "games": games,
            "boxscores": boxscores,
            "historical_games": historical_games,
            "historical_boxscores": historical_boxscores,
            "player_stats": player_stats,
            "player_history": {},
            "player_history_errors": {},
            "injuries": None,
            "injury_statuses": [],
            "injury_statuses_status": "not_requested",
            "team_stats": {},
            "team_stats_errors": [],
            "team_stats_status": "not_requested",
            "matchup_context": {},
            "league_pace": None,
            "league_pace_coverage": {
                "sample_size": 0,
                "required": 25,
                "total_teams": 30,
                "available": False,
            },
            "league_defensive_allowance": {
                category: None for category in _DEFENSIVE_ALIASES
            },
            "league_defensive_allowance_coverage": {
                category: {
                    "sample_size": 0,
                    "required": 25,
                    "total_teams": 30,
                    "available": False,
                }
                for category in _DEFENSIVE_ALIASES
            },
            "odds_events": odds_events,
            "event_odds": event_odds,
            "odds_offers": [],
            "api_audit": audit,
            "season_schedule_status": season_schedule_status,
            "historical_boxscores_status": historical_boxscores_status,
            "season_boxscores_status": "success",
            "season_boxscores_used": 0,
            "season_boxscore_errors": [],
            "season_boxscore_source": "not_required_no_offers",
            "roster_errors": [],
            "player_history_status": "not_requested",
            "errors": errors,
        }

    game_team_ids = {
        team["team_id"]
        for game in games
        for team in (game.get("home_team"), game.get("away_team"))
        if team and team.get("team_id")
    }
    selected_team_ids = set(str(item) for item in team_ids) | game_team_ids
    league_team_ids = {
        team["team_id"]
        for game in historical_games
        for team in (game.get("home_team"), game.get("away_team"))
        if team and team.get("team_id")
    }
    # Fetching team-level stats is inexpensive; the baseline uses all available
    # current-season teams, up to 25 as the minimum league-wide coverage.
    stats_team_ids = sorted(league_team_ids | selected_team_ids)

    injuries = fetch_injuries(timeout=timeout, fetcher=fetcher)
    if injuries is None and selected_team_ids:
        team_injuries: dict[str, Any] = {}
        for team_id in sorted(selected_team_ids):
            result = fetch_injuries(team_id, timeout=timeout, fetcher=fetcher)
            if result is None:
                team_injuries = {}
                break
            team_injuries[team_id] = result
        injuries = {"teams": team_injuries} if len(team_injuries) == len(selected_team_ids) else None
    if injuries is None:
        errors.append("injuries:unavailable")
    injury_statuses = _injury_records(injuries) if injuries is not None else []

    team_stats: dict[str, Any] = {}
    team_stats_errors: list[str] = []
    team_metric_data: dict[str, dict[str, Any]] = {}
    for team_id in stats_team_ids:
        result = fetch_team_stats(
            team_id, season_year, timeout=timeout, fetcher=fetcher
        )
        if result is None:
            team_stats_errors.append(f"team_stats:{team_id}:unavailable")
            continue
        team_stats[team_id] = result
        team_metric_data[team_id] = _team_metrics(result)

    season_boxscore_samples: dict[str, list[dict[str, Any]]] = {}
    season_boxscore_errors: list[str] = []
    completed_season_events = {
        game_id: event
        for game_id, event in historical_events.items()
        if _game_is_completed(event)
        and _is_regular_season_event(event)
        and (local_time := _event_local_datetime(event)) is not None
        and local_time.date() < day
    }
    missing_provider_metrics = any(
        team_id not in team_metric_data
        or team_metric_data[team_id].get("pace") is None
        or any(
            team_metric_data[team_id].get("defensive_allowance", {}).get(category) is None
            for category in _DEFENSIVE_ALIASES
        )
        for team_id in league_team_ids
    ) or len(league_team_ids) < 25
    season_boxscores_status = "success"
    season_boxscores_used = 0
    if missing_provider_metrics and historical_schedule_complete and completed_season_events:
        season_boxscore_samples, season_boxscores_used, season_boxscore_errors = (
            _season_boxscore_samples(
                completed_season_events,
                historical_games_by_id,
                historical_boxscores,
                timeout=timeout,
                fetcher=fetcher,
            )
        )
        if season_boxscore_errors:
            season_boxscores_status = (
                "partial" if season_boxscores_used else "unavailable"
            )
        else:
            missing_sample_teams: list[str] = []
            for team_id in league_team_ids:
                provider_metrics = team_metric_data.get(team_id, {})
                provider_defense = provider_metrics.get("defensive_allowance", {})
                samples = season_boxscore_samples.get(team_id, [])
                if provider_metrics.get("pace") is None and sum(
                    item.get("pace") is not None for item in samples
                ) < 1:
                    missing_sample_teams.append(team_id)
                    continue
                if any(
                    provider_defense.get(category) is None
                    and sum(item.get(category) is not None for item in samples) < 1
                    for category in _DEFENSIVE_ALIASES
                ):
                    missing_sample_teams.append(team_id)
            if missing_sample_teams:
                season_boxscores_status = "partial"
    elif missing_provider_metrics and not historical_schedule_complete:
        season_boxscores_status = "unavailable"
    elif missing_provider_metrics:
        season_boxscores_status = "unavailable"

    offer_names = {
        str(offer.get("player", "")).casefold()
        for offer in odds_offers
        if offer.get("player")
    }
    team_by_id = {
        team["team_id"]: team
        for game in games
        for team in (game.get("home_team"), game.get("away_team"))
        if team and team.get("team_id")
    }
    rosters: list[dict[str, Any]] = []
    roster_errors: list[str] = []
    if offer_names:
        for team_id in sorted(game_team_ids):
            roster_payload = fetch_team_roster(
                team_id, season_year, timeout=timeout, fetcher=fetcher
            )
            if roster_payload is None:
                roster_errors.append(f"roster:{team_id}:unavailable")
                continue
            team_players = _roster_players(roster_payload, team_id)
            for player in team_players:
                team_info = team_by_id.get(team_id, {})
                player["team"] = team_info.get("abbreviation") or team_info.get("name")
            rosters.extend(team_players)
    roster_by_name: dict[str, dict[str, Any]] = {}
    for player in rosters:
        roster_by_name[str(player.get("player", "")).casefold()] = player

    player_logs: list[dict[str, Any]] = []
    player_history_errors: dict[str, str] = {}
    requested_players: dict[str, dict[str, Any]] = {}
    for offer in odds_offers:
        name = str(offer.get("player", "")).casefold()
        roster_player = roster_by_name.get(name)
        if roster_player:
            offer["player_id"] = roster_player["player_id"]
            offer["team_id"] = roster_player.get("team_id")
            offer["team"] = roster_player.get("team")
            requested_players[roster_player["player_id"]] = roster_player
        elif offer.get("player_id"):
            requested_players[str(offer["player_id"])] = {
                "player_id": str(offer["player_id"]),
                "player": offer.get("player"),
                "team_id": offer.get("team_id"),
                "team": offer.get("team"),
            }
        elif name:
            player_history_errors[name] = "player_id_unresolved"
    if roster_errors:
        for offer in odds_offers:
            name = str(offer.get("player", "")).casefold()
            if name and name not in roster_by_name:
                player_history_errors[name] = "roster_unavailable"

    log_completed = 0
    for player in requested_players.values():
        player_id = player.get("player_id")
        if not player_id:
            continue
        log_payload = fetch_player_gamelog(
            player_id, season_year, timeout=timeout, fetcher=fetcher
        )
        if log_payload is None:
            player_history_errors[str(player_id)] = "gamelog_unavailable"
            continue
        rows = _normalize_gamelog(log_payload, player, season_year)
        # A valid empty gamelog is possible early in a season; require the ESPN
        # schema to be present so an unrecognized response isn't called complete.
        has_gamelog_shape = any(
            key in log_payload for key in ("seasonTypes", "labels", "names", "events")
        )
        if not has_gamelog_shape:
            player_history_errors[str(player_id)] = "gamelog_invalid_shape"
            continue
        log_completed += 1
        prior_rows = [row for row in rows if row["game_date"] < day.isoformat()]
        if not prior_rows:
            player_history_errors[str(player_id)] = "no_current_season_games"
        player_logs.extend(prior_rows)
    player_stats.extend(player_logs)
    player_history = _player_history(player_logs)
    if not odds_offers:
        player_history_status = "not_requested"
    elif player_history_errors:
        player_history_status = "partial" if player_history or log_completed else "unavailable"
    elif requested_players:
        player_history_status = "success"
    else:
        player_history_status = "unavailable"

    # Build matchup and league metrics from provider season values, with
    # completed boxscore samples as a transparent fallback.
    boxscore_team_samples = (
        season_boxscore_samples if season_boxscores_status == "success" else {}
    )

    teams_in_league = 30
    available_season_team_count = len(league_team_ids)
    minimum_league_coverage = (
        min(25, available_season_team_count) if available_season_team_count else 25
    )
    team_paces: dict[str, float] = {}
    team_defense: dict[str, dict[str, float]] = {}
    team_defense_samples: dict[str, dict[str, int]] = {}
    all_team_ids = sorted(set(stats_team_ids) | set(boxscore_team_samples))
    for team_id in all_team_ids:
        provider_metrics = team_metric_data.get(team_id, {})
        provider_defense = provider_metrics.get("defensive_allowance", {})
        pace_value = provider_metrics.get("pace")
        if pace_value is None:
            samples = [
                item["pace"]
                for item in boxscore_team_samples.get(team_id, [])
                if item.get("pace") is not None
            ]
            pace_value = sum(samples) / len(samples) if samples else None
        if pace_value is not None:
            team_paces[team_id] = float(pace_value)
        team_defense[team_id] = {}
        team_defense_samples[team_id] = {}
        for category in _DEFENSIVE_ALIASES:
            value = provider_defense.get(category)
            samples = [
                item[category]
                for item in boxscore_team_samples.get(team_id, [])
                if item.get(category) is not None
            ]
            if value is not None:
                team_defense[team_id][category] = float(value)
                team_defense_samples[team_id][category] = 0
            elif samples:
                team_defense[team_id][category] = sum(samples) / len(samples)
                team_defense_samples[team_id][category] = len(samples)

    league_pace_coverage = {
        "sample_size": len(team_paces),
        "required": minimum_league_coverage,
        "total_teams": teams_in_league,
        "available": len(team_paces) >= minimum_league_coverage,
    }
    league_pace = (
        sum(team_paces.values()) / len(team_paces)
        if league_pace_coverage["available"]
        else None
    )
    league_defensive_allowance: dict[str, float | None] = {}
    league_defensive_allowance_coverage: dict[str, dict[str, Any]] = {}
    for category in _DEFENSIVE_ALIASES:
        values = [metrics[category] for metrics in team_defense.values() if category in metrics]
        coverage = {
            "sample_size": len(values),
            "required": minimum_league_coverage,
            "total_teams": teams_in_league,
            "available": len(values) >= minimum_league_coverage,
        }
        league_defensive_allowance_coverage[category] = coverage
        league_defensive_allowance[category] = (
            sum(values) / len(values) if coverage["available"] else None
        )

    matchup_context: dict[str, dict[str, dict[str, Any]]] = {}
    for game in games:
        game_id = game.get("game_id")
        if not game_id:
            continue
        matchup_context[game_id] = {}
        for side in ("home_team", "away_team"):
            team = game.get(side) or {}
            opponent_side = "away_team" if side == "home_team" else "home_team"
            opponent = game.get(opponent_side) or {}
            team_id = team.get("team_id")
            opponent_id = opponent.get("team_id")
            allowance = team_defense.get(opponent_id, {})
            allowed = {
                category: allowance.get(category)
                for category in _DEFENSIVE_ALIASES
            }
            market_allowance = {
                "player_points": allowed["points"],
                "player_rebounds": allowed["rebounds"],
                "player_assists": allowed["assists"],
                "player_threes": allowed["threes"],
                "player_points_alternate": allowed["points"],
                "player_rebounds_alternate": allowed["rebounds"],
                "player_assists_alternate": allowed["assists"],
                "player_threes_alternate": allowed["threes"],
            }
            league_market_allowance = {
                "player_points": league_defensive_allowance["points"],
                "player_rebounds": league_defensive_allowance["rebounds"],
                "player_assists": league_defensive_allowance["assists"],
                "player_threes": league_defensive_allowance["threes"],
                "player_points_alternate": league_defensive_allowance["points"],
                "player_rebounds_alternate": league_defensive_allowance["rebounds"],
                "player_assists_alternate": league_defensive_allowance["assists"],
                "player_threes_alternate": league_defensive_allowance["threes"],
            }
            pace_available = team_id in team_paces and opponent_id in team_paces
            defense_available = {
                category: allowed[category] is not None
                and league_defensive_allowance[category] is not None
                for category in _DEFENSIVE_ALIASES
            }
            matchup_context[game_id][str(team_id)] = {
                "game_id": game_id,
                "team_id": team_id,
                "opponent_team_id": opponent_id,
                "is_home": side == "home_team",
                "team_pace": team_paces.get(team_id),
                "opponent_pace": team_paces.get(opponent_id),
                "defensive_allowance": allowed,
                "league_defensive_allowance": dict(league_defensive_allowance),
                "market_defensive_allowance": market_allowance,
                "market_league_defensive_allowance": league_market_allowance,
                "pace_available": pace_available,
                "defensive_allowance_available": defense_available,
                "defensive_allowance_sample_size": {
                    category: team_defense_samples.get(opponent_id, {}).get(category, 0)
                    for category in _DEFENSIVE_ALIASES
                },
                "league_defensive_allowance_coverage": league_defensive_allowance_coverage,
                "matchup_data_complete": pace_available and all(defense_available.values()),
            }

    if historical_schedule is None:
        season_schedule_status = "unavailable"
    elif not historical_schedule_complete:
        season_schedule_status = "partial"
    else:
        season_schedule_status = "success"
    if historical_schedule is None:
        historical_boxscores_status = "unavailable"
    elif historical_failures or not historical_schedule_complete:
        historical_boxscores_status = "partial" if historical_boxscores else "unavailable"
    else:
        historical_boxscores_status = "success"

    output: dict[str, Any] = {
        "target_date": day.isoformat(),
        "season": season_year,
        "next_upcoming_date": next_upcoming_date,
        "schedule": schedule,
        "games": games,
        "boxscores": boxscores,
        "historical_games": historical_games,
        "historical_boxscores": historical_boxscores,
        "player_stats": player_stats,
        "player_history": player_history,
        "injuries": injuries,
        "injury_statuses": injury_statuses,
        "team_stats": team_stats,
        "matchup_context": matchup_context,
        "league_pace": league_pace,
        "league_pace_coverage": league_pace_coverage,
        "league_defensive_allowance": league_defensive_allowance,
        "league_defensive_allowance_coverage": league_defensive_allowance_coverage,
        "season_boxscores_status": season_boxscores_status,
        "season_boxscores_used": season_boxscores_used,
        "season_boxscore_errors": season_boxscore_errors,
        "season_boxscore_source": (
            "completed_boxscore_sample"
            if season_boxscores_used
            else "espn_team_statistics"
            if team_stats
            else "unavailable"
        ),
        "team_stats_errors": team_stats_errors,
        "team_stats_status": "partial" if team_stats_errors else "success",
        "roster_errors": roster_errors,
        "player_history_errors": player_history_errors,
        "injury_statuses_status": "success" if injuries is not None else "unavailable",
        "odds_events": odds_events,
        "event_odds": event_odds,
        "odds_offers": odds_offers,
        "api_audit": audit,
        "season_schedule_status": season_schedule_status,
        "historical_boxscores_status": historical_boxscores_status,
        "player_history_status": player_history_status,
        "errors": errors,
    }
    return output


def _normalize_odds_offers(
    event_id: str,
    payload: Mapping[str, Any],
    *,
    game_id: str | None = None,
) -> list[dict[str, Any]]:
    """Flatten book/market outcomes while preserving their source records."""
    offers: list[dict[str, Any]] = []
    commence_time = payload.get("commence_time")
    locked = False
    if commence_time:
        parsed_time = _event_local_datetime({"commence_time": commence_time})
        locked = parsed_time is None or parsed_time.astimezone(timezone.utc) <= datetime.now(timezone.utc)
    for bookmaker in payload.get("bookmakers", []):
        if not isinstance(bookmaker, Mapping):
            continue
        book_key = str(bookmaker.get("key") or "").casefold()
        book_title = str(bookmaker.get("title") or "").casefold()
        if book_key != "fanduel" and book_title != "fanduel":
            continue
        for market in bookmaker.get("markets", []):
            if not isinstance(market, Mapping):
                continue
            for outcome in market.get("outcomes", []):
                if not isinstance(outcome, Mapping):
                    continue
                offers.append(
                    {
                        "event_id": str(event_id),
                        "game_id": game_id,
                        "commence_time": commence_time,
                        "player": outcome.get("description") or outcome.get("name"),
                        "player_id": outcome.get("player_id"),
                        "market": market.get("key"),
                        "line": outcome.get("point"),
                        "odds": outcome.get("price"),
                        "side": str(outcome.get("name", "")).casefold(),
                        "is_alternate": str(market.get("key", "")).endswith("_alternate"),
                        "bookmaker": bookmaker.get("key") or bookmaker.get("title"),
                        "game_status": "started" if locked else "scheduled",
                        "locked": locked,
                        "outcome": dict(outcome),
                    }
                )
    return offers


__all__ = [
    "DEFAULT_PROP_MARKETS",
    "acquire_nba_data",
    "fetch_boxscore",
    "fetch_event_odds",
    "fetch_injuries",
    "fetch_odds_events",
    "fetch_schedule",
    "fetch_team_stats",
]
