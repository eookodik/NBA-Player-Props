import unittest

from scripts.nba_projection import (
    MAX_PLAYERS_PER_TEAM,
    STAT_THRESHOLDS,
    _tier_for,
    _probability_tier,
    _blowout_quarter_discount,
    apply_guardrails,
    build_parlay_tickets,
    build_zero_overlap_tickets,
    project_player_prop,
    solid_core_eligible,
    zero_overlap_eligible,
    zero_overlap_rank,
)


def _history(points, minutes=30):
    return [
        {
            "game_id": str(index),
            "game_date": f"2026-01-{index + 1:02d}",
            "game_status": "completed",
            "stats": {
                "points": value,
                "rebounds": 5,
                "assists": 4,
                "threes": 2,
                "3pt_attempted": 7,
            },
            "minutes": minutes,
        }
        for index, value in enumerate(points)
    ]


def _target(**changes):
    target = {
        "game_id": "game-1",
        "game_status": "scheduled",
        "team_pace": 100,
        "opponent_pace": 100,
        "league_pace": 100,
        "defensive_allowance": {
            "points": 20,
            "rebounds": 5,
            "assists": 4,
            "threes": 2,
            "pra": 29,
        },
        "league_defensive_allowance": {
            "points": 20,
            "rebounds": 5,
            "assists": 4,
            "threes": 2,
            "pra": 29,
        },
        "defensive_allowance_available": {
            "points": True,
            "rebounds": True,
            "assists": True,
            "threes": True,
            "pra": True,
        },
        "is_home": False,
        "matchup_data_complete": True,
    }
    target.update(changes)
    return target


def _player(name="Player One", player_id="p1", team_id="t1", status="available"):
    return {
        "player": name,
        "player_id": player_id,
        "team_id": team_id,
        "team": team_id,
        "injury_status": status,
    }


def _offer(line, odds=-135, market="player_points", alternate=False, **changes):
    offer = {
        "event_id": "event-1",
        "game_id": "game-1",
        "player": "Player One",
        "player_id": "p1",
        "market": market,
        "line": line,
        "odds": odds,
        "side": "over",
        "bookmaker": "FanDuel",
        "game_status": "scheduled",
        "locked": False,
        "is_alternate": alternate,
    }
    offer.update(changes)
    return offer


