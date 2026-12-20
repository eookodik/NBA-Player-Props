import unittest
from datetime import datetime
from pathlib import Path

from scripts.nba_reporting import generate_markdown_report, upsert_predictions


class ReportingTests(unittest.TestCase):
    def setUp(self):
        self.log_path = Path(__file__).with_name(".nba_reporting_test.csv")
        self.log_path.unlink(missing_ok=True)

    def tearDown(self):
        self.log_path.unlink(missing_ok=True)

    @staticmethod
    def _prediction(game_id, player, market, *, line, game_time, **extra):
        return {
            "game_id": game_id,
            "game_date": game_time[:10],
            "game_time": game_time,
            "player": player,
            "player_id": player.lower().replace(" ", "-"),
            "team": "AAA",
            "opponent": "BBB",
            "market": market,
            "side": "over",
            "line": line,
            "projection": 20,
            "edge": 2,
            "raw_unit_edge": 0.1,
            "odds": -120,
            "tier": "TOP PRIORITY",
            "status": "STATUS_SCHEDULED",
            **extra,
        }

    def test_selection_snapshot_is_immutable_after_tipoff(self):
        before_tip = datetime.fromisoformat("2027-01-01T17:00:00-05:00")
        after_tip = datetime.fromisoformat("2027-01-01T20:00:00-05:00")
        original = self._prediction(
            "game-1",
            "Player One",
            "points",
            line=19.5,
            game_time="2027-01-01T19:00:00-05:00",
        )
        upsert_predictions([original], self.log_path, now=before_tip)

        refreshed = dict(original, line=21.5, projection=24, edge=2.5, odds=-140)
        row = upsert_predictions([refreshed], self.log_path, now=after_tip)[0]

        self.assertEqual(row["line"], "19.5")
        self.assertEqual(row["projection"], "20")
        self.assertEqual(row["edge"], "2")
        self.assertEqual(row["odds"], "-120")

    def test_later_run_grades_prior_rows_and_parses_espn_threes_and_dnp(self):
        early = datetime.fromisoformat("2027-01-01T17:00:00-05:00")
        later = datetime.fromisoformat("2027-01-02T12:00:00-05:00")
        made_threes = self._prediction(
            "game-3pt",
            "Shooter",
            "player_threes",
            line=2.5,
            game_time="2027-01-01T19:00:00-05:00",
        )
        dnp = self._prediction(
            "game-dnp",
            "Inactive",
            "points",
            line=10.5,
            game_time="2027-01-01T19:30:00-05:00",
        )
        upsert_predictions([made_threes, dnp], self.log_path, now=early)

        def summary(player, values, did_not_play=False):
            return {
                "boxscore": {
                    "players": [
                        {
                            "team": {"displayName": "AAA"},
                            "statistics": [
                                {
                                    "labels": ["MIN", "PTS", "3PT", "3PTA"],
                                    "athletes": [
                                        {
                                            "athlete": {"displayName": player},
                                            "stats": values,
                                            "didNotPlay": did_not_play,
                                        }
                                    ],
                                }
                            ],
                        }
                    ]
                }
            }

        final_rows = upsert_predictions(
            [],
            self.log_path,
            games=[
                {"game_id": "game-3pt", "status": "STATUS_FINAL"},
                {"game_id": "game-dnp", "status": "STATUS_FINAL"},
            ],
            completed_game_ids=["game-3pt", "game-dnp"],
            boxscores={
                "game-3pt": summary("Shooter", ["28", "20", "3-7", "7"]),
                "game-dnp": summary("Inactive", ["DNP", "--", "--", "--"], True),
            },
            now=later,
        )
        by_game = {row["game_id"]: row for row in final_rows}
        self.assertEqual(by_game["game-3pt"]["actual"], "3")
        self.assertEqual(by_game["game-3pt"]["result"], "WIN")
        self.assertEqual(by_game["game-dnp"]["actual"], "")
        self.assertEqual(by_game["game-dnp"]["result"], "VOID")

    def test_report_orders_tiers_by_tipoff_and_redacts_audit_query(self):
        generated = datetime.fromisoformat("2026-12-19T18:00:00-05:00")
        props = [
            self._prediction(
                "early",
                "First",
                "points",
                line=10.5,
                game_time="2026-12-20T19:00:00-05:00",
                tier="STRONG LEAN",
            ),
            self._prediction(
                "late",
                "Second",
                "rebounds",
                line=4.5,
                game_time="2026-12-20T20:00:00-05:00",
                tier="TOP PRIORITY",
            ),
        ]
        report = generate_markdown_report(
            props,
            generated_at=generated,
            api_audit=[
                {
                    "source": "espn",
                    "endpoint": f"https://site.api.espn.com/summary?event={number}",
                    "status": status,
                    "records": 1,
                    "timestamp": "2026-12-19T23:00:00+00:00",
                }
                for number, status in ((1, 200), (2, "error"), (3, 500))
            ]
            + [
                {
                    "source": "odds_api",
                    "endpoint": "https://api.example.test/odds?apiKey=secret-value",
                    "status": "ok",
                    "records": 2,
                    "requests_remaining": 8,
                }
            ],
        )

        section_start = report.index("## Top Individual NBA Player Prop Plays")
        audit_start = report.index("## Live Odds & API Credit Audit")
        plays = report[section_start:audit_start]
        self.assertLess(plays.index("First"), plays.index("Second"))
        self.assertIn("STRONG LEAN", plays)
        self.assertIn("TOP PRIORITY", plays)
        self.assertIn("Zero-Overlap NBA Player Prop Parlays", report)
        self.assertNotIn("secret-value", report)
        self.assertIn("Credits remaining", report)
        self.assertIn("ESPN (3 requests)", report)
        self.assertIn("1 succeeded · 2 failed", report)
        self.assertNotIn("event=1", report)

    def test_named_tickets_reject_wrong_sizes_and_preserve_individual_ranking(self):
        generated = datetime.fromisoformat("2026-12-19T18:00:00-05:00")
        props = [
            self._prediction("late", "Best", "points", line=20.5, game_time="2026-12-20T20:00:00-05:00", tier="TOP PRIORITY"),
            self._prediction("early", "Next", "points", line=20.5, game_time="2026-12-20T19:00:00-05:00", tier="TOP PRIORITY"),
        ]
        report = generate_markdown_report(
            props, generated_at=generated,
            parlays=[{"name": "4-Leg Core", "legs": props}],
        )
        tickets, individual = report.split("## Top Individual NBA Player Prop Plays")
        self.assertEqual(tickets.count("Unavailable:"), 3)
        self.assertNotIn("| Best |", tickets)
        self.assertLess(individual.index("| Best |"), individual.index("| Next |"))
        self.assertIn("| Hit Estimate |", report)


if __name__ == "__main__":
    unittest.main()
