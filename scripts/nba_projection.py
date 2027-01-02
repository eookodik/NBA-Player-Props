"""Pure NBA player-prop projection, qualification, and parlay logic."""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass
from datetime import date, datetime, timezone
from itertools import combinations
from math import erf, floor, isclose, isfinite, prod, sqrt, tanh
from statistics import mean, stdev
from typing import Any, Iterable, Mapping, Sequence


SEASON_WEIGHT = 0.45
RECENT_WEIGHT = 0.55
RECENT_GAMES = 5
MIN_SEASON_MINUTES = 24.0
MAIN_MAX_NEGATIVE_ODDS = -115
STRAIGHT_MAX_NEGATIVE_ODDS = -165
PARLAY_ONLY_ALT_MIN_ODDS = -275
ALT_MAX_NEGATIVE_ODDS = PARLAY_ONLY_ALT_MIN_ODDS
PARLAY_ONLY_MIN_HIT_ESTIMATE = 0.68
MAX_NON_BLOWOUT_SPREAD = 11.5
MAX_PARLAY_TICKETS = 3
MIN_PARLAY_SIZE = 3
MAX_PARLAY_SIZE = 3
MAX_PLAYERS_PER_TEAM = 1
MIN_PACE_FACTOR = 0.85
MAX_PACE_FACTOR = 1.15
DEFAULT_HOME_FACTOR = 1.02

STAT_THRESHOLDS: dict[str, tuple[float, float, float]] = {
    "points": (10.5, 3.0, 4.5),
    "rebounds": (4.5, 1.3, 2.0),
    "assists": (3.5, 1.2, 1.8),
    "threes": (1.5, 0.65, 1.0),
    "pra": (20.5, 4.0, 6.0),
}
SOLID_CORE_NAME = "Core Parlay Ring"
MIN_HIT_ESTIMATE = 0.64
CORE_MARKETS = frozenset({"rebounds", "assists", "pra", "threes"})
PRIORITY_MARKETS = frozenset({"rebounds", "assists", "pra"})
BLOWOUT_MARKETS = frozenset({"points", "rebounds", "assists", "pra"})
CORE_MIN_MPG = 28.0
MIN_SEASON_GAMES = 15
MIN_SEASON_PRA = 22.0
CORE_MIN_HIT_ESTIMATE = 0.68
CORE_MIN_L10_HIT_RATE = 0.80
CORE_MIN_REST_DAYS = 1
CORE_MAX_PLAYERS_PER_TEAM = 1
B2B_ALPHA_MIN_MPG = 32.0
B2B_ALPHA_MIN_L10_HIT_RATE = 0.85
B2B_HEAVY_MINUTES = 38.0
B2B_HEAVY_PROJECTION_FACTOR = 0.95
L10_GAMES = 10
SHOOTER_MIN_ATTEMPTS_PER_GAME = 5.5
SHOOTER_MIN_THREE_POINT_PERCENTAGE = 34.0
MAX_THREES_LINE = 3.0
MIN_THREES_LINE = 2.5
CORE_MIN_COMBINED_ODDS = 160
CORE_MAX_COMBINED_ODDS = 420


@dataclass(frozen=True)
class PropProjection:
    player: str
    market: str
    line: float
    projected_value: float | None
    standard_deviation: float
    probability_over: float
    probability_under: float
    sample_size: int
    probability_push: float = 0.0
    edge: float | None = None
    odds: float | None = None
    side: str = "over"
    player_id: str | None = None
    team_id: str | None = None
    team: str | None = None
    game_id: str | None = None
    game_status: str | None = None
    locked: bool = False
    season_average: float | None = None
    recent_average: float | None = None
    season_minutes: float | None = None
    projected_minutes: float | None = None
    pace_factor: float | None = None
    home_factor: float | None = None
    defense_factor: float | None = None
    line_edge: float | None = None
    raw_unit_edge: float | None = None
    bookmaker: str | None = None
    tier: str | None = None
    eligible: bool = False
    reasons: tuple[str, ...] = ()
    injury_status: str | None = None
    best_offer: Mapping[str, Any] | None = None
    team_total_proxy: float | None = None
    opponent_total_proxy: float | None = None
    league_team_total: float | None = None
    l10_hit_rate: float | None = None
    l10_hits: str | None = None
    l10_margin: float | None = None
    direct_usage_spike: bool = False
    usage_minutes_boost: float = 0.0
    redistribution_boost: float = 0.0
    redistribution_tag: str | None = None
    days_rest: int | None = None
    opponent_days_rest: int | None = None
    rest_tag: str | None = None
    last_game_minutes: float | None = None
    primary_star: bool = False
    season_games: int = 0
    season_pra: float | None = None
    season_three_pa_per_game: float | None = None
    season_three_pct: float | None = None
    point_spread: float | None = None
    parlay_only: bool = False
    blowout_quarter_discount: float = 0.0
    injury_boost: float = 0.0
    usage_percentage: float | None = None
    base_probability: float | None = None
    matchup_delta: float | None = None
    l5_minutes: float | None = None
    l10_minutes: float | None = None
    l10_three_pa_per_game: float | None = None
    recent_games: int = 0
    sample_credibility: float = 1.0

    @property
    def cushion(self) -> float | None:
        return self.line_edge

    @property
    def recommended_side(self) -> str:
        return "over"

    @property
    def recommended_probability(self) -> float:
        return self.probability_over


@dataclass(frozen=True)
class GuardrailResult:
    projection: PropProjection
    passed: bool
    reasons: tuple[str, ...]


@dataclass(frozen=True)
class ParlayResult:
    legs: tuple[Any, ...]
    target_size: int
    available_size: int
    accepted: bool
    reason: str | None = None


@dataclass(frozen=True)
class ParlayTicket:
    ticket_number: int
    legs: tuple[Any, ...]
    size: int
    combined_raw_unit_edge: float
    name: str | None = None
    stake: float | None = None
    combined_odds: float | None = None


