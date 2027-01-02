"""Production entrypoint for collecting, projecting, and reporting NBA props."""

from __future__ import annotations

import csv
import json
import os
import sys
import unicodedata
from collections import defaultdict
from dataclasses import asdict
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any, Mapping
from urllib.parse import urlsplit, urlunsplit
from zoneinfo import ZoneInfo

import nba_data
import nba_projection
import nba_reporting


ROOT = Path(__file__).resolve().parent.parent
LOG_PATH = ROOT / "results" / "history_log.csv"
LEGACY_LOG_PATH = ROOT / "data" / "daily_props_log.csv"
REPORT_PATH = ROOT / "results" / "README.md"
FULL_AUDIT_PATH = ROOT / "results" / "full_audit.md"
DAILY_SLATE_PATH = ROOT / "results" / "daily_slate.json"
EASTERN = ZoneInfo("America/New_York")
MARKETS = {
    "player_points": "player_points",
    "player_rebounds": "player_rebounds",
    "player_assists": "player_assists",
    "player_threes": "player_threes",
    "player_points_rebounds_assists": "player_pra",
    "player_points_alternate": "player_points",
    "player_rebounds_alternate": "player_rebounds",
    "player_assists_alternate": "player_assists",
    "player_threes_alternate": "player_threes",
    "player_points_rebounds_assists_alternate": "player_pra",
}


class PipelineError(Exception):
    """A required provider response or persisted input is unavailable."""


def _name(value: Any) -> str:
    value = unicodedata.normalize("NFKD", str(value or "")).casefold()
    return "".join(char for char in value if char.isalnum())


def _instant(value: Any) -> datetime | None:
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except (ValueError, TypeError):
        return None
    return parsed.astimezone(timezone.utc) if parsed.tzinfo else None


def _upcoming(game: Mapping[str, Any], now: datetime) -> bool:
    status = str(game.get("status") or "").strip().casefold().replace(" ", "_")
    tip = _instant(game.get("game_time"))
    return (
        status in {"status_scheduled", "scheduled", "pre", "status_pre", "not_started"}
        and tip is not None
        and tip > now
    )


def _read_log() -> list[dict[str, str]]:
    path = LOG_PATH if LOG_PATH.exists() else LEGACY_LOG_PATH
    if path == LEGACY_LOG_PATH and LOG_PATH != ROOT / "results" / "history_log.csv":
        return []
    if not path.exists():
        return []
    with path.open(newline="", encoding="utf-8") as handle:
        reader = csv.DictReader(handle)
        required = {"game_id", "game_date", "player", "market", "result"}
        if (
            not reader.fieldnames
            or not required.issubset(reader.fieldnames)
            or not set(reader.fieldnames).issubset(nba_reporting.CSV_FIELDS)
            or len(reader.fieldnames) != len(set(reader.fieldnames))
        ):
            raise PipelineError("Invalid prediction log header")
        rows = list(reader)
    if path == LEGACY_LOG_PATH:
        for row in rows:
            row["decision"] = "PLAY"
    if any(None in row or not row.get("game_id") or not row.get("player") or not row.get("market") for row in rows):
        raise PipelineError("Invalid prediction log row")
    return rows


def _summary_status(summary: Mapping[str, Any]) -> tuple[str, bool]:
    header = summary.get("header") or {}
    competitions = header.get("competitions") or []
    competition = competitions[0] if competitions else {}
    status = competition.get("status") or header.get("status") or {}
    status_type = status.get("type") or {}
    state = str(status_type.get("state") or status.get("state") or "").casefold()
    name = str(status_type.get("name") or "").casefold()
    completed = status_type.get("completed") is True or state == "post" or name in {
        "status_final", "status_full_time",
    }
    if completed:
        return "final", True
    if state in {"pre", "in"}:
        return ("scheduled" if state == "pre" else "in progress"), False
    if name in {"status_postponed", "status_canceled", "status_cancelled"}:
        return name.removeprefix("status_"), False
    raise PipelineError("Unable to determine logged game status")


