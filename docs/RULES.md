# NBA Props Methodology and Rules

This document holds the projection, qualification, and parlay rules. The
mobile-facing `results/README.md` contains only the current slate summary;
`results/full_audit.md` and `results/daily_slate.json` retain evaluated PLAY
and PASS records.

## Data and projection inputs

Injuries and player game logs come directly from ESPN's public JSON APIs; the
pipeline does not scrape HTML. ESPN season logs provide player statistics and
recent game history. Completed game summaries provide pace and defensive
allowances. Rosters help identify players missing from recent box scores.
Incomplete logs are not treated as full-season samples.

Each statistic's baseline blends 45% of the season per-game average with 55%
of the last five games' per-game average, using all available games when fewer
than five exist. Missing stats in the last-five sample make that projection
unavailable. The baseline is adjusted by opponent allowance versus league
average, team pace versus league pace (capped at 0.85–1.15), and a fixed 1.02
home factor.

PRA, Points, Rebounds, and Assists overs receive a fourth-quarter minutes and
production discount for spreads of at least 13.5 points. The discount starts
at 8% and caps at 14%; a prop that no longer meets its edge threshold is
blocked. PRA and Points require 26 projected minutes; Made Threes require 22.

## Injury and trend gates

Out and Doubtful players are blocked. Questionable status is surfaced and
kept off the Core Parlay Ring. A candidate needs ten complete recent games,
at least 7/10 hits, and positive average margin over the line. The hit floor
can be 6/10 only when a confirmed OUT teammate's complete ESPN log verifies
at least 24% usage.

For PRA, Assists, and Rebounds, each confirmed OUT teammate with at least 15
games, 28 MPG, and 22 PRA per game can add a 3% projection boost, capped at
9%. Missing teammate history does not qualify. These boosts and the fixed
home factor are heuristics, not fitted estimates.

Back-to-back players need explicit active status, 32+ MPG, and an 85%+ L10 hit
rate for the Core Parlay Ring. A player with 38+ minutes the previous day gets
a 5% projection haircut. Unknown active status does not count as confirmation.

## Markets, prices, and role

Only FanDuel overs in Points, PRA, Assists, Rebounds, and Made Threes are
considered. Straight prices range from -115 through -195, inclusive. Prices
down to -265 are parlay-only and require at least 68% model hit probability;
an available spread must be under 11.5 points in absolute value.

PRA, Assists, and Rebounds require at least 28 season MPG, 15 games played,
and 22 season PRA per game. Points can qualify as straight plays but are not
parlay legs. Made Threes require at least 5.5 season attempts per game and
34% season accuracy; only offered lines from Over 2.5 through Over 3.0 are
eligible. Over 3.0 pushes on exactly three makes. Lines and odds are never
invented.

The strong-lean and top-priority edge cushions are:

| Market | Minimum line | Strong lean | Top priority |
|---|---:|---:|---:|
| Rebounds | 4.5 | 1.3 | 2.0 |
| Assists | 3.5 | 1.2 | 1.8 |
| Made Threes | 2.5–3.0 | 0.65 | 1.0 |
| PRA | 20.5 | 4.0 | 6.0 |

Thresholds use unrounded values. Model hit estimates are not guarantees.

## Parlay construction and grading

The Core Parlay Ring contains 2–3 unique players and has estimated combined
odds from +160 through +420. Legs are limited to PRA, Rebounds, Assists, and
qualifying Made Threes; each requires at least 68% model hit probability,
positive edge, and 8/10 L10 hits. At most one player per team is allowed.
Player identities are checked by normalized name and player ID. Ticket legs
are ordered by tip-off time; combined prices are estimates and must be checked
at the sportsbook.

Recommendations are frozen after tip-off and graded from final box scores.
Both PLAY and PASS evaluations, including alternate offered lines, remain in
the full audit and daily JSON export. Missing final summaries defer grading.
