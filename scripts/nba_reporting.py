"""Persistence, grading, and reporting helpers for NBA player props.

The CSV is a durable snapshot keyed by game, player, market, and line. Once a game
has started, its original prop line and odds are retained even if a later
projection refresh supplies different values.
"""

from __future__ import annotations

import csv
import os
import tempfile
import unicodedata
from dataclasses import asdict, is_dataclass
from datetime import date, datetime, time, timezone
from itertools import combinations
from pathlib import Path
from typing import Any, Iterable, Mapping, Sequence
from urllib.parse import urlsplit, urlunsplit
from zoneinfo import ZoneInfo


NEW_YORK = ZoneInfo("America/New_York")
DEFAULT_LOG_PATH = Path("data/daily_props_log.csv")
DEFAULT_REPORT_PATH = Path("results/README.md")
CSV_FIELDS = (
    "game_id",
    "date",
    "game_date",
    "game_time",
    "player_id",
    "player",
    "team",
    "opponent",
    "market",
    "side",
    "line",
    "projection",
    "edge",
    "raw_unit_edge",
    "odds",
    "bookmaker",
    "tier",
    "probability",
    "probability_over",
    "probability_under",
    "standard_deviation",
    "sample_size",
    "minutes",
    "locked",
    "status",
    "start_et",
    "matchup",
    "l10_hits",
    "l10_margin",
    "l10_hit_rate",
    "win_pct",
    "decision",
    "block_code",
    "reason",
    "actual",
    "result",
    "updated_at",
)

_STAT_ALIASES = {
    "points": ("points", "pts", "player_points"),
    "rebounds": ("rebounds", "reb", "rebs", "player_rebounds"),
    "assists": ("assists", "ast", "asts", "player_assists"),
    "threes": (
        "threes",
        "three_pointers_made",
        "three pointers made",
        "threepointfieldgoals",
        "threepointfieldgoalsmade",
        "threepointersmade",
        "3pm",
        "3pt",
        "3ptm",
        "fg3m",
        "3-pointers made",
        "player_threes",
    ),
    "steals": ("steals", "stl", "player_steals"),
    "blocks": ("blocks", "blk", "player_blocks"),
    "turnovers": ("turnovers", "to", "player_turnovers"),
}
_COMPOSITE_MARKETS = {
    "pra": ("points", "rebounds", "assists"),
    "points_rebounds_assists": ("points", "rebounds", "assists"),
    "points_rebounds": ("points", "rebounds"),
    "points_assists": ("points", "assists"),
    "rebounds_assists": ("rebounds", "assists"),
}
_TEAM_ABBREVIATIONS = {"GS": "GSW", "NO": "NOP", "SA": "SAS", "UTAH": "UTA", "WSH": "WAS"}
_STARTED_STATUSES = {
    "in_progress",
    "in progress",
    "live",
    "halftime",
    "half",
    "final",
    "completed",
    "complete",
    "post",
    "closed",
}
_UNAVAILABLE_STATUSES = {
    "expired",
    "postponed",
    "canceled",
    "cancelled",
    "void",
}
_COMPLETED_STATUSES = {
    "final",
    "completed",
    "complete",
    "post",
    "finished",
}
_LOCKED_SELECTION_FIELDS = (
    "line",
    "projection",
    "edge",
    "raw_unit_edge",
    "odds",
    "bookmaker",
    "tier",
    "side",
    "probability",
    "probability_over",
    "probability_under",
    "standard_deviation",
    "sample_size",
    "minutes",
    "start_et",
    "matchup",
    "l10_hits",
    "l10_margin",
    "l10_hit_rate",
    "win_pct",
    "decision",
    "block_code",
    "reason",
)


def _text(value: Any) -> str:
    return "" if value is None else str(value).strip()


def _key(value: Any) -> str:
    return " ".join(_text(value).casefold().replace("_", " ").split())


def _team_name(value: Any) -> str:
    if isinstance(value, Mapping):
        return _text(value.get("abbreviation") or value.get("name") or value.get("team"))
    return _text(value)


def _object_mapping(value: Any) -> dict[str, Any]:
    if isinstance(value, Mapping):
        return dict(value)
    if is_dataclass(value):
        return asdict(value)
    if hasattr(value, "__dict__"):
        return vars(value).copy()
    return {}


def _parse_datetime(value: Any, game_date: Any = None) -> datetime | None:
    """Parse common ISO date/time inputs, treating naive times as New York."""
    if isinstance(value, datetime):
        parsed = value
    elif value:
        raw = _text(value)
        try:
            parsed = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        except ValueError:
            parsed = None
            for fmt in ("%I:%M %p", "%H:%M", "%H:%M:%S"):
                try:
                    clock = datetime.strptime(raw, fmt).time()
                    day = date.fromisoformat(_text(game_date)[:10])
                    parsed = datetime.combine(day, clock)
                    break
                except ValueError:
                    continue
            if parsed is None:
                try:
                    parsed = datetime.combine(date.fromisoformat(raw[:10]), time.min)
                except ValueError:
                    return None
    elif game_date:
        try:
            parsed = datetime.combine(date.fromisoformat(_text(game_date)[:10]), time.min)
        except ValueError:
            return None
    else:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=NEW_YORK)
    return parsed


def _is_started(record: Mapping[str, Any], now: datetime) -> bool:
    if _text(record.get("locked")).casefold() in {"true", "1", "yes"}:
        return True
    status = _key(record.get("status", record.get("game_status")))
    if status in _STARTED_STATUSES or any(
        token in status for token in ("in progress", "live", "halftime", "final", "completed")
    ):
        return True
    raw_tip = record.get("game_time", record.get("start_time", record.get("commence_time")))
    if not raw_tip:
        return False
    tip = _parse_datetime(raw_tip, record.get("game_date", record.get("date")))
    if len(_text(raw_tip)) == 10 and _text(raw_tip)[4:5] == "-":
        return False
    return tip is not None and tip <= now


def _is_unavailable(record: Mapping[str, Any]) -> bool:
    status = _key(record.get("status", record.get("game_status")))
    result = _key(record.get("result"))
    return (
        status in _UNAVAILABLE_STATUSES
        or result == "expired"
        or any(token in status for token in ("postponed", "canceled", "cancelled", "expired"))
    )


def _is_upcoming(record: Mapping[str, Any], now: datetime) -> bool:
    if _is_started(record, now) or _is_unavailable(record):
        return False
    raw_tip = record.get("game_time", record.get("start_time", record.get("commence_time")))
    tip = _parse_datetime(raw_tip, record.get("game_date", record.get("date")))
    return tip is not None and tip > now


