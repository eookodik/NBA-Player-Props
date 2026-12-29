import unittest
from datetime import datetime
from pathlib import Path

from scripts.nba_projection import build_zero_overlap_tickets
from scripts.nba_reporting import (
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

    def test_watchlist_shows_offered_pass_metrics_and_market_tag(self):
        generated = datetime.fromisoformat("2026-12-19T18:00:00-05:00")
        passing = self._prediction(
            "game", "Jamal Murray", "threes", line=2.5,
            game_time="2026-12-20T19:00:00-05:00",
            team="DEN", odds=-156, decision="PASS", tier="", bookmaker="fanduel",
            is_alternate=False,
            projection=2.9, season_average=3.1, l10_hits="6/10",
            edge=-0.04, win_pct=0.57, reason="Edge below threshold.",
        )
        report = generate_markdown_report([passing], watchlist=[passing], generated_at=generated)
        actionable = report.split("## Actionable Individual NBA Prop Plays")[1].split(
            "## Key Player & Market Watchlist"
        )[0]
        self.assertNotIn("Jamal Murray", actionable)
        watch = report.split("## Key Player & Market Watchlist")[1].split("## Zero-Overlap")[0]
        self.assertIn("Made Threes Over 2.5 (Main) / -156", watch)
        self.assertIn("| FanDuel |", watch)
        self.assertIn("2.9 | 6/10 | 3.1 | -4.0% | 57.0% | PASS: Edge below threshold.", watch)
        self.assertNotIn("No qualifying play", watch)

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

    def test_report_orders_tiers_by_tipoff_and_redacts_audit_query(self):
        generated = datetime.fromisoformat("2026-12-19T18:00:00-05:00")
        props = [
            self._prediction(
                "early",
                "First",
                "rebounds",
                line=10.5,
                game_time="2026-12-20T19:00:00-05:00",
                tier="TOP PRIORITY",
            ),
            self._prediction(
                "middle",
                "Strong",
                "rebounds",
                line=4.5,
                game_time="2026-12-20T19:30:00-05:00",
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

        section_start = report.index("## Actionable Individual NBA Prop Plays")
        watchlist_start = report.index("## Key Player & Market Watchlist")
        plays = report[section_start:watchlist_start]
        self.assertLess(plays.index("First"), plays.index("Second"))
        self.assertNotIn("Strong", plays)
        self.assertNotIn("STRONG LEAN", plays)
        self.assertIn("TOP PRIORITY", plays)
        self.assertIn("## Zero-Overlap Parlay Tickets", report)
        self.assertNotIn("secret-value", report)
        self.assertNotIn("event=1", report)
        self.assertEqual(
            [
                report.index("## PLAY vs. PASS Performance Scorecard"),
                report.index("## Best Straight Play of the Slate"),
                report.index("## Actionable Individual NBA Prop Plays"),
                report.index("## Key Player & Market Watchlist"),
                report.index("## Zero-Overlap Parlay Tickets"),
            ],
            sorted([
                report.index("## PLAY vs. PASS Performance Scorecard"),
                report.index("## Best Straight Play of the Slate"),
                report.index("## Actionable Individual NBA Prop Plays"),
                report.index("## Key Player & Market Watchlist"),
                report.index("## Zero-Overlap Parlay Tickets"),
            ]),
        )

    def test_named_tickets_reject_wrong_sizes_and_preserve_individual_ranking(self):
        generated = datetime.fromisoformat("2026-12-19T18:00:00-05:00")
        props = [
            self._prediction("late", "Best", "rebounds", line=8.5, game_time="2026-12-20T20:00:00-05:00", tier="TOP PRIORITY"),
            self._prediction("early", "Next", "assists", line=5.5, game_time="2026-12-20T19:00:00-05:00", tier="TOP PRIORITY"),
        ]
        parlay_only = self._prediction(
            "alternate", "Parlay Only", "assists", line=5.5,
            game_time="2026-12-20T21:00:00-05:00", odds=-265,
            parlay_only=True, point_spread=-4, probability_over=0.7,
        )
        report = generate_markdown_report(
            [*props, parlay_only], generated_at=generated,
            parlays=[{"name": "4-Leg Solid Core", "legs": props}],
        )
        individual = report.split("## Actionable Individual NBA Prop Plays")[1].split(
            "## Key Player & Market Watchlist"
        )[0]
        tickets = report.split("## Zero-Overlap Parlay Tickets")[1]
        self.assertEqual(tickets.count("Unavailable:"), 1)
        self.assertLess(individual.index("| AAA | BBB @ AAA | Next |"), individual.index("| AAA | BBB @ AAA | Best |"))
        self.assertNotIn("| Parlay Only |", individual)
        self.assertIn("| Win % |", report)

    def test_matchups_and_chronological_ticket_order(self):
        generated = datetime.fromisoformat("2026-12-19T18:00:00-05:00")
        props = [
            self._prediction(
                f"game-{index}", f"Player {index}", "pra", line=20.5,
                game_time=f"2026-12-20T{hour:02}:00:00-05:00",
                team=team, home_team={"abbreviation": "GS"},
                away_team={"abbreviation": "SA"}, probability_over=0.8,
                odds=-115, projected_minutes=34, season_minutes=34,
                points_floor=20, rebounds_floor=5, assists_floor=4,
                line_edge=5, l10_hit_rate=0.9, days_rest=1,
                primary_star=True,
            )
            for index, (hour, team) in enumerate(
                [(20, "GS"), (15, "SA"), (19, "GS"), (18, "SA")]
            )
        ]
        report = generate_markdown_report(
            props, generated_at=generated,
            parlays=build_zero_overlap_tickets(props),
        )
        tickets = report.split("## Zero-Overlap Parlay Tickets")[1]
        individual = report.split("## Actionable Individual NBA Prop Plays")[1].split(
            "## Key Player & Market Watchlist"
        )[0]
        self.assertIn("| Start ET | Team | Matchup | Player | Pick | Odds |", report)
        self.assertIn("| SAS | SAS @ GSW | Player 1 |", individual)
        self.assertIn("Combined odds: +250", tickets)
        ring = tickets.split("### Core Parlay Ring")[1]
        self.assertIn("Player 0", ring)
        self.assertIn("Player 1", ring)
        self.assertLess(individual.index("Player 1"), individual.index("Player 0"))

    def test_whole_number_threes_line_appears_in_ring_and_individual(self):
        generated = datetime.fromisoformat("2026-12-19T18:00:00-05:00")
        props = [
            self._prediction(
                f"game-{index}", f"Shooter {index}", "threes", line=3.0,
                game_time="2026-12-20T20:00:00-05:00", team=team,
                probability_over=0.8, odds=-115, projected_minutes=34,
                season_minutes=34, season_three_pa_per_game=6,
                season_three_pct=40, line_edge=1, l10_hit_rate=0.9,
                days_rest=1,
            )
            for index, team in enumerate(("AAA", "BBB"))
        ]
        report = generate_markdown_report(
            props, generated_at=generated, parlays=build_zero_overlap_tickets(props),
        )
        ring = report.split("## Zero-Overlap Parlay Tickets")[1]
        individual = report.split("## Actionable Individual NBA Prop Plays")[1].split(
            "## Key Player & Market Watchlist"
        )[0]
        self.assertIn("Shooter 0", ring)
        self.assertIn("Shooter 0", individual)
        self.assertIn("Made Threes Over 3", individual)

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

    def test_best_straight_watchlist_lifetime_record_and_play_pass_scorecard(self):
        generated = datetime.fromisoformat("2026-12-19T18:00:00-05:00")
        current = self._prediction(
            "today", "Jayson Tatum", "pra", line=30.5,
            game_time="2026-12-20T19:00:00-05:00",
            odds=-145, probability_over=0.82, l10_hit_rate=0.8,
            l10_hits="8/10", decision="PLAY", reason="L10 form and matchup clear the edge floor.",
        )
        history = [
            {
                "game_id": f"past-{index}", "player": "Jayson Tatum",
                "market": "pra", "decision": "PLAY",
                "result": "WIN" if index < 7 else "LOSS",
            }
            for index in range(9)
        ] + [{
            "game_id": "pass-loss", "player": "Other Player",
            "market": "rebounds", "decision": "PASS", "result": "LOSS",
        }]
        report = generate_markdown_report(
            [current], history=history, generated_at=generated,
        )
        self.assertIn("| PLAY | 7-2 |", report)
        self.assertIn("| PASS | 0-1 |", report)
        self.assertIn("## Best Straight Play of the Slate", report)
        self.assertIn("## Key Player & Market Watchlist", report)
        self.assertIn("8/10 | 7-2 (78%)", report)
        self.assertIn("L10 form and matchup clear the edge floor.", report)

    def test_mobile_report_hides_pass_and_alternate_lines_but_audit_keeps_them(self):
        generated = datetime.fromisoformat("2026-12-19T18:00:00-05:00")
        first_line = self._prediction(
            "game", "Same Player", "pra", line=29.5,
            game_time="2026-12-20T19:00:00-05:00",
            odds=-140, decision="PLAY", tier="TOP PRIORITY",
            reason="Best offered edge.",
        )
        alternate = dict(first_line, line=30.5, odds=-130, win_pct=0.65)
        rejected = self._prediction(
            "game", "Rejected Player", "threes", line=4.5,
            game_time="2026-12-20T19:00:00-05:00",
            odds=None, decision="PASS", tier="", block_code="NO_OFFER",
            reason="No qualifying offered line.",
        )
        report = generate_markdown_report(
            [first_line, alternate, rejected], generated_at=generated,
        )
        actionable = report.split("## Actionable Individual NBA Prop Plays")[1].split(
            "## Key Player & Market Watchlist"
        )[0]
        self.assertEqual(actionable.count("Same Player"), 1)
        self.assertIn("Over 29.5", actionable)
        self.assertNotIn("Over 30.5", actionable)
        self.assertNotIn("Rejected Player", actionable)
        self.assertNotIn("Over 4.5", report)
        self.assertNotIn("Rejected Player", report)
        self.assertLess(
            report.index("## Best Straight Play of the Slate"),
            report.index("## Actionable Individual NBA Prop Plays"),
        )

        audit = generate_full_audit_report([first_line, alternate, rejected], generated_at=generated)
        self.assertIn("Rejected Player", audit)
        self.assertIn("| 4.5 (Main) |", audit)
        self.assertIn("30.5", audit)
        self.assertIn("| PASS |", audit)

    def test_actionable_and_watchlist_tables_enforce_straight_and_main_line_gates(self):
        generated = datetime.fromisoformat("2026-12-19T18:00:00-05:00")
        straight = self._prediction(
            "game", "Priority", "rebounds", line=5.5,
            game_time="2026-12-20T19:00:00-05:00",
            tier="TOP PRIORITY", odds=-165,
        )
        too_juiced = dict(straight, player="Too Juiced", odds=-166)
        lower_tier = dict(straight, player="Lower Tier", tier="STRONG LEAN")
        watch_valid = self._prediction(
            "watch-game", "Jamal Murray", "threes", line=2.5,
            game_time="2026-12-20T19:00:00-05:00",
            team="DEN", odds=-110, bookmaker="draftkings", is_alternate=False,
            decision="PASS", tier="",
        )
        watch_farther = dict(watch_valid, line=3.5, odds=-125)
        watch_wrong_team = dict(watch_valid, player="Duncan Robinson", team="DEN")
        watch_ladder = dict(watch_valid, player="Jayson Tatum", team="BOS", odds=5000)
        watch_alt = dict(watch_valid, player="Austin Reaves", team="LAL", is_alternate=True)
        report = generate_markdown_report(
            [straight, too_juiced, lower_tier],
            watchlist=[watch_valid, watch_farther, watch_wrong_team, watch_ladder, watch_alt],
            generated_at=generated,
        )
        actionable = report.split("## Actionable Individual NBA Prop Plays")[1].split(
            "## Key Player & Market Watchlist"
        )[0]
        watch = report.split("## Key Player & Market Watchlist")[1].split(
            "## Zero-Overlap"
        )[0]
        self.assertIn("Priority", actionable)
        self.assertNotIn("Too Juiced", actionable)
        self.assertNotIn("Lower Tier", actionable)
        self.assertIn("Jamal Murray", watch)
        self.assertIn("Over 2.5 (Main) / -110", watch)
        self.assertNotIn("Over 3.5 (Main) / -125", watch)
        self.assertNotIn("Duncan Robinson", watch)
        self.assertNotIn("Jayson Tatum", watch)
        self.assertNotIn("Austin Reaves", watch)

    def test_empty_actionable_table_has_only_the_required_no_play_line(self):
        report = generate_markdown_report(
            [self._prediction(
                "game", "Strong", "rebounds", line=5.5,
                game_time="2026-12-20T19:00:00-05:00", tier="STRONG LEAN",
            )],
            generated_at=datetime.fromisoformat("2026-12-19T18:00:00-05:00"),
        )
        actionable = report.split("## Actionable Individual NBA Prop Plays")[1].split(
            "## Key Player & Market Watchlist"
        )[0]
        self.assertEqual(
            actionable.count("No TOP PRIORITY straight plays qualify on today's slate."),
            1,
        )
        self.assertNotIn("| Start ET |", actionable)

    def test_core_ring_renders_two_or_three_qualified_unique_players(self):
        generated = datetime.fromisoformat("2026-12-19T18:00:00-05:00")
        common = {
            "tier": "TOP PRIORITY", "eligible": True, "side": "over",
            "line_edge": 5, "probability_over": 0.7, "projected_minutes": 34,
            "season_minutes": 34, "points_floor": 20, "rebounds_floor": 5,
            "assists_floor": 4, "odds": -185, "primary_star": True,
            "tier": "PARLAY_ONLY", "parlay_only": True, "is_alternate": True,
        }
        core = [
            self._prediction(
                f"core-{i}", f"Core {i}", "pra", line=20.5,
                game_time="2026-12-20T19:00:00-05:00",
                **{**common, "team": f"C{i}", "l10_hit_rate": 0.9, "days_rest": 1},
            )
            for i in range(4)
        ]
        incomplete = {**core[0], "player": "Incomplete", "team": "CI", "l10_hit_rate": None}
        tickets = build_zero_overlap_tickets([incomplete, *core])
        report = generate_markdown_report(
            [incomplete, *core], parlays=tickets, generated_at=generated,
        )
        core_section = report.split("## Zero-Overlap Parlay Tickets")[1]
        self.assertNotIn("Unavailable:", core_section)
        self.assertNotIn("Incomplete", core_section)
        self.assertIn("Combined odds: +266", core_section)
        self.assertEqual(core_section.count("| Core "), 3)

    def test_ring_caps_at_three_legs_and_reports_actual_combined_odds(self):
        generated = datetime.fromisoformat("2026-12-19T18:00:00-05:00")
        common = {
            "tier": "TOP PRIORITY", "eligible": True, "side": "over",
            "line_edge": 5, "probability_over": 0.7, "projected_minutes": 34,
            "season_minutes": 34, "points_floor": 20, "rebounds_floor": 5,
            "assists_floor": 4, "l10_hit_rate": 0.9, "days_rest": 1,
            "odds": -185, "primary_star": True,
            "tier": "PARLAY_ONLY", "parlay_only": True, "is_alternate": True,
        }
        core = [
            self._prediction(
                f"core-{i}", f"Core {i}", "pra", line=20.5,
                game_time="2026-12-20T19:00:00-05:00", **{**common, "team": f"C{i}"},
            )
            for i in range(3)
        ]
        report = generate_markdown_report(core, parlays=build_zero_overlap_tickets(core), generated_at=generated)
        section = report.split("## Zero-Overlap Parlay Tickets")[1]
        self.assertNotIn("Unavailable:", section)
        self.assertIn("Combined odds: +266", section)
        for i in range(3):
            self.assertIn(f"| C{i} | BBB @ AAA | Core {i} |", section)

    def test_pra_price_and_expanded_ring_window_are_rendered(self):
        generated = datetime.fromisoformat("2026-12-19T18:00:00-05:00")
        pra = self._prediction(
            "pra", "Starter", "pra", line=20.5, odds=-160,
            season_minutes=28, team="AAA", game_time="2026-12-20T19:00:00-05:00",
        )
        assists = self._prediction(
            "assists", "Other", "assists", line=3.5, odds=-135,
            season_minutes=28, team="BBB", game_time="2026-12-20T19:00:00-05:00",
        )
        non_pra = {**assists, "player": "Too Expensive", "odds": -196}
        report = generate_markdown_report(
            [pra, assists, non_pra], parlays=build_zero_overlap_tickets([pra, assists]),
            generated_at=generated,
        )
        ring = report.split("## Zero-Overlap Parlay Tickets")[1]
        individual = report.split("## Actionable Individual NBA Prop Plays")[1].split(
            "## Key Player & Market Watchlist"
        )[0]
        self.assertIn("Combined odds: +183", ring)
        self.assertIn("| AAA | BBB @ AAA | Starter |", ring)
        self.assertIn("| AAA | BBB @ AAA | Starter |", individual)
        self.assertNotIn("Too Expensive", individual)


if __name__ == "__main__":
    unittest.main()
