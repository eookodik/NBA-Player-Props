import unittest
from datetime import datetime
from math import tanh
from pathlib import Path
from unittest.mock import patch

from scripts.nba_reporting import (
    composite_score,
    generate_full_audit_report,
    generate_markdown_report,
    upsert_predictions,
)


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
            "home_team": {"abbreviation": "AAA"},
            "away_team": {"abbreviation": "BBB"},
            "market": market,
            "side": "over",
            "line": line,
            "projection": 20,
            "edge": 2,
            "raw_unit_edge": 0.1,
            "odds": -120,
            "tier": "TOP PRIORITY",
            "status": "STATUS_SCHEDULED",
            "eligible": True,
            "primary_star": True,
            "season_minutes": 34,
            "projected_minutes": 34,
            "probability_over": 0.70,
            "line_edge": 2,
            "l10_hit_rate": 0.90,
            "days_rest": 1,
            **extra,
        }

    def test_composite_scales_all_signals_and_price_without_veto(self):
        row = self._prediction(
            "game", "Player", "points", line=10,
            game_time="2026-12-20T19:00:00-05:00",
            projection=12, probability_over=0.65, l10_hit_rate=0.8,
            usage_percentage=24, base_probability=0.75, matchup_delta=0.05, odds=-142.5,
        )
        implied = 142.5 / 242.5
        expected = 26 + 0.30 * (50 + 500 * (0.65 - implied))
        expected += 0.15 * (80 + 80 + 75) / 3 + 0.15 * (77.5 / 120 * 100)
        expected *= 0.65 + 0.35 * (1 + tanh((34 - 22) / 8)) / 2
        self.assertAlmostEqual(composite_score(row), expected)
        scores = [composite_score(dict(row, odds=price)) for price in (-220, -200, -170, -120, 100, 200)]
        self.assertEqual(scores, sorted(scores))
        self.assertLess(scores[0], scores[1])
        self.assertLess(scores[1], scores[2])
        self.assertGreater(composite_score(dict(row, probability_over=0.70)), composite_score(row))
        self.assertGreater(composite_score(dict(row, l10_hit_rate=0.9)), composite_score(row))
        self.assertGreater(composite_score(dict(row, usage_percentage=27)), composite_score(row))
        self.assertGreater(composite_score(dict(row, matchup_delta=0.06)), composite_score(row))

    def test_slate_thresholds_ranking_caps_identity_and_clean_layout(self):
        generated = datetime.fromisoformat("2026-12-19T18:00:00-05:00")
        def candidate(name, win, score, **extra):
            return self._prediction(
                "game", name, "rebounds", line=5.5,
                game_time="2026-12-20T19:00:00-05:00",
                win_pct=win, composite_score=score, **extra,
            )
        rows = [candidate(f"Top {i}", 0.8, 90 - i) for i in range(10)]
        rows += [candidate(f"Lean {i}", 0.72, 74 - i * 0.5) for i in range(8)]
        rows += [
            candidate("Boundary Top", 0.75, 75),
            candidate("Boundary Lean", 0.70, 68),
            candidate("Below Win", 0.6999, 100),
            candidate("Below Top Score", 0.75, 74.999),
            candidate("Below Lean Score", 0.70, 67.999),
            candidate("No Star", 0.72, 74, primary_star=False),
            candidate("Top 0", 0.7499, 99),
            candidate("Injured", 0.99, 99, injury_status="out"),
            candidate("Unavailable", 0.99, 99, decision="PASS", block_code="MATCHUP_DATA_INCOMPLETE"),
            candidate("Incomplete", 0.99, 99, decision="PASS", block_code="QUESTIONABLE_STATUS",
                      reasons=["VARIANCE_UNAVAILABLE"], injury_status="questionable"),
        ]
        with patch("scripts.nba_reporting.composite_score", side_effect=lambda row: row["composite_score"]):
            report = generate_markdown_report(rows, generated_at=generated)
        top, lean = report.split("## STRONG LEAN")
        self.assertEqual(top.count("| TOP PRIORITY ("), 8)
        self.assertEqual(lean.count("| STRONG LEAN ("), 6)
        self.assertEqual(report.count("Top 0 / AAA"), 1)
        self.assertNotIn("Below", report)
        self.assertIn("No Star", report)
        self.assertNotIn("Injured", report)
        self.assertNotIn("Unavailable", report)
        self.assertNotIn("Incomplete", report)
        self.assertLess(top.index("Top 0"), top.index("Top 1"))
        self.assertNotIn("Top 8", top)
        self.assertNotIn("Lean 6", lean)
        for line in report.splitlines():
            if "| TOP PRIORITY (" in line or "| STRONG LEAN (" in line:
                self.assertEqual(len(line.split("|")), 12)
                self.assertLessEqual(len(line.split("|")[-2].strip()), 60)
                self.assertNotIn("{", line)
        self.assertEqual(report.count("| Time | Player / Team |"), 2)

        with patch("scripts.nba_reporting.composite_score", side_effect=lambda row: row["composite_score"]):
            boundary_report = generate_markdown_report(rows[18:24], generated_at=generated)
        self.assertIn("Boundary Top", boundary_report)
        self.assertIn("Boundary Lean", boundary_report)
        self.assertNotIn("Below Win", boundary_report)
        self.assertIn("Below Top Score", boundary_report)
        self.assertIn("Below Lean Score", boundary_report)
        self.assertIn("No Star", boundary_report)

        edge = candidate("Rounding", 0.74999, 70)
        with patch("scripts.nba_reporting.composite_score", return_value=70):
            report = generate_markdown_report([edge], generated_at=generated)
        self.assertIn("74.9% | STRONG LEAN", report)

    def test_continuous_volume_role_sample_and_script_weighting(self):
        row = self._prediction(
            "game", "Shooter", "threes", line=2.5,
            game_time="2026-12-20T19:00:00-05:00",
            probability_over=0.85, season_three_pa_per_game=7.5,
            l10_three_pa_per_game=7.5, l5_minutes=32, l10_minutes=32,
            sample_credibility=1.0, point_spread=0,
        )
        for line, midpoint in ((2.5, 7.5), (1.5, 4.5)):
            scores = [
                composite_score(dict(row, line=line, season_three_pa_per_game=volume, l10_three_pa_per_game=volume))
                for volume in (0, 2.1, midpoint - 0.001, midpoint, midpoint + 0.001, 10)
            ]
            self.assertEqual(scores, sorted(scores))
            self.assertLess(scores[4] - scores[2], 0.1)
        self.assertLess(composite_score(dict(row, l10_three_pa_per_game=2)), composite_score(row))
        self.assertLess(composite_score(dict(row, l5_minutes=18, l10_minutes=18)), composite_score(row))
        self.assertLess(composite_score(dict(row, l5_minutes=18)), composite_score(row))
        self.assertGreater(composite_score(dict(row, l5_minutes=36)), composite_score(row))
        self.assertLess(composite_score(dict(row, sample_credibility=0.4)), composite_score(row))
        self.assertLess(composite_score(dict(row, point_spread=20)), composite_score(row))
        self.assertTrue(0 <= composite_score(row) <= 100)

    def test_both_tables_sort_by_et_tip_then_score_and_keep_columns(self):
        rows = []
        for tier, win in (("Top", 0.8), ("Lean", 0.72)):
            for name, tip, score in (
                ("Late", "2026-12-21T03:00:00Z", 99),
                ("Early Low", "2026-12-21T00:00:00Z", 80),
                ("Early High", "2026-12-20T19:00:00-05:00", 90),
                ("Unknown", "", 95),
            ):
                rows.append(self._prediction(
                    "game", f"{tier} {name}", "threes", line=2.5, game_time=tip,
                    win_pct=win, composite_score=score, season_three_pa_per_game=8.4,
                    point_spread=2, projected_minutes=34,
                ))
        with patch("scripts.nba_reporting.composite_score", side_effect=lambda row: row["composite_score"]):
            report = generate_markdown_report(rows, generated_at=datetime.fromisoformat("2026-12-19T18:00:00-05:00"))
        for tier, section in zip(("Top", "Lean"), report.split("## STRONG LEAN")):
            self.assertLess(section.index(f"{tier} Early High"), section.index(f"{tier} Early Low"))
            self.assertLess(section.index(f"{tier} Early Low"), section.index(f"{tier} Late"))
            self.assertLess(section.index(f"{tier} Late"), section.index(f"{tier} Unknown"))
        self.assertEqual(report.count("| Time | Player / Team | Market | Proj | Line / Odds | Base% | Match% | Win% | Decision | Reason |"), 2)
        self.assertIn("8.4 3PA; 34m; close spread", report)

    def test_selects_legacy_pass_without_edge_or_price_veto(self):
        row = self._prediction(
            "game", "Player", "rebounds", line=5.5,
            game_time="2026-12-20T19:00:00-05:00",
            probability_over=0.95, projection=20, odds=-200,
            decision="PASS", block_code="EDGE_OR_WIN_PROBABILITY_BELOW_THRESHOLD",
            base_probability=0.85, matchup_delta=0.10,
        )
        report = generate_markdown_report([row], generated_at=datetime.fromisoformat("2026-12-19T18:00:00-05:00"))
        self.assertIn("Player / AAA", report)
        self.assertIn("85.0% | +10.0% | 95.0%", report)
        self.assertIn("/ -200", report)

    def test_low_score_low_usage_and_pass_label_do_not_veto_playable_lines(self):
        rows = [
            self._prediction(
                "game", name, "rebounds", line=5.5,
                game_time="2026-12-20T19:00:00-05:00",
                win_pct=win, odds=odds, primary_star=False, usage_percentage=10,
                decision="PASS",
            )
            for name, win, odds in (("Top", 0.75, -220), ("Lean", 0.70, -170))
        ]
        with patch("scripts.nba_reporting.composite_score", return_value=10):
            report = generate_markdown_report(
                rows, generated_at=datetime.fromisoformat("2026-12-19T18:00:00-05:00")
            )
        self.assertIn("Top / AAA", report)
        self.assertIn("Lean / AAA", report)
        self.assertIn("TOP PRIORITY (10.0)", report)
        self.assertIn("STRONG LEAN (10.0)", report)

    def test_full_audit_keeps_passes_and_redacts_provider_query(self):
        row = self._prediction(
            "game", "Rejected", "threes", line=4.5,
            game_time="2026-12-20T19:00:00-05:00",
            decision="PASS", block_code="NO_OFFER", odds=None,
        )
        report = generate_full_audit_report(
            [row],
            api_audit=[{"source": "odds_api", "endpoint": "https://example.test/odds?apiKey=secret", "status": "ok"}],
            generated_at=datetime.fromisoformat("2026-12-19T18:00:00-05:00"),
        )
        self.assertIn("Rejected", report)
        self.assertIn("| PASS |", report)
        self.assertNotIn("apiKey", report)
        self.assertNotIn("secret", report)


    def test_selection_snapshot_is_immutable_after_tipoff(self):
        before_tip = datetime.fromisoformat("2027-01-01T17:00:00-05:00")
        after_tip = datetime.fromisoformat("2027-01-01T20:00:00-05:00")
        original = self._prediction(
            "game-1",
            "Player One",
            "rebounds",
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





    def test_missing_matchup_is_not_inferred(self):
        row = self._prediction(
            "game", "Player", "rebounds", line=5.5,
            game_time="2026-12-20T19:00:00-05:00",
            home_team=None, away_team=None,
        )
        report = generate_markdown_report(
            [row], generated_at=datetime.fromisoformat("2026-12-19T18:00:00-05:00")
        )
        self.assertNotIn("| Player | Rebounds", report)









if __name__ == "__main__":
    unittest.main()
