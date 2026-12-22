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
statistic, qualifying options eligible for the Solid Core are preferred,
then ranked by the ticket score. An alternate such as 15+ points is an over 14.5 line;
always check the line and odds shown in the report before placing a bet.

| Statistic | Minimum line | Strong lean cushion | Top priority cushion |
|---|---:|---:|---:|
| Points | 10.5 | 3.0 | 4.5 |
| Rebounds | 4.5 | 1.3 | 2.0 |
| Assists | 3.5 | 1.2 | 1.8 |
| Made threes | 1.5 | 0.65 | 1.0 |
| PRA (points + rebounds + assists) | 20.5 | 4.0 | 6.0 |

Players averaging fewer than 24 minutes, players listed Out or Doubtful, and
started games are excluded (`LOW_MINUTES`, `INJURY_OUT`, and `GAME_LOCK`).
The thresholds are applied to unrounded values, not the displayed rounding.
Statistics and injury feeds can be incomplete or delayed; no projection is a
guarantee.

## Dedicated zero-overlap tickets

The report allocates two tickets, in order: **3-to-4-Leg Solid Core** ($5.00) and
the optional **6-Leg Lotto** ($2.00).

**Official gate.** Out and Doubtful players are excluded everywhere.
Questionable players are capped below TOP PRIORITY and kept off the Solid Core.
Players on 0 days of rest (back-to-back) qualify for the Solid Core only with
explicit active/available status, 32+ MPG, and an 85%+ L10 hit rate. If they
played 38+ minutes yesterday, their projection is reduced by 5% before
offer selection and qualification. An absent injury listing is not a
confirmation of active status.

**Ticket 1 — Solid Core.** Rebounds, Points + Rebounds + Assists, or Points
only; 30+ MPG; at least 8 of the last 10 games over the line (80% L10 hit
rate); at least 1 day of rest unless the back-to-back alpha exception applies;
no Made Threes; at most 1 player per team.
If any of the last ten games lacks the relevant statistic, or rest is
unknown, the player does not qualify for the Solid Core.

**Ticket 2 — Iffy / High-Upside Lotto.** Made Threes (Over 2.5), back-to-back
players, and streaky scorers (65%–79% hit estimate), at most 2 per team, so
volatile legs never sink the Solid Core.

Both tickets also require every play must have an unrounded model
Hit Estimate of at least 64%, positive projection edge, and 30+ projected
minutes. This primary-minutes filter excludes low-minute role centers such as
Daniel Gafford based on their data, not a name blacklist.

Scoring floors below 15.5 (and Points lines below 15.5) are excluded unless
the player has an 8+ rebound or assist floor. Floors are the empirical lower
20th-percentile observation in the available rolling history, not guaranteed
minimums. PRA sums all three statistics per game and their defensive allowances;
it requires all three components.

Ranking combines hit chance, projection cushion divided by line, pace, and
team-total proxies. Historical team scoring and opponent points allowed,
averaged and pace-adjusted, supply team-total proxies. A primary-star boost
requires 30+ minutes, `(points + 2 * assists) / minutes >= 0.8`, above-league
pace, and an above-league team-total proxy. A proxy scoring gap of 12+ penalizes
blowout exposure, more heavily for non-primary players. Missing optional
environment proxies receive no boost; no separate lineup feed is required.
These are heuristics, not confirmed starters, sportsbook Over totals, or a
calibrated usage percentage. DET @ BOS is boosted only when its data supports it.

There is no repeated player within or across tickets, at most one player per
team on the Solid Core, and at most two on the Lotto. The Solid Core requires
at least three qualifying players and uses up to four; the Lotto requires six.
Fewer qualifying players produce an explicit unavailable message. The full individual
table retains all qualifying markets, ordered by ranking; ticket tables use ET
tip-off order. Both tables show the away-at-home matchup and player team;
missing matchup data is shown as unavailable. Hit Estimate is an uncalibrated
normal-model probability, not a guarantee.

The log preserves a selection once its game starts and grades completed games
against the final box score. The audit reports live odds availability and the
API credit headers when supplied by The Odds API. Odds, schedules, injuries,
and results can change; consult the sportsbook and official sources.
