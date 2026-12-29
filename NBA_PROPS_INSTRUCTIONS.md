# NBA player props

The pipeline uses Eastern calendar dates, not UTC dates, to isolate a slate.
It queries ESPN's standard daily scoreboards for today and tomorrow, preferring
today's games. If ESPN is unavailable, The Odds API events endpoint (queried
with `apiKey` only) supplies the slate. Games that have started are locked and must not generate
new recommendations.

## Running

Install dependencies with `python -m pip install -r requirements.txt`, set
`ODDS_API_KEY` to a The Odds API key, then run `python scripts/nba_props.py`.
The workflow uses the GitHub Actions secret of the same name. It runs at 11 AM,
5 PM, and 8:15 PM America/New_York, including daylight-saving changes, and can
also be started manually. The report is `results/README.md`, the current slate
export is `results/daily_slate.json`, and persistent graded history is
`results/history_log.csv`. The previous `data/daily_props_log.csv` is imported
when the new history file is first created.

## Projections and qualification

The preceding 14 Eastern calendar days are fetched individually from ESPN's
daily scoreboard; completed game summaries supply matchup pace and defensive
allowances and identify players. Injuries and player game logs are fetched
directly from ESPN's public JSON APIs; the pipeline does not scrape HTML.
Offered players' ESPN season game logs supply their season statistics and
recent game history. Rosters help identify offered players who have not
appeared in the recent box scores. A missing season game log is not treated as
a full-season sample.

For each statistic the baseline is 45% of the available season per-game
average plus 55% of the last five games' per-game average (or all available
games when fewer than five are available). If a last-five game is missing the
statistic, the projection is unavailable rather than substituting an older game.
The baseline is multiplied by:

1. The opponent's per-game allowance for that statistic divided by the league
   average allowance for that statistic.
2. The mean pace of the two teams divided by league-average pace, capped to
   the range 0.85–1.15.
3. 1.02 at home or 1.00 away, a fixed heuristic rather than a fitted estimate.

PRA and Points require at least 26 projected minutes; Made Threes require at
least 22 projected minutes. A spread of at least 13.5 points applies the
fourth-quarter discount to PRA, Points, Rebounds, and Assists overs. A prop
fourth-quarter discount curve to projected minutes and production. Assuming
one quarter of projected minutes occurs in the fourth quarter, both are
multiplied by `1 - discount/4`; the curve starts at an 8% fourth-quarter
discount and caps at 14%. This is a heuristic, not a measured benching
probability. A prop that no longer clears its strong-lean cushion is blocked
as `BLOCKED_BLOWOUT_BENCH`.

Every candidate requires a verified 10-game sample, at least 7 hits, and
positive average margin over its line. The floor relaxes to 6/10 only when a
confirmed OUT teammate has a complete ESPN game log showing at least 24% usage.
Questionable status is explicitly surfaced; Out and Doubtful players are
blocked.

For those same markets, each teammate confirmed OUT who has a complete season
log with at least 15 games, 28 MPG, and 22 PRA/game adds a 3% projection
boost, capped at 9%. Teammate identity and team must match, and questionable
or doubtful players do not trigger it. This is an uncalibrated usage, rebound,
and assist opportunity heuristic, not an observed on/off split; missing
teammate history yields no inferred boost.

When a provider's pace is unavailable, the box-score approximation of team
possessions is `FGA - offensive rebounds + turnovers + 0.44 * FTA`; the
game's pace is the average of both teams' possessions. Missing or stale input
should not be mistaken for a strong recommendation. Provider outages are
audited and unsupported picks are omitted without failing the run. If a
logged game's summary is unavailable, grading is deferred. Invalid persisted
inputs, missing configuration, and publication failures still fail explicitly.

Only FanDuel overs are considered. Points, PRA
(`player_points_rebounds_assists`), Assists (`player_assists`), Rebounds
(`player_rebounds`), and Made Threes (`player_threes`) are explicitly enabled.
Straight-bet prices must fall between
-115 and -195, inclusive, with $25–$30 core unit sizing. Legs below -195 and down to -265 are parlay-only:
they require at least a 68% model hit probability; any available point spread
must have an absolute value below 11.5. An unknown spread does not
block an otherwise qualifying alternate; it does not establish that a game is
competitive. Always check the line and odds before placing a bet.

PRA, Assists, and Rebounds require at least 28.0 season MPG, 15 games
played, and 22.0 season PRA per game, calculated from available season box
scores. Prior-season count and usage percentage are not required. Points may
qualify as straight plays with the 26-minute projected floor, but remain
excluded from parlay legs.