def _records(value: Any) -> list[dict[str, Any]]:
    if value is None:
        return []
    mapping = _object_mapping(value)
    if mapping:
        # A single prediction/prop is a mapping; keyed collections often have
        # dict values, so preserve the outer keys as game IDs when absent.
        if any(key in mapping for key in ("player", "player_name", "athlete", "legs")):
            return [mapping]
        result: list[dict[str, Any]] = []
        for outer_key, item in mapping.items():
            if isinstance(item, Mapping):
                row = dict(item)
                row.setdefault("game_id", outer_key)
                result.append(row)
            elif isinstance(item, Sequence) and not isinstance(item, (str, bytes)):
                for child in item:
                    child_mapping = _object_mapping(child)
                    if child_mapping:
                        row = child_mapping
                        row.setdefault("game_id", outer_key)
                        result.append(row)
        return result
    if isinstance(value, Sequence) and not isinstance(value, (str, bytes)):
        return [row for item in value if (row := _object_mapping(item))]
    return []


def _normalise_prediction(record: Mapping[str, Any]) -> dict[str, Any]:
    row = {field: _text(record.get(field)) for field in CSV_FIELDS}
    for field in (
        "parlay_only", "point_spread", "l10_hit_rate", "l10_hits", "l10_margin",
        "win_pct", "decision", "block_code", "reason", "projected_minutes",
        "season_minutes", "days_rest", "injury_status", "primary_star",
        "season_three_pa_per_game", "season_three_pct",
    ):
        if field in record:
            row[field] = record[field]
    for field in ("home_team", "away_team"):
        row[field] = _team_name(record.get(field))
    if not row["projection"]:
        row["projection"] = _text(record.get("projected_value", record.get("projection_value")))
    if not row["probability"]:
        row["probability"] = _text(
            record.get(
                "recommended_probability",
                record.get("probability_over", record.get("confidence")),
            )
        )
    line_edge = record.get("line_edge", record.get("cushion"))
    if line_edge is not None:
        row["edge"] = _text(line_edge)
    elif not row["edge"]:
        row["edge"] = _text(record.get("edge"))
    if not row["raw_unit_edge"]:
        raw_edge = record.get("raw_unit_edge", record.get("raw_edge"))
        if raw_edge is None and record.get("line_edge") is None:
            raw_edge = record.get("edge")
        row["raw_unit_edge"] = _text(raw_edge)
    if not row["minutes"]:
        row["minutes"] = _text(record.get("projected_minutes"))
    aliases = {
        "game_id": ("event_id", "id"),
        "game_date": ("date", "commence_date"),
        "game_time": ("start_time", "commence_time", "tipoff"),
        "player_id": ("athlete_id",),
        "player": ("player_name", "athlete"),
        "market": ("prop", "stat", "market_name"),
        "line": ("prop_line", "over_under_line", "point"),
        "projection": ("projected_value", "predicted_value"),
        "odds": ("price", "american_odds"),
        "bookmaker": ("sportsbook",),
        "tier": ("recommendation_tier",),
        "side": ("recommended_side", "selection"),
        "status": ("game_status",),
        "locked": ("is_locked",),
    }
    for field, names in aliases.items():
        if not row[field]:
            for name in names:
                if record.get(name) is not None:
                    row[field] = _text(record[name])
                    break
    if not row["date"]:
        row["date"] = row["game_date"]
    tip = _parse_datetime(record.get("game_time"), record.get("game_date"))
    if not row["start_et"] and tip is not None:
        row["start_et"] = tip.astimezone(NEW_YORK).strftime("%-I:%M %p ET")
    if not row["matchup"]:
        away = _team_name(record.get("away_team"))
        home = _team_name(record.get("home_team"))
        if away and home:
            row["matchup"] = f"{away} @ {home}"
    if not row["win_pct"]:
        row["win_pct"] = _text(
            record.get("win_pct", record.get("probability_over", record.get("probability")))
        )
    if not row["decision"]:
        row["decision"] = "PLAY" if record.get("eligible") else "PASS"
    if not row["probability_over"]:
        row["probability_over"] = _text(record.get("probability_over"))
    if not row["probability_under"]:
        row["probability_under"] = _text(record.get("probability_under"))
    return row


def _market_components(market: Any) -> tuple[str, ...]:
    raw = _key(market).replace("player ", "").replace("player_", "")
    compact = raw.replace(" ", "_").removesuffix("_alternate")
    if compact in _COMPOSITE_MARKETS:
        return _COMPOSITE_MARKETS[compact]
    for stat, names in _STAT_ALIASES.items():
        if compact == stat or compact in {_key(name).replace(" ", "_") for name in names}:
            return (stat,)
    return (raw,)


def _numeric(value: Any) -> float | None:
    try:
        if value is None or _text(value) == "":
            return None
        return float(str(value).replace(",", ""))
    except (TypeError, ValueError):
        return None


def _minutes_number(value: Any) -> float | None:
    numeric = _numeric(value)
    if numeric is not None:
        return numeric
    raw = _text(value)
    if ":" in raw:
        parts = raw.split(":", 1)
        major = _numeric(parts[0])
        minor = _numeric(parts[1])
        if major is not None and minor is not None:
            return major + minor / 60.0
    return None


def _find_stat(stats: Mapping[str, Any], component: str) -> float | None:
    aliases = _STAT_ALIASES.get(component, (component,))
    normalized = {_key(key): value for key, value in stats.items()}
    for alias in aliases:
        value = normalized.get(_key(alias))
        numeric = _numeric(value)
        if numeric is not None:
            return numeric
        # ESPN uses made-attempted strings like "3-7" for 3PT. Only parse
        # labels known to mean made threes; 3PTA/3PA are intentionally absent.
        if component == "threes" and "-" in _text(value):
            made = _numeric(_text(value).split("-", 1)[0])
            if made is not None:
                return made
    return None


def _actual_stats_payload(record: Mapping[str, Any], stats: Mapping[str, Any]) -> dict[str, Any]:
    result = dict(stats)
    if "minutes" not in result and record.get("minutes") is not None:
        result["minutes"] = record["minutes"]
    if record.get("player_status") is not None:
        result["__player_status"] = record["player_status"]
    elif record.get("participation_status") is not None:
        result["__player_status"] = record["participation_status"]
    if record.get("did_not_play") or record.get("dnp"):
        result["__player_status"] = "DNP"
    return result