def _grade_inputs(
    rows: list[dict[str, str]], data: dict[str, Any], today: date
) -> tuple[dict[str, Any], list[dict[str, Any]], set[str]]:
    boxscores = dict(data.get("boxscores") or {})
    games = list(data.get("games") or [])
    completed: set[str] = set()
    pending_ids: set[str] = set()
    for row in rows:
        if str(row.get("result") or "").upper() in {"WIN", "LOSS", "PUSH", "VOID", "EXPIRED"}:
            continue
        try:
            game_date = date.fromisoformat(row.get("game_date") or "")
        except ValueError as exc:
            raise PipelineError("Invalid logged game date") from exc
        if game_date <= today:
            pending_ids.add(row["game_id"])
    for game_id in sorted(pending_ids):
        summary = boxscores.get(game_id)
        if not isinstance(summary, Mapping):
            summary = nba_data.fetch_boxscore(game_id)
            data.setdefault("api_audit", []).append({
                "source": "espn",
                "endpoint": "summary",
                "status": "ok" if summary is not None else "unavailable",
                "records": int(summary is not None),
                "timestamp": datetime.now(timezone.utc).isoformat(),
            })
        if not isinstance(summary, Mapping):
            print(f"NBA props: logged game {game_id} unavailable; grading deferred", file=sys.stderr)
            continue
        status, is_final = _summary_status(summary)
        boxscores[game_id] = summary
        games.append({"game_id": game_id, "status": status})
        if is_final:
            completed.add(game_id)
    return boxscores, games, completed


def _logged_game_ids(rows: list[dict[str, str]], today: date) -> set[str]:
    ids = set()
    for row in rows:
        if str(row.get("result") or "").upper() in {"WIN", "LOSS", "PUSH", "VOID", "EXPIRED"}:
            continue
        try:
            game_date = date.fromisoformat(row.get("game_date") or "")
        except ValueError as exc:
            raise PipelineError("Invalid logged game date") from exc
        if game_date <= today:
            ids.add(row["game_id"])
    return ids


def _safe_audit(audit: Any, secret: str) -> list[dict[str, Any]]:
    safe = []
    for entry in audit or []:
        if not isinstance(entry, Mapping):
            continue
        item = {}
        for key, value in entry.items():
            if isinstance(value, str):
                if key == "endpoint":
                    parts = urlsplit(value)
                    value = urlunsplit((parts.scheme, parts.netloc, parts.path, "", ""))
                value = value.replace(secret, "[redacted]") if secret else value
            item[key] = value
        if "remaining_credits" not in item:
            item["remaining_credits"] = item.get("requests_remaining")
        safe.append(item)
    return safe


