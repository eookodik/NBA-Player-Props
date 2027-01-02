import csv
import io
import json
import os
import shutil
import sys
import unittest
from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
import nba_props


def slate_fixture():
    now = datetime.now(timezone.utc)
    tip = now + timedelta(hours=2)
    day = tip.astimezone(nba_props.EASTERN).date()
    game = {
        "game_id": "game1", "game_date": day.isoformat(),
        "game_time": tip.isoformat(), "status": "STATUS_SCHEDULED",
        "home_team": {"team_id": "1", "abbreviation": "AAA"},
        "away_team": {"team_id": "2", "abbreviation": "BBB"},
    }
    rows = [
        {
            "game_id": str(index), "game_date": (day - timedelta(days=16-index)).isoformat(),
            "game_status": "final", "player_id": "7", "player": "Test Player",
            "team_id": "1", "team": "AAA", "minutes": 32,
            "stats": {"points": 30, "rebounds": 12, "assists": 8},
        }
        for index in range(15)
    ]
    offer = {
        "game_id": "game1", "player": "Test Player", "market": "player_points_rebounds_assists",
        "line": 30.5, "odds": -135, "side": "over", "bookmaker": "fanduel",
        "commence_time": tip.isoformat(),
    }
    context = {
        "team_pace": 100, "opponent_pace": 100, "pace_available": True, "is_home": True,
        "defensive_allowance": {"points": 110, "rebounds": 45, "assists": 25, "pra": 180},
        "league_defensive_allowance": {"points": 110, "rebounds": 45, "assists": 25, "pra": 180},
        "defensive_allowance_available": {"points": True, "rebounds": True, "assists": True, "pra": True},
    }
    data = {
        "target_date": day.isoformat(), "schedule": {"events": [{}]}, "games": [game],
        "odds_events": [{"id": "odds1"}], "event_odds": {"odds1": {}},
        "odds_offers": [offer],
        "player_history": {"7": {
            "player_id": "7", "player": "Test Player", "team_id": "1", "team": "AAA",
            "season_history": rows,
            "season_history_complete": True,
        }},
        "injuries": {"injuries": []}, "injury_statuses": [], "team_stats": {"1": {}},
        "matchup_context": {"game1": {"1": context}}, "league_pace": 100,
        "season_schedule_status": "success", "season_boxscores_status": "success",
        "player_history_status": "partial",
        "boxscores": {}, "api_audit": [], "errors": [],
    }
    return now, day, data