Made Threes props require at least 5.5 season 3PA/game and 34% season
3P%, calculated from season makes and attempts.
Only offered lines from Over 2.5 through Over 3.0 are eligible; Over 3.0
requires four makes to win and pushes on exactly three. Lines below 2.5 or
above 3.0, including Over 3.5 and 4.5, are blocked. The pipeline never
invents a line or its odds.
Rookie status, career-season count, and a 15-game rolling shooting sample
are not required.

| Statistic | Minimum line | Strong lean cushion | Top priority cushion |
|---|---:|---:|---:|
| Rebounds | 4.5 | 1.3 | 2.0 |
| Assists | 3.5 | 1.2 | 1.8 |
| Made threes | 2.5–3.0 | 0.65 | 1.0 |
| PRA (points + rebounds + assists) | 20.5 | 4.0 | 6.0 |

Players listed Out or Doubtful and started games are excluded
(`INJURY_OUT` and `GAME_LOCK`).
The thresholds are applied to unrounded values, not the displayed rounding.
Statistics and injury feeds can be incomplete or delayed; no projection is a
guarantee.

## Core Parlay Ring

**Official gate.** Out and Doubtful players are excluded everywhere.
Questionable players are capped below TOP PRIORITY and kept off the Solid Core.
Players on 0 days of rest (back-to-back) qualify for the Solid Core only with
explicit active/available status, 32+ MPG, and an 85%+ L10 hit rate. If they
played 38+ minutes yesterday, their projection is reduced by 5% before
offer selection and qualification. An absent injury listing is not a
confirmation of active status.

Create one **2-to-3-leg Core Parlay Ring ($5.00)** with combined odds from +160 to
+420. All qualifying TOP PRIORITY and STRONG LEAN players in Rebounds, Assists,
PRA, or qualifying Made Threes are considered, with at least 68% model
hit probability, positive projection edge, and at least
8 of the last 10 games over the line (80% L10 hit rate). Require at least 1
day of rest unless the back-to-back alpha exception applies, and keep at most
one player per team. Pure Points are never ring legs. Made Threes retain
the strict season shooting thresholds and 2.5–3.0 line restriction.
If any of the last ten games lacks the relevant statistic, or rest is
unknown, the player does not qualify for the Solid Core.

Require at least two unique players and a valid combined price in range; do not
pad, split, or fall back to 6-to-7-leg multi-SGP stacks. No player or SGP core
may appear in more than one generated ticket. Player identity is checked by
both normalized name and player ID. Combined odds multiply the individual
decimal prices and are estimates, not a quoted sportsbook parlay price;
confirm the actual combined price, especially for same-game legs. A push on
an Over 3.0 leg changes the settled parlay payout.

PRA sums all three statistics per game and their defensive allowances; it
requires all three components.

Ranking combines hit chance, projection cushion divided by line, pace, team
total, and season role. The role boost applies to Alt PRA, Assists, and
Rebounds when the 28 MPG, 15 games, and 22 PRA thresholds are met; no usage
percentage or experience is inferred from that role.
The individual table shows evaluated PLAY and PASS props in ascending tip-off
order with Team, full Matchup, L10, exact player-market historical W-L, and
reason. Best Straight Play of the Slate selects a TOP PRIORITY straight play
priced at -150 or better. The watchlist includes Jamal Murray — 3PM, Duncan
Robinson — 3PM, Cooper Flagg — PRA, LaMelo Ball — PRA, Austin Reaves — PRA,
Jayson Tatum — PRA / 3PM, and other player-markets with at least four graded
plays and a 70% hit rate. Hit estimates are uncalibrated normal-model
probabilities, not guarantees.

The log preserves a selection once its game starts and grades completed games
against the final box score. Both PLAY and PASS evaluations are recorded and
graded; the JSON export contains the evaluated slate. Parlay tickets allow no
more than one player per team and are ordered by tip-off time. The report
includes a PLAY/PASS scorecard, best straight play, and key player-market
watchlist. The audit reports live odds availability and the
API credit headers when supplied by The Odds API. Odds, schedules, injuries,
and results can change; consult the sportsbook and official sources. The next
active-slate report is the live verification point. Season logs and live odds
can be unavailable or delayed.

The Live Odds & API Credit Audit includes selection exclusions by player and
market, including unavailable season history, missing PRA matchup components,
price/cushion/model gates, and ring-only hit-rate, injury, or rest gates.
Stars are not exempt from quality cutoffs; their exclusions are visible rather
than silently removed. Players without any offered market cannot be evaluated.
