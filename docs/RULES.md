# NBA Props Methodology

The pipeline uses offered FanDuel overs for Points, Rebounds, Assists, PRA and
made threes. It never invents lines or prices. ESPN injuries are fetched live:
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

Absolute spreads above 10 reduce minutes by 0.25 per additional point. Road
back-to-backs reduce the resulting minutes by 3%. Minutes cannot be negative.
Missing spread or rest data does not imply a discount.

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
American odds are converted to implied probability; edge is win probability
minus implied probability. TOP PRIORITY requires at least 6 percentage points
of edge and 58% win probability. STRONG LEAN requires at least 3 points of
edge and 55% win probability. Other lines are PASS. Thresholds use unrounded
values. Historical hit rates and role are informational, not qualification
gates. The normal model and zero-variance samples can produce overconfident
estimates and are not guarantees.

## Reports and grading

The slate report lists one best PLAY per player in tip-off order, and displays
offered Main and Alt labels. Its watchlist includes the best offered line per
tracked player and market, including PASS reasons; unavailable lines are not
fabricated. All evaluated offered lines are retained in the full audit and
daily JSON. The best straight play must be TOP PRIORITY at -165 or better.

The Core Parlay Ring uses two or three eligible PLAYs, no repeated player or
team, and estimated combined odds from +160 to +420. Legs are chronological.
Recommendations freeze after tip-off and final box scores grade both PLAY and
PASS records. Combined odds are estimates, not a quoted parlay price. Verify
all prices, injury status and actual sportsbook availability before betting.
