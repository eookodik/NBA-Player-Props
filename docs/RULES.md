# NBA Props Methodology

The pipeline uses offered FanDuel or DraftKings overs for Points, Rebounds,
Assists, PRA and made threes. Odds requests are restricted to those two books.
Main and alternate outcomes are normalized into the candidate pool only at
American odds of -220 or better (including positive prices). It never invents
lines or prices. ESPN injuries are fetched live:
Out, IR and Doubtful players are unavailable. A missing injury feed, required
statistics, matchup input or price prevents a recommendation; started games
are locked. Questionable players remain eligible but should be checked before
tip-off.

## Projection

The baseline expected minutes are 50% last-five MPG, 30% last-ten MPG and
20% season MPG. When fewer games exist, each horizon uses the available
games. A confirmed Out teammate on the same team with at least 24 MPG or 24%
usage adds 1.5 minutes plus 0.25 minutes per point above that threshold, up to
4.5 total minutes across teammates. A further 2% per added minute boosts the
beneficiary's per-minute production rate. These are opportunity heuristics,
not observed on/off splits.

Absolute spreads taper expected fourth-quarter participation with a smooth
curve centered at 8.5 points: `d = 0.20 * (tanh((abs(spread)-8.5)/6)
- tanh(-8.5/6)) / (1-tanh(-8.5/6))`. Expected minutes are multiplied by
`1-d`, including any injury opportunity boost. The loss approaches 20% of
full-game minutes (80% of a proportional fourth-quarter allocation), never
introduces a threshold jump, and affects both teams. Reduced late-game
production flows through the per-minute projection for every market,
including points, rebounds and made threes. Missing spreads receive no
invented adjustment and are labeled unavailable in the reason. Live
schedule rest data applies a 1.2-minute reduction on Road B2B and 0.6 minute
on Home B2B. The projection efficiency reduction is 4.5% for players at 33.5
MPG or age 30+ and 2.5% for standard Road B2B players, or 2.5%/1.0% on Home
B2B. Road B2B Points and Made Threes overs receive a further 1.5% fatigue drag.
A rested player facing an opponent on a Road B2B receives a 2.0% efficiency/pace
boost.
Minutes cannot be negative. Missing rest data does not imply a discount.

For each market, the sum of production divided by the sum of minutes is
calculated for the season, last ten games and last five games. Their rates
are blended 40%/35%/25%, multiplied by expected minutes and the injury rate
factor, and then multiplied by projected game pace over league pace and
an opponent defensive factor. PRA requires all three components.
When available, opponent three-point attempts allowed are used for made
threes; otherwise opponent made threes allowed is used. Other markets use
opponent defensive rating (points allowed per 100 possessions) relative to
the league when available, otherwise team-level allowances relative to the
league. These are not position-specific splits; the defensive factors and
estimated possession-based pace are proxies.

## Probability and decisions

The model applies a normal distribution with historical sample standard
deviation around the adjusted projection. Integer-valued outcomes use a
continuity correction and integer lines have a separate push probability.
Recent-sample credibility is `c = min(1, n/6)`, where `n` counts up to ten
completed games with positive minutes in the preceding 30 calendar days.
Undated histories receive zero credibility. Over probability becomes
`c * raw_over + (1-c) * (1-push)/2`; Under is the remaining non-push
probability. This is applied consistently to offer evaluation, Base%, Win%,
edge and parlay inputs. Samples of six or more games are not shrunk. A
two-game return sample cannot exceed 70% Over
probability even with zero observed variance. This is a modeling heuristic,
not an empirically calibrated guarantee.
American odds are converted to implied probability; edge is win probability
minus implied probability. The full audit and parlay engine retain their
legacy PLAY/PASS, edge and price rules. These labels do not gate the straight
slate: playable, available offers are independently ranked, including offers
outside the legacy price range. Unavailable inputs, locked games and
Out/IR/Doubtful status still prevent selection.

The straight slate uses a 0–100 composite, computed without rounding:

* 40%: model win probability, on a 0–100 scale.
* 30%: `clamp(50 + 500 * (model win probability - implied probability), 0, 100)`.
* 15%: the mean of L10 hit rate (0–100), usage percentage scaled to 30%
  (or projected minutes scaled to 36 if usage is unavailable), and
  `clamp(50 + 500 * matchup probability delta, 0, 100)`. Each is clamped
  to 0–100. Missing inputs contribute a neutral 50.
* 15%: `clamp((American odds + 220) / 120 * 100, 0, 100)`, so -220
  scores 0 and -100 or better scores 100. Within the playable pool, price
  is not a veto.

The resulting composite is multiplied by continuous volume, role, stability,
credibility and script factors, with no binary eligibility cutoffs:

* Made threes volume: blend 55% L10 and 45% season ESPN 3PA/G, then multiply
  by `0.6 + 0.4 * (1+tanh((3PA/G-3*line)/3))/2`. Thus support around 7.5
  attempts for a 2.5 line or 4.5 attempts for a 1.5 line transitions smoothly.
  Available horizons are used; missing attempts are not inferred from makes.
* Minutes: blend 60% L5 and 40% L10 MPG, then apply
  `0.65 + 0.35 * (1+tanh((MPG-22)/8))/2`. If unavailable, use projected
  minutes. A falling trend also multiplies by
  `1/(1+max(0,L10-L5)/(L10+1))`.
* Sample credibility: multiply by `c` above.
* Late-game script: multiply by `1-d` above, in addition to the minutes
  adjustment already reflected in the projection.

These factors only discount the 0–100 composite. Missing legacy context
does not create statistics or a new eligibility gate.
Base% is the model probability before the pace and defense multipliers;
Match% is the resulting signed probability-point change, and Win% is the
adjusted probability. TOP PRIORITY requires Win% >= 75%; STRONG LEAN
requires 70% <= Win% < 75%. Composite scores select offers within each
tier, without score or usage cutoffs. Selected rows are displayed in ascending
Eastern tip-off order, then descending unrounded composite score for ties;
unknown times sort last. Thresholds use unrounded values.
Win% is displayed to one decimal place by truncation, so a displayed value
cannot cross a tier boundary due to rounding.
The normal model can still produce overconfident estimates and is not a guarantee.

## Reports and grading

The slate report lists up to eight TOP PRIORITY and six STRONG LEAN straight
plays, selected by composite score and displayed chronologically, with at most one selection per player across
both tables. TOP PRIORITY takes precedence. Other evaluations remain in the
full audit and daily JSON. The separate JSON watchlist includes a tracked player only when
their mapped current team is on the slate and a Main FanDuel/DraftKings line is
offered between -165 and +140; it selects the price closest to -110.

All ten existing table columns remain: Time, Player / Team, Market, Proj,
Line / Odds, Base%, Match%, Win%, Decision and Reason. PRA and 3PM abbreviate
wide market names; Reason is one compact semicolon-separated line of observed
attempts, projected minutes, sample or spread context. Markdown is rendered by
GitHub: horizontal scrolling on narrow viewports cannot be disabled with
repository Markdown or inline CSS. No columns are hidden to evade this limit.

The legacy Core Parlay Ring engine uses two or three eligible PLAYs, no repeated player or
team, and estimated combined odds from +160 to +420. Legs are chronological.
Historical evaluations freeze after tip-off and final box scores grade both PLAY and
PASS records. Composite-slate selections are not the legacy PLAY/PASS scorecard.
Combined odds are estimates, not a quoted parlay price. Verify
all prices, injury status and actual sportsbook availability before betting.