def _number(value: Any, name: str) -> float:
    try:
        result = float(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{name} must be a finite number") from exc
    if not isfinite(result):
        raise ValueError(f"{name} must be a finite number")
    return result


def _key(value: Any) -> str:
    return str(value or "").strip().lower().replace(" ", "_").replace("-", "_")


def _canonical_market(value: Any) -> str:
    key = _key(value)
    key = key.removeprefix("player_").removesuffix("_alternate")
    aliases = {
        "points_rebounds_assists": "pra",
        "pts": "points",
        "point": "points",
        "reb": "rebounds",
        "rebound": "rebounds",
        "ast": "assists",
        "assist": "assists",
        "three_pointers": "threes",
        "three_pointer": "threes",
        "three_pointers_made": "threes",
        "three_point_field_goals_made": "threes",
        "fg3m": "threes",
        "3pm": "threes",
        "3ptm": "threes",
        "3_point_field_goals_made": "threes",
    }
    return aliases.get(key, key)


def _market_value(stats: Mapping[str, Any], market: str) -> float | None:
    wanted = _canonical_market(market)
    if wanted == "pra":
        components = [_market_value(stats, category) for category in ("points", "rebounds", "assists")]
        return sum(value for value in components if value is not None) if all(value is not None for value in components) else None
    for key, value in stats.items():
        if _canonical_market(key) == wanted:
            try:
                return _number(value, f"stat {key}")
            except ValueError:
                return None
    return None


def _minutes_value(record: Mapping[str, Any]) -> float | None:
    raw = record.get("minutes")
    stats = record.get("stats")
    if raw is None and isinstance(stats, Mapping):
        for key in ("minutes", "min", "mins"):
            if key in stats:
                raw = stats[key]
                break
    if raw is None:
        return None
    if isinstance(raw, str) and ":" in raw:
        try:
            minutes, seconds = raw.split(":", 1)
            return float(minutes) + float(seconds) / 60.0
        except ValueError:
            return None
    try:
        return _number(raw, "minutes")
    except ValueError:
        return None


def _completed(row: Mapping[str, Any]) -> bool:
    status = _key(row.get("game_status", row.get("status", "completed")))
    status = status.removeprefix("status_")
    return status not in {
        "scheduled",
        "pre",
        "in_progress",
        "live",
        "started",
        "postponed",
        "cancelled",
    }


def _history_rows(
    history: Sequence[Mapping[str, Any]] | Mapping[str, Any],
) -> tuple[Mapping[str, Any], ...]:
    if isinstance(history, Mapping):
        rows: Any = (
            history.get("season_history")
            or history.get("history")
            or history.get("games")
            or history.get("season")
            or ()
        )
        if isinstance(rows, Mapping):
            rows = rows.get("games") or rows.get("history") or rows.get("records") or ()
    else:
        rows = history
    completed = [
        row for row in rows
        if isinstance(row, Mapping) and _completed(row)
    ]
    return tuple(sorted(completed, key=lambda row: str(row.get("game_date", ""))))


def _recent_rows(
    history: Sequence[Mapping[str, Any]] | Mapping[str, Any],
    season_rows: Sequence[Mapping[str, Any]],
) -> tuple[Mapping[str, Any], ...]:
    if isinstance(history, Mapping):
        recent: Any = (
            history.get("last5")
            or history.get("last_5")
            or history.get("last_5_games")
            or history.get("last7")
            or history.get("last_7")
            or history.get("last_7_games")
        )
        if isinstance(recent, Mapping):
            recent = recent.get("games") or recent.get("history") or ()
        if isinstance(recent, Sequence) and not isinstance(recent, (str, bytes)):
            usable = [
                row for row in recent
                if isinstance(row, Mapping) and _completed(row)
            ]
            return tuple(
                sorted(usable, key=lambda row: str(row.get("game_date", "")))[-RECENT_GAMES:]
            )
    return tuple(season_rows[-RECENT_GAMES:])


def _days_rest(rows: Sequence[Mapping[str, Any]], target: Mapping[str, Any]) -> int | None:
    try:
        game_day = date.fromisoformat(str(target.get("game_date") or "")[:10])
        last_day = date.fromisoformat(str(rows[-1].get("game_date") or "")[:10]) if rows else None
    except ValueError:
        return None
    if last_day is None or last_day >= game_day:
        return None
    return (game_day - last_day).days - 1


def _l10_hit_rate(rows: Sequence[Mapping[str, Any]], market: str, line: float) -> float | None:
    metrics = _l10_metrics(rows, market, line)
    return metrics[0] if metrics else None


def _l10_metrics(
    rows: Sequence[Mapping[str, Any]], market: str, line: float
) -> tuple[float, str, float] | None:
    last_games = rows[-L10_GAMES:]
    if len(last_games) < L10_GAMES:
        return None
    values = [
        value for row in last_games
        if isinstance(row.get("stats"), Mapping)
        and (value := _market_value(row["stats"], market)) is not None
    ]
    if len(values) < L10_GAMES:
        return None
    hits = sum(value > line for value in values)
    return hits / L10_GAMES, f"{hits}/10", mean(value - line for value in values)


def _normal_cdf(value: float, center: float, deviation: float) -> float:
    if deviation <= 0:
        return 0.0 if value < center else 1.0 if value > center else 0.5
    return 0.5 * (1.0 + erf((value - center) / (deviation * sqrt(2.0))))


def _probability_over(
    values: Sequence[float],
    line: float,
    projection: float,
    deviation: float | None = None,
) -> float:
    if deviation is None:
        deviation = stdev(values) if len(values) > 1 else 0.0
    # Box-score stats resolve to whole numbers; this boundary handles integer
    # and half-point sportsbook lines without rounding projection inputs.
    boundary = floor(line) + 0.5
    return min(1.0, max(0.0, 1.0 - _normal_cdf(boundary, projection, deviation)))


def calculate_raw_unit_edge(probability: float, american_odds: float, push_probability: float = 0.0) -> float:
    """Return expected net units per unit staked; informational, not a filter."""
    chance = _number(probability, "probability")
    price = _number(american_odds, "american_odds")
    push = _number(push_probability, "push_probability")
    if not 0 <= chance <= 1 or not 0 <= push <= 1 - chance:
        raise ValueError("probability must be between 0 and 1")
    if price == 0:
        raise ValueError("american_odds must not be zero")
    profit = price / 100.0 if price > 0 else 100.0 / abs(price)
    return chance * profit - (1.0 - chance - push)


def _probability_push(line: float, projection: float, deviation: float) -> float:
    if not line.is_integer():
        return 0.0
    return max(0.0, _normal_cdf(line + 0.5, projection, deviation) -
               _normal_cdf(line - 0.5, projection, deviation))


def _game_locked(status: Any, locked: Any = False) -> bool:
    if bool(locked):
        return True
    normalized = _key(status).removeprefix("status_")
    return normalized in {
        "started",
        "in_progress",
        "live",
        "final",
        "completed",
        "closed",
    }


def _injury_status(player: Mapping[str, Any], target: Mapping[str, Any]) -> str:
    status: Any = None
    statuses = target.get("injury_statuses") or target.get("injuries")
    if isinstance(statuses, Mapping):
        pid = player.get("player_id")
        status = statuses.get(str(pid)) or statuses.get(player.get("player"))
    elif isinstance(statuses, Sequence) and not isinstance(statuses, (str, bytes)):
        for record in statuses:
            if not isinstance(record, Mapping):
                continue
            same_id = (
                player.get("player_id") is not None
                and str(record.get("player_id")) == str(player.get("player_id"))
            )
            player_name = _key(player.get("player"))
            same_name = (
                bool(player_name)
                and (not player.get("player_id") or not record.get("player_id"))
                and _key(record.get("player")) == player_name
            )
            if same_id or same_name:
                status = record.get("status") or record.get("injury_status")
                break
    if not status:
        status = player.get("injury_status") or player.get("status")
    if isinstance(status, Mapping):
        status = status.get("status") or status.get("name")
    return _key(status or "unknown")


def _bounded_pace_factor(value: float) -> float:
    return value


def _category_value(value: Any, market: str) -> Any:
    if not isinstance(value, Mapping):
        return value
    category = _canonical_market(market)
    for key, item in value.items():
        if _canonical_market(key) == category:
            return item
    return None


def _matchup_factors(
    player: Mapping[str, Any],
    target: Mapping[str, Any],
    market: str,
    league_pace: float,
) -> tuple[float | None, float | None, float | None, tuple[str, ...]]:
    reasons: list[str] = []
    direct_pace = target.get("pace_factor")
    if direct_pace is not None:
        try:
            pace_factor = _bounded_pace_factor(_number(direct_pace, "pace_factor"))
            if pace_factor <= 0:
                raise ValueError
        except ValueError:
            pace_factor = None
            reasons.append("PACE_UNAVAILABLE")
    else:
        team_pace = target.get("team_pace")
        opponent_pace = target.get("opponent_pace")
        try:
            if team_pace is None or opponent_pace is None:
                raise ValueError
            neutral_pace = _number(
                target.get("league_pace")
                if target.get("league_pace") is not None
                else league_pace,
                "league_pace",
            )
            if neutral_pace <= 0:
                raise ValueError
            pace_factor = _bounded_pace_factor(
                mean(
                    (
                        _number(team_pace, "team_pace"),
                        _number(opponent_pace, "opponent_pace"),
                    )
                )
                / neutral_pace
            )
            if pace_factor <= 0:
                raise ValueError
        except ValueError:
            pace_factor = None
            reasons.append("PACE_UNAVAILABLE")
    if target.get("pace_available") is False:
        pace_factor = None
        reasons.append("PACE_UNAVAILABLE")

    direct_defense = _category_value(
        target.get("defense_factor", target.get("defensive_factor")), market
    )
    if direct_defense is not None:
        try:
            defense_factor = _number(direct_defense, "defense_factor")
            if defense_factor <= 0:
                raise ValueError
        except ValueError:
            defense_factor = None
            reasons.append("DEFENSIVE_ALLOWANCE_UNAVAILABLE")
    allowance_available = target.get("defensive_allowance_available")
    if isinstance(allowance_available, Mapping):
        allowance_available = _category_value(allowance_available, market)
    if allowance_available is False and direct_defense is None:
        defense_factor = None
        reasons.append("DEFENSIVE_ALLOWANCE_UNAVAILABLE")
    elif direct_defense is None:
        allowance = _category_value(target.get("defensive_allowance"), market)
        league_allowance = _category_value(
            target.get("league_defensive_allowance"), market
        )
        try:
            if allowance is None or league_allowance is None:
                raise ValueError
            denominator = _number(league_allowance, "league_defensive_allowance")
            if denominator <= 0:
                raise ValueError
            defense_factor = _number(allowance, "defensive_allowance") / denominator
            if defense_factor <= 0:
                raise ValueError
        except ValueError:
            defense_factor = None
            reasons.append("DEFENSIVE_ALLOWANCE_UNAVAILABLE")

    direct_home = target.get("home_factor")
    if direct_home is not None:
        try:
            home_factor = _number(direct_home, "home_factor")
            if home_factor <= 0:
                raise ValueError
        except ValueError:
            home_factor = None
            reasons.append("HOME_AWAY_UNAVAILABLE")
    else:
        is_home = target.get("is_home")
        if is_home is None:
            home_team = target.get("home_team")
            team_id = player.get("team_id")
            if isinstance(home_team, Mapping) and team_id is not None:
                is_home = str(home_team.get("team_id")) == str(team_id)
        if is_home is None:
            home_factor = None
            reasons.append("HOME_AWAY_UNAVAILABLE")
        else:
            home_factor = 1.0
    if target.get("pace_stale"):
        pace_factor = None
        reasons.append("PACE_STALE")
    if target.get("defensive_allowance_stale"):
        defense_factor = None
        reasons.append("DEFENSIVE_ALLOWANCE_STALE")
    return pace_factor, home_factor, defense_factor, tuple(dict.fromkeys(reasons))


def _stat_thresholds(market: str) -> tuple[float, float, float] | None:
    return STAT_THRESHOLDS.get(_canonical_market(market))


def _tier_for(market: str, cushion: float) -> str | None:
    thresholds = _stat_thresholds(market)
    if thresholds is None:
        return None
    _, strong, top = thresholds
    if cushion > top or isclose(cushion, top, rel_tol=1e-12, abs_tol=1e-12):
        return "TOP PRIORITY"
    if cushion > strong or isclose(cushion, strong, rel_tol=1e-12, abs_tol=1e-12):
        return "STRONG LEAN"
    return None


def _probability_tier(probability: float, edge: float) -> str | None:
    if edge >= 0.06 and probability >= 0.58:
        return "TOP PRIORITY"
    if edge >= 0.03 and probability >= 0.55:
        return "STRONG LEAN"
    return None


def _offer_is_alternate(offer: Mapping[str, Any]) -> bool:
    market = _key(offer.get("market"))
    return bool(
        offer.get("is_alternate")
        or offer.get("alternate")
        or market.endswith("_alternate")
    )


def _blowout_quarter_discount(spread: float | None) -> float:
    if spread is None:
        return 0.0
    floor_value = tanh(-8.5 / 6.0)
    return 0.20 * (tanh((abs(spread) - 8.5) / 6.0) - floor_value) / (1 - floor_value)


def _credible_probability(probability: float, push: float, credibility: float) -> float:
    """Shrink sparse samples toward equal over/under chance, retaining pushes."""
    return credibility * probability + (1 - credibility) * (1 - push) / 2


def _recent_game_count(rows: Sequence[Mapping[str, Any]], target: Mapping[str, Any]) -> int:
    reference = str(target.get("game_date") or (rows[-1].get("game_date") if rows else ""))[:10]
    try:
        day = date.fromisoformat(reference)
        return sum(
            0 <= (day - date.fromisoformat(str(row.get("game_date", ""))[:10])).days <= 30
            and (_minutes_value(row) or 0) > 0
            for row in rows[-L10_GAMES:]
        )
    except ValueError:
        # Undated histories must not acquire recent-sample credibility.
        return 0


def _usage_percentage(player: Mapping[str, Any]) -> float | None:
    value = player.get("usage_percentage", player.get("usage_pct"))
    if value is None:
        usage_values = [
            float(stats[key])
            for row in _history_rows(player)
            if isinstance((stats := row.get("stats")), Mapping)
            for key in ("usage", "usage_percentage", "usage_pct", "usg_pct")
            if isinstance(stats.get(key), (int, float))
        ]
        value = mean(usage_values) if usage_values else None
    try:
        usage = _number(value, "usage_percentage")
    except ValueError:
        return None
    return usage * 100 if 0 < usage <= 1 else usage


def _out_usage_minutes_boost(player: Mapping[str, Any], target: Mapping[str, Any]) -> float:
    boost = 0.0
    for teammate in target.get("out_costars", ()):
        if not isinstance(teammate, Mapping) or not player.get("team_id"):
            continue
        if str(teammate.get("team_id")) != str(player["team_id"]):
            continue
        if str(teammate.get("player_id") or "") == str(player.get("player_id") or ""):
            continue
        minutes = [m for row in _history_rows(teammate) if (m := _minutes_value(row)) is not None and m > 0]
        mpg = mean(minutes) if minutes else 0.0
        usage = _usage_percentage(teammate) or 0.0
        if mpg >= 24 or usage >= 24:
            boost += 1.5 + min(3.0, max(0.0, mpg - 24, usage - 24) * 0.25)
    return min(4.5, boost)


def _out_costar_boost(player: Mapping[str, Any], target: Mapping[str, Any]) -> float:
    """Conservative heuristic for verified OUT teammates with established star roles."""
    count = 0
    for teammate in target.get("out_costars", ()):
        if not isinstance(teammate, Mapping) or teammate.get("season_history_complete") is not True:
            continue
        if not player.get("team_id") or str(teammate.get("team_id")) != str(player["team_id"]):
            continue
        if str(teammate.get("player_id") or "") == str(player.get("player_id") or ""):
            continue
        rows = _history_rows(teammate)
        minutes = [_minutes_value(row) for row in rows]
        pra = [_market_value(row.get("stats") or {}, "pra") for row in rows]
        if (
            len(rows) >= MIN_SEASON_GAMES
            and all(value is not None and value > 0 for value in minutes)
            and all(value is not None for value in pra)
            and mean(minutes) >= CORE_MIN_MPG
            and mean(pra) >= MIN_SEASON_PRA
        ):
            count += 1
    return min(0.09, 0.03 * count)


REDISTRIBUTION_CAP = 0.18
REDISTRIBUTION_MIN = 0.08
REDISTRIBUTION_MAX = 0.15
REDISTRIBUTION_MIN_MPG = 24.0
REDISTRIBUTION_TOP_STARTERS = 3
_REDISTRIBUTION_UNAVAILABLE = {"out", "ir", "doubtful"}


def _season_profile(record: Mapping[str, Any]) -> dict[str, float]:
    rows = _history_rows(record)
    profile: dict[str, float] = {}
    minutes = [m for row in rows if (m := _minutes_value(row)) is not None and m > 0]
    if minutes:
        profile["mpg"] = mean(minutes)
    for key, market in (("ppg", "points"), ("apg", "assists"), ("rpg", "rebounds")):
        values = [
            v for row in rows
            if isinstance(row.get("stats"), Mapping)
            and (v := _market_value(row["stats"], market)) is not None
        ]
        if values:
            profile[key] = mean(values)
    usage = _usage_percentage(record)
    if usage is not None:
        profile["usage"] = usage
    return profile


def _smooth_bump(value: float, floor: float, span: float) -> float:
    fraction = min(1.0, max(0.0, (value - floor) / span))
    return REDISTRIBUTION_MIN + (REDISTRIBUTION_MAX - REDISTRIBUTION_MIN) * fraction


def _star_out_redistribution(
    player: Mapping[str, Any], market: str, target: Mapping[str, Any],
    season_mpg: float | None,
) -> tuple[float, str | None]:
    """Usage/rebound bump for top active starters when primary teammates are confirmed OUT."""
    canonical = _canonical_market(market)
    if (
        canonical not in {"points", "assists", "pra", "rebounds"}
        or season_mpg is None or season_mpg < REDISTRIBUTION_MIN_MPG
        or not player.get("team_id")
    ):
        return 0.0, None
    team_id = str(player["team_id"])
    me = str(player.get("player_id") or "")
    usage_bumps: list[tuple[float, str]] = []
    reb_bumps: list[tuple[float, str]] = []
    for teammate in target.get("out_costars", ()):
        if not isinstance(teammate, Mapping) or str(teammate.get("team_id")) != team_id:
            continue
        if str(teammate.get("player_id") or "") == me:
            continue
        profile = _season_profile(teammate)
        name = str(teammate.get("player") or "").split()[-1:] or ["Teammate"]
        ppg, rpg = profile.get("ppg", 0.0), profile.get("rpg", 0.0)
        if ppg >= 20.0:
            usage_bumps.append((_smooth_bump(ppg, 20.0, 10.0), name[0]))
        if rpg >= 8.0:
            reb_bumps.append((_smooth_bump(rpg, 8.0, 4.0), name[0]))
    if not usage_bumps and not reb_bumps:
        return 0.0, None

    roster = []
    for record in target.get("team_roster", ()):
        if not isinstance(record, Mapping) or str(record.get("team_id")) != team_id:
            continue
        if _injury_status(record, target) in _REDISTRIBUTION_UNAVAILABLE:
            continue
        profile = _season_profile(record)
        if profile.get("mpg", 0.0) >= REDISTRIBUTION_MIN_MPG:
            roster.append((str(record.get("player_id") or ""), profile))
    rank_key = "rpg" if canonical == "rebounds" else "ppg"
    top = {
        pid for pid, _ in sorted(
            roster, key=lambda entry: entry[1].get(rank_key, 0.0), reverse=True
        )[:REDISTRIBUTION_TOP_STARTERS]
    }
    if me not in top:
        return 0.0, None
    bumps = reb_bumps if canonical == "rebounds" else usage_bumps
    if not bumps:
        return 0.0, None
    total = min(REDISTRIBUTION_CAP, sum(b for b, _ in bumps))
    label = "reb" if canonical == "rebounds" else "usage"
    names = ", ".join(dict.fromkeys(n for _, n in bumps))
    return total, f"{names} OUT (+{total * 100:.0f}% {label})"


def best_odds_offer(
    projection: PropProjection,
    offers: Iterable[Mapping[str, Any]],
    *,
    history_rows: Sequence[Mapping[str, Any]] = (),
    evaluate_unrestricted: bool = False,
) -> dict[str, Any] | None:
    """Choose a supported-book over with the largest probability edge."""
    if _stat_thresholds(projection.market) is None or projection.projected_value is None:
        return None
    candidates: list[tuple[float, float, dict[str, Any]]] = []
    for offer in offers:
        if _game_locked(
            offer.get("game_status", projection.game_status),
            offer.get("locked", False),
        ):
            continue
        if str(offer.get("bookmaker", "")).casefold() not in {"fanduel", "draftkings"}:
            continue
        if str(offer.get("side", "")).casefold() != "over":
            continue
        if _canonical_market(offer.get("market")) != _canonical_market(projection.market):
            continue
        offer_player_id = offer.get("player_id")
        offer_player = offer.get("player")
        if offer_player_id and projection.player_id:
            if str(offer_player_id) != projection.player_id:
                if (
                    not offer_player
                    or _normalized_name(offer_player)
                    != _normalized_name(projection.player)
                ):
                    continue
        if not offer_player_id and not _normalized_name(offer_player):
            continue
        if (
            offer_player
            and projection.player
            and _normalized_name(offer_player)
            != _normalized_name(projection.player)
        ):
            continue
        if projection.game_id and offer.get("game_id"):
            if str(offer["game_id"]) != projection.game_id:
                continue
        try:
            line = _number(offer.get("line"), "offer line")
            odds = _number(offer.get("odds"), "offer odds")
        except ValueError:
            continue
        if odds == 0:
            continue
        is_alternate = _offer_is_alternate(offer)
        outside_legacy_prices = odds < STRAIGHT_MAX_NEGATIVE_ODDS and (
            not is_alternate or odds < PARLAY_ONLY_ALT_MIN_ODDS
        )
        if outside_legacy_prices and not evaluate_unrestricted:
            continue
        projected_value = projection.projected_value
        cushion = projected_value - line
        probability = _probability_over(
            (),
            line,
            projected_value,
            projection.standard_deviation,
        )
        push_probability = _probability_push(line, projected_value, projection.standard_deviation)
        probability = _credible_probability(probability, push_probability, projection.sample_credibility)
        implied = abs(odds) / (abs(odds) + 100) if odds < 0 else 100 / (odds + 100)
        edge = probability - implied
        parlay_only = is_alternate and odds < STRAIGHT_MAX_NEGATIVE_ODDS
        tier = _probability_tier(probability, edge)
        if parlay_only:
            tier = "PARLAY_ONLY" if probability >= PARLAY_ONLY_MIN_HIT_ESTIMATE else None
        if outside_legacy_prices:
            tier = None
        raw_unit_edge = calculate_raw_unit_edge(probability, odds, push_probability)
        selected = dict(offer)
        selected.update(
            line=line,
            odds=odds,
            side="over",
            tier=tier,
            cushion=cushion,
            line_edge=cushion,
            projected_value=projected_value,
            probability_over=probability,
            probability_push=push_probability,
            raw_unit_edge=raw_unit_edge,
            edge=edge,
            parlay_only=parlay_only,
        )
        candidates.append((edge, probability, selected))
    if not candidates:
        return None
    return max(candidates, key=lambda item: (item[0], item[1]))[2]


def project_player_prop(
    player: Mapping[str, Any],
    market: str,
    history: Sequence[Mapping[str, Any]] | Mapping[str, Any],
    target: Mapping[str, Any],
    *,
    line: float,
    odds_offers: Iterable[Mapping[str, Any]] = (),
    min_minutes: float = MIN_SEASON_MINUTES,
    league_pace: float | None = None,
    evaluate_unrestricted: bool = False,
) -> PropProjection:
    """Project and qualify an offered prop from multi-horizon per-minute rates."""
    initial_line = _number(line, "line")
    season_rows = _history_rows(history)
    values_and_rows: list[tuple[Mapping[str, Any], float, float | None]] = []
    for row in season_rows:
        stats = row.get("stats")
        if not isinstance(stats, Mapping):
            continue
        value = _market_value(stats, market)
        if value is not None:
            values_and_rows.append((row, value, _minutes_value(row)))

    values = [entry[1] for entry in values_and_rows]
    recent_rows = _recent_rows(history, season_rows)
    recent_values = []
    recent_minutes = []
    for row in recent_rows:
        stats = row.get("stats")
        if isinstance(stats, Mapping):
            recent_value = _market_value(stats, market)
            if recent_value is not None:
                recent_values.append(recent_value)
        row_minutes = _minutes_value(row)
        if row_minutes is not None:
            recent_minutes.append(row_minutes)
    if len(recent_values) != len(recent_rows):
        recent_values = []
    season_average = mean(values) if values else None
    recent_average = mean(recent_values) if recent_values else None
    def rate(rows: Sequence[Mapping[str, Any]]) -> float | None:
        pairs = [
            (_market_value(row.get("stats") or {}, market), _minutes_value(row))
            for row in rows
        ]
        if not pairs or any(value is None or minutes is None or minutes <= 0 for value, minutes in pairs):
            return None
        return sum(value for value, _ in pairs) / sum(minutes for _, minutes in pairs)

    season_rate = rate(season_rows)
    l10_rate = rate(season_rows[-10:])
    recent_rate = rate(recent_rows)
    baseline = (
        0.40 * season_rate + 0.35 * l10_rate + 0.25 * recent_rate
        if season_rate is not None and l10_rate is not None and recent_rate is not None
        else None
    )

    season_minutes = [
        row_minutes
        for row in season_rows
        if (row_minutes := _minutes_value(row)) is not None and row_minutes > 0
    ]
    season_mpg = mean(season_minutes) if season_minutes else None
    season_pra_values = [
        _market_value(row.get("stats") or {}, "pra") for row in season_rows
    ]
    season_pra = (
        mean(season_pra_values)
        if season_pra_values and all(value is not None for value in season_pra_values)
        else None
    )
    three_attempts, three_percentage = _three_point_profile(season_rows)
    l10_three_attempts, _ = _three_point_profile(season_rows[-L10_GAMES:])
    recent_games = _recent_game_count(season_rows, target)
    sample_credibility = min(1.0, recent_games / 6.0)
    primary_star = (
        season_mpg is not None and season_mpg >= CORE_MIN_MPG
        and len(season_minutes) >= MIN_SEASON_GAMES
        and season_pra is not None and season_pra >= MIN_SEASON_PRA
    )
    last10_minutes = [_minutes_value(row) for row in season_rows[-10:]]
    projected_minutes = None
    if season_mpg is not None and recent_rows and len(recent_minutes) == len(recent_rows) and all(
        value is not None and value > 0 for value in last10_minutes
    ):
        projected_minutes = 0.5 * mean(recent_minutes) + 0.3 * mean(last10_minutes) + 0.2 * season_mpg

    pace_factor, home_factor, defense_factor, matchup_reasons = _matchup_factors(
        player, target, market, league_pace
    )
    spread = _optional_number(target, "point_spread")
    quarter_discount = _blowout_quarter_discount(spread)
    usage_minutes_boost = _out_usage_minutes_boost(player, target)
    direct_usage_spike = usage_minutes_boost > 0
    injury_boost = usage_minutes_boost * 0.02
    redistribution_boost, redistribution_tag = _star_out_redistribution(
        player, market, target, season_mpg
    )
    if projected_minutes is not None:
        projected_minutes = max(0.0, projected_minutes + usage_minutes_boost) * (1 - quarter_discount)
    deviation = stdev(values) if len(values) > 1 else 0.0
    status = _injury_status(player, target)
    game_status = target.get("game_status")
    locked = _game_locked(game_status)
    history_days_rest = _days_rest(season_rows, target)
    days_rest = target.get("days_rest")
    if days_rest is None:
        days_rest = history_days_rest
    try:
        days_rest = int(days_rest) if days_rest is not None else None
    except (TypeError, ValueError):
        days_rest = history_days_rest
    opponent_days_rest = target.get("opponent_days_rest")
    try:
        opponent_days_rest = (
            int(opponent_days_rest) if opponent_days_rest is not None else None
        )
    except (TypeError, ValueError):
        opponent_days_rest = None
    last_game_minutes = _minutes_value(season_rows[-1]) if season_rows else None
    age = _optional_number(player, "age")
    heavy_or_veteran = (
        (season_mpg is not None and season_mpg >= 33.5)
        or (age is not None and age >= 30)
    )
    rest_tag = None
    rest_factor = 1.0
    shooting_fatigue_factor = 1.0
    if days_rest == 0 and target.get("is_home") is False:
        rest_tag = "Road B2B"
        rest_factor = 1.0 - (0.045 if heavy_or_veteran else 0.025)
        if _canonical_market(market) in {"points", "threes"}:
            shooting_fatigue_factor = 0.985
    elif days_rest == 0 and target.get("is_home") is True:
        rest_tag = "Home B2B"
        rest_factor = 1.0 - (0.025 if heavy_or_veteran else 0.01)
    elif (
        days_rest is not None and days_rest >= 1
        and opponent_days_rest == 0 and target.get("is_home") is True
    ):
        rest_tag = "vs Opp Road B2B"
        rest_factor = 1.02
    if projected_minutes is not None:
        rest_minutes_discount = (
            1.2 if rest_tag == "Road B2B" else 0.6 if rest_tag == "Home B2B" else 0.0
        )
        projected_minutes = max(0.0, projected_minutes - rest_minutes_discount)
    projection_value = (
        baseline * projected_minutes * (1 + injury_boost) * (1 + redistribution_boost) * pace_factor * defense_factor
        * rest_factor * shooting_fatigue_factor
        if baseline is not None and projected_minutes is not None
        and pace_factor is not None and defense_factor is not None
        else None
    )

    reasons = list(matchup_reasons)
    if not values:
        reasons.append("PLAYER_STATS_UNAVAILABLE")
    if recent_rows and not recent_values:
        reasons.append("RECENT_STATS_INCOMPLETE")
    if target.get("player_stats_stale") or player.get("stats_stale"):
        projection_value = None
        reasons.append("PLAYER_STATS_STALE")
    if season_mpg is None:
        reasons.append("MINUTES_UNAVAILABLE")
    if status in {"out", "ir", "doubtful"}:
        reasons.append("INJURY_OUT")
    if locked:
        reasons.append("GAME_LOCK")
    if baseline is None or projected_minutes is None:
        reasons.append("RATE_OR_MINUTES_UNAVAILABLE")
    if len(values) < 2:
        reasons.append("VARIANCE_UNAVAILABLE")

    stat_limits = _stat_thresholds(market)
    if stat_limits is None:
        reasons.append("UNSUPPORTED_MARKET")

    preliminary_projection = projection_value
    if preliminary_projection is not None:
        # Dedicated tickets recheck hit chance after selecting the actual offer.
        probability = (
            _probability_over(values, initial_line, preliminary_projection)
            if values
            else 0.0
        )
    else:
        probability = 0.0
    preliminary_push = (
        _probability_push(initial_line, preliminary_projection, deviation)
        if preliminary_projection is not None else 0.0
    )
    preliminary = PropProjection(
        player=str(player.get("player") or player.get("name") or ""),
        market=_canonical_market(market),
        line=initial_line,
        projected_value=preliminary_projection,
        standard_deviation=deviation,
        probability_over=probability,
        probability_under=1.0 - probability - preliminary_push,
        probability_push=preliminary_push,
        sample_size=len(values),
        player_id=(
            str(player.get("player_id")) if player.get("player_id") is not None else None
        ),
        team_id=str(player.get("team_id")) if player.get("team_id") is not None else None,
        team=str(player.get("team") or player.get("team_abbreviation") or "") or None,
        game_id=(
            str(target.get("game_id")) if target.get("game_id") is not None else None
        ),
        game_status=game_status,
        locked=locked,
        season_average=season_average,
        recent_average=recent_average,
        season_minutes=season_mpg,
        projected_minutes=projected_minutes,
        pace_factor=pace_factor,
        home_factor=home_factor,
        defense_factor=defense_factor,
        injury_status=status,
        reasons=tuple(dict.fromkeys(reasons)),
        primary_star=primary_star,
        season_games=len(season_minutes),
        season_pra=season_pra,
        season_three_pa_per_game=three_attempts,
        season_three_pct=three_percentage,
        l10_three_pa_per_game=l10_three_attempts,
        l5_minutes=mean(recent_minutes) if recent_minutes and len(recent_minutes) == len(recent_rows) else None,
        l10_minutes=mean(last10_minutes) if last10_minutes and all(value is not None for value in last10_minutes) else None,
        recent_games=recent_games,
        sample_credibility=sample_credibility,
        point_spread=spread,
        blowout_quarter_discount=quarter_discount,
        injury_boost=injury_boost,
        direct_usage_spike=direct_usage_spike,
        usage_minutes_boost=usage_minutes_boost,
        redistribution_boost=redistribution_boost,
        redistribution_tag=redistribution_tag,
        team_total_proxy=target.get("team_total_proxy"),
        opponent_total_proxy=target.get("opponent_total_proxy"),
        league_team_total=target.get("league_team_total"),
        days_rest=days_rest,
        opponent_days_rest=opponent_days_rest,
        rest_tag=rest_tag,
        last_game_minutes=last_game_minutes,
        usage_percentage=_usage_percentage(player),
    )
    offer = best_odds_offer(
        preliminary, odds_offers, history_rows=season_rows,
        evaluate_unrestricted=evaluate_unrestricted,
    ) if projection_value is not None else None
    if offer is None:
        reasons.append("ODDS_UNAVAILABLE")

    selected_line = _number(offer["line"], "offer line") if offer else initial_line
    hit_rate = _l10_hit_rate(season_rows, market, selected_line)
    l10_metrics = _l10_metrics(season_rows, market, selected_line)
    l10_hits = l10_metrics[1] if l10_metrics else None
    l10_margin = l10_metrics[2] if l10_metrics else None
    if projection_value is not None:
        projection_value = (
            _number(offer["projected_value"], "projected_value")
            if offer else preliminary.projected_value
        )
        probability = _probability_over(values, selected_line, projection_value) if values else 0.0
    final_push = (
        _probability_push(selected_line, projection_value, deviation)
        if projection_value is not None else 0.0
    )
    if projection_value is not None:
        probability = _credible_probability(probability, final_push, sample_credibility)
    cushion = (
        projection_value - selected_line if projection_value is not None else None
    )
    matchup_factor = pace_factor * defense_factor if pace_factor is not None and defense_factor is not None else None
    base_probability = (
        _probability_over(values, selected_line, projection_value / matchup_factor)
        if projection_value is not None and matchup_factor and values else None
    )
    if base_probability is not None:
        base_push = _probability_push(selected_line, projection_value / matchup_factor, deviation)
        base_probability = _credible_probability(base_probability, base_push, sample_credibility)
    final_probability = _number(offer["probability_over"], "probability_over") if offer else probability
    tier = offer["tier"] if offer else None
    raw_unit_edge = (
        _number(offer["raw_unit_edge"], "raw_unit_edge") if offer else None
    )
    if offer is not None and tier is None:
        reasons.append("EDGE_OR_WIN_PROBABILITY_BELOW_THRESHOLD")
    eligible = (
        offer is not None
        and tier in {"TOP PRIORITY", "STRONG LEAN", "PARLAY_ONLY"}
        and not reasons
    )
    if not eligible and offer is not None and reasons:
        tier = None
    return PropProjection(
        **{
            **preliminary.__dict__,
            "line": selected_line,
            "projected_value": projection_value,
            "probability_over": (
                _number(offer["probability_over"], "probability_over")
                if offer
                else probability
            ),
            "probability_under": (
                1.0 - _number(offer["probability_over"], "probability_over")
                - _number(offer["probability_push"], "probability_push")
                if offer
                else 1.0 - probability - final_push
            ),
            "probability_push": _number(offer["probability_push"], "probability_push") if offer else final_push,
            "edge": offer["edge"] if offer else None,
            "odds": _number(offer["odds"], "odds") if offer else None,
            "line_edge": cushion,
            "raw_unit_edge": raw_unit_edge,
            "bookmaker": str(offer.get("bookmaker")) if offer else None,
            "tier": tier,
            "eligible": eligible,
            "reasons": tuple(dict.fromkeys(reasons)),
            "best_offer": offer,
            "l10_hit_rate": hit_rate,
            "l10_hits": l10_hits,
            "l10_margin": l10_margin,
            "parlay_only": bool(offer and offer.get("parlay_only")),
            "base_probability": base_probability,
            "matchup_delta": final_probability - base_probability if base_probability is not None else None,
        }
    )


def _three_point_profile(
    rows: Sequence[Mapping[str, Any]],
) -> tuple[float | None, float | None]:
    if not rows:
        return None, None
    attempts: list[float] = []
    makes: list[float] = []
    for row in rows:
        stats = row.get("stats")
        if not isinstance(stats, Mapping):
            return None, None
        made = _market_value(stats, "threes")
        raw_attempts = next(
            (
                stats[key] for key in (
                    "3pt_attempted", "three_point_field_goals_attempted",
                    "three_pointers_attempted", "3pta",
                ) if key in stats
            ),
            None,
        )
        try:
            attempts_value = _number(raw_attempts, "three-point attempts")
        except ValueError:
            return None, None
        if made is None or attempts_value < 0 or made < 0 or made > attempts_value:
            return None, None
        makes.append(made)
        attempts.append(attempts_value)
    total_attempts = sum(attempts)
    if total_attempts <= 0:
        return 0.0, None
    return total_attempts / len(rows), 100 * sum(makes) / total_attempts


def project_prop(
    history: Iterable[float],
    line: float,
    *,
    player: str = "",
    market: str = "",
    recent_window: int = RECENT_GAMES,
    recent_weight: float = RECENT_WEIGHT,
    implied_probability: float | None = None,
    odds: float | None = None,
    side: str | None = "over",
    player_id: str | None = None,
    game_id: str | None = None,
    game_status: str | None = None,
    locked: bool = False,
) -> PropProjection:
    """Compatibility helper for a pre-extracted history series."""
    values = tuple(_number(value, "history value") for value in history)
    if not values:
        raise ValueError("history must contain at least one value")
    if recent_window < 1:
        raise ValueError("recent_window must be at least 1")
    if side is not None and side.lower() != "over":
        raise ValueError("NBA prop picks are over-only")
    weight = _number(recent_weight, "recent_weight")
    if not 0 <= weight <= 1:
        raise ValueError("recent_weight must be between 0 and 1")
    prop_line = _number(line, "line")
    season_average = mean(values)
    recent_average = mean(values[-recent_window:])
    projected = (1 - weight) * season_average + weight * recent_average
    probability = _probability_over(values, prop_line, projected)
    push_probability = _probability_push(
        prop_line, projected, stdev(values) if len(values) > 1 else 0.0
    )
    raw_edge = (
        calculate_raw_unit_edge(probability, odds, push_probability) if odds is not None else None
    )
    if odds is None and implied_probability is not None:
        raw_edge = probability - _number(implied_probability, "implied_probability")
    is_locked = bool(locked) or _game_locked(game_status)
    reasons = ("GAME_LOCK",) if is_locked else ()
    return PropProjection(
        player=player,
        market=_canonical_market(market),
        line=prop_line,
        projected_value=projected,
        standard_deviation=stdev(values) if len(values) > 1 else 0.0,
        probability_over=probability,
        probability_under=1.0 - probability - push_probability,
        probability_push=push_probability,
        sample_size=len(values),
        edge=raw_edge,
        odds=_number(odds, "odds") if odds is not None else None,
        side="over",
        player_id=player_id,
        game_id=game_id,
        game_status=game_status,
        locked=is_locked,
        season_average=season_average,
        recent_average=recent_average,
        line_edge=projected - prop_line,
        raw_unit_edge=raw_edge if odds is not None else None,
        eligible=not is_locked,
        reasons=reasons,
    )


def apply_guardrails(
    projection: PropProjection,
) -> GuardrailResult:
    """Recheck availability and the projection's qualification."""
    reasons = list(projection.reasons)
    if projection.locked or _game_locked(projection.game_status):
        reasons.append("GAME_LOCK")
    if projection.sample_size == 0:
        reasons.append("PLAYER_STATS_UNAVAILABLE")
    if projection.season_minutes is None:
        reasons.append("MINUTES_UNAVAILABLE")
    if _key(projection.injury_status) in {"out", "ir", "doubtful"}:
        reasons.append("INJURY_OUT")
    deduped = tuple(dict.fromkeys(reasons))
    return GuardrailResult(projection, projection.eligible and not deduped, deduped)


def _value(leg: Any, key: str, default: Any = None) -> Any:
    if isinstance(leg, Mapping):
        return leg.get(key, default)
    return getattr(leg, key, default)


def _normalized_name(value: Any) -> str:
    ascii_name = (
        unicodedata.normalize("NFKD", str(value or ""))
        .encode("ascii", "ignore")
        .decode("ascii")
        .casefold()
    )
    return re.sub(r"[^a-z0-9]", "", ascii_name)


def _player_identity(leg: Any) -> str:
    name = _normalized_name(_value(leg, "player"))
    if name:
        return f"name:{name}"
    player_id = _value(leg, "player_id")
    if player_id is not None and str(player_id).strip():
        return f"id:{str(player_id).strip().casefold()}"
    return ""


def _tier_rank(leg: Any) -> int:
    return 2 if _value(leg, "tier") == "TOP PRIORITY" else 1


def _team_identity(leg: Any) -> str:
    team_id = _value(leg, "team_id")
    team = team_id if team_id is not None and str(team_id).strip() else _value(leg, "team")
    return _normalized_name(team)


def _cushion(leg: Any) -> float:
    value = _value(leg, "cushion")
    if value is None:
        value = _value(leg, "line_edge")
    if value is None:
        return float("-inf")
    try:
        return _number(value, "cushion")
    except ValueError:
        return float("-inf")


def _raw_edge(leg: Any) -> float:
    edge = _value(leg, "raw_unit_edge")
    if edge is None:
        edge = _value(leg, "edge")
    try:
        return _number(edge, "raw_unit_edge") if edge is not None else 0.0
    except ValueError:
        return 0.0


def _eligible_leg(leg: Any) -> bool:
    return (
        bool(_value(leg, "eligible", True))
        and _key(_value(leg, "injury_status")) not in {"out", "ir", "doubtful"}
        and _value(leg, "side", "over") == "over"
        and not bool(_value(leg, "locked", False))
        and not _game_locked(_value(leg, "game_status"))
        and _value(leg, "tier") in {"TOP PRIORITY", "STRONG LEAN", "PARLAY_ONLY"}
        and bool(_player_identity(leg))
        and bool(_team_identity(leg))
    )


def _optional_number(leg: Any, key: str) -> float | None:
    value = _value(leg, key)
    try:
        return _number(value, key) if value is not None else None
    except ValueError:
        return None


def zero_overlap_eligible(leg: Any) -> bool:
    """Allow qualified plays with a valid offered price."""
    probability = _optional_number(leg, "probability_over")
    odds = _optional_number(leg, "odds")
    parlay_only = bool(_value(leg, "parlay_only")) or _value(leg, "tier") == "PARLAY_ONLY"
    offer = _value(leg, "best_offer")
    is_alternate = bool(_value(leg, "is_alternate", False)) or (
        isinstance(offer, Mapping) and _offer_is_alternate(offer)
    )
    if parlay_only:
        price_allowed = (
            odds is not None
            and is_alternate
            and PARLAY_ONLY_ALT_MIN_ODDS <= odds < STRAIGHT_MAX_NEGATIVE_ODDS
        )
    else:
        price_allowed = odds is not None and odds >= STRAIGHT_MAX_NEGATIVE_ODDS
    return (
        _eligible_leg(leg)
        and probability is not None and 0 <= probability <= 1
        and odds is not None and odds != 0 and price_allowed
        and _optional_number(leg, "line") is not None
    )


def zero_overlap_rank(leg: Any) -> float:
    """Combine hit chance, unitless cushion, and conservative environment proxies."""
    probability = _optional_number(leg, "probability_over") or 0
    line = _optional_number(leg, "line") or 1
    pace = _optional_number(leg, "pace_factor") or 1
    total = _optional_number(leg, "team_total_proxy")
    opponent = _optional_number(leg, "opponent_total_proxy")
    league = _optional_number(leg, "league_team_total")
    primary = bool(_value(leg, "primary_star", False))
    shootout = pace > 1 and total is not None and league is not None and total > league
    bonus = 0.06 if primary and shootout else 0
    environment = 0.2 * (pace - 1)
    if total is not None and league is not None and league > 0:
        environment += 0.1 * (total / league - 1)
    blowout = total is not None and opponent is not None and abs(total - opponent) >= 12
    penalty = (0.03 if primary else 0.10) if blowout else 0
    preferred_star_market = (
        bool(_value(leg, "primary_star", False))
        and _canonical_market(_value(leg, "market")) in PRIORITY_MARKETS
    )
    return (
        probability + 0.1 * min(1, _cushion(leg) / max(1, line))
        + environment + bonus + (0.08 if preferred_star_market else 0)
        - penalty
    )


def _unavailable_for_core(leg: Any) -> bool:
    return _key(_value(leg, "injury_status") or "available") in {"out", "ir", "doubtful", "questionable"}


def _back_to_back(leg: Any) -> bool:
    return _optional_number(leg, "days_rest") == 0


def _b2b_alpha(leg: Any, hit_rate: float | None) -> bool:
    mpg = _optional_number(leg, "season_minutes")
    if mpg is None:
        mpg = _optional_number(leg, "projected_minutes")
    return (
        _back_to_back(leg)
        and _key(_value(leg, "injury_status")) in {"active", "available"}
        and mpg is not None and mpg >= B2B_ALPHA_MIN_MPG
        and hit_rate is not None and B2B_ALPHA_MIN_L10_HIT_RATE <= hit_rate <= 1
    )


def _adjust_b2b_projection(projection: PropProjection, hit_rate: float | None) -> float:
    assert projection.projected_value is not None
    minutes = _optional_number(projection, "last_game_minutes")
    if _b2b_alpha(projection, hit_rate) and minutes is not None and minutes >= B2B_HEAVY_MINUTES:
        return projection.projected_value * B2B_HEAVY_PROJECTION_FACTOR
    return projection.projected_value


def solid_core_eligible(leg: Any) -> bool:
    """Allow any qualified play as a ticket candidate."""
    return zero_overlap_eligible(leg)


def core_exclusion_reasons(leg: Any) -> tuple[str, ...]:
    """Explain ring-only gates without hiding an eligible individual play."""
    reasons = []
    if (_optional_number(leg, "probability_over") or 0) < CORE_MIN_HIT_ESTIMATE:
        reasons.append("CORE_HIT_ESTIMATE_BELOW_68_PERCENT")
    if (_optional_number(leg, "l10_hit_rate") or 0) < CORE_MIN_L10_HIT_RATE:
        reasons.append("CORE_L10_HIT_RATE_BELOW_80_PERCENT_OR_UNAVAILABLE")
    if _unavailable_for_core(leg):
        reasons.append("CORE_INJURY_STATUS")
    rest = _optional_number(leg, "days_rest")
    if not (rest is not None and rest >= CORE_MIN_REST_DAYS or _b2b_alpha(
        leg, _optional_number(leg, "l10_hit_rate")
    )):
        reasons.append("CORE_REST_OR_CONFIRMED_B2B_ALPHA_REQUIRED")
    if (_optional_number(leg, "season_minutes") or 0) < CORE_MIN_MPG:
        reasons.append("CORE_SEASON_MPG_BELOW_28")
    return tuple(reasons or ("CORE_ROLE_OR_MARKET_GATE",))


def _player_keys(leg: Any) -> frozenset[str]:
    keys = set()
    name = _normalized_name(_value(leg, "player"))
    player_id = _value(leg, "player_id")
    if name:
        keys.add(f"name:{name}")
    if player_id is not None and str(player_id).strip():
        keys.add(f"id:{str(player_id).strip().casefold()}")
    return frozenset(keys)


def _chronological_key(leg: Any) -> tuple[float, str]:
    raw = _value(leg, "game_time") or _value(leg, "start_et")
    try:
        parsed = datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return parsed.astimezone(timezone.utc).timestamp(), _player_identity(leg)
    except (TypeError, ValueError, OverflowError):
        return float("inf"), _player_identity(leg)


def _combined_american_odds(legs: Sequence[Any]) -> float | None:
    decimal_odds: list[float] = []
    for leg in legs:
        odds = _optional_number(leg, "odds")
        if odds is None or odds == 0:
            return None
        decimal_odds.append(1 + 100 / abs(odds) if odds < 0 else 1 + odds / 100)
    combined_decimal = prod(decimal_odds)
    if combined_decimal >= 2:
        return 100 * (combined_decimal - 1)
    return -100 / (combined_decimal - 1)


def build_zero_overlap_tickets(legs: Sequence[Any]) -> tuple[ParlayTicket, ...]:
    """Build one 2-3-leg ring with unique players and qualifying combined odds."""
    ranked = sorted(
        (leg for leg in legs if solid_core_eligible(leg)),
        key=lambda leg: (-zero_overlap_rank(leg), -_tier_rank(leg), _player_identity(leg)),
    )
    best: tuple[tuple[float, float, int], tuple[Any, ...], float] | None = None
    for size in (2, 3):
        for selected in combinations(ranked, size):
            teams = [_team_identity(leg) for leg in selected]
            if (
                any(
                    _player_keys(first) & _player_keys(second)
                    for first, second in combinations(selected, 2)
                )
                or any(not team for team in teams)
                or len(set(teams)) != len(teams)
            ):
                continue
            combined_odds = _combined_american_odds(selected)
            if combined_odds is None or not CORE_MIN_COMBINED_ODDS <= combined_odds <= CORE_MAX_COMBINED_ODDS:
                continue
            probabilities = [
                _optional_number(leg, "probability_over") or 0 for leg in selected
            ]
            score = (
                prod(probabilities),
                sum(zero_overlap_rank(leg) for leg in selected),
                size,
            )
            if best is None or score > best[0]:
                best = (score, selected, combined_odds)
    if best is None:
        return ()
    _, selected, combined_odds = best
    return (
        ParlayTicket(
            1,
            tuple(sorted(selected, key=_chronological_key)),
            len(selected),
            sum(_raw_edge(leg) for leg in selected),
            SOLID_CORE_NAME,
            5.00,
            combined_odds,
        ),
    )


def build_parlay_tickets(
    legs: Sequence[Any],
    *,
    tickets: int = MAX_PARLAY_TICKETS,
    min_size: int = MIN_PARLAY_SIZE,
    max_size: int = MAX_PARLAY_SIZE,
    max_players_per_team: int = MAX_PLAYERS_PER_TEAM,
) -> tuple[ParlayTicket, ...]:
    """Build disjoint adaptive tickets, honoring priority and team limits."""
    if min_size < 1 or max_size < min_size:
        raise ValueError("parlay sizes must satisfy 1 <= min_size <= max_size")
    if max_players_per_team < 1:
        raise ValueError("max_players_per_team must be at least 1")
    ticket_count = min(MAX_PARLAY_TICKETS, max(0, int(tickets)))
    size_limit = min(MAX_PARLAY_SIZE, max_size)
    min_size = max(MIN_PARLAY_SIZE, min_size)
    max_players_per_team = min(MAX_PLAYERS_PER_TEAM, max_players_per_team)

    best_by_player: dict[str, tuple[int, Any]] = {}
    for index, leg in enumerate(legs):
        if (
            not _eligible_leg(leg)
            or _canonical_market(_value(leg, "market")) == "points"
        ):
            continue
        identity = _player_identity(leg)
        current = best_by_player.get(identity)
        if current is None or (
            _tier_rank(leg), _cushion(leg), _raw_edge(leg)
        ) > (
            _tier_rank(current[1]), _cushion(current[1]), _raw_edge(current[1])
        ):
            best_by_player[identity] = (index, leg)
    ranked = sorted(
        best_by_player.values(),
        key=lambda item: (
            -_tier_rank(item[1]),
            -_cushion(item[1]),
            -_raw_edge(item[1]),
            item[0],
        ),
    )

    output: list[ParlayTicket] = []
    used_players: set[str] = set()
    for _ in range(ticket_count):
        remaining = [
            leg for _, leg in ranked
            if _player_identity(leg) not in used_players
        ]
        top = [leg for leg in remaining if _value(leg, "tier") == "TOP PRIORITY"]
        strong = [leg for leg in remaining if _value(leg, "tier") == "STRONG LEAN"]

        def fit_team_limit(candidates: Sequence[Any]) -> list[Any]:
            selected: list[Any] = []
            selected_player_keys: set[str] = set()
            counts: dict[str, int] = {}
            for candidate in candidates:
                team = _team_identity(candidate)
                player_keys = _player_keys(candidate)
                if (
                    not team
                    or not player_keys
                    or player_keys & used_players
                    or player_keys & selected_player_keys
                ):
                    continue
                if counts.get(team, 0) >= max_players_per_team:
                    continue
                selected.append(candidate)
                selected_player_keys.update(player_keys)
                counts[team] = counts.get(team, 0) + 1
                if len(selected) >= size_limit:
                    break
            return selected

        selected = fit_team_limit(top)
        if len(top) < min_size:
            selected = fit_team_limit([*top, *strong])
        if len(selected) < min_size:
            break
        output.append(
            ParlayTicket(
                ticket_number=len(output) + 1,
                legs=tuple(sorted(selected, key=_chronological_key)),
                size=len(selected),
                combined_raw_unit_edge=sum(_raw_edge(leg) for leg in selected),
            )
        )
        used_players.update(key for leg in selected for key in _player_keys(leg))
    return tuple(output)


def select_zero_overlap_parlay(
    legs: Sequence[Any],
    requested_size: int | None = None,
    *,
    min_size: int = MIN_PARLAY_SIZE,
    max_size: int = MAX_PARLAY_SIZE,
    player_key: str = "player",
) -> ParlayResult:
    """Compatibility wrapper producing at most one qualifying ticket."""
    del player_key
    size = min(MAX_PARLAY_SIZE, requested_size or max_size)
    selected = build_parlay_tickets(
        legs,
        tickets=1,
        min_size=min_size,
        max_size=size,
    )
    available = len(
        {
            _player_identity(leg)
            for leg in legs
            if _eligible_leg(leg)
        }
    )
    if not selected:
        return ParlayResult(
            (),
            min(size, available),
            available,
            False,
            "INSUFFICIENT_QUALIFYING_LEGS",
        )
    ticket = selected[0]
    return ParlayResult(ticket.legs, ticket.size, available, True)


__all__ = [
    "ALT_MAX_NEGATIVE_ODDS",
    "DEFAULT_HOME_FACTOR",
    "MAIN_MAX_NEGATIVE_ODDS",
    "MAX_PARLAY_SIZE",
    "MAX_PARLAY_TICKETS",
    "MAX_PLAYERS_PER_TEAM",
    "MAX_PACE_FACTOR",
    "MIN_PARLAY_SIZE",
    "MIN_PACE_FACTOR",
    "MIN_SEASON_MINUTES",
    "RECENT_GAMES",
    "RECENT_WEIGHT",
    "SEASON_WEIGHT",
    "STAT_THRESHOLDS",
    "GuardrailResult",
    "ParlayResult",
    "ParlayTicket",
    "PropProjection",
    "apply_guardrails",
    "best_odds_offer",
    "build_parlay_tickets",
    "calculate_raw_unit_edge",
    "project_player_prop",
    "project_prop",
    "select_zero_overlap_parlay",
]