def _extract_espn_stats(boxscore: Mapping[str, Any]) -> list[tuple[str, str, dict[str, Any]]]:
    """Return (player, team, stats) entries from ESPN summary/boxscore payloads."""
    result: list[tuple[str, str, dict[str, float]]] = []
    for team_group in boxscore.get("boxscore", {}).get("players", []) or []:
        team = _text(team_group.get("team", {}).get("displayName"))
        for stat_group in team_group.get("statistics", []) or []:
            labels = stat_group.get("labels", []) or []
            for athlete in stat_group.get("athletes", []) or []:
                athlete_info = athlete.get("athlete", {}) or {}
                name = _text(athlete_info.get("displayName") or athlete_info.get("fullName"))
                values = athlete.get("stats", []) or []
                raw_stats = dict(zip(labels, values))
                stats: dict[str, Any] = {}
                minutes_raw = next(
                    (value for label, value in raw_stats.items() if _key(label) in {"min", "minutes"}),
                    None,
                )
                if minutes_raw is not None:
                    stats["__minutes_raw"] = minutes_raw
                    minutes_number = _minutes_number(minutes_raw)
                    if minutes_number is not None:
                        stats["__minutes"] = minutes_number
                reason = athlete.get("reason") or athlete.get("status")
                if athlete.get("didNotPlay") or any(
                    token in _key(reason)
                    for token in ("dnp", "did not play", "did not participate", "inactive")
                ):
                    stats["__player_status"] = "DNP"
                for stat in _STAT_ALIASES:
                    value = _find_stat(raw_stats, stat)
                    if value is not None:
                        stats[stat] = value
                if name:
                    result.append((name, team, stats))
    return result


def _actuals_for_game(
    boxscores: Any, game_id: str
) -> dict[str, tuple[str, dict[str, Any]]]:
    """Normalize direct actual-stat dictionaries or raw ESPN boxscore payloads."""
    if isinstance(boxscores, Sequence) and not isinstance(boxscores, (str, bytes)):
        direct: dict[str, tuple[str, dict[str, Any]]] = {}
        for item in boxscores:
            if not isinstance(item, Mapping) or _text(item.get("game_id")) != game_id:
                continue
            player = _key(item.get("player", item.get("player_name")))
            stats = item.get("stats", item.get("statistics", {}))
            if player and isinstance(stats, Mapping):
                entry = (_text(item.get("team")), _actual_stats_payload(item, stats))
                direct[player] = entry
                if item.get("player_id") is not None:
                    direct[_key(item["player_id"])] = entry
        return direct
    if not isinstance(boxscores, Mapping):
        return {}
    payload = boxscores.get(game_id)
    if payload is None:
        # Permit a single raw summary, and direct keys such as
        # (game_id, player) -> {points: ...}.
        payload = boxscores
    if isinstance(payload, Mapping):
        direct: dict[str, tuple[str, dict[str, Any]]] = {}
        for key, value in payload.items():
            if isinstance(key, tuple) and len(key) == 2 and _text(key[0]) == game_id:
                if isinstance(value, Mapping):
                    direct[_key(key[1])] = ("", dict(value))
            elif isinstance(value, Mapping):
                stats = value.get("stats", value.get("statistics", value))
                if isinstance(stats, Mapping) and (
                    any(_key(stat) in {_key(alias) for aliases in _STAT_ALIASES.values() for alias in aliases}
                        for stat in stats)
                    or value.get("stats") is not None
                    or value.get("statistics") is not None
                ):
                    direct[_key(value.get("player", key))] = (
                        _text(value.get("team")),
                        _actual_stats_payload(value, stats),
                    )
                    if value.get("player_id") is not None:
                        direct[_key(value["player_id"])] = (
                            _text(value.get("team")),
                            _actual_stats_payload(value, stats),
                        )
        if direct:
            return direct
        for player, team, stats in _extract_espn_stats(payload):
            direct[_key(player)] = (team, stats)
        return direct
    return {}


def _is_completed(record: Mapping[str, Any], completed_game_ids: set[str]) -> bool:
    status = _key(record.get("status"))
    return (
        _text(record.get("game_id")) in completed_game_ids
        or status in _COMPLETED_STATUSES
        or any(token in status for token in ("final", "completed", "complete", "finished"))
        or _key(record.get("game_status")) in _COMPLETED_STATUSES
    )


def _confirmed_dnp(actual_stats: Mapping[str, Any]) -> bool:
    if actual_stats.get("did_not_play") or actual_stats.get("dnp"):
        return True
    status = _key(actual_stats.get("__player_status", actual_stats.get("player_status")))
    if any(token in status for token in ("dnp", "did not play", "did not participate", "inactive")):
        return True
    minutes_raw = actual_stats.get("__minutes_raw", actual_stats.get("minutes"))
    return _key(minutes_raw) in {"dnp", "did not play", "did not participate", "inactive"}


def grade_prediction(
    prediction: Mapping[str, Any], actual_stats: Mapping[str, Any]
) -> dict[str, Any]:
    """Return a graded copy of a prop using its actual boxscore values."""
    row = dict(prediction)
    if _confirmed_dnp(actual_stats):
        row["actual"] = ""
        row["result"] = "VOID"
        return row
    line = _numeric(row.get("line"))
    components = _market_components(row.get("market", ""))
    values = [_find_stat(actual_stats, component) for component in components]
    actual = sum(values) if values and all(value is not None for value in values) else None
    if actual == 0:
        minutes = _minutes_number(
            actual_stats.get("__minutes", actual_stats.get("minutes", actual_stats.get("min")))
        )
        all_stats = [
            _find_stat(actual_stats, stat)
            for stat in _STAT_ALIASES
        ]
        has_positive_boxscore_stat = any(value is not None and value > 0 for value in all_stats)
        active_status = _key(
            actual_stats.get("__player_status", actual_stats.get("player_status"))
        ) in {"active", "played", "participated"}
        if (minutes is None or minutes <= 0) and not has_positive_boxscore_stat and not active_status:
            actual = None
    row["actual"] = "" if actual is None else _format_number(actual)
    side = _key(row.get("side", row.get("selection", row.get("bet", ""))))
    if side not in {"over", "under"}:
        market_text = _key(row.get("market", ""))
        if market_text.startswith("over "):
            side = "over"
        elif market_text.startswith("under "):
            side = "under"
    if line is None or actual is None:
        row["result"] = "UNAVAILABLE"
    elif actual == line:
        row["result"] = "PUSH"
    elif side == "under":
        row["result"] = "WIN" if actual < line else "LOSS"
    else:
        row["result"] = "WIN" if actual > line else "LOSS"
    return row