class ProjectionTests(unittest.TestCase):
    def test_probability_tiers_use_unrounded_edge_and_win_chance(self):
        self.assertEqual(_probability_tier(0.58, 0.06), "TOP PRIORITY")
        self.assertEqual(_probability_tier(0.5799, 0.06), "STRONG LEAN")
        self.assertEqual(_probability_tier(0.55, 0.03), "STRONG LEAN")
        self.assertIsNone(_probability_tier(0.5499, 0.06))
        self.assertIsNone(_probability_tier(0.90, 0.0299))

    def test_minutes_and_rates_blend_all_horizons_before_matchup(self):
        rows = _history([10] * 5 + [20] * 5 + [30] * 5)
        for index, row in enumerate(rows):
            row["minutes"] = 20 if index < 5 else 30 if index < 10 else 40
        result = project_player_prop(
            _player(), "points", rows,
            _target(pace_factor=1.1, defense_factor={"points": 1.2}),
            line=10.5, odds_offers=[_offer(10.5)],
        )
        minutes = 0.5 * 40 + 0.3 * 35 + 0.2 * 30
        rate = 0.4 * (300 / 450) + 0.35 * (250 / 350) + 0.25 * (150 / 200)
        self.assertAlmostEqual(result.projected_minutes, minutes)
        self.assertAlmostEqual(result.projected_value, rate * minutes * 1.1 * 1.2)
        self.assertAlmostEqual(result.edge, result.probability_over - 135 / 235)

    def test_six_of_ten_elite_shooter_is_not_blocked(self):
        rows = _history([20] * 30, minutes=23)
        makes = [5] * 20 + [2, 4, 2, 4, 2, 4, 2, 4, 4, 4]
        for row, made in zip(rows, makes):
            row["stats"].update(threes=made, **{"3pt_attempted": 9})
        result = project_player_prop(
            _player(), "threes", rows, _target(point_spread=14), line=2.5,
            odds_offers=[_offer(2.5, odds=-110, market="player_threes")],
        )
        self.assertEqual(result.l10_hits, "6/10")
        self.assertGreater(result.season_three_pct, 40)
        self.assertAlmostEqual(result.projected_minutes, 23 * (1 - _blowout_quarter_discount(14)))
        self.assertGreaterEqual(result.edge, 0.06)
        self.assertTrue(result.eligible)

    def test_signed_blowout_curve_reduces_minutes_continuously(self):
        rows = _history([20] * 15, minutes=32)
        player = _player()
        baseline = project_player_prop(player, "pra", rows, _target(), line=20.5)
        for spread in (-13.49, -13.5, -16.5, -19.5, 10, 13.49, 13.5, 19.5):
            with self.subTest(spread=spread):
                result = project_player_prop(player, "pra", rows, _target(point_spread=spread), line=20.5)
                factor = 1 - _blowout_quarter_discount(spread)
                self.assertAlmostEqual(result.projected_minutes, baseline.projected_minutes * factor)
                self.assertAlmostEqual(result.projected_value, baseline.projected_value * factor)
        threes = project_player_prop(player, "threes", rows, _target(point_spread=-20), line=2.5)
        self.assertAlmostEqual(threes.projected_minutes, 32 * (1 - _blowout_quarter_discount(-20)))

    def test_sparse_return_sample_shrinks_probability_and_preserves_pushes(self):
        for line in (1.5, 2):
            with self.subTest(line=line):
                result = project_player_prop(
                    _player(), "threes", _history([20, 20]), _target(),
                    line=line, odds_offers=[_offer(line, market="player_threes")],
                )
                self.assertEqual(result.recent_games, 2)
                self.assertAlmostEqual(result.sample_credibility, 1 / 3)
                self.assertLessEqual(result.probability_over, 0.7)
                self.assertAlmostEqual(result.probability_over + result.probability_under + result.probability_push, 1)
                self.assertAlmostEqual(result.edge, result.probability_over - 135 / 235)
                self.assertAlmostEqual(result.base_probability, result.probability_over)
        full = project_player_prop(_player(), "points", _history([20] * 6), _target(), line=10.5)
        self.assertEqual(full.sample_credibility, 1)
        self.assertEqual(full.probability_over, 1)
        rows = _history([20] * 15)
        rows[-2]["game_date"] = "2026-03-01"
        rows[-1]["game_date"] = "2026-03-03"
        result = project_player_prop(_player(), "points", rows, _target(game_date="2026-03-05"), line=10.5)
        self.assertEqual(result.recent_games, 2)
        self.assertLessEqual(result.probability_over, 0.7)

    def test_blowout_curve_has_no_jump_and_is_bounded_for_either_team(self):
        discounts = [_blowout_quarter_discount(spread) for spread in (0, 4, 8.49, 8.5, 8.51, 12, 20, 100)]
        self.assertEqual(discounts, sorted(discounts))
        self.assertLess(discounts[4] - discounts[2], 0.001)
        self.assertEqual(discounts[0], 0)
        self.assertLessEqual(discounts[-1], 0.20)
        for spread in (8.5, 20, 100):
            self.assertEqual(_blowout_quarter_discount(spread), _blowout_quarter_discount(-spread))

    def test_whole_threes_line_accounts_for_pushes(self):
        rows = _history([25] * 15)
        for index, row in enumerate(rows[-10:]):
            row["stats"]["threes"] = 3 if index < 2 else 5
        projection = project_player_prop(
            _player(), "threes", rows, _target(), line=3.0,
            odds_offers=[_offer(3.0, market="player_threes")],
        )
        self.assertTrue(projection.eligible)
        self.assertGreater(projection.probability_push, 0)
        self.assertAlmostEqual(
            projection.probability_over + projection.probability_under + projection.probability_push, 1
        )
        self.assertAlmostEqual(
            projection.raw_unit_edge,
            projection.probability_over * 100 / 135 - projection.probability_under,
        )

    def test_missing_last_five_stat_does_not_replace_it_with_older_game(self):
        rows = _history([20] * 15)
        del rows[-1]["stats"]["assists"]
        result = project_player_prop(_player(), "pra", rows, _target(), line=20.5)
        self.assertIsNone(result.projected_value)
        self.assertIn("RECENT_STATS_INCOMPLETE", result.reasons)

    def test_baseline_blends_three_per_minute_horizons(self):
        rows = _history([10, 10, 10, 20, 20, 20, 20, 20, 20, 20])
        rows = [
            {**row, "stats": {**row["stats"], "rebounds": 5, "assists": 4}}
            for row in rows
        ]
        projection = project_player_prop(
            _player(),
            "pra",
            rows,
            _target(),
            line=20.5,
            odds_offers=[_offer(20.5, market="player_points_rebounds_assists")],
        )
        # PRA season and L10 average 26; L5 averages 29.
        self.assertAlmostEqual(projection.projected_value, 26 * 0.75 + 29 * 0.25)
        self.assertEqual(projection.sample_size, 10)
        self.assertNotIn("SEASON_ROLE_NOT_QUALIFIED", projection.reasons)

    def test_last_five_uses_available_games_without_minimum_five(self):
        rows = [
            {**row, "stats": {**row["stats"], "rebounds": 5, "assists": 4}}
            for row in _history([18, 19, 20])
        ]
        projection = project_player_prop(
            _player(),
            "pra",
            rows,
            _target(),
            line=20.5,
            odds_offers=[_offer(20.5, market="player_points_rebounds_assists")],
        )
        self.assertEqual(projection.sample_size, 3)
        self.assertAlmostEqual(projection.projected_value, 28.0)

    def test_main_and_alternate_price_limits_and_best_cushion(self):
        rows = _history([20] * 15)
        offers = [
            _offer(21.5, odds=-135, market="player_points_rebounds_assists"),
            _offer(
                20.5,
                odds=-185,
                market="player_points_rebounds_assists_alternate",
                alternate=True,
            ),
            _offer(19.5, odds=-186, market="player_points_rebounds_assists_alternate", alternate=True),
            _offer(20.5, odds=-120, market="player_points_rebounds_assists", bookmaker="OtherBook"),
        ]
        projection = project_player_prop(
            _player(),
            "pra",
            rows,
            _target(),
            line=21.5,
            odds_offers=offers,
        )
        self.assertEqual(projection.line, 21.5)
        self.assertEqual(projection.odds, -135)
        self.assertTrue(projection.eligible)

    def test_high_cushion_does_not_override_negative_probability_edge(self):
        rows = _history([0, 0, 0, 0, 150] + [25] * 10)
        projection = project_player_prop(
            _player(),
            "pra",
            rows,
            _target(),
            line=20.5,
            odds_offers=[_offer(
                20.5, market="player_points_rebounds_assists_alternate",
                odds=-275, alternate=True,
            )],
        )
        self.assertGreaterEqual(projection.cushion, 4.5)
        self.assertLess(projection.raw_unit_edge, 0)
        self.assertFalse(projection.eligible)
        self.assertLess(projection.edge, 0)
        self.assertIsNone(projection.tier)
        self.assertIn("EDGE_OR_WIN_PROBABILITY_BELOW_THRESHOLD", projection.reasons)

    def test_exact_cushion_boundary_is_inclusive(self):
        for market, (minimum_line, strong, top) in STAT_THRESHOLDS.items():
            self.assertEqual(_tier_for(market, strong - 1e-13), "STRONG LEAN")
            self.assertEqual(_tier_for(market, top - 1e-13), "TOP PRIORITY")
            self.assertIsNone(_tier_for(market, strong - 1e-5))
            self.assertGreaterEqual(minimum_line, 0)

    def test_minimum_line_and_24_minute_boundaries_are_inclusive(self):
        rows = _history([20] * 15, minutes=24)
        accepted = project_player_prop(
            _player(),
            "pra",
            rows,
            _target(),
            line=20.5,
            odds_offers=[_offer(20.5, market="player_points_rebounds_assists", odds=-135)],
        )
        below_line = project_player_prop(
            _player(),
            "pra",
            rows,
            _target(),
            line=20.49,
            odds_offers=[_offer(20.49, market="player_points_rebounds_assists", odds=-135)],
        )
        self.assertTrue(accepted.eligible)
        self.assertTrue(apply_guardrails(accepted).passed)
        self.assertTrue(below_line.eligible)

    def test_stat_specific_lines_and_priority_cushions(self):
        examples = {
            "points": (10.5, 4.5, 15.0),
            "rebounds": (4.5, 2.0, 6.5),
            "assists": (3.5, 1.8, 5.3),
            "threes": (2.5, 1.5, 4.0),
        }
        for market, (line, cushion, stat_value) in examples.items():
            with self.subTest(market=market):
                rows = _history([stat_value] * 15)
                if market == "threes":
                    for row in rows:
                        row["stats"]["3pt_attempted"] = 7
                        row["stats"]["threes"] = 4
                else:
                    rows = [
                        {
                            **row,
                            "stats": {
                                **row["stats"],
                                "points": 20,
                                "rebounds": 6 if market == "rebounds" else 5,
                                "assists": 4 if market == "assists" else 4,
                                market: stat_value,
                            },
                        }
                        for row in rows
                    ]
                offer = _offer(line, market=f"player_{market}")
                projection = project_player_prop(
                    _player(),
                    f"player_{market}",
                    rows,
                    _target(),
                    line=line,
                    odds_offers=[offer],
                )
                self.assertTrue(projection.eligible)
                self.assertAlmostEqual(projection.cushion, cushion)
                self.assertEqual(projection.tier, "TOP PRIORITY")

    def test_straight_bet_price_bounds_are_inclusive(self):
        rows = _history([20] * 15)
        accepted = project_player_prop(
            _player(), "pra", rows, _target(), line=20.5,
            odds_offers=[_offer(20.5, market="player_points_rebounds_assists", odds=-165)],
        )
        rejected = project_player_prop(
            _player(), "pra", rows, _target(), line=20.5,
            odds_offers=[_offer(20.5, market="player_points_rebounds_assists", odds=-166)],
        )
        self.assertTrue(accepted.eligible)
        self.assertEqual(accepted.tier, "TOP PRIORITY")
        self.assertFalse(rejected.eligible)
        self.assertIn("ODDS_UNAVAILABLE", rejected.reasons)

    def test_alternate_lines_worse_than_cap_are_parlay_only_and_capped_at_minus_275(self):
        rows = _history([24] * 15)
        for row in rows:
            row["stats"].update(rebounds=7, assists=6, threes=4)
        market = "player_points_rebounds_assists_alternate"
        line = 20.5
        eligible = project_player_prop(
            _player(), "pra", rows, _target(), line=line,
            odds_offers=[_offer(line, market=market, odds=-275, alternate=True)],
        )
        too_expensive = project_player_prop(
            _player(), "pra", rows, _target(), line=line,
            odds_offers=[_offer(line, market=market, odds=-276, alternate=True)],
        )
        main_too_expensive = project_player_prop(
            _player(), "pra", rows, _target(), line=line,
            odds_offers=[_offer(line, market="player_points_rebounds_assists", odds=-200)],
        )
        self.assertTrue(eligible.eligible)
        self.assertEqual(eligible.tier, "PARLAY_ONLY")
        self.assertTrue(eligible.parlay_only)
        self.assertFalse(too_expensive.eligible)
        self.assertFalse(main_too_expensive.eligible)

    def test_draftkings_offer_is_accepted_for_supported_market(self):
        rows = _history([20] * 15)
        projection = project_player_prop(
            _player(), "pra", rows, _target(), line=20.5,
            odds_offers=[_offer(
                20.5, market="player_points_rebounds_assists",
                bookmaker="DraftKings", odds=-165,
            )],
        )
        self.assertTrue(projection.eligible)
        self.assertEqual(projection.bookmaker, "DraftKings")

    def test_alternate_price_and_spread_are_continuous_inputs(self):
        rows = _history([30] * 15)
        player = _player()
        line = 20.5
        offer = _offer(
            line, odds=-265, alternate=True, market="player_points_rebounds_assists_alternate",
        )
        accepted = project_player_prop(
            player, "pra", rows, _target(point_spread=-11.49),
            line=line, odds_offers=[offer],
        )
        rejected_spread = project_player_prop(
            player, "pra", rows, _target(point_spread=-11.5),
            line=line, odds_offers=[offer],
        )
        missing_spread = project_player_prop(
            player, "pra", rows, _target(), line=line, odds_offers=[offer],
        )
        self.assertTrue(accepted.eligible)
        self.assertTrue(accepted.parlay_only)
        self.assertEqual(accepted.tier, "PARLAY_ONLY")
        self.assertTrue(rejected_spread.eligible)
        self.assertTrue(missing_spread.eligible)
        self.assertTrue(missing_spread.parlay_only)
        self.assertLess(rejected_spread.projected_minutes, accepted.projected_minutes)

    def test_threes_use_offered_lines_without_volume_gate(self):
        rows = _history([24] * 15)
        for row in rows:
            row["stats"]["threes"] = 4
            row["stats"]["3pt_attempted"] = 7
        player = _player()
        offer = _offer(2.5, market="player_threes")
        eligible = project_player_prop(
            player, "threes", rows, _target(), line=2.5, odds_offers=[offer],
        )
        blocked_high_line = project_player_prop(
            player, "threes", rows, _target(), line=3.5,
            odds_offers=[_offer(3.5, market="player_threes_alternate", alternate=True)],
        )
        stepped_down = project_player_prop(
            player,
            "threes",
            rows,
            _target(),
            line=3.5,
            odds_offers=[
                _offer(3.5, market="player_threes_alternate", alternate=True),
                _offer(2.5, market="player_threes"),
            ],
        )
        self.assertTrue(eligible.eligible)
        self.assertEqual(eligible.season_minutes, 30)
        self.assertTrue(blocked_high_line.eligible)
        self.assertTrue(stepped_down.eligible)
        self.assertEqual(stepped_down.line, 3.5)
        low_volume_rows = [{**row, "stats": {**row["stats"], "3pt_attempted": 5.49}} for row in rows]
        low_efficiency_rows = [
            {**row, "stats": {**row["stats"], "threes": 2}} for row in rows
        ]
        low_volume = project_player_prop(
            player, "threes", low_volume_rows, _target(), line=2.5,
            odds_offers=[offer],
        )
        low_efficiency = project_player_prop(
            player, "threes", low_efficiency_rows, _target(), line=2.5,
            odds_offers=[offer],
        )
        self.assertNotIn("NOT_QUALIFIED_VOLUME_SHOOTER", low_volume.reasons)
        self.assertNotIn("NOT_QUALIFIED_VOLUME_SHOOTER", low_efficiency.reasons)
        self.assertLess(low_efficiency.projected_value, eligible.projected_value)

    def test_primary_star_uses_role_thresholds_only(self):
        rows = _history([24] * 15, minutes=32)
        player = _player()
        projection = project_player_prop(
            player, "pra", rows, _target(), line=20.5,
            odds_offers=[_offer(20.5, market="player_points_rebounds_assists")],
        )
        unknown = project_player_prop(
            _player(),
            "pra",
            _history([24] * 14, minutes=27),
            _target(),
            line=20.5,
            odds_offers=[_offer(20.5, market="player_points_rebounds_assists")],
        )
        self.assertTrue(projection.primary_star)
        self.assertFalse(unknown.primary_star)
        points = project_player_prop(
            player, "points", rows, _target(), line=20.5,
            odds_offers=[_offer(20.5)],
        )
        self.assertTrue(points.eligible)
        self.assertNotIn("POINTS_BLOCKED", points.reasons)

    def test_season_role_thresholds_are_inclusive_and_independent(self):
        def projection(count=15, minutes=28, points=13):
            return project_player_prop(
                _player(), "rebounds", _history([points] * count, minutes=minutes),
                _target(), line=4.5,
                odds_offers=[_offer(4.5, market="player_rebounds")],
            )

        self.assertTrue(projection().primary_star)
        self.assertFalse(projection(count=14).primary_star)
        self.assertFalse(projection(minutes=27.99).primary_star)
        self.assertFalse(projection(points=12.99).primary_star)

    def test_season_three_point_volume_and_accuracy_boundaries(self):
        rows = _history([24] * 20)
        for index, row in enumerate(rows):
            row["stats"]["3pt_attempted"] = 5 if index % 2 == 0 else 6
            row["stats"]["threes"] = 2
        volume = project_player_prop(
            _player(), "threes", rows, _target(), line=2.5,
            odds_offers=[_offer(2.5, market="player_threes")],
        )
        self.assertEqual(volume.season_three_pa_per_game, 5.5)
        self.assertNotIn("NOT_QUALIFIED_VOLUME_SHOOTER", volume.reasons)
        rows = rows[:18]
        for index, row in enumerate(rows):
            row["stats"]["3pt_attempted"] = 6 if index < 10 else 5
            row["stats"]["threes"] = 2 if index < 16 else 1
        accuracy = project_player_prop(
            _player(), "threes", rows, _target(), line=2.5,
            odds_offers=[_offer(2.5, market="player_threes")],
        )
        self.assertEqual(accuracy.season_three_pct, 34)
        self.assertNotIn("NOT_QUALIFIED_VOLUME_SHOOTER", accuracy.reasons)

    def test_minutes_injury_lock_and_missing_matchup_fail_closed(self):
        rows = _history([20] * 8, minutes=23.99)
        kwargs = dict(
            market="points",
            history=rows,
            target=_target(),
            line=10.5,
            odds_offers=[_offer(10.5)],
        )
        low_minutes = project_player_prop(_player(), **kwargs)
        self.assertNotIn("LOW_MINUTES", low_minutes.reasons)

        out = project_player_prop(_player(status="out"), **kwargs)
        ir = project_player_prop(_player(status="IR"), **kwargs)
        doubtful = project_player_prop(_player(status="doubtful"), **kwargs)
        questionable = project_player_prop(_player(status="questionable"), **kwargs)
        self.assertIn("INJURY_OUT", out.reasons)
        self.assertIn("INJURY_OUT", ir.reasons)
        self.assertFalse(apply_guardrails(ir).passed)
        self.assertIn("INJURY_OUT", doubtful.reasons)
        self.assertNotIn("INJURY_OUT", questionable.reasons)

        live_ir = project_player_prop(
            _player(), **{**kwargs, "target": _target(injury_statuses=[
                {"player_id": "p1", "player": "Player One", "status": "IR"},
            ])}
        )
        self.assertIn("INJURY_OUT", live_ir.reasons)

        locked = project_player_prop(
            _player(),
            "points",
            _history([20] * 8),
            _target(game_status="started"),
            line=10.5,
            odds_offers=[_offer(10.5)],
        )
        self.assertIn("GAME_LOCK", locked.reasons)

        missing_context = project_player_prop(
            _player(),
            "points",
            _history([20] * 8),
            _target(team_pace=None, defensive_allowance=None),
            line=10.5,
            odds_offers=[_offer(10.5)],
        )
        self.assertFalse(missing_context.eligible)
        self.assertIn("PACE_UNAVAILABLE", missing_context.reasons)
        self.assertIn("DEFENSIVE_ALLOWANCE_UNAVAILABLE", missing_context.reasons)


