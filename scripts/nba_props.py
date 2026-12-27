"""Production entrypoint for collecting, projecting, and reporting NBA props."""

from __future__ import annotations

import csv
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
LOG_PATH = ROOT / "data" / "daily_props_log.csv"
REPORT_PATH = ROOT / "results" / "README.md"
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
    if not LOG_PATH.exists():
        return []
    with LOG_PATH.open(newline="", encoding="utf-8") as handle:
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


def _project(
    data: Mapping[str, Any], now: datetime,
    *, exclusions: list[dict[str, Any]] | None = None,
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
    for offer in data.get("odds_offers", []):
        game_id = str(offer.get("game_id") or "")
        market = MARKETS.get(str(offer.get("market") or ""))
        if game_id not in games or market is None or market == "player_points" or offer.get("locked"):
            continue
        if str(offer.get("side") or "").casefold() != "over":
            continue
        if str(offer.get("bookmaker") or "").casefold() != "fanduel":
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
            continue
        context = (data.get("matchup_context") or {}).get(game_id, {})
        context = context.get(str(player["team_id"]), {}) if isinstance(context, Mapping) else {}
        if not isinstance(context, Mapping):
            excluded(player["player"], market, ("MATCHUP_DATA_UNAVAILABLE",))
            continue
        point_spread = context.get("point_spread")
        category = market.removeprefix("player_")
        allowances = context.get("defensive_allowance")
        league_allowances = context.get("league_defensive_allowance")
        availability = context.get("defensive_allowance_available")
        if category == "pra":
            components = ("points", "rebounds", "assists")
            if not all(
                isinstance(values, Mapping) and all(values.get(key) is not None for key in components)
                for values in (allowances, league_allowances)
            ) or not isinstance(availability, Mapping) or not all(availability.get(key) for key in components):
                excluded(player["player"], market, ("PRA_MATCHUP_COMPONENTS_UNAVAILABLE",))
                continue
            allowances = {**allowances, "pra": sum(allowances[key] for key in components)}
            league_allowances = {**league_allowances, "pra": sum(league_allowances[key] for key in components)}
            availability = {**availability, "pra": True}
        if (
            not context.get("pace_available")
            or not isinstance(availability, Mapping)
            or not availability.get(category)
            or not isinstance(allowances, Mapping)
            or not isinstance(league_allowances, Mapping)
            or data.get("league_pace") is None
        ):
            excluded(player["player"], market, ("MATCHUP_DATA_INCOMPLETE",))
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
            "league_pace": data.get("league_pace"),
            "point_spread": point_spread,
            "defensive_allowance": allowances.get(category),
            "league_defensive_allowance": league_allowances.get(category),
            "defensive_allowance_available": availability,
        }
        best_by_price_type = {}
        rejected_reasons: set[str] = set()
        for offer in offers:
            try:
                projection = nba_projection.project_player_prop(
                    player, market, history, target, line=offer["line"], odds_offers=[offer]
                )
            except (ValueError, TypeError, KeyError) as exc:
                rejected_reasons.add(f"INVALID_PROJECTION_INPUT:{type(exc).__name__}")
                continue
            if not nba_projection.zero_overlap_eligible(projection):
                rejected_reasons.update(projection.reasons or ("HIT_PRICE_OR_EDGE_GATE",))
                if projection.best_offer is None:
                    try:
                        price = float(offer["odds"])
                        offered_line = float(offer["line"])
                    except (ValueError, TypeError, KeyError):
                        rejected_reasons.add("INVALID_OFFER_LINE_OR_PRICE")
                    else:
                        if not -265 <= price <= -115:
                            rejected_reasons.add("PRICE_OUTSIDE_MINUS_265_TO_MINUS_115")
                        if category == "threes" and not 2.5 <= offered_line <= 3.0:
                            rejected_reasons.add("THREES_REQUIRE_OFFERED_OVER_2_5_TO_3_0")
                        limits = nba_projection.STAT_THRESHOLDS.get(category)
                        if limits and offered_line < limits[0]:
                            rejected_reasons.add("LINE_BELOW_MINIMUM")
                        if limits and projection.projected_value is not None and (
                            projection.projected_value - offered_line < limits[1]
                        ):
                            rejected_reasons.add("CUSHION_BELOW_STRONG_LEAN")
                        if price < -195:
                            if projection.probability_over < 0.68:
                                rejected_reasons.add("PARLAY_PRICE_REQUIRES_68_PERCENT_HIT_ESTIMATE")
                            if projection.point_spread is not None and abs(projection.point_spread) >= 11.5:
                                rejected_reasons.add("PARLAY_PRICE_BLOWOUT_SPREAD")
            best = best_by_price_type.get(projection.parlay_only)
            if nba_projection.zero_overlap_eligible(projection) and (
                best is None
                or (
                    nba_projection.solid_core_eligible(projection),
                    nba_projection.zero_overlap_rank(projection),
                ) > (
                    nba_projection.solid_core_eligible(best),
                    nba_projection.zero_overlap_rank(best),
                )
            ):
                best_by_price_type[projection.parlay_only] = projection
        if not best_by_price_type:
            excluded(player["player"], market, sorted(rejected_reasons))
        elif not any(nba_projection.solid_core_eligible(p) for p in best_by_price_type.values()):
            excluded(player["player"], market, nba_projection.core_exclusion_reasons(
                next(iter(best_by_price_type.values()))
            ))
        for best in best_by_price_type.values():
            item = asdict(best)
            item.update(
                game_date=game.get("game_date"),
                game_time=game.get("game_time"),
                status=game.get("status"),
                opponent=player.get("opponent"),
                home_team=game.get("home_team"),
                away_team=game.get("away_team"),
                edge=best.cushion,
            )
            opponent = next((team for team in teams if str(team.get("team_id")) != str(player["team_id"])), {})
            item["opponent"] = opponent.get("abbreviation") or opponent.get("name")
            predictions.append(item)
    return sorted(predictions, key=nba_projection.zero_overlap_rank, reverse=True)