def _evaluation_record(
    offer: Mapping[str, Any],
    game: Mapping[str, Any],
    market: str,
    *,
    player: Mapping[str, Any] | None = None,
    projection: Any = None,
    decision: str = "PASS",
    block_code: str = "",
) -> dict[str, Any]:
    item = asdict(projection) if projection is not None else {}
    teams = [game.get("home_team") or {}, game.get("away_team") or {}]
    player_team_id = str((player or {}).get("team_id") or "")
    team = next(
        (candidate for candidate in teams if str(candidate.get("team_id") or "") == player_team_id),
        {},
    )
    away = game.get("away_team") or {}
    home = game.get("home_team") or {}
    away_label = away.get("abbreviation") or away.get("name")
    home_label = home.get("abbreviation") or home.get("name")
    matchup = f"{away_label} @ {home_label}" if away_label and home_label else ""
    tip = _instant(game.get("game_time") or offer.get("commence_time"))
    reasons = list(item.get("reasons") or ())
    status = item.get("injury_status")
    if status == "questionable":
        reasons.append("QUESTIONABLE_STATUS")
    reason_text = {
        "INJURY_OUT": "Player is listed Out, IR, or Doubtful on the live ESPN injury feed.",
        "INJURY_FEED_UNAVAILABLE": "Live injury status could not be verified.",
        "L10_HISTORY_UNAVAILABLE": "Fewer than 10 complete recent games are available.",
        "L10_HIT_RATE_BELOW_70_OR_MARGIN_NONPOSITIVE": "L10 hit rate is below 70% or average margin over the line is not positive.",
        "L10_HIT_RATE_BELOW_60_WITH_OUT_USAGE_SPIKE": "L10 hit rate is below 60% despite a verified high-usage teammate absence.",
        "BLOCKED_BLOWOUT_BENCH": "The 4th-quarter blowout discount leaves insufficient edge.",
        "PROJECTED_MINUTES_BELOW_ROLE_FLOOR": "Projected minutes are below the market-specific role floor.",
        "SEASON_ROLE_NOT_QUALIFIED": "Season role does not meet the established minutes and production requirements.",
        "ODDS_UNAVAILABLE": "No qualifying price and projection edge were available.",
        "EDGE_OR_WIN_PROBABILITY_BELOW_THRESHOLD": "Probability or edge is below the PLAY thresholds.",
        "QUESTIONABLE_STATUS": "Questionable status; verify active before tip-off.",
    }
    reason = "; ".join(
        dict.fromkeys(reason_text.get(code, code.replace("_", " ").capitalize()) for code in reasons)
    )
    rest_tag = item.get("rest_tag")
    if not block_code:
        priority = (
            "INJURY_OUT", "BLOCKED_BLOWOUT_BENCH", "L10_HISTORY_UNAVAILABLE",
            "L10_HIT_RATE_BELOW_70_OR_MARGIN_NONPOSITIVE",
            "L10_HIT_RATE_BELOW_60_WITH_OUT_USAGE_SPIKE",
            "PROJECTED_MINUTES_BELOW_ROLE_FLOOR", "SEASON_ROLE_NOT_QUALIFIED",
            "ODDS_UNAVAILABLE", "QUESTIONABLE_STATUS",
        )
        block_code = next((code for code in priority if code in reasons), next(iter(reasons), ""))
    reason = reason or (
        "Meets the projection probability and edge thresholds."
        if decision == "PLAY"
        else reason_text.get(block_code, block_code)
    )
    if rest_tag:
        reason = f"{rest_tag}: {reason}"
    item.update(
        game_id=str(game.get("game_id") or offer.get("game_id") or ""),
        date=game.get("game_date"),
        game_date=game.get("game_date"),
        game_time=game.get("game_time") or offer.get("commence_time"),
        start_et=tip.astimezone(EASTERN).strftime("%-I:%M %p ET") if tip else "",
        team=team.get("abbreviation") or team.get("name") or (player or {}).get("team"),
        team_id=player_team_id or None,
        opponent=next(
            (candidate.get("abbreviation") or candidate.get("name") for candidate in teams
             if candidate is not team),
            None,
        ),
        matchup=matchup,
        home_team=home,
        away_team=away,
        player=(player or {}).get("player") or offer.get("player"),
        player_id=(player or {}).get("player_id") or offer.get("player_id"),
        market=market,
        line=item.get("line") if item.get("line") is not None else offer.get("line"),
        odds=item.get("odds") if item.get("odds") is not None else offer.get("odds"),
        projection=item.get("projected_value"),
        probability_over=item.get("probability_over") if item.get("projected_value") is not None else None,
        edge=item.get("edge"),
        win_pct=item.get("probability_over") if item.get("projected_value") is not None else None,
        l10_hits=item.get("l10_hits"),
        l10_hit_rate=item.get("l10_hit_rate"),
        l10_margin=item.get("l10_margin"),
        tier=item.get("tier"),
        decision=decision,
        block_code=block_code,
        reason=reason,
        eligible=decision == "PLAY",
        is_alternate=nba_projection._offer_is_alternate(offer),
        status=game.get("status"),
    )
    item["composite_score"] = nba_reporting.composite_score(item)
    return item