class ParlayTests(unittest.TestCase):
    def _leg(self, name, tier, cushion, team, player_id=None):
        return {
            "player": name,
            "player_id": player_id,
            "team": team,
            "tier": tier,
            "cushion": cushion,
            "raw_unit_edge": -0.5,
            "eligible": True,
            "side": "over",
        }

    def test_top_priority_wins_duplicate_player_and_tickets_are_disjoint(self):
        legs = [
            self._leg("A One", "STRONG LEAN", 4.0, "A", "a1"),
            self._leg("A-One", "TOP PRIORITY", 1.0, "A", "a1"),
        ]
        legs.extend(
            self._leg(f"Player {index}", "TOP PRIORITY", 1.0, f"T{index % 5}", f"p{index}")
            for index in range(2, 11)
        )
        tickets = build_parlay_tickets(legs, tickets=3, min_size=3, max_size=3)
        self.assertEqual(len(tickets), 3)
        all_players = []
        for ticket in tickets:
            self.assertEqual(ticket.size, 3)
            self.assertTrue(all(leg["tier"] == "TOP PRIORITY" for leg in ticket.legs))
            team_counts = {}
            for leg in ticket.legs:
                team_counts[leg["team"]] = team_counts.get(leg["team"], 0) + 1
                all_players.append(leg["player_id"])
            self.assertLessEqual(max(team_counts.values()), MAX_PLAYERS_PER_TEAM)
        self.assertEqual(len(all_players), len(set(all_players)))

    def test_strong_leans_fill_only_when_fewer_than_three_tops_exist(self):
        top_and_strong = [
            self._leg(f"Top {index}", "TOP PRIORITY", 5 - index, f"T{index}", f"t{index}")
            for index in range(2)
        ]
        top_and_strong.extend(
            self._leg(f"Strong {index}", "STRONG LEAN", 3.0, f"S{index}", f"s{index}")
            for index in range(3)
        )
        tickets = build_parlay_tickets(top_and_strong, tickets=1)
        self.assertEqual(len(tickets), 1)
        self.assertEqual(tickets[0].size, 3)
        self.assertEqual(
            sum(leg["tier"] == "STRONG LEAN" for leg in tickets[0].legs), 1
        )

        three_top = [
            self._leg(f"Top {index}", "TOP PRIORITY", 5 - index, f"T{index}", f"t{index}")
            for index in range(3)
        ]
        three_top.append(self._leg("Strong", "STRONG LEAN", 3.0, "S", "s"))
        ticket = build_parlay_tickets(three_top, tickets=1)[0]
        self.assertEqual(ticket.size, 3)
        self.assertTrue(all(leg["tier"] == "TOP PRIORITY" for leg in ticket.legs))

    def test_missing_identity_and_team_cap_fail_closed(self):
        missing = [
            self._leg("No team", "TOP PRIORITY", 5, "", "p1"),
            self._leg("", "TOP PRIORITY", 5, "T", ""),
            self._leg("Also no team", "TOP PRIORITY", 5, None, "p3"),
        ]
        self.assertEqual(build_parlay_tickets(missing), ())

        same_team = [
            self._leg(f"Player {index}", "TOP PRIORITY", 5, "T", f"p{index}")
            for index in range(3)
        ]
        self.assertEqual(build_parlay_tickets(same_team), ())

    def test_no_weak_legs_are_used(self):
        legs = [
            self._leg(f"Player {index}", "TOP PRIORITY", 5, f"T{index}", f"p{index}")
            for index in range(2)
        ]
        legs.append(self._leg("Weak", "WEAK", 100, "T3", "weak"))
        self.assertEqual(build_parlay_tickets(legs), ())

    def test_missing_odds_player_ids_deduplicate_normalized_names(self):
        legs = [
            self._leg("A. Player", "TOP PRIORITY", 5, "T1", "stats-id-1"),
            self._leg("A Player", "TOP PRIORITY", 4, "T2", "stats-id-2"),
            self._leg("B Player", "TOP PRIORITY", 3, "T3", "stats-id-3"),
        ]
        for leg in legs:
            leg["best_offer"] = {"bookmaker": "FanDuel"}
        self.assertEqual(build_parlay_tickets(legs), ())


