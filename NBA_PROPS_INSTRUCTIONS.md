# NBA player props

The pipeline uses Eastern calendar dates, not UTC dates, to isolate a slate.
It queries ESPN's standard daily scoreboards for today and tomorrow, preferring
today's games. If ESPN is unavailable, The Odds API events endpoint (queried
with `apiKey` only) supplies the slate. Games that have started are locked and must not generate
new recommendations.

## Running

Install dependencies with `python -m pip install -r requirements.txt`, set
`ODDS_API_KEY` to a The Odds API key, then run `python scripts/nba_props.py`.
The workflow uses the GitHub Actions secret of the same name. It runs at 11 AM
and 5 PM America/New_York, including daylight-saving changes, and can also be
started manually. The report is `results/README.md` and the persistent
history is `data/daily_props_log.csv`.

## Projections and qualification

The preceding 14 Eastern calendar days are fetched individually from ESPN's
daily scoreboard; completed games' summaries supply points, rebounds, assists,
made threes, minutes, pace, and defensive allowance. No bulk season schedule
or athlete gamelog is required. The legacy `season_*` fields describe this
rolling window, not a full season.

For each statistic the baseline is 60% of the available 14-day per-game
average plus 40% of the last seven games' per-game average (or all available
games when fewer than seven are available). The baseline is multiplied by:

1. The opponent's per-game allowance for that statistic divided by the league
   average allowance for that statistic.
2. The mean pace of the two teams divided by league-average pace, capped to
   the range 0.85–1.15.
3. 1.02 at home or 1.00 away, a fixed heuristic rather than a fitted estimate.

When a provider's pace is unavailable, the box-score approximation of team
possessions is `FGA - offensive rebounds + turnovers + 0.44 * FTA`; the
game's pace is the average of both teams' possessions. Missing or stale input
should not be mistaken for a strong recommendation. Provider outages are
audited and unsupported picks are omitted without failing the run. If a
logged game's summary is unavailable, grading is deferred. Invalid persisted
inputs, missing configuration, and publication failures still fail explicitly.

Only FanDuel overs are considered. Main markets must be priced at -135 or
better; alternate markets must be -185 or better. For each player and
statistic, the qualifying option with the greatest projection-minus-line
cushion is selected. An alternate such as 15+ points is an over 14.5 line;
always check the line and odds shown in the report before placing a bet.

| Statistic | Minimum line | Strong lean cushion | Top priority cushion |
|---|---:|---:|---:|
| Points | 10.5 | 3.0 | 4.5 |
| Rebounds | 4.5 | 1.3 | 2.0 |
| Assists | 3.5 | 1.2 | 1.8 |
| Made threes | 1.5 | 0.65 | 1.0 |

Players averaging fewer than 24 minutes, players listed Out or Doubtful, and
started games are excluded (`LOW_MINUTES`, `INJURY_OUT`, and `GAME_LOCK`).
The thresholds are applied to unrounded values, not the displayed rounding.
Statistics and injury feeds can be incomplete or delayed; no projection is a
guarantee.

## Adaptive zero-overlap tickets

Tickets contain three to seven qualifying legs. Top priority plays are used
first; strong leans fill a ticket only when fewer than three top priority
players are available. A ticket is omitted rather than filled with weaker
plays. At most three tickets are produced, with no player repeated within or
across tickets and no more than two players from one team per ticket.

The log preserves a selection once its game starts and grades completed games
against the final box score. The audit reports live odds availability and the
API credit headers when supplied by The Odds API. Odds, schedules, injuries,
and results can change; consult the sportsbook and official sources.