def _format_number(value: float | None) -> str:
    if value is None:
        return ""
    return str(int(value)) if value.is_integer() else f"{value:g}"


def read_log(path: str | os.PathLike[str] = DEFAULT_LOG_PATH) -> list[dict[str, str]]:
    """Read the persistent prediction snapshot, returning an empty list if absent."""
    log_path = Path(path)
    if not log_path.exists():
        return []
    with log_path.open("r", newline="", encoding="utf-8") as handle:
        return [dict(row) for row in csv.DictReader(handle)]


def upsert_predictions(
    predictions: Any,
    path: str | os.PathLike[str] = DEFAULT_LOG_PATH,
    *,
    boxscores: Any = None,
    player_stats: Any = None,
    games: Any = None,
    completed_game_ids: Iterable[str | int] = (),
    api_audit: Any = None,
    now: datetime | None = None,
) -> list[dict[str, Any]]:
    """Persist/update predictions while freezing lines after tip-off.

    The key is ``(game_id, player, market, line)``. Completed games are graded from
    ``boxscores``; pass ``completed_game_ids`` to explicitly mark games final
    when the prediction rows do not carry a final status.
    """
    del api_audit  # Audit data is passed to the report generator.
    instant = now or datetime.now(timezone.utc)
    if instant.tzinfo is None:
        instant = instant.replace(tzinfo=NEW_YORK)
    existing = read_log(path)
    indexed = {
        (
            _text(row.get("game_id")), _key(row.get("player")),
            "_".join(_market_components(row.get("market"))), _text(row.get("line")),
        ): row
        for row in existing
    }
    complete = {_text(game_id) for game_id in completed_game_ids}
    game_by_id = {
        _text(game.get("game_id", game.get("id"))): game
        for game in _records(games)
        if game.get("game_id", game.get("id")) is not None
    }
    stats_source = player_stats if player_stats is not None else boxscores
    incoming_keys: set[tuple[str, str, str, str]] = set()

    for incoming in _records(predictions):
        row = _normalise_prediction(incoming)
        key = (
            _text(row["game_id"]), _key(row["player"]),
            "_".join(_market_components(row["market"])), _text(row["line"]),
        )
        if not key[0] or not key[1] or not key[2]:
            continue
        incoming_keys.add(key)
        game = game_by_id.get(key[0], {})
        for field in ("game_date", "game_time", "status"):
            if not row[field]:
                fallback = {
                    "game_date": game.get("date"),
                    "game_time": game.get("start_time", game.get("commence_time")),
                    "status": game.get("game_status"),
                }.get(field)
                row[field] = _text(game.get(field) or fallback)
        if not row["team"]:
            row["team"] = _team_name(game.get("team", game.get("home_team", "")))
        if not row["opponent"]:
            row["opponent"] = _team_name(game.get("opponent", game.get("away_team", "")))
        previous = indexed.get(key)
        if previous is None:
            started_siblings = [
                (sibling_key, sibling)
                for sibling_key, sibling in indexed.items()
                if sibling_key[:3] == key[:3] and _is_started(sibling, instant)
            ]
            if started_siblings:
                key, previous = started_siblings[0]
        if previous and _is_started(previous, instant):
            # Keep the recommendation snapshot auditable after tip-off.
            for field in _LOCKED_SELECTION_FIELDS:
                if previous.get(field) not in (None, ""):
                    row[field] = previous[field]
        if previous:
            was_expired = _text(previous.get("result")).upper() == "EXPIRED"
            may_reactivate = was_expired and not _is_started(previous, instant)
            if may_reactivate:
                row["result"] = ""
                row["actual"] = ""
            elif was_expired:
                row["result"] = "EXPIRED"
            for field in ("actual", "result"):
                if not row[field] and not was_expired:
                    row[field] = previous.get(field, "")

        if _is_completed(row, complete):
            actuals = _actuals_for_game(stats_source, key[0])
            stats = actuals.get(key[1]) or actuals.get(_key(row["player_id"]))
            if stats:
                row = grade_prediction(row, stats[1])
        row["updated_at"] = instant.astimezone(NEW_YORK).isoformat(timespec="seconds")
        indexed[key] = row

    # A later run may contain only today's slate. Revisit all persisted rows so
    # yesterday's completed props are graded as soon as final player stats arrive.
    actuals_by_game: dict[str, dict[str, tuple[str, dict[str, Any]]]] = {}
    for key, row in indexed.items():
        game = game_by_id.get(key[0], {})
        current_status = _text(
            game.get("status", game.get("game_status", game.get("state")))
        )
        if current_status:
            row["status"] = current_status
        if key not in incoming_keys and game and _is_upcoming(game, instant):
            row["status"] = "expired"
            row["result"] = "EXPIRED"
            row["actual"] = ""
            row["updated_at"] = instant.astimezone(NEW_YORK).isoformat(timespec="seconds")
            continue
        if _text(row.get("result")).upper() in {"VOID", "EXPIRED"}:
            continue
        if not _is_completed(row, complete):
            continue
        actuals = actuals_by_game.setdefault(
            key[0], _actuals_for_game(stats_source, key[0])
        )
        stats = actuals.get(key[1]) or actuals.get(_key(row.get("player_id")))
        if stats:
            graded = grade_prediction(row, stats[1])
            row["actual"] = graded["actual"]
            row["result"] = graded["result"]
            row["updated_at"] = instant.astimezone(NEW_YORK).isoformat(timespec="seconds")

    rows = sorted(
        indexed.values(),
        key=lambda row: (
            _parse_datetime(row.get("game_time"), row.get("game_date")) or datetime.max.replace(tzinfo=NEW_YORK),
            _key(row.get("game_id")),
            _key(row.get("player")),
            _key(row.get("market")),
        ),
    )
    _write_csv_atomic(Path(path), rows)
    return rows