def _publish(
    predictions: list[dict[str, Any]], data: dict[str, Any], rows: list[dict[str, str]],
    now: datetime, secret: str,
) -> None:
    boxscores, games, completed = _grade_inputs(rows, data, now.astimezone(EASTERN).date())
    # Tip-off may occur while the acquisition and grading requests are running.
    now = datetime.now(timezone.utc)
    live_games = {
        str(game["game_id"]) for game in data.get("games", [])
        if game.get("game_id") and _upcoming(game, now)
    }
    predictions = [row for row in predictions if str(row.get("game_id")) in live_games]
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
    log_predictions = [row for row in predictions if not row.get("parlay_only")]
    logged_keys = {
        (str(row.get("game_id")), _name(row.get("player")), row.get("market"))
        for row in log_predictions
    }
    for ticket in tickets:
        for leg in ticket.legs:
            key = (str(leg.get("game_id")), _name(leg.get("player")), leg.get("market"))
            if leg.get("parlay_only") and key not in logged_keys:
                log_predictions.append(leg)
                logged_keys.add(key)
    audit = _safe_audit(data.get("api_audit"), secret)
    LOG_PATH.parent.mkdir(parents=True, exist_ok=True)
    REPORT_PATH.parent.mkdir(parents=True, exist_ok=True)
    log_stage = LOG_PATH.with_name(f".{LOG_PATH.name}.{os.getpid()}.stage")
    report_stage = REPORT_PATH.with_name(f".{REPORT_PATH.name}.{os.getpid()}.stage")
    try:
        if LOG_PATH.exists():
            with LOG_PATH.open("rb") as source, log_stage.open("xb") as target:
                target.write(source.read())
        history = nba_reporting.upsert_predictions(
            log_predictions, path=log_stage, boxscores=boxscores, games=games,
            completed_game_ids=completed, now=now,
        )
        report = nba_reporting.generate_markdown_report(
            predictions, parlays=tickets, api_audit=audit, generated_at=now, history=history
        )
        with report_stage.open("x", encoding="utf-8") as handle:
            handle.write(report)
        os.replace(log_stage, LOG_PATH)
        os.replace(report_stage, REPORT_PATH)
    finally:
        log_stage.unlink(missing_ok=True)
        report_stage.unlink(missing_ok=True)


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
            predictions = _project(data, now, exclusions=data["api_audit"])
        else:
            predictions = []
        _publish(predictions, data, rows, now, secret)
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
