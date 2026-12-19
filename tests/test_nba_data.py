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
        self.assertEqual(derived["1"]["threes"], 2)
        self.assertIsNotNone(derived["1"]["pace"])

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
        self.assertEqual(odds_query["bookmakers"], ["fanduel"])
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


if __name__ == "__main__":
    unittest.main()
