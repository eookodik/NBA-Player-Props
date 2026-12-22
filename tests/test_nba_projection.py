import unittest

from scripts.nba_projection import (
    MAX_PLAYERS_PER_TEAM,
    STAT_THRESHOLDS,
    _tier_for,
    apply_guardrails,
    build_parlay_tickets,
    build_zero_overlap_tickets,
    lotto_eligible,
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
        },
        "league_defensive_allowance": {
            "points": 20,
            "rebounds": 5,
            "assists": 4,
            "threes": 2,
        },
        "defensive_allowance_available": {
            "points": True,
            "rebounds": True,
            "assists": True,
            "threes": True,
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
    def test_baseline_is_60_percent_season_and_40_percent_last_seven(self):
        rows = _history([10, 10, 10, 20, 20, 20, 20, 20, 20, 20])
        projection = project_player_prop(
            _player(),
            "player_points",
            rows,
            _target(),
            line=10.5,
            odds_offers=[_offer(10.5)],
        )
        # Season average 17, last-seven average 20: 0.6*17 + 0.4*20.
        self.assertAlmostEqual(projection.projected_value, 18.2)
        self.assertEqual(projection.sample_size, 10)
        self.assertEqual(projection.tier, "TOP PRIORITY")

    def test_last_seven_uses_available_games_without_minimum_seven(self):
        projection = project_player_prop(
            _player(),
            "points",
            _history([18, 19, 20]),
            _target(),
            line=10.5,
            odds_offers=[_offer(10.5)],
        )
        self.assertTrue(projection.eligible)
        self.assertEqual(projection.sample_size, 3)
        self.assertAlmostEqual(projection.projected_value, 19.0)

    def test_main_and_alternate_price_limits_and_best_cushion(self):
        rows = _history([20] * 8)
        offers = [
            _offer(15.5, odds=-135),
            _offer(
                14.5,
                odds=-185,
                market="player_points_alternate",
                alternate=True,
            ),
            _offer(13.5, odds=-186, market="player_points_alternate", alternate=True),
            _offer(12.5, odds=-120, bookmaker="OtherBook"),
        ]
        projection = project_player_prop(
            _player(),
            "points",
            rows,
            _target(),
            line=15.5,
            odds_offers=offers,
        )
        self.assertEqual(projection.line, 14.5)
        self.assertEqual(projection.odds, -185)
        self.assertTrue(projection.eligible)

    def test_high_cushion_is_not_rejected_by_negative_raw_unit_ev(self):
        rows = _history([0, 0, 0, 0, 0, 0, 100, 100])
        projection = project_player_prop(
            _player(),
            "points",
            rows,
            _target(),
            line=20.5,
            odds_offers=[_offer(20.5, odds=-135)],
        )
        self.assertGreaterEqual(projection.cushion, 4.5)
        self.assertLess(projection.raw_unit_edge, 0)
        self.assertTrue(projection.eligible)

    def test_exact_cushion_boundary_is_inclusive(self):
        for market, (minimum_line, strong, top) in STAT_THRESHOLDS.items():
            self.assertEqual(_tier_for(market, strong - 1e-13), "STRONG LEAN")
            self.assertEqual(_tier_for(market, top - 1e-13), "TOP PRIORITY")
            self.assertIsNone(_tier_for(market, strong - 1e-5))
            self.assertGreaterEqual(minimum_line, 0)

    def test_minimum_line_and_24_minute_boundaries_are_inclusive(self):
        rows = _history([20] * 8, minutes=24)
        accepted = project_player_prop(
            _player(),
            "points",
            rows,
            _target(),
            line=10.5,
            odds_offers=[_offer(10.5, odds=-135)],
        )
        below_line = project_player_prop(
            _player(),
            "points",
            rows,
            _target(),
            line=10.49,
            odds_offers=[_offer(10.49, odds=-135)],
        )
        self.assertTrue(accepted.eligible)
        self.assertNotIn("LOW_MINUTES", accepted.reasons)
        self.assertTrue(apply_guardrails(accepted).passed)
        self.assertIn("LINE_BELOW_MINIMUM", below_line.reasons)

    def test_stat_specific_lines_and_priority_cushions(self):
        examples = {
            "points": (10.5, 4.5, 15.0),
            "rebounds": (4.5, 2.0, 6.5),
            "assists": (3.5, 1.8, 5.3),
            "threes": (1.5, 1.0, 2.5),
        }
        for market, (line, cushion, stat_value) in examples.items():
            with self.subTest(market=market):
                rows = [
                    {
                        "game_date": f"2026-01-{index + 1:02d}",
                        "game_status": "completed",
                        "stats": {market: stat_value},
                        "minutes": 30,
                    }
                    for index in range(8)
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

    def test_main_price_worse_than_minus_135_is_rejected(self):
        projection = project_player_prop(
            _player(),
            "points",
            _history([20] * 8),
            _target(),
            line=10.5,
            odds_offers=[_offer(10.5, odds=-136)],
        )
        self.assertFalse(projection.eligible)
        self.assertIn("ODDS_UNAVAILABLE", projection.reasons)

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
        self.assertIn("LOW_MINUTES", low_minutes.reasons)
        self.assertFalse(apply_guardrails(low_minutes).passed)

        out = project_player_prop(_player(status="out"), **kwargs)
        doubtful = project_player_prop(_player(status="doubtful"), **kwargs)
        questionable = project_player_prop(_player(status="questionable"), **kwargs)
        self.assertIn("INJURY_OUT", out.reasons)
        self.assertIn("INJURY_OUT", doubtful.reasons)
        self.assertNotIn("INJURY_OUT", questionable.reasons)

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
        self.assertEqual(tickets[0].size, 5)
        self.assertEqual(
            sum(leg["tier"] == "STRONG LEAN" for leg in tickets[0].legs), 3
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
            "market": "points", "line": 20.5, "line_edge": 5,
            "probability_over": 0.70, "projected_minutes": 34,
            "points_floor": 20, "rebounds_floor": 5, "assists_floor": 4,
            "pace_factor": 1, "usage_proxy": 1,
            **changes,
        }

    def core(self, index=0, **changes):
        return self.leg(index, **{"l10_hit_rate": 0.9, "days_rest": 1, "season_minutes": 34, "injury_status": "available", **changes})

    def lotto(self, index=0, **changes):
        return self.leg(index, **{"market": "threes", "line": 2.5, "l10_hit_rate": 0.7, "days_rest": 1, **changes})

    def test_core_and_lotto_never_overlap_and_carry_stakes(self):
        legs = [self.core(i) for i in range(4)] + [self.lotto(i) for i in range(4, 10)]
        legs.append(self.lotto(0, player="Player-0", player_id="other"))
        tickets = build_zero_overlap_tickets(legs)
        self.assertEqual([(t.size, t.name, t.stake) for t in tickets], [(4, "4-Leg Solid Core", 5.0), (6, "6-Leg Lotto", 2.0)])
        names = [leg["player"].replace("-", " ").lower() for t in tickets for leg in t.legs]
        self.assertEqual(len(set(names)), 10)
        self.assertEqual(len({leg["team"] for leg in tickets[0].legs}), 4)

    def test_core_gate_rejects_risky_legs(self):
        self.assertTrue(solid_core_eligible(self.core()))
        for changes in (
            {"market": "threes"}, {"market": "assists"}, {"l10_hit_rate": 0.7}, {"l10_hit_rate": None},
            {"days_rest": None}, {"season_minutes": 29.9},
            {"injury_status": "questionable"}, {"injury_status": "out"}, {"injury_status": "doubtful"},
        ):
            with self.subTest(changes=changes):
                self.assertFalse(solid_core_eligible(self.core(**changes)))

    def test_back_to_back_alpha_requires_all_thresholds_and_confirmed_status(self):
        alpha = self.core(days_rest=0, season_minutes=32, l10_hit_rate=0.85, injury_status="active")
        self.assertTrue(solid_core_eligible(alpha))
        for changes in (
            {"season_minutes": 31.99}, {"l10_hit_rate": 0.849},
            {"l10_hit_rate": None}, {"injury_status": "questionable"},
            {"injury_status": "unknown"}, {"injury_status": None},
        ):
            with self.subTest(changes=changes):
                leg = {**alpha, **changes}
                self.assertFalse(solid_core_eligible(leg))
                self.assertTrue(lotto_eligible(leg))

    def test_core_builds_three_or_four_legs_without_weakening_constraints(self):
        for count in (2, 3, 4, 5):
            with self.subTest(count=count):
                tickets = build_zero_overlap_tickets([self.core(i) for i in range(count)])
                if count < 3:
                    self.assertEqual(tickets, ())
                else:
                    self.assertEqual(tickets[0].size, min(count, 4))
                    self.assertEqual(len(tickets[0].legs), min(count, 4))
                    self.assertEqual(tickets[0].stake, 5.0)
        legs = [self.core(0), self.core(1), self.core(2, team="T1")]
        self.assertEqual(build_zero_overlap_tickets(legs), ())

    def test_back_to_back_heavy_alpha_projection_is_adjusted_before_offer_selection(self):
        rows = _history([23, 24, 25, 26, 27, 23, 24, 25, 26, 27], minutes=32)
        target = _target(game_date="2026-01-11")
        rows[-1]["minutes"] = 38
        offers = [_offer(20.5), _offer(21.5)]
        heavy = project_player_prop(_player(status="active"), "points", rows, target, line=20.5, odds_offers=offers)
        rows[-1]["minutes"] = 37.99
        light = project_player_prop(_player(status="active"), "points", rows, target, line=20.5, odds_offers=offers)
        self.assertAlmostEqual(heavy.projected_value, light.projected_value * 0.95)
        self.assertAlmostEqual(heavy.line_edge, heavy.projected_value - heavy.line)
        self.assertLess(heavy.probability_over, light.probability_over)
        self.assertEqual(heavy.line, 20.5)
        self.assertTrue(solid_core_eligible(heavy))

        rows[-1]["minutes"] = 38
        unknown = project_player_prop(_player(status=None), "points", rows, target, line=20.5, odds_offers=offers)
        self.assertAlmostEqual(unknown.projected_value, light.projected_value)
        self.assertFalse(solid_core_eligible(unknown))
        rested = project_player_prop(_player(status="active"), "points", rows, _target(game_date="2026-01-12"), line=20.5, odds_offers=offers)
        self.assertAlmostEqual(rested.projected_value, light.projected_value)

    def test_haircut_uses_each_offer_l10_and_can_reject_an_offer(self):
        rows = _history([21, 21, 25, 25, 25, 25, 25, 25, 25, 25], minutes=32)
        rows[-1]["minutes"] = 38
        target = _target(game_date="2026-01-11")
        player = _player(status="active")
        # 20.5 has a 100% hit rate and is haircutted; 21.5 has 80% and is not.
        projection = project_player_prop(player, "points", rows, target, line=20.5, odds_offers=[_offer(20.5), _offer(21.5)])
        self.assertEqual(projection.line, 21.5)
        self.assertAlmostEqual(projection.projected_value, projection.season_average * 0.6 + projection.recent_average * 0.4)
        self.assertFalse(solid_core_eligible(projection))

    def test_core_allows_one_player_per_team(self):
        legs = [self.core(i, team="same") for i in range(4)]
        self.assertEqual(build_zero_overlap_tickets(legs), ())

    def test_lotto_pool_takes_threes_b2b_and_streaky_but_not_out(self):
        self.assertTrue(lotto_eligible(self.lotto()))
        self.assertTrue(lotto_eligible(self.core(days_rest=0)))
        self.assertTrue(lotto_eligible(self.core(l10_hit_rate=0.7)))
        self.assertFalse(lotto_eligible(self.core()))
        self.assertFalse(lotto_eligible(self.lotto(line=1.5)))
        self.assertFalse(lotto_eligible(self.lotto(injury_status="out")))

    def test_questionable_top_priority_is_capped(self):
        rows = _history([24] * 10)
        player = {**_player(), "injury_status": "questionable"}
        offer = _offer(20.5)
        projection = project_player_prop(player, "points", rows, _target(), line=20.5, odds_offers=[offer])
        self.assertNotEqual(projection.tier, "TOP PRIORITY")

    def test_rest_days_and_l10_hit_rate(self):
        rows = _history([24] * 10)
        target = _target(game_date="2026-01-12")
        projection = project_player_prop(_player(), "points", rows, target, line=20.5, odds_offers=[_offer(20.5)])
        self.assertEqual(projection.days_rest, 1)
        self.assertEqual(projection.l10_hit_rate, 1.0)
        self.assertEqual(projection.last_game_minutes, 30)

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
        self.assertTrue(zero_overlap_eligible(self.leg(probability_over=0.64, projected_minutes=30)))
        for changes in (
            {"probability_over": 0.639999}, {"probability_over": None},
            {"probability_over": float("nan")}, {"projected_minutes": 29.999},
            {"points_floor": 15.49}, {"points_floor": None}, {"line": 14.5},
            {"player": "Daniel Gafford", "market": "rebounds", "projected_minutes": 24, "rebounds_floor": 8},
        ):
            with self.subTest(changes=changes):
                self.assertFalse(zero_overlap_eligible(self.leg(**changes)))
        self.assertTrue(zero_overlap_eligible(self.leg(points_floor=10, rebounds_floor=8, line=14.5)))
        self.assertTrue(zero_overlap_eligible(self.leg(points_floor=10, assists_floor=8)))

    def test_shootout_primary_star_boost_and_blowout_penalty(self):
        neutral = self.leg(team_total_proxy=112, opponent_total_proxy=112, league_team_total=112)
        shootout = {**neutral, "pace_factor": 1.08, "team_total_proxy": 125, "opponent_total_proxy": 124}
        self.assertGreater(zero_overlap_rank(shootout), zero_overlap_rank(neutral))
        role = {**shootout, "usage_proxy": 0.4}
        self.assertGreater(zero_overlap_rank(shootout), zero_overlap_rank(role))
        self.assertLess(zero_overlap_rank({**role, "opponent_total_proxy": 100}), zero_overlap_rank(role))

    def test_insufficient_players_do_not_shorten_lotto(self):
        self.assertEqual(build_zero_overlap_tickets([self.lotto(i) for i in range(5)]), ())
        tickets = build_zero_overlap_tickets([self.core(i) for i in range(8)])
        self.assertEqual([ticket.size for ticket in tickets], [4])

    def test_pra_projects_sum_and_requires_every_component(self):
        rows = _history([24] * 8)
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