class DedicatedParlayTests(unittest.TestCase):
    def leg(self, index=0, **changes):
        return {
            "player": f"Player {index}", "team": f"T{index % 8}",
            "tier": "TOP PRIORITY", "eligible": True, "side": "over",
            "market": "pra", "line": 20.5, "line_edge": 5,
            "probability_over": 0.70, "projected_minutes": 34,
            "points_floor": 20, "rebounds_floor": 5, "assists_floor": 4,
            "pace_factor": 1, "usage_proxy": 1, "odds": -115,
            **changes,
        }

    def core(self, index=0, **changes):
        return self.leg(index, **{"l10_hit_rate": 0.9, "days_rest": 1, "season_minutes": 34, "injury_status": "available", "primary_star": True, **changes})

    def threes_leg(self, index=0, **changes):
        return self.leg(index, **{"market": "threes", "line": 2.5, "l10_hit_rate": 0.7, "days_rest": 1, **changes})

    def test_core_ring_uses_unique_players_and_qualifying_combined_odds(self):
        legs = [self.core(i) for i in range(4)]
        legs.append(self.core(0, player="Player-0", player_id="other"))
        tickets = build_zero_overlap_tickets(legs)
        self.assertEqual(
            [(t.size, t.name, t.stake) for t in tickets],
            [(2, "Core Parlay Ring", 5.0)],
        )
        self.assertGreaterEqual(tickets[0].combined_odds, 180)
        self.assertLessEqual(tickets[0].combined_odds, 380)
        self.assertEqual(len({leg["player"] for leg in tickets[0].legs}), 2)
        duplicate_ids = [
            self.core(20, player_id="same-id"),
            self.core(21, player_id="same-id"),
        ]
        self.assertEqual(build_zero_overlap_tickets(duplicate_ids), ())

    def test_core_gate_rejects_only_unavailable_players(self):
        self.assertTrue(solid_core_eligible(self.core()))
        for changes in (
            {"market": "threes"}, {"market": "points"}, {"l10_hit_rate": 0.7}, {"l10_hit_rate": None},
            {"days_rest": None}, {"season_minutes": 27.9},
            {"injury_status": "questionable"},
        ):
            with self.subTest(changes=changes):
                self.assertTrue(solid_core_eligible(self.core(**changes)))
        for status in ("out", "ir", "doubtful"):
            self.assertFalse(solid_core_eligible(self.core(injury_status=status)))

    def test_back_to_back_has_no_binary_ticket_gate(self):
        alpha = self.core(days_rest=0, season_minutes=32, l10_hit_rate=0.85, injury_status="active")
        self.assertTrue(solid_core_eligible(alpha))
        for changes in (
            {"season_minutes": 31.99}, {"l10_hit_rate": 0.849},
            {"l10_hit_rate": None}, {"injury_status": "questionable"},
            {"injury_status": "unknown"}, {"injury_status": None},
        ):
            with self.subTest(changes=changes):
                leg = {**alpha, **changes}
                self.assertTrue(solid_core_eligible(leg))

    def test_core_ring_builds_two_or_three_legs_without_weakening_constraints(self):
        for count in (2, 3, 4, 5):
            with self.subTest(count=count):
                odds = -135 if count == 2 else -185
                changes = {} if count == 2 else {
                    "tier": "PARLAY_ONLY", "parlay_only": True, "is_alternate": True,
                }
                tickets = build_zero_overlap_tickets([
                    self.core(i, odds=odds, **changes) for i in range(count)
                ])
                self.assertEqual(tickets[0].size, 2 if count == 2 else 3)
                self.assertEqual(len(tickets[0].legs), tickets[0].size)
                self.assertEqual(tickets[0].stake, 5.0)
        legs = [self.core(0), self.core(1), self.core(2, team="T1")]
        self.assertEqual(
            [ticket.size for ticket in build_zero_overlap_tickets(legs)],
            [2],
        )

    def test_expanded_core_odds_window(self):
        for odds, expected in ((-160, True), (-170, False)):
            with self.subTest(odds=odds):
                tickets = build_zero_overlap_tickets([self.core(i, odds=odds) for i in range(2)])
                self.assertEqual(bool(tickets), expected)
        for odds, expected in ((-137, True), (-136, False)):
            with self.subTest(odds=odds):
                tickets = build_zero_overlap_tickets([
                    self.core(i, odds=odds, probability_over=1) for i in range(3)
                ])
                self.assertEqual(bool(tickets and tickets[0].size == 3), expected)

    def test_road_back_to_back_has_continuous_minutes_drag(self):
        rows = _history([23, 24, 25, 26, 27, 23, 24, 25, 26, 27], minutes=32)
        target = _target(game_date="2026-01-11")
        offers = [_offer(20.5), _offer(21.5)]
        standard = project_player_prop(_player(status="active"), "rebounds", rows, target, line=4.5, odds_offers=offers)
        rested = project_player_prop(_player(status="active"), "points", rows, _target(game_date="2026-01-12"), line=20.5, odds_offers=offers)
        rested_rebounds = project_player_prop(
            _player(status="active"), "rebounds", rows,
            _target(game_date="2026-01-12"), line=4.5, odds_offers=offers,
        )
        self.assertAlmostEqual(standard.projected_minutes, rested.projected_minutes - 1.2)
        self.assertAlmostEqual(
            standard.projected_value,
            rested_rebounds.projected_value * standard.projected_minutes / rested_rebounds.projected_minutes * 0.975,
        )
        self.assertEqual(standard.rest_tag, "Road B2B")
        points = project_player_prop(_player(status="active"), "points", rows, target, line=20.5, odds_offers=offers)
        self.assertAlmostEqual(
            points.projected_value,
            rested.projected_value * points.projected_minutes / rested.projected_minutes * 0.975 * 0.985,
        )
        heavy_rows = _history([23, 24, 25, 26, 27, 23, 24, 25, 26, 27], minutes=34)
        heavy = project_player_prop(
            _player(status="active"), "rebounds", heavy_rows, target,
            line=4.5, odds_offers=offers,
        )
        rested_heavy = project_player_prop(
            _player(status="active"), "rebounds", heavy_rows,
            _target(game_date="2026-01-12"), line=4.5, odds_offers=offers,
        )
        veteran = project_player_prop(
            {**_player(status="active"), "age": 30}, "rebounds", rows, target,
            line=4.5, odds_offers=offers,
        )
        expected_heavy = rested_heavy.projected_value * heavy.projected_minutes / rested_heavy.projected_minutes * 0.955
        self.assertAlmostEqual(heavy.projected_value, expected_heavy)
        self.assertAlmostEqual(veteran.projected_value, rested_rebounds.projected_value * veteran.projected_minutes / rested_rebounds.projected_minutes * 0.955)
        home = project_player_prop(
            _player(), "rebounds", rows, _target(game_date="2026-01-11", is_home=True),
            line=4.5, odds_offers=offers,
        )
        self.assertAlmostEqual(
            home.projected_value,
            rested_rebounds.projected_value * home.projected_minutes / rested_rebounds.projected_minutes * 0.99,
        )
        self.assertEqual(home.rest_tag, "Home B2B")
        rested_against_road_b2b = project_player_prop(
            _player(), "rebounds", rows,
            _target(game_date="2026-01-12", is_home=True, days_rest=1, opponent_days_rest=0),
            line=4.5, odds_offers=offers,
        )
        self.assertAlmostEqual(rested_against_road_b2b.projected_value, rested_rebounds.projected_value * 1.02)
        self.assertEqual(rested_against_road_b2b.rest_tag, "vs Opp Road B2B")

    def test_offer_selection_uses_probability_edge(self):
        rows = _history([27] * 5 + [21, 21] + [27] * 8, minutes=32)
        rows[-1]["minutes"] = 38
        target = _target(game_date="2026-01-16")
        player = _player(status="active")
        offers = [
            _offer(29.5, market="player_points_rebounds_assists"),
            _offer(30.5, market="player_points_rebounds_assists"),
        ]
        projection = project_player_prop(player, "pra", rows, target, line=29.5, odds_offers=offers)
        self.assertEqual(projection.line, 29.5)
        self.assertAlmostEqual(projection.edge, projection.probability_over - 135 / 235)

    def test_core_allows_one_player_per_team(self):
        legs = [self.core(i, team="same") for i in range(4)]
        self.assertEqual(build_zero_overlap_tickets(legs), ())

    def test_ring_allows_qualified_threes_and_points(self):
        threes = [self.threes_leg(i) for i in range(3)]
        points = [self.core(i, market="points") for i in range(3)]
        self.assertTrue(build_zero_overlap_tickets(threes))
        self.assertTrue(build_zero_overlap_tickets(points))
        qualified_threes = [
            self.core(
                i, market="threes", line=2.5, primary_star=False,
                season_three_pa_per_game=5.5, season_three_pct=34,
            )
            for i in range(2)
        ]
        self.assertEqual(len(build_zero_overlap_tickets(qualified_threes)), 1)
        qualified_threes[0]["season_three_pa_per_game"] = 5.49
        self.assertTrue(build_zero_overlap_tickets(qualified_threes))

    def test_questionable_does_not_cap_tier(self):
        rows = _history([24] * 10)
        player = {**_player(), "injury_status": "questionable"}
        offer = _offer(20.5)
        projection = project_player_prop(player, "points", rows, _target(), line=20.5, odds_offers=[offer])
        self.assertEqual(projection.tier, "TOP PRIORITY")

    def test_rest_days_and_l10_hit_rate(self):
        rows = _history([24] * 10)
        target = _target(game_date="2026-01-12")
        projection = project_player_prop(_player(), "points", rows, target, line=20.5, odds_offers=[_offer(20.5)])
        self.assertEqual(projection.days_rest, 1)
        self.assertEqual(projection.l10_hit_rate, 1.0)
        self.assertEqual(projection.last_game_minutes, 30)

    def test_l10_floor_margin_and_verified_out_usage_relaxation(self):
        rows = _history([20] * 15, minutes=32)
        for row in rows[-10:-7]:
            row["stats"]["points"] = 10
        target = _target()
        offer = _offer(20.5, market="player_points_rebounds_assists")
        standard = project_player_prop(
            _player(), "pra", rows, target, line=20.5, odds_offers=[offer],
        )
        self.assertTrue(standard.eligible)
        self.assertEqual(standard.l10_hits, "7/10")
        self.assertGreater(standard.l10_margin, 0)

        for row in rows[-10:-7]:
            row["stats"]["points"] = 10
        rows[-7]["stats"]["points"] = 10
        without_spike = project_player_prop(
            _player(), "pra", rows, target, line=20.5, odds_offers=[offer],
        )
        self.assertEqual(without_spike.l10_hits, "6/10")
        self.assertTrue(without_spike.eligible)

        target["out_costars"] = [{
            "player_id": "out-star", "team_id": "t1",
            "season_history_complete": True, "usage_percentage": 24.0,
        }]
        with_spike = project_player_prop(
            _player(), "pra", rows, target, line=20.5, odds_offers=[offer],
        )
        self.assertTrue(with_spike.direct_usage_spike)
        self.assertEqual(with_spike.usage_minutes_boost, 1.5)
        self.assertGreater(with_spike.projected_minutes, standard.projected_minutes)
        self.assertTrue(with_spike.eligible)
        self.assertEqual(with_spike.l10_hits, "6/10")

    def test_l10_does_not_replace_missing_recent_stat_with_older_game(self):
        rows = _history([24] * 11)
        rows[-1]["stats"].pop("points")
        target = _target(game_date="2026-01-13")
        projection = project_player_prop(_player(), "points", rows, target, line=20.5, odds_offers=[_offer(20.5)])
        self.assertIsNone(projection.l10_hit_rate)
        self.assertFalse(solid_core_eligible(projection))

        rows[-1]["stats"]["points"] = 24
        rows[0]["stats"].pop("points")
        projection = project_player_prop(_player(), "points", rows, target, line=20.5, odds_offers=[_offer(20.5)])
        self.assertEqual(projection.l10_hit_rate, 1.0)

    def test_thresholds_and_low_floor_role_center_fail_closed(self):
        self.assertTrue(zero_overlap_eligible(self.leg(probability_over=0.64, projected_minutes=25)))
        for changes in (
            {"probability_over": None},
            {"probability_over": float("nan")},
        ):
            with self.subTest(changes=changes):
                self.assertFalse(zero_overlap_eligible(self.leg(**changes)))
        self.assertTrue(zero_overlap_eligible(self.leg(points_floor=10, rebounds_floor=8, line=14.5)))
        self.assertTrue(zero_overlap_eligible(self.leg(points_floor=10, assists_floor=8)))
        self.assertTrue(zero_overlap_eligible(self.leg(
            parlay_only=True, is_alternate=True, odds=-265,
            probability_over=0.68, point_spread=-11.49,
            best_offer={"market": "player_points_alternate", "is_alternate": True},
        )))
        self.assertTrue(zero_overlap_eligible(self.leg(
            parlay_only=True, odds=-265, probability_over=0.679, point_spread=-10,
            best_offer={"market": "player_points_alternate", "is_alternate": True},
        )))
        self.assertTrue(zero_overlap_eligible(self.leg(
            parlay_only=True, odds=-265, probability_over=0.68, point_spread=-11.5,
            best_offer={"market": "player_points_alternate", "is_alternate": True},
        )))

    def test_shootout_primary_star_boost_and_blowout_penalty(self):
        neutral = self.leg(team_total_proxy=112, opponent_total_proxy=112, league_team_total=112)
        shootout = {**neutral, "pace_factor": 1.08, "team_total_proxy": 125, "opponent_total_proxy": 124}
        self.assertGreater(zero_overlap_rank(shootout), zero_overlap_rank(neutral))
        star_shootout = {**shootout, "primary_star": True}
        role = {**shootout, "primary_star": False}
        self.assertGreater(zero_overlap_rank(star_shootout), zero_overlap_rank(role))
        self.assertLess(zero_overlap_rank({**role, "opponent_total_proxy": 100}), zero_overlap_rank(role))
        star = self.core(30, market="pra", primary_star=True)
        regular = self.core(31, market="pra", primary_star=False)
        points = self.core(32, market="points", primary_star=True)
        self.assertGreater(zero_overlap_rank(star), zero_overlap_rank(regular))
        self.assertGreater(zero_overlap_rank(star), zero_overlap_rank(points))

    def test_ring_requires_two_to_three_qualified_legs(self):
        self.assertTrue(build_zero_overlap_tickets([self.threes_leg(i) for i in range(5)]))
        tickets = build_zero_overlap_tickets([self.core(i) for i in range(8)])
        self.assertEqual([ticket.size for ticket in tickets], [2])

    def test_pra_projects_sum_and_requires_every_component(self):
        rows = _history([24] * 15)
        target = _target()
        target["defensive_allowance"]["pra"] = 29
        target["league_defensive_allowance"]["pra"] = 29
        target["defensive_allowance_available"]["pra"] = True
        offer = _offer(20.5, market="player_points_rebounds_assists")
        projection = project_player_prop(_player(), "pra", rows, target, line=20.5, odds_offers=[offer])
        self.assertTrue(projection.eligible)
        self.assertEqual(projection.projected_value, 33)
        for row in rows:
            del row["stats"]["assists"]
        missing = project_player_prop(_player(), "pra", rows, target, line=20.5, odds_offers=[offer])
        self.assertFalse(missing.eligible)


if __name__ == "__main__":
    unittest.main()
