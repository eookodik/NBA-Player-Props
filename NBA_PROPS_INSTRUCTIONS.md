# NBA player props

The pipeline uses Eastern calendar dates to isolate a slate. It queries ESPN
daily scoreboards for today and tomorrow, preferring today. If ESPN is
unavailable, The Odds API events endpoint supplies the slate. Started games
are locked.

## Running

Install dependencies with `python -m pip install -r requirements.txt`, set
`ODDS_API_KEY` to a The Odds API key, then run `python scripts/nba_props.py`.
The workflow uses the GitHub Actions secret of the same name and runs at
11 AM, 5 PM, and 8:15 PM America/New_York; it can also be started manually.

The report is `results/README.md`, the current slate export is
`results/daily_slate.json`, persistent graded history is
`results/history_log.csv`, and full evaluations are in
`results/full_audit.md`. The previous `data/daily_props_log.csv` is imported
when the history file is first created.

ESPN season game logs and the preceding 14 days of completed game summaries
supply player statistics, pace and defensive allowances. Injuries are fetched
from ESPN's live injury feed. Missing or stale inputs are audited and must not
be treated as reliable projections. If a final game summary is unavailable,
grading is deferred. Missing configuration and publication failures fail
explicitly.

See [`docs/RULES.md`](docs/RULES.md) for projection, qualification,
watchlist and parlay methodology. Odds, schedules, injuries and results can
change; verify them with the sportsbook and official sources.
