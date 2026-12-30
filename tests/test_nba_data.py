import unittest
from datetime import date, datetime, time, timedelta, timezone
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

from scripts import nba_data


class NbaDataTests(unittest.TestCase):
    def setUp(self):
        self.player = {
            "player_id": "42",
            "player": "Fixture Player",
            "team_id": "1",
            "team": "LAL",
        }

    def test_normalizes_real_espn_gamelog_shape_and_deduplicates(self):
        payload = {
            "names": ["MIN", "FG", "3PT", "FT", "OREB", "REB", "AST", "TO", "PTS"],
            "events": {
                "event-1": {
                    "gameDate": "2026-01-03T00:30:00Z",
                    "opponent": "BOS",
                }
            },
            "seasonTypes": [
                {
                    "categories": [
                        {
                            "events": [
                                {
                                    "eventId": "event-1",
                                    "stats": [
                                        "32:15",
                                        "7-15",
                                        "3-8",
                                        "2-2",
                                        "1",
                                        "5",
                                        "4",
                                        "2",
                                        "19",
                                    ],
                                }
                            ]
                        }
                    ]
                }
            ],
        }

        rows = nba_data._normalize_gamelog(payload, self.player, 2026)
        history = nba_data._player_history(rows + rows)["42"]

        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["game_id"], "event-1")
        self.assertEqual(rows[0]["game_date"], "2026-01-02")
        self.assertEqual(rows[0]["stats"]["threes"], 3)
        self.assertEqual(rows[0]["stats"]["3pt_attempted"], 8)
        self.assertEqual(rows[0]["stats"]["points"], 19)
        self.assertEqual(rows[0]["minutes"], 32.25)
        self.assertEqual(history["season_games"], 1)
        self.assertEqual(len(history["season_history"]), 1)

    def test_summary_labels_parse_made_attempted_values_and_allowances(self):
        def team_group(team_id, name, stats):
            return {
                "team": {"id": team_id, "displayName": name, "abbreviation": name},
                "statistics": [
                    {
                        "keys": [
                            "fieldGoalsMade-fieldGoalsAttempted",
                            "threePointFieldGoalsMade-threePointFieldGoalsAttempted",
                            "freeThrowsMade-freeThrowsAttempted",
                            "offensiveRebounds",
                            "rebounds",
                            "assists",
                            "turnovers",
                            "points",
                        ],
                        "labels": ["FG", "3PT", "FT", "OREB", "REB", "AST", "TO", "PTS"],
                        "athletes": [
                            {
                                "athlete": {"id": team_id, "displayName": name},
                                "stats": stats,
                            }
                        ],
                    }
                ],
            }

        summary = {
            "boxscore": {
                "players": [
                    team_group("1", "A", ["7-15", "3-8", "2-2", "1", "5", "4", "2", "19"]),
                    team_group("2", "B", ["5-12", "2-6", "3-4", "2", "6", "3", "1", "15"]),
                ]
            }
        }
        game = {
            "game_id": "event-1",
            "game_date": "2026-01-02",
            "home_team": {"team_id": "1"},
            "away_team": {"team_id": "2"},
        }

        stats = nba_data._normalize_player_stats(summary, game)
        derived = nba_data._boxscore_team_game_metrics(summary, game)

        self.assertEqual(stats[0]["stats"]["threes"], 3)
        self.assertEqual(stats[0]["stats"]["3pt_attempted"], 8)
        self.assertEqual(derived["1"]["points"], 15)
        self.assertEqual(derived["1"]["points_for"], 19)
        self.assertEqual(derived["1"]["threes"], 2)
        self.assertEqual(derived["1"]["three_attempts"], 6)
        self.assertIsNotNone(derived["1"]["pace"])

    def test_season_gamelog_excludes_dnp_and_missing_minutes(self):
        payload = {
            "names": ["MIN", "PTS", "REB", "AST", "3PT"],
            "events": {
                str(index): {"gameDate": f"2026-01-0{index}T19:00:00-05:00"}
                for index in (1, 2, 3)
            },
            "seasonTypes": [{"categories": [{"events": [
                {"eventId": "1", "stats": ["30", "20", "5", "5", "3-8"]},
                {"eventId": "2", "stats": ["0", "0", "0", "0", "0-0"]},
                {"eventId": "3", "stats": ["DNP", "0", "0", "0", "0-0"]},
            ]}]}],
        }
        rows = nba_data._normalize_gamelog(payload, self.player, 2026)
        self.assertEqual([row["game_id"] for row in rows], ["1"])

    def test_odds_endpoints_use_required_queries_and_new_york_date_filter(self):
        seen = []

        def fetcher(url, headers, timeout):
            seen.append(url)
            if urlsplit(url).path.endswith("/events"):
                return [
                    {"id": "inside", "commence_time": "2099-12-02T03:30:00Z"},
                    {"id": "outside", "commence_time": "2099-12-02T05:30:00Z"},
                ]
            return {}

        events = nba_data.fetch_odds_events(
            "2099-12-01",
            api_key="unit-test-key",
            fetcher=fetcher,
        )
        self.assertEqual([event["id"] for event in events], ["inside"])
        event_query = parse_qs(urlsplit(seen[0]).query)
        self.assertEqual(set(event_query), {"apiKey"})

        commence_time = "2099-12-02T03:30:00Z"
        odds = nba_data.fetch_event_odds(
            "inside",
            api_key="unit-test-key",
            commence_time=commence_time,
            fetcher=fetcher,
        )
        odds_query = parse_qs(urlsplit(seen[1]).query)
        self.assertEqual(odds, {})
        self.assertEqual(odds_query["regions"], ["us"])
        self.assertEqual(odds_query["bookmakers"], ["fanduel,draftkings"])
        self.assertEqual(odds_query["oddsFormat"], ["american"])
        self.assertEqual(
            odds_query["markets"][0],
            ",".join(nba_data.DEFAULT_PROP_MARKETS),
        )

    def test_event_odds_refuses_started_games_without_request(self):
        seen = []
        started = (datetime.now(timezone.utc) - timedelta(minutes=5)).isoformat()
        result = nba_data.fetch_event_odds(
            "started",
            api_key="unit-test-key",
            commence_time=started,
            fetcher=lambda *args: seen.append(args) or {},
        )
        self.assertIsNone(result)
        self.assertEqual(seen, [])

    def test_spreads_require_matching_teams_and_consistent_signed_lines(self):
        event = {"home_team": "Team A", "away_team": "Team B"}
        odds = {"bookmakers": [{"key": "fanduel", "markets": [{
            "key": "spreads", "outcomes": [
                {"name": "Team A", "point": -11.5},
                {"name": "Team B", "point": 11.5},
            ],
        }]}]}
        self.assertEqual(nba_data._team_spreads(event, odds), {"Team A": -11.5, "Team B": 11.5})
        odds["bookmakers"][0]["markets"][0]["outcomes"][1]["point"] = -11.5
        self.assertEqual(nba_data._team_spreads(event, odds), {})

    def test_only_fanduel_and_draftkings_outcomes_are_normalized(self):
        payload = {
            "bookmakers": [
                {
                    "key": bookmaker,
                    "markets": [{
                        "key": "player_points",
                        "outcomes": [{
                            "name": "Over", "description": "Fixture Player",
                            "point": 20.5, "price": -115,
                        }],
                    }],
                }
                for bookmaker in ("fanduel", "draftkings", "offshore")
            ],
        }
        offers = nba_data._normalize_odds_offers("event", payload)
        self.assertEqual({row["bookmaker"] for row in offers}, {"fanduel", "draftkings"})

    def test_normalization_filters_main_and_alternate_prices_at_ingestion(self):
        prices = [-7000, -2800, -500, -225, -221, -220, -219, -170, -110, 100, 200,
                  None, 0, -99, 99, "nan", True]
        payload = {"bookmakers": [{"key": "fanduel", "markets": [
            {"key": market, "outcomes": [
                {"name": "Over", "description": "Player", "point": 10.5, "price": price}
                for price in prices
            ]}
            for market in ("player_points", "player_points_alternate")
        ]}]}
        offers = nba_data._normalize_odds_offers("event", payload)
        for market in ("player_points", "player_points_alternate"):
            self.assertEqual(
                [offer["odds"] for offer in offers if offer["market"] == market],
                [-220, -219, -170, -110, 100, 200],
            )

    def test_non_list_successful_event_response_is_an_api_failure(self):
        base = {
            "source": "odds_api",
            "endpoint": "/v4/sports/basketball_nba/events",
            "status": 200,
        }
        self.assertTrue(
            nba_data._odds_events_request_failed(
                [{**base, "response_type": "object"}]
            )
        )
        self.assertTrue(
            nba_data._odds_events_request_failed(
                [{**base, "response_type": "str"}]
            )
        )
        self.assertFalse(
            nba_data._odds_events_request_failed(
                [{**base, "response_type": "list", "records": 0}]
            )
        )

    def test_failed_historical_boxscore_is_explicit_in_aggregate(self):
        target_day = datetime.now(nba_data.NEW_YORK).date()
        target_time = datetime.combine(target_day, time(19), nba_data.NEW_YORK).isoformat()
        prior_time = datetime.combine(
            target_day - timedelta(days=1), time(19), nba_data.NEW_YORK
        ).isoformat()
        def event(event_id, event_time):
            return {
                "id": event_id,
                "date": event_time,
                "status": {
                    "state": "post",
                    "type": {"name": "STATUS_FINAL", "completed": True},
                },
                "competitions": [
                    {
                        "competitors": [
                            {
                                "homeAway": "home",
                                "team": {"id": "1", "abbreviation": "A", "displayName": "Team A"},
                            },
                            {
                                "homeAway": "away",
                                "team": {"id": "2", "abbreviation": "B", "displayName": "Team B"},
                            },
                        ]
                    }
                ],
            }

        target_event = event("target-game", target_time)
        prior_event = event("prior-game", prior_time)
        summary = {"boxscore": {"players": []}}
        with (
            patch.object(nba_data, "fetch_schedule", return_value={"events": [target_event]}),
            patch.object(
                nba_data,
                "fetch_season_schedule",
                return_value={"events": [prior_event], "_complete": True},
            ),
            patch.object(nba_data, "fetch_odds_events", return_value=[]),
            patch.object(
                nba_data,
                "fetch_boxscore",
                side_effect=lambda game_id, **kwargs: summary if game_id == "target-game" else None,
            ),
        ):
            result = nba_data.acquire_nba_data(
                target_day,
                api_key="unit-test-key",
            )

        self.assertEqual(result["historical_boxscores_status"], "unavailable")
        self.assertIn(
            "historical_boxscore:prior-game:unavailable",
            result["errors"],
        )
        self.assertEqual(result["odds_events"], [])
        self.assertNotIn("odds_events", result["errors"])

    def test_audit_endpoint_never_contains_query_credentials(self):
        audit = []
        token = nba_data._REQUEST_AUDIT.set(audit)
        try:
            nba_data._record_audit(
                "https://api.the-odds-api.com/v4/sports/basketball_nba/events?apiKey=secret",
                [],
                200,
            )
        finally:
            nba_data._REQUEST_AUDIT.reset(token)
        self.assertEqual(audit[0]["endpoint"], "/v4/sports/basketball_nba/events")
        self.assertNotIn("secret", str(audit))

    def test_recent_schedule_uses_14_daily_requests_and_keeps_partial_results(self):
        seen = []
        end = date(2099, 12, 1)

        def fetcher(url, headers, timeout):
            query = parse_qs(urlsplit(url).query)
            self.assertEqual(set(query), {"dates"})
            day = query["dates"][0]
            seen.append(day)
            if day == "20991125":
                raise TimeoutError()
            return {"events": [{"id": day}]}

        result = nba_data.fetch_season_schedule(2100, end, fetcher=fetcher)
        self.assertEqual(seen, [
            (end - timedelta(days=offset)).strftime("%Y%m%d")
            for offset in range(13, -1, -1)
        ])
        self.assertFalse(result["_complete"])
        self.assertEqual(len(result["events"]), 13)

    def test_slate_checks_today_and_tomorrow_in_eastern_time(self):
        seen = []

        def fetcher(url, headers, timeout):
            query = parse_qs(urlsplit(url).query)
            if urlsplit(url).path.endswith("/events"):
                self.assertEqual(set(query), {"apiKey"})
                return []
            seen.append(query["dates"][0])
            return {"events": [{
                "id": "tomorrow", "date": "2099-12-03T00:30:00Z",
            }]} if query["dates"] == ["20991202"] else {"events": []}

        result = nba_data.select_slate_date(
            "2099-12-01", api_key="unit-test-key", fetcher=fetcher
        )
        self.assertEqual(result, date(2099, 12, 2))
        self.assertEqual(seen, ["20991201", "20991202"])

    def test_espn_outage_uses_odds_events_with_no_fake_team_ids(self):
        def fetcher(url, headers, timeout):
            if "espn.com" in url:
                raise TimeoutError()
            query = parse_qs(urlsplit(url).query)
            self.assertEqual(set(query), {"apiKey"})
            return [{
                "id": "fallback", "commence_time": "2099-12-02T00:30:00Z",
                "home_team": "Team A", "away_team": "Team B",
            }]

        with patch.object(nba_data, "fetch_event_odds", return_value=None):
            result = nba_data.acquire_nba_data(
                "2099-12-01", api_key="unit-test-key", fetcher=fetcher
            )
        self.assertEqual(result["games"][0]["game_id"], "odds:fallback")
        self.assertIsNone(result["games"][0]["home_team"]["team_id"])
        self.assertIn("schedule:odds_api_fallback", result["errors"])
        self.assertEqual(result["odds_offers"], [])

    def test_recent_boxscores_supply_player_logs_and_matchup_metrics(self):
        day = date(2099, 12, 1)

        def event(event_id, game_day, final=False):
            return {
                "id": event_id,
                "date": datetime.combine(game_day, time(19), nba_data.NEW_YORK).isoformat(),
                "status": {"type": {
                    "name": "STATUS_FINAL" if final else "STATUS_SCHEDULED",
                    "completed": final,
                }},
                "competitions": [{"competitors": [
                    {"homeAway": side, "team": {
                        "id": team_id, "displayName": f"Team {team_id}",
                    }}
                    for side, team_id in (("home", "1"), ("away", "2"))
                ]}],
            }

        summary = {
            "header": {"competitions": [{"status": {"type": {"completed": True}}}]},
            "boxscore": {"players": [
                {"team": {"id": team_id}, "statistics": [{
                    "labels": ["MIN", "FG", "3PT", "FT", "OREB", "REB", "AST", "TO", "PTS"],
                    "athletes": [{
                        "athlete": {"id": team_id, "displayName": f"Player {team_id}"},
                        "stats": ["32:30", "7-15", "3-8", "2-2", "1", "5", "4", "2", "19"],
                    }],
                }]}
                for team_id in ("1", "2")
            ]},
        }
        seen_summaries = []

        def fetcher(url, headers, timeout):
            path = urlsplit(url).path
            query = parse_qs(urlsplit(url).query)
            if path.endswith("/scoreboard"):
                if query["dates"] == ["20991201"]:
                    return {"events": [event("upcoming", day)]}
                if query["dates"] == ["20991120"]:
                    return {"events": [event("recent", date(2099, 11, 20), True)]}
                if query["dates"] == ["20991121"]:
                    return {"events": [event("unavailable", date(2099, 11, 21), True)]}
                if query["dates"] == ["20991125"]:
                    raise TimeoutError()
                return {"events": []}
            if path.endswith("/summary"):
                seen_summaries.append(query["event"][0])
                if query["event"] == ["unavailable"]:
                    raise TimeoutError()
                return summary
            self.fail(f"Unexpected endpoint: {path}")

        gamelog = {
            "names": ["MIN", "PTS", "REB", "AST", "3PT"],
            "events": {
                str(index): {
                    "gameDate": (day - timedelta(days=index + 1)).isoformat() + "T19:00:00-05:00",
                }
                for index in range(15)
            },
            "seasonTypes": [{"categories": [{"events": [
                {"eventId": str(index), "stats": ["32:30", "19", "5", "4", "3-8"]}
                for index in range(15)
            ]}]}],
        }
        with patch.object(nba_data, "fetch_odds_events", return_value=[{
            "id": "odds", "home_team": "Team 1", "away_team": "Team 2",
            "commence_time": event("upcoming", day)["date"],
        }]), patch.object(nba_data, "fetch_event_odds", return_value={
            "commence_time": event("upcoming", day)["date"],
            "bookmakers": [{"key": "fanduel", "markets": [{
                "key": "player_rebounds", "outcomes": [
                    {"name": "Over", "description": name, "point": 5.5, "price": -135}
                    for name in ("Player 1", "Player 3")
                ],
            }, {
                "key": "spreads", "outcomes": [
                    {"name": "Team 1", "point": -12.5},
                    {"name": "Team 2", "point": 12.5},
                ],
            }]}],
        }) as fetch_odds, patch.object(nba_data, "fetch_injuries", return_value={
            "injuries": [{"id": "1", "displayName": "Team 1", "injuries": [{
                "athlete": {"id": "4", "displayName": "Injured Star"}, "status": "Out",
            }]}],
        }), \
             patch.object(nba_data, "fetch_team_roster", return_value={
                 "athletes": [{"id": "3", "displayName": "Player 3"}],
             }), \
             patch.object(nba_data, "fetch_player_gamelog", return_value=gamelog) as fetch_log:
            result = nba_data.acquire_nba_data(day, api_key="unit-test-key", fetcher=fetcher)
            fetch_log.return_value = None
            incomplete = nba_data.acquire_nba_data(day, api_key="unit-test-key", fetcher=fetcher)
        self.assertEqual(fetch_log.call_count, 6)
        self.assertIn("spreads", fetch_odds.call_args.kwargs["markets"])
        self.assertTrue(result["player_history"]["4"]["season_history_complete"])
        self.assertEqual(result["injury_statuses"][0]["team_id"], "1")
        self.assertFalse(incomplete["player_history"]["1"]["season_history_complete"])
        self.assertIn("player_gamelog:1:unavailable", incomplete["errors"])
        self.assertTrue(result["player_history"]["3"]["season_history_complete"])
        self.assertEqual(result["player_history"]["3"]["season_games"], 15)
        self.assertEqual(seen_summaries[0], "recent")
        self.assertIn("unavailable", seen_summaries)
        history = result["player_history"]["1"]["season_history"]
        self.assertEqual(len(history), 15)
        self.assertTrue(result["player_history"]["1"]["season_history_complete"])
        self.assertEqual(history[0]["minutes"], 32.5)
        self.assertEqual(history[0]["stats"]["threes"], 3)
        self.assertEqual(history[0]["stats"]["assists"], 4)
        context = result["matchup_context"]["upcoming"]["1"]
        self.assertEqual(context["point_spread"], -12.5)
        self.assertEqual(result["matchup_context"]["upcoming"]["2"]["point_spread"], 12.5)
        self.assertTrue(context["pace_available"])
        self.assertEqual(context["defensive_allowance"]["points"], 19)
        self.assertEqual(context["defensive_allowance"]["rebounds"], 5)
        self.assertEqual(context["team_total_proxy"], 19)
        self.assertEqual(context["opponent_total_proxy"], 19)
        self.assertEqual(context["league_team_total"], 19)
        self.assertEqual(result["season_schedule_status"], "partial")
        self.assertEqual(result["season_boxscores_status"], "partial")
        self.assertEqual(result["team_stats"]["1"]["sample_size"], 1)
        self.assertEqual(result["team_rest_days"], {"1": 9, "2": 9})


if __name__ == "__main__":
    unittest.main()