class PropsIntegrationTests(unittest.TestCase):
    def setUp(self):
        self.directory = ROOT / f".nba_props_test_{os.getpid()}"
        self.directory.mkdir()
        self.log = self.directory / "log.csv"
        self.report = self.directory / "report.md"
        self.audit = self.directory / "full_audit.md"
        self.daily_slate = self.directory / "daily_slate.json"
        self.patches = [
            patch.object(nba_props, "LOG_PATH", self.log),
            patch.object(nba_props, "REPORT_PATH", self.report),
            patch.object(nba_props, "FULL_AUDIT_PATH", self.audit),
            patch.object(nba_props, "DAILY_SLATE_PATH", self.daily_slate),
            patch.dict(os.environ, {"ODDS_API_KEY": "test-key"}),
        ]
        for item in self.patches:
            item.start()

    def tearDown(self):
        for item in reversed(self.patches):
            item.stop()
        shutil.rmtree(self.directory)

    def run_pipeline(self, day, data):
        with patch.object(nba_props.nba_data, "select_slate_date", return_value=day), \
             patch.object(nba_props.nba_data, "acquire_nba_data", return_value=data) as acquire, \
             redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            result = nba_props.main()
        return result, acquire

    def test_market_context_injury_and_started_games_fail_closed(self):
        now, _, data = slate_fixture()
        data["odds_offers"].append({
            **data["odds_offers"][0], "market": "player_rebounds", "line": 5.5,
        })
        picks = nba_props._project(data, now)
        self.assertEqual(
            [(pick["market"], pick["line"]) for pick in picks],
            [("rebounds", 5.5), ("pra", 30.5)],
        )
        self.assertEqual(picks[0]["home_team"]["abbreviation"], "AAA")
        self.assertEqual(picks[0]["away_team"]["abbreviation"], "BBB")
        data["injuries"] = None
        self.assertEqual(nba_props._project(data, now), [])
        data["injuries"] = {"injuries": []}
        data["injury_statuses"] = [{"player_id": "7", "status": "Out"}]
        self.assertEqual(nba_props._project(data, now), [])
        data["injury_statuses"] = []
        data["games"][0]["status"] = "STATUS_IN_PROGRESS"
        self.assertEqual(nba_props._project(data, now), [])
        data["games"][0]["status"] = "STATUS_SCHEDULED"
        data["games"][0]["game_time"] = (now - timedelta(seconds=1)).isoformat()
        self.assertEqual(nba_props._project(data, now), [])

    def test_unmatched_player_keeps_all_offered_lines_in_audit(self):
        now, _, data = slate_fixture()
        data["odds_offers"] = [
            {**data["odds_offers"][0], "player": "Unknown Player", "line": 25.5},
            {**data["odds_offers"][0], "player": "Unknown Player", "line": 27.5,
             "market": "player_points_rebounds_assists_alternate", "is_alternate": True},
        ]
        evaluations = []
        self.assertEqual(nba_props._project(data, now, evaluations=evaluations), [])
        self.assertEqual([row["line"] for row in evaluations], [25.5, 27.5])
        self.assertTrue(evaluations[1]["is_alternate"])
        self.assertTrue(all(row["decision"] == "PASS" for row in evaluations))

    def test_defensive_rating_factor_can_replace_missing_market_allowances(self):
        now, _, data = slate_fixture()
        context = data["matchup_context"]["game1"]["1"]
        context["defense_factor"] = {"pra": 1.1}
        context["defensive_allowance_available"]["assists"] = False
        picks = nba_props._project(data, now)
        self.assertEqual(len(picks), 1)
        self.assertAlmostEqual(picks[0]["projected_value"], 55)

    def test_home_back_to_back_does_not_depend_on_active_status(self):
        now, day, data = slate_fixture()
        rows = data["player_history"]["7"]["season_history"]
        rows[-1]["game_date"] = (day - timedelta(days=1)).isoformat()
        rows[-1]["minutes"] = 38
        unconfirmed = nba_props._project(data, now)[0]
        self.assertEqual(unconfirmed["injury_status"], "unknown")
        self.assertIn("Home B2B", unconfirmed["reason"])
        self.assertTrue(nba_props.nba_projection.solid_core_eligible(unconfirmed))
        data["injury_statuses"] = [{"player_id": "7", "status": "Active"}]
        active = nba_props._project(data, now)[0]
        self.assertTrue(nba_props.nba_projection.solid_core_eligible(active))
        self.assertAlmostEqual(active["projected_value"], unconfirmed["projected_value"])

    def test_core_offer_is_not_discarded_for_higher_ranked_noncore_offer(self):
        now, day, data = slate_fixture()
        rows = data["player_history"]["7"]["season_history"]
        for i, row in enumerate(rows):
            row["stats"]["points"] = 16 if i < 2 else 22
        rows[-1]["game_date"] = (day - timedelta(days=1)).isoformat()
        rows[-1]["minutes"] = 38
        data["injury_statuses"] = [{"player_id": "7", "status": "Active"}]
        data["matchup_context"]["game1"]["1"]["is_home"] = False
        offer = data["odds_offers"][0]
        data["odds_offers"] = [{**offer, "line": 30.5}, {**offer, "line": 31.5}]
        pick = nba_props._project(data, now)[0]
        self.assertEqual(pick["line"], 30.5)
        self.assertTrue(nba_props.nba_projection.solid_core_eligible(pick))

    def test_empty_odds_still_grades_logged_game(self):
        now, day, data = slate_fixture()
        prior = (now - timedelta(days=1)).astimezone(nba_props.EASTERN)
        row = {
            "game_id": "old", "game_date": prior.date().isoformat(),
            "game_time": prior.isoformat(), "player": "Test Player", "market": "points",
            "side": "over", "line": "20.5", "odds": "-110", "tier": "TOP PRIORITY",
        }
        with self.log.open("w", newline="", encoding="utf-8") as handle:
            writer = csv.DictWriter(handle, fieldnames=nba_props.nba_reporting.CSV_FIELDS)
            writer.writeheader()
            writer.writerow(row)
        data["odds_events"] = []
        data["odds_offers"] = []
        data["errors"] = ["injuries:unavailable"]
        data["boxscores"]["old"] = {
            "header": {"competitions": [{"status": {"type": {"completed": True, "state": "post"}}}]},
            "boxscore": {"players": [{
                "team": {"displayName": "AAA"}, "statistics": [{
                    "labels": ["PTS"], "athletes": [{
                        "athlete": {"displayName": "Test Player"}, "stats": ["25"],
                    }],
                }],
            }]},
        }
        result, acquire = self.run_pipeline(day, data)
        self.assertEqual(result, 0)
        self.assertIn("old", acquire.call_args.kwargs["logged_game_ids"])
        self.assertEqual(nba_props._read_log()[0]["result"], "WIN")
        self.assertNotIn("Test Player", self.report.read_text(encoding="utf-8"))

    def test_partial_provider_failures_omit_unsupported_picks_without_aborting(self):
        _, day, data = slate_fixture()
        data["errors"] = ["player_gamelog:unrelated:unavailable", "team_stats:other:unavailable"]
        result, _ = self.run_pipeline(day, data)
        self.assertEqual(result, 0)
        self.assertIn("Test Player", self.report.read_text(encoding="utf-8"))
        data["season_schedule_status"] = "partial"
        data["season_boxscores_status"] = "partial"
        result, _ = self.run_pipeline(day, data)
        self.assertEqual(result, 0)
        self.assertIn("Test Player", self.report.read_text(encoding="utf-8"))
        data["injuries"] = None
        data["errors"].append("injuries:unavailable")
        result, _ = self.run_pipeline(day, data)
        self.assertEqual(result, 0)
        report = self.report.read_text(encoding="utf-8")
        self.assertNotIn("Test Player", report)
        self.assertIn("Test Player", self.audit.read_text(encoding="utf-8"))

    def test_empty_slate_and_failed_odds_are_nonfatal(self):
        _, day, data = slate_fixture()
        data.update(games=[], odds_events=[], odds_offers=[])
        data["errors"] = ["schedule:unavailable", "odds_events:unavailable"]
        result, _ = self.run_pipeline(day, data)
        self.assertEqual(result, 0)
        self.assertTrue(self.report.exists())

    def test_all_provider_timeouts_still_publish_an_empty_report(self):
        with patch.object(nba_props.nba_data, "_http_json", side_effect=TimeoutError), \
             patch.object(nba_props.nba_data.time, "sleep"), \
             redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            result = nba_props.main()
        self.assertEqual(result, 0)
        self.assertTrue(self.report.exists())
        self.assertEqual(nba_props._read_log(), [])

    def test_unavailable_logged_summary_defers_grading(self):
        _, day, data = slate_fixture()
        row = {
            "game_id": "old", "game_date": (day - timedelta(days=1)).isoformat(),
            "player": "Test Player", "market": "points", "line": "20.5",
        }
        with self.log.open("w", newline="", encoding="utf-8") as handle:
            writer = csv.DictWriter(handle, fieldnames=nba_props.nba_reporting.CSV_FIELDS)
            writer.writeheader()
            writer.writerow(row)
        with patch.object(nba_props.nba_data, "fetch_boxscore", return_value=None):
            result, _ = self.run_pipeline(day, data)
        self.assertEqual(result, 0)
        self.assertEqual(nba_props._read_log()[0]["result"], "")

    def test_scheduled_event_without_offers_needs_no_projection_inputs(self):
        _, day, data = slate_fixture()
        data.update(
            odds_offers=[], injuries=None, season_boxscores_status="not_requested",
            player_history_status="not_requested", player_history={}, team_stats={},
        )
        result, _ = self.run_pipeline(day, data)
        self.assertEqual(result, 0)
        self.assertNotIn("Test Player", self.report.read_text(encoding="utf-8"))

    def test_projected_picks_feed_zero_overlap_tickets(self):
        now, _, data = slate_fixture()
        original = data["player_history"]["7"]
        original["team"] = None
        for row in original["season_history"]:
            row["stats"]["assists"] = 8
        context = data["matchup_context"]["game1"]["1"]
        context["defensive_allowance"].update(rebounds=45, assists=25, pra=180)
        context["league_defensive_allowance"].update(rebounds=45, assists=25, pra=180)
        context["defensive_allowance_available"].update(rebounds=True, assists=True, pra=True)
        data["odds_offers"][0].update(
            market="player_points_rebounds_assists", line=30.5,
        )
        for index in range(14):
            player_id, name, team_id = str(index + 8), f"Player {index}", str(index + 3)
            player = {
                **original, "player_id": player_id, "player": name, "team_id": team_id,
                "team": "AAA" if team_id == "1" else "BBB",
                "season_history": [
                    {**row, "player_id": player_id, "player": name, "team_id": team_id}
                    for row in original["season_history"]
                ],
            }
            data["player_history"][player_id] = player
            game_id = f"game{index + 2}"
            data["games"].append({
                **data["games"][0], "game_id": game_id,
                "home_team": {"team_id": team_id, "abbreviation": f"T{index}"},
            })
            data["matchup_context"][game_id] = {
                team_id: data["matchup_context"]["game1"]["1"],
            }
            data["odds_offers"].append({**data["odds_offers"][0], "player": name, "game_id": game_id})
        data["matchup_context"]["game1"]["2"] = {
            **data["matchup_context"]["game1"]["1"], "is_home": False,
        }
        picks = nba_props._project(data, now)
        tickets = nba_props.nba_projection.build_zero_overlap_tickets(picks)
        self.assertEqual([ticket.size for ticket in tickets], [2])
        self.assertEqual(tickets[0].stake, 5.00)
        report = nba_props.nba_reporting.generate_markdown_report(
            picks, parlays=tickets, generated_at=now
        )
        self.assertIn("Player 13", report)
        self.assertEqual(report.count("| TOP PRIORITY ("), 8)
        self.assertIn("| Time | Player / Team | Market | Proj | Line / Odds | Base% | Match% | Win% | Decision | Reason |", report)

    def test_boxscore_rows_do_not_duplicate_season_history(self):
        now, _, data = slate_fixture()
        history = data["player_history"]["7"]["season_history"]
        data["player_stats"] = history + [
            {**history[-1], "minutes": 5, "stats": {"points": 0}}
        ]
        picks = nba_props._project(data, now)
        self.assertEqual(len(picks), 1)
        self.assertEqual(picks[0]["sample_size"], 15)
        self.assertEqual(picks[0]["season_average"], 50)
        self.assertEqual(picks[0]["season_minutes"], 32)

    def test_pra_flows_from_offer_through_complete_matchup_context(self):
        now, _, data = slate_fixture()
        for row in data["player_history"]["7"]["season_history"]:
            row["stats"]["assists"] = 8
        context = data["matchup_context"]["game1"]["1"]
        context["defensive_allowance"].update(rebounds=45, assists=25)
        context["league_defensive_allowance"]["assists"] = 25
        context["defensive_allowance_available"].update(rebounds=True, assists=True)
        data["odds_offers"] = [{
            **data["odds_offers"][0], "market": "player_points_rebounds_assists", "line": 30.5,
        }]
        picks = nba_props._project(data, now)
        self.assertEqual(len(picks), 1)
        self.assertEqual(picks[0]["market"], "pra")
        self.assertAlmostEqual(picks[0]["projected_value"], 50)
        context["defensive_allowance_available"]["assists"] = False
        self.assertEqual(nba_props._project(data, now), [])

    def test_starter_pra_price_flows_to_individual_and_core_ring(self):
        now, _, data = slate_fixture()
        player = data["player_history"]["7"]
        for row in player["season_history"]:
            row["minutes"] = 28
            row["stats"] = {"points": 13, "rebounds": 7, "assists": 5}
        data["odds_offers"][0].update(line=20.5, odds=-165)

        other = {
            **player, "player_id": "8", "player": "Other Starter", "team_id": "3",
        }
        data["player_history"]["8"] = other
        data["games"].append({
            **data["games"][0], "game_id": "game2",
            "home_team": {"team_id": "3", "abbreviation": "CCC"},
        })
        data["matchup_context"]["game2"] = {"3": data["matchup_context"]["game1"]["1"]}
        data["odds_offers"].append({
            **data["odds_offers"][0], "game_id": "game2", "player": "Other Starter",
            "odds": -135,
        })
        picks = nba_props._project(data, now)
        tickets = nba_props.nba_projection.build_zero_overlap_tickets(picks)
        report = nba_props.nba_reporting.generate_markdown_report(
            picks, parlays=tickets, generated_at=now,
        )
        self.assertEqual(len(tickets), 1)
        self.assertEqual({leg["player"] for leg in tickets[0].legs}, {"Test Player", "Other Starter"})
        self.assertIn("Other Starter / CCC", report)

    def test_low_minutes_star_is_not_excluded(self):
        now, _, data = slate_fixture()
        player = data["player_history"]["7"]
        player["player"] = "Cooper Flagg"
        data["odds_offers"][0].update(player="Cooper Flagg", odds=-165)
        data["odds_offers"].append({
            **data["odds_offers"][0], "market": "player_assists", "line": 3.5, "odds": -160,
        })
        for row in player["season_history"]:
            row["minutes"] = 27.99
        audit = []
        picks = nba_props._project(data, now, exclusions=audit)
        self.assertEqual({pick["market"] for pick in picks}, {"pra", "assists"})
        self.assertTrue(all(pick["eligible"] for pick in picks))

    def test_main_market_price_does_not_imply_alternate(self):
        now, _, data = slate_fixture()
        data["odds_offers"][0]["odds"] = -265
        self.assertEqual(nba_props._project(data, now), [])
        data["odds_offers"][0].update(
            market="player_points_rebounds_assists_alternate", is_alternate=True,
        )
        picks = nba_props._project(data, now)
        self.assertEqual(len(picks), 1)
        self.assertTrue(picks[0]["parlay_only"])
        self.assertEqual(picks[0]["tier"], "PARLAY_ONLY")

    def test_expensive_main_offer_is_evaluated_for_composite_slate(self):
        now, _, data = slate_fixture()
        data["odds_offers"][0]["odds"] = -200
        evaluations = []
        picks = nba_props._project(data, now, evaluations=evaluations)
        self.assertEqual(picks, [])
        self.assertEqual(len(evaluations), 1)
        row = evaluations[0]
        self.assertEqual(row["decision"], "PASS")
        self.assertEqual(row["block_code"], "EDGE_OR_WIN_PROBABILITY_BELOW_THRESHOLD")
        self.assertIsNotNone(row["composite_score"])
        report = nba_props.nba_reporting.generate_markdown_report(evaluations, generated_at=now)
        self.assertIn("Test Player / AAA", report)
        self.assertIn("/ -200", report)

    def test_ingested_playable_main_and_alt_are_scored_without_price_veto(self):
        now, _, data = slate_fixture()
        payload = {
            "commence_time": data["games"][0]["game_time"],
            "bookmakers": [{"key": "fanduel", "markets": [
                {"key": market, "outcomes": [
                    {"name": "Over", "description": "Test Player", "point": 30.5, "price": price}
                    for price in prices
                ]}
                for market, prices in (
                    ("player_points_rebounds_assists", [-170, -225]),
                    ("player_points_rebounds_assists_alternate", [-220, -500, -7000]),
                )
            ]}],
        }
        data["odds_offers"] = nba_props.nba_data._normalize_odds_offers(
            "event", payload, game_id="game1",
        )
        evaluations = []
        nba_props._project(data, now, evaluations=evaluations)
        self.assertEqual([row["odds"] for row in evaluations], [-170, -220])
        self.assertTrue(all(row["composite_score"] is not None for row in evaluations))
        for row in evaluations:
            report = nba_props.nba_reporting.generate_markdown_report([row], generated_at=now)
            self.assertIn("Test Player / AAA", report)
            self.assertIn(f"/ {row['odds']:+g}", report)

    def test_team_spread_and_verified_out_costar_reach_projection(self):
        now, _, data = slate_fixture()
        original = nba_props._project(data, now)[0]
        teammate = {
            **data["player_history"]["7"],
            "player_id": "8", "player": "Teammate",
        }
        data["player_history"]["8"] = teammate
        data["injury_statuses"] = [{"player_id": "8", "team_id": "1", "status": "Out"}]
        data["matchup_context"]["game1"]["1"]["point_spread"] = -14.5
        result = nba_props._project(data, now)[0]
        self.assertAlmostEqual(result["usage_minutes_boost"], 3.5)
        self.assertAlmostEqual(result["injury_boost"], 0.07)
        self.assertAlmostEqual(result["projected_minutes"], (32 + 3.5) * (1 - result["blowout_quarter_discount"]))
        self.assertAlmostEqual(result["projected_value"], original["projected_value"] * result["projected_minutes"] / 32 * 1.07 * 1.15)
        self.assertAlmostEqual(result["redistribution_boost"], 0.15)
        self.assertEqual(result["redistribution_tag"], "Teammate OUT (+15% usage)")
        self.assertIn("Teammate OUT (+15% usage)", result["reason"])
        data["injury_statuses"][0]["status"] = "Doubtful"
        self.assertEqual(nba_props._project(data, now)[0]["injury_boost"], 0)
        data["injury_statuses"][0]["status"] = "Out"
        teammate["season_history"] = []
        self.assertEqual(nba_props._project(data, now)[0]["injury_boost"], 0)

    def test_redistribution_requires_confirmed_out_and_is_capped(self):
        now, _, data = slate_fixture()
        star = data["player_history"]["7"]
        for index in (8, 9):
            data["player_history"][str(index)] = {
                **star, "player_id": str(index), "player": f"Star {index}",
            }
        data["injury_statuses"] = [{"player_id": "8", "team_id": "1", "status": "Questionable"}]
        self.assertEqual(nba_props._project(data, now)[0]["redistribution_boost"], 0)
        data["injury_statuses"] = [
            {"player_id": "8", "team_id": "1", "status": "Out"},
            {"player_id": "9", "team_id": "1", "status": "Out"},
        ]
        result = nba_props._project(data, now)[0]
        self.assertAlmostEqual(result["redistribution_boost"], 0.18)
        self.assertIn("(+18% usage)", result["redistribution_tag"])
        for row in star["season_history"]:
            row["minutes"] = 20
        self.assertEqual(nba_props._project(data, now)[0]["redistribution_boost"], 0)

    def test_out_costar_boost_is_team_scoped_role_checked_and_capped(self):
        now, _, data = slate_fixture()
        star = data["player_history"]["7"]
        for index in range(8, 13):
            data["player_history"][str(index)] = {
                **star, "player_id": str(index), "player": f"Star {index}",
                "team_id": "2" if index == 12 else "1",
            }
            data["injury_statuses"].append({"player_id": str(index), "status": "Out"})
        self.assertAlmostEqual(nba_props._project(data, now)[0]["injury_boost"], 0.09)
        data["injury_statuses"] = [data["injury_statuses"][-1]]
        self.assertEqual(nba_props._project(data, now)[0]["injury_boost"], 0)
        data["injury_statuses"] = [{"player_id": "8", "status": "Out"}]
        data["player_history"]["8"]["season_history"] = [
            {**row, "minutes": 23} for row in star["season_history"]
        ]
        self.assertEqual(nba_props._project(data, now)[0]["injury_boost"], 0)

    def test_play_and_pass_are_exported_and_persisted_with_required_fields(self):
        now, day, data = slate_fixture()
        player = data["player_history"]["7"]
        second = {
            **player, "player_id": "8", "player": "Second Player",
            "season_history": [
                {**row, "player_id": "8", "player": "Second Player"}
                for row in player["season_history"]
            ],
        }
        data["player_history"]["8"] = second
        data["injury_statuses"] = [{"player_id": "7", "team_id": "1", "status": "Out"}]
        data["odds_offers"].append({
            **data["odds_offers"][0], "player": "Second Player", "player_id": "8",
        })

        result, _ = self.run_pipeline(day, data)

        self.assertEqual(result, 0)
        exported = json.loads(self.daily_slate.read_text(encoding="utf-8"))
        decisions = {row["player"]: row["decision"] for row in exported["props"]}
        self.assertEqual(decisions, {"Test Player": "PASS", "Second Player": "PLAY"})
        self.assertIn("Test Player", self.audit.read_text(encoding="utf-8"))
        with self.log.open(newline="", encoding="utf-8") as handle:
            reader = csv.DictReader(handle)
            fields = set(reader.fieldnames or ())
            rows = list(reader)
        self.assertTrue({
            "date", "start_et", "team", "matchup", "player", "market", "line",
            "projection", "l10_hits", "edge", "win_pct", "odds", "decision",
            "tier", "block_code", "reason",
        }.issubset(fields))
        self.assertEqual({row["decision"] for row in rows}, {"PLAY", "PASS"})
        self.assertEqual(
            {row["player"]: row["block_code"] for row in rows}["Test Player"],
            "INJURY_OUT",
        )

    def test_alternate_lines_are_exported_graded_and_keep_post_tip_snapshots(self):
        now, _, data = slate_fixture()
        first_offer = data["odds_offers"][0]
        data["odds_offers"] = [
            {**first_offer, "line": 30.5},
            {**first_offer, "line": 40.5, "odds": -110},
        ]
        evaluations = []
        predictions = nba_props._project(data, now, evaluations=evaluations)

        nba_props._publish(predictions, data, [], now, "test-key", evaluations)

        exported = json.loads(self.daily_slate.read_text(encoding="utf-8"))
        self.assertEqual(
            {row["line"] for row in exported["props"]},
            {30.5, 40.5},
        )
        audit_text = self.audit.read_text(encoding="utf-8")
        self.assertIn("30.5", audit_text)
        self.assertIn("40.5", audit_text)
        self.assertIn("Test Player", audit_text)
        before_tip = nba_props.nba_reporting.read_log(self.log)
        line_30 = next(row for row in before_tip if row["line"] == "30.5")
        self.assertEqual(
            {row["line"] for row in before_tip if row["player"] == "Test Player"},
            {"30.5", "40.5"},
        )

        boxscore = {
            "boxscore": {"players": [{
                "team": {"displayName": "AAA"},
                "statistics": [{
                    "labels": ["PTS", "REB", "AST"],
                    "athletes": [{
                        "athlete": {"displayName": "Test Player"},
                        "stats": ["25", "8", "7"],
                    }],
                }],
            }]},
        }
        final_game = {"game_id": "game1", "status": "STATUS_FINAL"}
        nba_props.nba_reporting.upsert_predictions(
            [], self.log, games=[final_game], completed_game_ids=["game1"],
            boxscores={"game1": boxscore}, now=now + timedelta(hours=3),
        )
        changed = dict(line_30, projection="999", odds="-999")
        graded = nba_props.nba_reporting.upsert_predictions(
            [changed], self.log, games=[final_game], completed_game_ids=["game1"],
            boxscores={"game1": boxscore}, now=now + timedelta(hours=3),
        )
        graded_by_line = {row["line"]: row for row in graded}
        self.assertEqual(graded_by_line["30.5"]["result"], "WIN")
        self.assertEqual(graded_by_line["40.5"]["result"], "LOSS")
        self.assertEqual(graded_by_line["30.5"]["projection"], line_30["projection"])
        self.assertEqual(graded_by_line["30.5"]["odds"], line_30["odds"])

    def test_static_watchlist_tracks_player_when_market_line_is_missing(self):
        now, _, data = slate_fixture()
        player = data["player_history"]["7"]
        player["player"] = "Jayson Tatum"
        data["games"][0]["home_team"]["abbreviation"] = "BOS"
        player["team"] = "BOS"
        offer = data["odds_offers"][0]
        offer.update(player="Jayson Tatum", bookmaker="draftkings", odds=-110)
        evaluation = {
            **nba_props._evaluation_record(
                offer, data["games"][0], "pra", player=player,
                projection=nba_props.nba_projection.project_player_prop(
                    player, "pra", player["season_history"],
                    {**data["matchup_context"]["game1"]["1"], "game_id": "game1",
                     "game_status": "STATUS_SCHEDULED", "game_date": data["target_date"],
                     "is_home": True, "days_rest": 1, "opponent_days_rest": 0,
                     "league_pace": 100},
                    line=30.5, odds_offers=[offer],
                ),
                decision="PLAY",
            ),
        }
        farther_price = {**evaluation, "line": 31.5, "odds": -125}
        watchlist = nba_props._watchlist_rows(data, [farther_price, evaluation], now)
        self.assertEqual(len(watchlist), 1)
        self.assertEqual(watchlist[0]["team"], "BOS")
        self.assertEqual(watchlist[0]["bookmaker"], "draftkings")
        self.assertEqual(watchlist[0]["odds"], -110.0)
        self.assertIn("vs Opp Road B2B", watchlist[0]["reason"])

    def test_provider_exception_does_not_expose_key_or_replace_report(self):
        _, day, _ = slate_fixture()
        self.report.write_text("existing report", encoding="utf-8")
        with patch.object(nba_props.nba_data, "select_slate_date", return_value=day), \
             patch.object(nba_props.nba_data, "acquire_nba_data", side_effect=RuntimeError(
                 "https://example.invalid/?apiKey=test-key"
             )), redirect_stderr(io.StringIO()) as stderr:
            self.assertEqual(nba_props.main(), 1)
        self.assertNotIn("test-key", stderr.getvalue())
        self.assertEqual(self.report.read_text(encoding="utf-8"), "existing report")


if __name__ == "__main__":
    unittest.main()