def _write_csv_atomic(path: Path, rows: Sequence[Mapping[str, Any]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)
    try:
        with os.fdopen(fd, "w", newline="", encoding="utf-8") as handle:
            writer = csv.DictWriter(handle, fieldnames=CSV_FIELDS, extrasaction="ignore")
            writer.writeheader()
            writer.writerows(rows)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
    except BaseException:
        try:
            os.unlink(temporary)
        except FileNotFoundError:
            pass
        raise


def _display_time(record: Mapping[str, Any]) -> tuple[datetime | None, str]:
    raw_time = record.get("game_time", record.get("start_time"))
    parsed = (
        _parse_datetime(raw_time, record.get("game_date", record.get("date")))
        if raw_time
        else None
    )
    if parsed is None:
        return None, "Time TBD"
    local = parsed.astimezone(NEW_YORK)
    return local, local.strftime("%b %-d, %Y · %-I:%M %p ET")


def _md(value: Any) -> str:
    return _text(value).replace("|", "\\|").replace("\n", " ")


def _display_value(value: Any) -> str:
    numeric = _numeric(value)
    if numeric is not None:
        return f"{numeric:.2f}".rstrip("0").rstrip(".")
    return _md(value)


def _display_market(value: Any) -> str:
    market = _key(value).replace("player ", "").replace("player_", "")
    market = market.replace("_alternate", "").replace(" alternate", "")
    labels = {
        "points": "Points",
        "rebounds": "Rebounds",
        "assists": "Assists",
        "threes": "Made Threes",
        "pra": "Points + Rebounds + Assists",
        "points_rebounds_assists": "Points + Rebounds + Assists",
        "points_rebounds": "Points + Rebounds",
        "points_assists": "Points + Assists",
        "rebounds_assists": "Rebounds + Assists",
    }
    return labels.get(market, market.replace("_", " ").title())


def _safe_endpoint(value: Any) -> str:
    endpoint = _text(value)
    if not endpoint:
        return ""
    parsed = urlsplit(endpoint)
    host = parsed.netloc.rsplit("@", 1)[-1]
    return urlunsplit((parsed.scheme, host, parsed.path, "", ""))


def _prop_sort_key(row: Mapping[str, Any]) -> tuple[datetime, str, str]:
    return (
        _display_time(row)[0] or datetime.max.replace(tzinfo=NEW_YORK),
        _key(row.get("game_id")),
        _key(row.get("player")),
    )


def _start_et(row: Mapping[str, Any]) -> str:
    parsed, _ = _display_time(row)
    if parsed is not None:
        return parsed.strftime("%-I:%M %p ET")
    return _text(row.get("start_et")) or "Time TBD"


def _model_wl(
    row: Mapping[str, Any], history: Sequence[Mapping[str, Any]]
) -> str:
    player = _key(row.get("player"))
    market = _market_components(row.get("market"))
    graded = [
        item for item in history
        if _key(item.get("player")) == player
        and _market_components(item.get("market")) == market
        and _text(item.get("result")).upper() in {"WIN", "LOSS"}
    ]
    wins = sum(_text(item.get("result")).upper() == "WIN" for item in graded)
    losses = len(graded) - wins
    return f"{wins}-{losses} ({wins / len(graded):.0%})" if graded else "New"


def _prop_table(
    rows: Sequence[Mapping[str, Any]],
    history: Sequence[Mapping[str, Any]] = (),
) -> list[str]:
    lines = [
        "| Start ET | Team | Matchup | Player | Pick / Odds | Proj | L10 | Model W-L | Edge | Win % | Tier | Reason |",
        "|---|---|---|---|---|---:|---:|---|---:|---:|---|---|",
    ]
    for row in rows:
        when = _start_et(row)
        team = _TEAM_ABBREVIATIONS.get(_text(row.get("team")), _text(row.get("team")))
        away = _TEAM_ABBREVIATIONS.get(_text(row.get("away_team")), _text(row.get("away_team")))
        home = _TEAM_ABBREVIATIONS.get(_text(row.get("home_team")), _text(row.get("home_team")))
        matchup = (
            f"{_md(away)} @ {_md(home)}" if away and home
            else _md(row.get("matchup")) or "—"
        )
        player = _md(row.get("player")) or "—"
        prop = _display_market(row.get("market"))
        side = _text(row.get("side"))
        if side:
            prop = f"{prop} {side.title()} {_display_value(row.get('line'))}"
        probability = _numeric(row.get("probability_over") or row.get("probability"))
        if probability is None:
            probability = _numeric(row.get("win_pct"))
        reason = _text(row.get("reason"))
        if not reason and _key(row.get("injury_status")) == "questionable":
            reason = "Questionable status; verify active before tip-off."
        if not reason:
            reason = "—"
        lines.append(
            "| "
            + " | ".join(
                (
                    when,
                    _md(team) or "—",
                    matchup,
                    player,
                    f"{prop or '—'} / {_md(row.get('odds')) or '—'}",
                    _display_value(row.get("projection")) or "—",
                    _md(row.get("l10_hits")) or "—",
                    _model_wl(row, history),
                    _display_value(row.get("edge")) or "—",
                    f"{probability:.1%}" if probability is not None else "—",
                    _md(row.get("tier")) or "—",
                    _md(reason),
                )
            )
            + " |"
        )
    return lines


def _best_line_rank(row: Mapping[str, Any]) -> tuple[float, float, float, float]:
    return (
        1.0 if _text(row.get("tier")).upper() == "TOP PRIORITY" else 0.0,
        _numeric(row.get("win_pct") or row.get("probability_over")) or 0.0,
        _numeric(row.get("l10_hit_rate")) or 0.0,
        _numeric(row.get("edge")) or 0.0,
    )


def generate_full_audit_report(
    predictions: Any,
    *,
    watchlist: Any = None,
    api_audit: Any = None,
    generated_at: datetime | None = None,
) -> str:
    """Render all evaluated lines, including PASS and watchlist-only records."""
    timestamp = generated_at or datetime.now(timezone.utc)
    if timestamp.tzinfo is None:
        timestamp = timestamp.replace(tzinfo=NEW_YORK)
    rows = [_normalise_prediction(record) for record in _records(predictions)]
    rows.extend(_normalise_prediction(record) for record in _records(watchlist))
    unique: dict[tuple[str, str, str, str], dict[str, Any]] = {}
    for row in rows:
        key = (
            _key(row.get("game_id")),
            _key(row.get("player")),
            "_".join(_market_components(row.get("market"))),
            _text(row.get("line")),
        )
        unique[key] = row
    rows = sorted(unique.values(), key=_prop_sort_key)
    lines = [
        "# Full NBA Props Audit",
        "",
        f"_Generated {timestamp.astimezone(NEW_YORK).strftime('%b %-d, %Y %-I:%M %p ET')}_",
        "",
        "| Start ET | Team | Matchup | Player | Market | Line | Proj | L10 | Edge | Win % | Odds | Decision | Tier | Block Code | Reason | Actual | Result |",
        "|---|---|---|---|---|---:|---:|---:|---:|---:|---:|---|---|---|---|---:|---|",
    ]
    for row in rows:
        probability = _numeric(row.get("win_pct") or row.get("probability_over"))
        values = (
            _start_et(row),
            _text(row.get("team")) or "—",
            _text(row.get("matchup")) or "—",
            _text(row.get("player")) or "—",
            _display_market(row.get("market")) or "—",
            _display_value(row.get("line")) or "—",
            _display_value(row.get("projection")) or "—",
            _text(row.get("l10_hits")) or "—",
            _display_value(row.get("edge")) or "—",
            f"{probability:.1%}" if probability is not None else "—",
            _text(row.get("odds")) or "—",
            _text(row.get("decision")) or "—",
            _text(row.get("tier")) or "—",
            _text(row.get("block_code")) or "—",
            _text(row.get("reason")) or "—",
            _text(row.get("actual")) or "—",
            _text(row.get("result")) or "—",
        )
        lines.append("| " + " | ".join(_md(value) for value in values) + " |")
    if not rows:
        lines.append("")
        lines.append("No evaluations are available for this snapshot.")
    audit_rows = _audit_report_rows(_records(api_audit))
    if audit_rows:
        lines.extend([
            "",
            "## Provider Audit",
            "",
            "| Source | Endpoint | Status | Records | Credits remaining | Checked (ET) |",
            "|---|---|---|---:|---:|---|",
        ])
        for item in audit_rows:
            checked = item.get("timestamp", item.get("checked_at", item.get("time")))
            parsed = _parse_datetime(checked)
            checked_text = (
                parsed.astimezone(NEW_YORK).strftime("%b %-d, %-I:%M %p ET")
                if parsed else _text(checked) or "—"
            )
            lines.append("| " + " | ".join(_md(value) for value in (
                _safe_endpoint(item.get("source", item.get("provider"))) or "—",
                _safe_endpoint(item.get("endpoint", item.get("category"))) or "—",
                _text(item.get("status", item.get("outcome"))) or "—",
                _text(item.get("records", item.get("count"))) or "—",
                _text(item.get(
                    "remaining_credits",
                    item.get("credits_remaining", item.get("requests_remaining")),
                )) or "—",
                checked_text,
            )) + " |")
    selection_rows = [
        row for row in _records(api_audit) if row.get("source") == "selection"
    ]
    if selection_rows:
        lines.extend([
            "",
            "## Selection Exclusions",
            "",
            "| Player | Market | Reason |",
            "|---|---|---|",
        ])
        seen: set[tuple[str, str, str]] = set()
        for row in selection_rows:
            values = tuple(_text(row.get(field)) for field in ("player", "market", "reasons"))
            if values not in seen:
                lines.append("| " + " | ".join(_md(value) or "—" for value in values) + " |")
                seen.add(values)
    return "\n".join(lines) + "\n"


def _parlay_table(rows: Sequence[Mapping[str, Any]]) -> list[str]:
    lines = [
        "| Start ET | Team | Matchup | Player | Pick | Odds |",
        "|---|---|---|---|---|---:|",
    ]
    for row in rows:
        away = _team_name(row.get("away_team"))
        home = _team_name(row.get("home_team"))
        matchup = f"{_md(away)} @ {_md(home)}" if away and home else _md(row.get("matchup")) or "—"
        pick = f"{_display_market(row.get('market'))} {_text(row.get('side') or 'over').title()} {_display_value(row.get('line'))}"
        lines.append(
            "| " + " | ".join((
                _start_et(row),
                _md(row.get("team")) or "—",
                matchup,
                _md(row.get("player")) or "—",
                pick,
                _md(row.get("odds")) or "—",
            )) + " |"
        )
    return lines


def _parlay_rows(parlays: Any) -> list[dict[str, Any]]:
    if parlays is None:
        return []
    if isinstance(parlays, Mapping) and "tickets" in parlays:
        parlays = parlays["tickets"]
    if isinstance(parlays, Sequence) and not isinstance(parlays, (str, bytes)):
        return [_object_mapping(item) for item in parlays if _object_mapping(item)]
    return [_object_mapping(parlays)] if _object_mapping(parlays) else []


def _parlay_leg_mapping(leg: Any) -> dict[str, Any]:
    row = _object_mapping(leg)
    if isinstance(row.get("projection"), Mapping):
        merged = dict(row["projection"])
        merged.update({key: value for key, value in row.items() if key != "projection"})
        return _normalise_prediction(merged)
    return _normalise_prediction(row)


def _audit_report_rows(audit_rows: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """Collapse high-volume ESPN fetches while retaining each live odds request."""
    espn: list[Mapping[str, Any]] = []
    odds: list[Mapping[str, Any]] = []
    other: list[Mapping[str, Any]] = []
    for row in audit_rows:
        source = _key(row.get("source", row.get("provider")))
        if "espn" in source:
            espn.append(row)
        elif "odds" in source:
            odds.append(row)
        else:
            other.append(row)

    summary: list[dict[str, Any]] = []
    if espn:
        succeeded = failed = unknown = records = 0
        latest: Mapping[str, Any] | None = None
        for row in espn:
            status = _text(row.get("status", row.get("outcome"))).casefold()
            status_code = _numeric(status.removeprefix("http_"))
            if status in {"ok", "success"} or (status_code is not None and 200 <= status_code < 300):
                succeeded += 1
            elif status in {"error", "failed", "unavailable"} or (
                status_code is not None and status_code >= 400
            ):
                failed += 1
            else:
                unknown += 1
            records += int(_numeric(row.get("records", row.get("count"))) or 0)
            if latest is None or _text(row.get("timestamp")) > _text(latest.get("timestamp")):
                latest = row
        outcome = f"{succeeded} succeeded · {failed} failed"
        if unknown:
            outcome += f" · {unknown} unknown"
        summary.append(
            {
                "source": f"ESPN ({len(espn)} requests)",
                "endpoint": "ESPN requests (aggregated)",
                "status": outcome,
                "records": records,
                "timestamp": latest.get("timestamp") if latest else "",
            }
        )
    summary.extend(dict(row) for row in odds)
    summary.extend(dict(row) for row in other)
    return summary


def generate_markdown_report(
    predictions: Any,
    *,
    parlays: Any = None,
    history: Any = None,
    api_audit: Any = None,
    watchlist: Any = None,
    generated_at: datetime | None = None,
) -> str:
    """Render the concise slate summary in Eastern Time."""
    timestamp = generated_at or datetime.now(timezone.utc)
    if timestamp.tzinfo is None:
        timestamp = timestamp.replace(tzinfo=NEW_YORK)
    all_rows = [_normalise_prediction(record) for record in _records(predictions)]
    rows = [
        row for row in all_rows
        if not _is_started(row, timestamp) and not _is_unavailable(row)
        and bool(_text(row.get("team")))
        and (
            bool(_text(row.get("matchup")))
            or (bool(_text(row.get("home_team"))) and bool(_text(row.get("away_team"))))
        )
    ]
    grading_rows = [
        _normalise_prediction(record)
        for record in _records(history if history is not None else predictions)
    ]
    graded = [
        row for row in grading_rows
        if _text(row.get("result")).upper() in {"WIN", "LOSS", "PUSH"}
    ]
    scorecard: dict[str, tuple[int, int]] = {}
    for decision in ("PLAY", "PASS"):
        decided = [
            row for row in graded
            if _text(row.get("decision")).upper() == decision
            and _text(row.get("result")).upper() in {"WIN", "LOSS"}
        ]
        scorecard[decision] = (
            sum(_text(row.get("result")).upper() == "WIN" for row in decided),
            sum(_text(row.get("result")).upper() == "LOSS" for row in decided),
        )
    lines = [
        "# NBA Player Props",
        "",
        f"_Generated {timestamp.astimezone(NEW_YORK).strftime('%b %-d, %Y %-I:%M %p ET')}_",
        "",
        "## PLAY vs. PASS Performance Scorecard",
        "",
        "| Decision | W-L |",
        "|---|---:|",
        f"| PLAY | {scorecard['PLAY'][0]}-{scorecard['PLAY'][1]} |",
        f"| PASS | {scorecard['PASS'][0]}-{scorecard['PASS'][1]} |",
        "",
    ]
    accepted: list[dict[str, Any]] = []
    players_in_tickets: set[str] = set()
    for ticket in _parlay_rows(parlays):
        if ticket.get("accepted") is False:
            continue
        legs = ticket.get("legs", ticket.get("props", []))
        if isinstance(legs, Sequence) and not isinstance(legs, (str, bytes)):
            leg_rows = [_parlay_leg_mapping(leg) for leg in legs]
            player_keys = [
                {
                    key for key in (
                        "name:" + "".join(
                            char for char in unicodedata.normalize(
                                "NFKD", _key(row.get("player"))
                            ) if char.isalnum()
                        ),
                        "id:" + _key(row.get("player_id")),
                    ) if key.split(":", 1)[1]
                }
                for row in leg_rows
            ]
            teams = [_key(row.get("team")) for row in leg_rows]
            combined_odds = _numeric(ticket.get("combined_odds"))
            eligible = (
                len(leg_rows) == len(legs)
                and all(player_keys)
                and all(
                    not first & second
                    for first, second in combinations(player_keys, 2)
                )
                and not any(set(keys) & players_in_tickets for keys in player_keys)
                and all(
                    not _is_started(row, timestamp) and not _is_unavailable(row)
                    for row in leg_rows
                )
                and all(
                    bool(_text(row.get("team")))
                    and bool(_text(row.get("home_team")))
                    and bool(_text(row.get("away_team")))
                    for row in leg_rows
                )
                and 2 <= len(leg_rows) <= 3
                and combined_odds is not None
                and 160 <= combined_odds <= 420
                and all(
                    _market_components(row.get("market")) in {
                        ("points", "rebounds", "assists"), ("rebounds",), ("assists",), ("threes",),
                    }
                    and (
                        _market_components(row.get("market")) != ("threes",)
                        or (
                            (line := _numeric(row.get("line"))) is not None
                            and 2.5 <= line <= 3.0
                        )
                    )
                    for row in leg_rows
                )
                and all(
                    (probability := _numeric(row.get("probability_over"))) is not None
                    and 0.68 <= probability <= 1
                    for row in leg_rows
                )
                and all(
                    (odds := _numeric(row.get("odds"))) is not None
                    and (
                        -265 <= odds < -195
                        if row.get("parlay_only")
                        else -195 <= odds <= -115
                    )
                    for row in leg_rows
                )
                and all(
                    (_numeric(row.get("season_minutes")) or 0) >= 28
                    and (
                        (
                            (_numeric(row.get("season_three_pa_per_game")) or 0) >= 5.5
                            and (_numeric(row.get("season_three_pct")) or 0) >= 34
                        )
                        if _market_components(row.get("market")) == ("threes",)
                        else bool(row.get("primary_star"))
                    )
                    and (_numeric(row.get("l10_hit_rate")) or 0) >= 0.80
                    and (_numeric(row.get("line_edge", row.get("edge"))) or 0) > 0
                    and _key(row.get("injury_status") or "available")
                    not in {"out", "doubtful", "questionable"}
                    for row in leg_rows
                )
                and all(
                    not row.get("parlay_only")
                    or (
                        (probability := _numeric(row.get("probability_over"))) is not None
                        and probability >= 0.68
                        and (
                            (spread := _numeric(row.get("point_spread"))) is None
                            or abs(spread) < 11.5
                        )
                    )
                    for row in leg_rows
                )
            )
            eligible = eligible and all(
                team == "" or teams.count(team) == 1 for team in set(teams)
            )
            eligible = eligible and ticket.get("name") == "Core Parlay Ring"
            if eligible and not accepted:
                ticket = dict(ticket)
                ticket["legs"] = leg_rows
                accepted.append(ticket)
                players_in_tickets.update(
                    key for keys in player_keys for key in keys
                )
    play_candidates = [
        row for row in rows
        if _text(row.get("decision")).upper() == "PLAY"
        and _text(row.get("tier")).upper() in {"TOP PRIORITY", "STRONG LEAN"}
        and _numeric(row.get("odds")) not in {None, 0}
        and _numeric(row.get("line")) is not None
    ]
    best_by_player: dict[str, dict[str, Any]] = {}
    for row in play_candidates:
        player = _key(row.get("player"))
        if player and (
            player not in best_by_player
            or _best_line_rank(row) > _best_line_rank(best_by_player[player])
        ):
            best_by_player[player] = row
    individual_plays = sorted(best_by_player.values(), key=_prop_sort_key)

    straight_plays = [
        row for row in play_candidates
        if _text(row.get("tier")).upper() == "TOP PRIORITY"
        and (_numeric(row.get("odds")) or 0) >= -150
    ]
    best_straight = max(
        straight_plays,
        key=lambda row: (
            _numeric(row.get("win_pct") or row.get("probability_over")) or 0,
            _numeric(row.get("l10_hit_rate")) or 0,
            _prop_sort_key(row),
        ),
        default=None,
    )
    lines.extend(["## Best Straight Play of the Slate", ""])
    lines.extend([
        "| Start ET | Team | Matchup | Player | Pick / Odds | Proj | L10 | Win % | Reason |",
        "|---|---|---|---|---|---:|---:|---:|---|",
    ])
    if best_straight:
        row = best_straight
        probability = _numeric(row.get("win_pct") or row.get("probability_over"))
        pick = f"{_display_market(row.get('market'))} Over {_display_value(row.get('line'))} / {_text(row.get('odds'))}"
        cells = (
            _start_et(row), _text(row.get("team")) or "—",
            _text(row.get("matchup")) or "—", _text(row.get("player")) or "—",
            pick, _display_value(row.get("projection")) or "—",
            _text(row.get("l10_hits")) or "—",
            f"{probability:.1%}" if probability is not None else "—",
            _text(row.get("reason")) or "Highest conviction by win probability and L10 hit rate.",
        )
        lines.append("| " + " | ".join(_md(value) for value in cells) + " |")
    else:
        lines.append("| — | — | — | No qualifying straight play | — | — | — | — | — |")

    lines.extend([
        "",
        "## Actionable Individual NBA Prop Plays",
        "",
        "_PLAY only · best valid-odds line per player · chronological by Start ET._",
        "",
    ])
    if individual_plays:
        lines.extend(_prop_table(individual_plays, grading_rows))
    else:
        lines.extend(_prop_table([]))
        lines.extend(["", "No qualifying plays available."])
    lines.append("")

    if watchlist is None:
        static_watchlist = {
            ("jamal murray", ("threes",)),
            ("duncan robinson", ("threes",)),
            ("cooper flagg", ("points", "rebounds", "assists")),
            ("lamelo ball", ("points", "rebounds", "assists")),
            ("austin reaves", ("points", "rebounds", "assists")),
            ("jayson tatum", ("points", "rebounds", "assists")),
            ("jayson tatum", ("threes",)),
        }
        watchlist_keys = set(static_watchlist)
        for row in grading_rows:
            name = _key(row.get("player"))
            components = _market_components(row.get("market"))
            matching = [
                item for item in grading_rows
                if _key(item.get("player")) == name
                and _market_components(item.get("market")) == components
                and _text(item.get("result")).upper() in {"WIN", "LOSS"}
            ]
            wins_for_combo = sum(
                _text(item.get("result")).upper() == "WIN" for item in matching
            )
            if len(matching) >= 4 and wins_for_combo / len(matching) >= 0.70:
                watchlist_keys.add((name, components))
        watchlist_rows = [
            row for row in rows
            if (_key(row.get("player")), _market_components(row.get("market"))) in watchlist_keys
        ]
    else:
        watchlist_rows = [_normalise_prediction(record) for record in _records(watchlist)]
    watchlist_by_player: dict[str, list[dict[str, Any]]] = {}
    for row in watchlist_rows:
        key = _key(row.get("player"))
        if key:
            watchlist_by_player.setdefault(key, []).append(row)
    lines.extend(["## Key Player & Market Watchlist", ""])
    lines.extend([
        "| Start ET | Team | Matchup | Player | Market status |",
        "|---|---|---|---|---|",
    ])
    for player_rows in sorted(
        watchlist_by_player.values(), key=lambda group: _prop_sort_key(group[0])
    ):
        player_rows.sort(key=lambda row: _display_market(row.get("market")))
        row = player_rows[0]
        statuses = []
        for item in player_rows:
            market = _display_market(item.get("market"))
            if _text(item.get("decision")).upper() == "PLAY":
                status = (
                    f"{market} Over {_display_value(item.get('line'))} / "
                    f"{_text(item.get('odds'))}"
                )
            elif _numeric(item.get("line")) is None:
                status = f"{market}: No line"
            else:
                status = f"{market}: No qualifying play"
            statuses.append(status)
        lines.append("| " + " | ".join(_md(value) for value in (
            _start_et(row), _text(row.get("team")) or "—",
            _text(row.get("matchup")) or "—", _text(row.get("player")) or "—",
            "; ".join(statuses),
        )) + " |")
    if not watchlist_by_player:
        lines.append("| — | — | — | No tracked players on slate | — |")

    lines.extend(["", "## Zero-Overlap Parlay Tickets", "", "### Core Parlay Ring ($5.00)", ""])
    if not accepted:
        lines.extend(_parlay_table([]))
        lines.extend([
            "",
            "Unavailable: fewer than 2 qualifying unique players or no 2–3-leg "
            "combination falls within +160 to +420.",
            "",
        ])
    else:
        ticket = accepted[0]
        legs = sorted(ticket["legs"], key=_prop_sort_key)
        combined = _numeric(ticket.get("combined_odds"))
        lines.extend([
            f"Combined odds: {'+' if combined and combined > 0 else ''}{combined:.0f}",
            "",
        ])
        lines.extend(_parlay_table(legs))
        lines.append("")
    return "\n".join(lines)


def write_markdown_report(
    predictions: Any,
    path: str | os.PathLike[str] = DEFAULT_REPORT_PATH,
    *,
    parlays: Any = None,
    history: Any = None,
    api_audit: Any = None,
    watchlist: Any = None,
    generated_at: datetime | None = None,
) -> str:
    """Write and return a Markdown report."""
    report = generate_markdown_report(
        predictions,
        parlays=parlays,
        history=history,
        api_audit=api_audit,
        watchlist=watchlist,
        generated_at=generated_at,
    )
    output = Path(path)
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(report, encoding="utf-8")
    return report


__all__ = [
    "CSV_FIELDS",
    "DEFAULT_LOG_PATH",
    "DEFAULT_REPORT_PATH",
    "generate_markdown_report",
    "generate_full_audit_report",
    "grade_prediction",
    "read_log",
    "upsert_predictions",
    "write_markdown_report",
]