def _market_key(value: Any) -> str:
    components = nba_reporting._market_components(value)
    return "pra" if components == ("points", "rebounds", "assists") else "_".join(components)


def _watchlist_rows(
    data: Mapping[str, Any],
    evaluations: list[dict[str, Any]],
    now: datetime,
) -> list[dict[str, Any]]:
    tracked: dict[str, set[str]] = {
        _name(player): set(markets)
        for player, markets in nba_data.WATCHLIST_MARKETS.items()
    }
    expected_teams = {
        _name(player): team for player, team in nba_data.WATCHLIST_TEAMS.items()
    }
    current_games = [
        game for game in data.get("games", [])
        if isinstance(game, Mapping) and _upcoming(game, now)
    ]
    scheduled_teams = {
        (str(game.get("game_id") or ""), str(team.get("abbreviation") or "").upper())
        for game in current_games
        for team in (game.get("home_team") or {}, game.get("away_team") or {})
        if isinstance(team, Mapping)
    }
    candidates: dict[tuple[str, str], list[dict[str, Any]]] = defaultdict(list)

    def watchlist_rank(row: Mapping[str, Any]) -> tuple[float, float]:
        try:
            edge = float(row.get("edge"))
        except (TypeError, ValueError):
            edge = float("-inf")
        return abs(float(row["odds"]) + 110), -edge

    for row in evaluations:
        player_key = _name(row.get("player"))
        team = str(row.get("team") or "").upper()
        odds = row.get("odds")
        try:
            price = float(odds)
        except (TypeError, ValueError):
            continue
        if (
            player_key not in expected_teams
            or team != expected_teams[player_key]
            or _market_key(row.get("market")) not in tracked.get(player_key, ())
            or bool(row.get("is_alternate"))
            or str(row.get("bookmaker") or "").casefold() not in {"fanduel", "draftkings"}
            or price == 0
            or not -165 <= price <= 140
            or (str(row.get("game_id") or ""), team) not in scheduled_teams
        ):
            continue
        candidates[(player_key, _market_key(row.get("market")))].append(row)
    output = [
        min(rows, key=watchlist_rank)
        for rows in candidates.values()
    ]
    unique = {
        (
            str(row.get("game_id")),
            _name(row.get("player")),
            _market_key(row.get("market")),
        ): row
        for row in output
    }
    return sorted(unique.values(), key=lambda row: (row.get("start_et") or "", row.get("team") or "", row.get("player") or ""))


