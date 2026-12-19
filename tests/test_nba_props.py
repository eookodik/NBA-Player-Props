import csv
import io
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
            "game_id": str(index), "game_date": (day - timedelta(days=10-index)).isoformat(),
            "game_status": "final", "player_id": "7", "player": "Test Player",
            "team_id": "1", "team": "AAA", "minutes": 32,
            "stats": {"points": 30, "rebounds": 12},
        }
        for index in range(8)
    ]
    offer = {
        "game_id": "game1", "player": "Test Player", "market": "player_points",
        "line": 20.5, "odds": -110, "side": "over", "bookmaker": "fanduel",
        "commence_time": tip.isoformat(),
    }
    context = {
        "team_pace": 100, "opponent_pace": 100, "pace_available": True, "is_home": True,
        "defensive_allowance": {"points": 110, "rebounds": None},
        "league_defensive_allowance": {"points": 110, "rebounds": 45},
        "defensive_allowance_available": {"points": True, "rebounds": False},
    }
    data = {
        "target_date": day.isoformat(), "schedule": {"events": [{}]}, "games": [game],
        "odds_events": [{"id": "odds1"}], "event_odds": {"odds1": {}},
        "odds_offers": [offer],
        "player_history": {"7": {
            "player_id": "7", "player": "Test Player", "team_id": "1", "team": "AAA",
            "season_history": rows,
        }},
        "injuries": {"injuries": []}, "injury_statuses": [], "team_stats": {"1": {}},
        "matchup_context": {"game1": {"1": context}}, "league_pace": 100,
        "season_schedule_status": "success", "player_history_status": "partial",
        "boxscores": {}, "api_audit": [], "errors": [],
    }
    return now, day, data


class PropsIntegrationTests(unittest.TestCase):
    def setUp(self):
        self.directory = ROOT / f".nba_props_test_{os.getpid()}"
        self.directory.mkdir()
        self.log = self.directory / "log.csv"
        self.report = self.directory / "report.md"
        self.patches = [
            patch.object(nba_props, "LOG_PATH", self.log),
            patch.object(nba_props, "REPORT_PATH", self.report),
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
        self.assertEqual([(pick["market"], pick["line"]) for pick in picks], [("points", 20.5)])
        data["injuries"] = None
        self.assertEqual(nba_props._project(data, now), [])
        data["injuries"] = {"injuries": []}
        data["games"][0]["status"] = "STATUS_IN_PROGRESS"
        self.assertEqual(nba_props._project(data, now), [])
        data["games"][0]["status"] = "STATUS_SCHEDULED"
        data["games"][0]["game_time"] = (now - timedelta(seconds=1)).isoformat()
        self.assertEqual(nba_props._project(data, now), [])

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

    def test_partial_failures_allow_valid_picks_but_injury_failure_is_fatal(self):
        _, day, data = slate_fixture()
        data["errors"] = ["player_gamelog:unrelated:unavailable", "team_stats:other:unavailable"]
        result, _ = self.run_pipeline(day, data)
        self.assertEqual(result, 0)
        self.assertIn("Test Player", self.report.read_text(encoding="utf-8"))
        original = self.report.read_bytes()
        data["injuries"] = None
        data["errors"].append("injuries:unavailable")
        result, _ = self.run_pipeline(day, data)
        self.assertEqual(result, 1)
        self.assertEqual(self.report.read_bytes(), original)


if __name__ == "__main__":
    unittest.main()