def _project(
    data: Mapping[str, Any], now: datetime,
    *, exclusions: list[dict[str, Any]] | None = None,
    evaluations: list[dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    def excluded(player: str, market: str, reasons: Any) -> None:
        if exclusions is not None:
            exclusions.append({
                "source": "selection", "player": player, "market": market,
                "reasons": ", ".join(reasons), "timestamp": now.isoformat(),
            })

    if data.get("injuries") is None:
        for offer in data.get("odds_offers", []):
            excluded(str(offer.get("player") or ""), str(offer.get("market") or ""),
                     ("INJURY_FEED_UNAVAILABLE",))
            if evaluations is not None:
                game = next(
                    (item for item in data.get("games", [])
                     if str(item.get("game_id")) == str(offer.get("game_id"))),
                    {},
                )
                market = MARKETS.get(str(offer.get("market") or ""), "unknown")
                player_match = next(
                    (
                        entry for entry in (data.get("player_history") or {}).values()
                        if isinstance(entry, Mapping)
                        and _name(entry.get("player")) == _name(offer.get("player"))
                        and str(entry.get("team_id") or "") in {
                            str((game.get("home_team") or {}).get("team_id") or ""),
                            str((game.get("away_team") or {}).get("team_id") or ""),
                        }
                    ),
                    None,
                )
                evaluation = _evaluation_record(
                    offer, game, market, player=player_match,
                    decision="PASS", block_code="INJURY_FEED_UNAVAILABLE",
                )
                evaluations.append(evaluation)
        return []
    games = {
        str(game["game_id"]): game for game in data.get("games", [])
        if game.get("game_id") and _upcoming(game, now)
    }
    by_name: dict[str, list[tuple[dict[str, Any], list[dict[str, Any]]]]] = defaultdict(list)
    for player in (data.get("player_history") or {}).values():
        if not isinstance(player, Mapping):
            continue
        if player.get("season_history_complete") is False:
            continue
        rows = player.get("season_history") or []
        if player.get("player") and player.get("team_id") and rows:
            by_name[_name(player["player"])].append((dict(player), rows))

    grouped: dict[tuple[str, str, str], list[dict[str, Any]]] = defaultdict(list)
    out_ids = {
        str(record["player_id"])
        for record in data.get("injury_statuses") or []
        if isinstance(record, Mapping) and record.get("player_id")
        and str(record.get("status") or "").strip().casefold() == "out"
    }
    out_costars = [
        player for player in (data.get("player_history") or {}).values()
        if isinstance(player, Mapping) and str(player.get("player_id") or "") in out_ids
    ]
    team_roster = [
        player for player in (data.get("player_history") or {}).values()
        if isinstance(player, Mapping) and str(player.get("player_id") or "") not in out_ids
    ]
    for offer in data.get("odds_offers", []):
        game_id = str(offer.get("game_id") or "")
        market = MARKETS.get(str(offer.get("market") or ""))
        if game_id not in games or market is None or offer.get("locked"):
            continue
        if str(offer.get("side") or "").casefold() != "over":
            continue
        if str(offer.get("bookmaker") or "").casefold() not in {"fanduel", "draftkings"}:
            continue
        commence_time = _instant(offer.get("commence_time"))
        if commence_time is None or commence_time <= now:
            continue
        grouped[(game_id, _name(offer.get("player")), market)].append(offer)

    predictions: list[dict[str, Any]] = []
    for (game_id, player_name, market), offers in grouped.items():
        game = games[game_id]
        teams = [game.get("home_team") or {}, game.get("away_team") or {}]
        team_ids = {str(team.get("team_id")) for team in teams}
        matches = [
            (player, rows) for player, rows in by_name.get(player_name, [])
            if str(player.get("team_id")) in team_ids
        ]
        if len(matches) != 1:
            excluded(str(offers[0].get("player") or ""), market,
                     ("SEASON_HISTORY_OR_PLAYER_MATCH_UNAVAILABLE",))
            if evaluations is not None:
                candidates = [
                    player for player in (data.get("player_history") or {}).values()
                    if isinstance(player, Mapping)
                    and _name(player.get("player")) == player_name
                    and str(player.get("team_id") or "") in team_ids
                ]
                for offer in offers:
                    evaluations.append(_evaluation_record(
                        offer, game, market, player=candidates[0] if len(candidates) == 1 else None,
                        block_code="SEASON_HISTORY_OR_PLAYER_MATCH_UNAVAILABLE",
                    ))
            continue
        player, history = matches[0]
        player = dict(player)
        team = next(
            (team for team in teams if str(team.get("team_id")) == str(player["team_id"])),
            {},
        )
        player["team"] = team.get("abbreviation") or team.get("name") or player.get("team")
        if not player["team"]:
            excluded(player["player"], market, ("TEAM_UNAVAILABLE",))
            if evaluations is not None:
                for offer in offers:
                    evaluations.append(_evaluation_record(
                        offer, game, market, player=player, block_code="TEAM_UNAVAILABLE",
                    ))
            continue
        context = (data.get("matchup_context") or {}).get(game_id, {})
        context = context.get(str(player["team_id"]), {}) if isinstance(context, Mapping) else {}
        if not isinstance(context, Mapping):
            excluded(player["player"], market, ("MATCHUP_DATA_UNAVAILABLE",))
            if evaluations is not None:
                for offer in offers:
                    evaluations.append(_evaluation_record(
                        offer, game, market, player=player, block_code="MATCHUP_DATA_UNAVAILABLE",
                    ))
            continue
        point_spread = context.get("point_spread")
        category = market.removeprefix("player_")
        allowances = context.get("defensive_allowance")
        league_allowances = context.get("league_defensive_allowance")
        availability = context.get("defensive_allowance_available")
        factors = context.get("defense_factor")
        has_direct_defense = isinstance(factors, Mapping) and factors.get(category) is not None
        if category == "pra" and not has_direct_defense:
            components = ("points", "rebounds", "assists")
            if not all(
                isinstance(values, Mapping) and all(values.get(key) is not None for key in components)
                for values in (allowances, league_allowances)
            ) or not isinstance(availability, Mapping) or not all(availability.get(key) for key in components):
                excluded(player["player"], market, ("PRA_MATCHUP_COMPONENTS_UNAVAILABLE",))
                if evaluations is not None:
                    for offer in offers:
                        evaluations.append(_evaluation_record(
                            offer, game, market, player=player,
                            block_code="PRA_MATCHUP_COMPONENTS_UNAVAILABLE",
                        ))
                continue
            allowances = {**allowances, "pra": sum(allowances[key] for key in components)}
            league_allowances = {**league_allowances, "pra": sum(league_allowances[key] for key in components)}
            availability = {**availability, "pra": True}
        if (
            not context.get("pace_available")
            or (
                not has_direct_defense and (
                    not isinstance(availability, Mapping)
                    or not availability.get(category)
                    or not isinstance(allowances, Mapping)
                    or not isinstance(league_allowances, Mapping)
                )
            )
            or data.get("league_pace") is None
        ):
            excluded(player["player"], market, ("MATCHUP_DATA_INCOMPLETE",))
            if evaluations is not None:
                for offer in offers:
                    evaluations.append(_evaluation_record(
                        offer, game, market, player=player,
                        block_code="MATCHUP_DATA_INCOMPLETE",
                    ))
            continue
        target = {
            **context,
            "game_id": game_id,
            "game_status": game.get("status"),
            "game_date": game.get("game_date"),
            "home_team": game.get("home_team"),
            "away_team": game.get("away_team"),
            "team_id": player["team_id"],
            "injury_statuses": data.get("injury_statuses"),
            "out_costars": out_costars,
            "team_roster": team_roster,
            "league_pace": data.get("league_pace"),
            "point_spread": point_spread,
            "defensive_allowance": allowances.get(category) if isinstance(allowances, Mapping) else None,
            "league_defensive_allowance": league_allowances.get(category) if isinstance(league_allowances, Mapping) else None,
            "defensive_allowance_available": availability,
        }
        best_by_price_type = {}
        rejected_reasons: set[str] = set()
        for offer in offers:
            try:
                projection = nba_projection.project_player_prop(
                    player, market, history, target, line=offer["line"], odds_offers=[offer],
                    evaluate_unrestricted=True,
                )
            except (ValueError, TypeError, KeyError) as exc:
                invalid_code = f"INVALID_PROJECTION_INPUT:{type(exc).__name__}"
                rejected_reasons.add(invalid_code)
                if evaluations is not None:
                    evaluations.append(_evaluation_record(
                        offer, game, market, player=player,
                        block_code=invalid_code,
                    ))
                continue
            if not projection.eligible:
                rejected_reasons.update(projection.reasons or ("EDGE_OR_WIN_PROBABILITY_BELOW_THRESHOLD",))
            candidate_eval = _evaluation_record(
                offer, game, market, player=player, projection=projection,
                decision="PLAY" if projection.eligible else "PASS",
            )
            if evaluations is not None:
                evaluations.append(candidate_eval)
            best = best_by_price_type.get(projection.parlay_only)
            if projection.eligible and (
                best is None
                or (
                    projection.edge if projection.edge is not None else float("-inf"),
                    projection.probability_over,
                ) > (
                    best.edge if best.edge is not None else float("-inf"),
                    best.probability_over,
                )
            ):
                best_by_price_type[projection.parlay_only] = projection
        if not best_by_price_type:
            excluded(player["player"], market, sorted(rejected_reasons))
        for best in best_by_price_type.values():
            item = asdict(best)
            item.update(
                game_date=game.get("game_date"),
                game_time=game.get("game_time"),
                status=game.get("status"),
                opponent=player.get("opponent"),
                home_team=game.get("home_team"),
                away_team=game.get("away_team"),
                edge=best.edge,
                is_alternate=nba_projection._offer_is_alternate(best.best_offer or {}),
                decision="PLAY",
                block_code="",
                reason=(
                    f"{best.rest_tag}: " if best.rest_tag else ""
                ) + (
                    "Questionable status; verify active before tip-off."
                    if best.injury_status == "questionable"
                    else "Meets the projection probability and edge thresholds."
                ) + (f" {best.redistribution_tag}." if best.redistribution_tag else ""),
            )
            opponent = next((team for team in teams if str(team.get("team_id")) != str(player["team_id"])), {})
            item["opponent"] = opponent.get("abbreviation") or opponent.get("name")
            predictions.append(item)
    return sorted(predictions, key=nba_projection.zero_overlap_rank, reverse=True)


def _publish(
    predictions: list[dict[str, Any]], data: dict[str, Any], rows: list[dict[str, str]],
    now: datetime, secret: str, evaluations: list[dict[str, Any]] | None = None,
) -> None:
    boxscores, games, completed = _grade_inputs(rows, data, now.astimezone(EASTERN).date())
    # Tip-off may occur while the acquisition and grading requests are running.
    now = datetime.now(timezone.utc)
    live_games = {
        str(game["game_id"]) for game in data.get("games", [])
        if game.get("game_id") and _upcoming(game, now)
    }
    predictions = [row for row in predictions if str(row.get("game_id")) in live_games]
    evaluations = [
        row for row in (evaluations or predictions)
        if str(row.get("game_id")) in live_games
    ]
    tickets = nba_projection.build_zero_overlap_tickets(predictions)
    ticket_players = {
        _name(leg.get("player")) for ticket in tickets for leg in ticket.legs
    }
    for row in predictions:
        if (
            nba_projection.solid_core_eligible(row)
            and _name(row.get("player")) not in ticket_players
        ):
            data.setdefault("api_audit", []).append({
                "source": "selection", "player": row["player"], "market": row["market"],
                "reasons": "CORE_NOT_SELECTED: combined odds, team/player uniqueness, or higher-ranked combination",
                "timestamp": now.isoformat(),
            })
    log_predictions = list(evaluations)
    evaluation_keys = {
        (
            str(row.get("game_id")), _name(row.get("player")),
            _market_key(row.get("market")), str(row.get("line") or ""),
        )
        for row in log_predictions
    }
    for row in predictions:
        key = (
            str(row.get("game_id")), _name(row.get("player")),
            _market_key(row.get("market")), str(row.get("line") or ""),
        )
        if key not in evaluation_keys:
            log_predictions.append(row)
            evaluation_keys.add(key)
    audit = _safe_audit(data.get("api_audit"), secret)
    LOG_PATH.parent.mkdir(parents=True, exist_ok=True)
    REPORT_PATH.parent.mkdir(parents=True, exist_ok=True)
    log_stage = LOG_PATH.with_name(f".{LOG_PATH.name}.{os.getpid()}.stage")
    report_stage = REPORT_PATH.with_name(f".{REPORT_PATH.name}.{os.getpid()}.stage")
    audit_stage = FULL_AUDIT_PATH.with_name(f".{FULL_AUDIT_PATH.name}.{os.getpid()}.stage")
    json_stage = DAILY_SLATE_PATH.with_name(f".{DAILY_SLATE_PATH.name}.{os.getpid()}.stage")
    try:
        if LOG_PATH.exists():
            with LOG_PATH.open("rb") as source, log_stage.open("xb") as target:
                target.write(source.read())
        elif rows:
            nba_reporting.upsert_predictions(rows, path=log_stage, now=now)
        history = nba_reporting.upsert_predictions(
            log_predictions, path=log_stage, boxscores=boxscores, games=games,
            completed_game_ids=completed, now=now,
        )
        history_index = {
            (
                str(row.get("game_id")), _name(row.get("player")),
                _market_key(row.get("market")), str(row.get("line") or ""),
            ): row
            for row in history
        }
        for evaluation in evaluations:
            saved = history_index.get((
                str(evaluation.get("game_id")),
                _name(evaluation.get("player")),
                _market_key(evaluation.get("market")),
                str(evaluation.get("line") or ""),
            ))
            if saved:
                evaluation["actual"] = saved.get("actual", "")
                evaluation["result"] = saved.get("result", "")
        watchlist = _watchlist_rows(data, evaluations, now)
        report = nba_reporting.generate_markdown_report(
            evaluations, parlays=tickets, api_audit=audit, generated_at=now,
            history=history, watchlist=watchlist,
        )
        full_audit = nba_reporting.generate_full_audit_report(
            evaluations, watchlist=watchlist, api_audit=audit, generated_at=now,
        )
        with report_stage.open("x", encoding="utf-8") as handle:
            handle.write(report)
        with audit_stage.open("x", encoding="utf-8") as handle:
            handle.write(full_audit)
        with json_stage.open("x", encoding="utf-8") as handle:
            json.dump(
                {
                    "date": now.astimezone(EASTERN).date().isoformat(),
                    "generated_at": now.astimezone(EASTERN).isoformat(timespec="seconds"),
                    "props": evaluations,
                    "watchlist": watchlist,
                },
                handle,
                ensure_ascii=False,
                indent=2,
            )
            handle.write("\n")
        os.replace(log_stage, LOG_PATH)
        os.replace(report_stage, REPORT_PATH)
        os.replace(audit_stage, FULL_AUDIT_PATH)
        os.replace(json_stage, DAILY_SLATE_PATH)
    finally:
        log_stage.unlink(missing_ok=True)
        report_stage.unlink(missing_ok=True)
        audit_stage.unlink(missing_ok=True)
        json_stage.unlink(missing_ok=True)


def main() -> int:
    secret = os.environ.get("ODDS_API_KEY", "").strip()
    if not secret:
        print("NBA props: ODDS_API_KEY is required", file=sys.stderr)
        return 1
    try:
        now = datetime.now(timezone.utc)
        today = now.astimezone(EASTERN).date()
        rows = _read_log()
        slate = nba_data.select_slate_date(today, api_key=secret)
        logged_ids = _logged_game_ids(rows, today)
        data = nba_data.acquire_nba_data(
            slate, api_key=secret, logged_game_ids=logged_ids
        )
        if (
            not isinstance(data, dict)
            or data.get("target_date") != slate.isoformat()
            or not isinstance(data.get("schedule"), Mapping)
            or not isinstance(data.get("games"), list)
            or not isinstance(data.get("odds_events"), list)
            or not isinstance(data.get("boxscores"), Mapping)
            or not isinstance(data.get("api_audit"), list)
            or not isinstance(data.get("errors"), list)
        ):
            raise PipelineError("Invalid slate acquisition response")
        errors = data.get("errors") or []
        if errors:
            print("NBA props: provider data incomplete; see API audit", file=sys.stderr)
        if data.get("odds_offers"):
            evaluations: list[dict[str, Any]] = []
            predictions = _project(
                data, now, exclusions=data["api_audit"], evaluations=evaluations
            )
        else:
            predictions = []
            evaluations = []
        _publish(predictions, data, rows, now, secret, evaluations)
    except PipelineError as exc:
        print(f"NBA props: {exc}", file=sys.stderr)
        return 1
    except Exception as exc:
        # Provider exceptions can contain authenticated URLs; never print them.
        print(f"NBA props: pipeline failed ({type(exc).__name__})", file=sys.stderr)
        return 1
    print("NBA props: report and history updated")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
