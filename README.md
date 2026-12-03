# StormGlass

Sailors read a storm glass before leaving port. StormGlass reads the market's weather
before you sell index options.

It's a regime-aware advisory engine for self-directed SPX / XSP option sellers. It
reads real-time tastytrade quotes, classifies the volatility regime from the VIX term structure,
builds and sizes candidate short-premium positions against your account profile, and
either gives you a specific proposal with its risk numbers or says **STAND DOWN** with
the reasons. It never places an order.

Westmont College CS 195 Senior Seminar capstone, Fall 2026. Student: Aaron Wu
(`aawu`, GitHub `2004aaron`). Instructor: Mike Ryu. Mentor: Jonathan Hong.

The project started as SPX Quant. The Python package and the commands keep that
working name (`python -m spx_quant`), so existing scripts and schedules still run.

## Alpha release (v0.6.1-alpha, October 19, 2026)

Alpha covers US-01 to US-06 from the final proposal (September 27, 2026), plus the
scan log and the scripts that check the Alpha key results. v0.6.1 adds the October 19
rules pivot (an inverted VIX curve is now information, not a stand-down) and the final
Alpha key results. Every acceptance criterion
has a test; the map is in [`docs/story-map.md`](docs/story-map.md).

| Story | What it does | Module |
| --- | --- | --- |
| US-01 account profile | size, margin type, BP cap, delta:theta limit, worst-case limit; account tiers; bad input keeps the old profile | `profile.py` |
| US-02 regime | contango / flat / backwardation and a volatility bucket, with the VIX values and a timestamp; names a missing point | `regime.py` |
| US-03 sized proposal | three builders (strangle, naked put, put vertical) about 60 days out, on SPX, falling back to XSP when SPX can't fit; Reg-T and portfolio margin; inclusive cap; contracts cut so the stress-test worst case stays within the profile's limit (default 5% of net liq); account tiers set the delta:theta default (1:2 under $1M, 1:7 above, in SPY-weighted deltas); naked put and put vertical only when the SPX 50-day is above the 200-day; a structure whose bid/ask fill gives up more than 25% of the credit is refused; ranked naked put first in an uptrend, then by expected annual return on buying power | `strategies.py`, `trend.py`, `margin.py`, `sizing.py`, `engine.py` |
| US-04 stand-down | STAND DOWN only below the VIX 13 floor or at the 28 ceiling (`regime.STAND_DOWN`); backwardation shown as information since the [2026-10-19 rules pivot](docs/results/rules-pivot.md); reasons logged | `regime.py`, `engine.py` |
| US-05 risk block | probability of profit, expected value, worst case (index -10%, volatility +10 points), CVaR 5% / 1%, breakevens, stress rows, implied crash rate, stated assumptions; refuses to default a missing assumption | `analytics.py` |
| US-06 data check | one fetch per scan, checked for shape, size and quote age before use; NO ADVICE on stale or incomplete data | `data/cboe.py` |
| Scan log | every scheduled scan and its result, with the quotes behind it, in append-only SQLite | `store.py`, `pipeline.py` |
| Alpha KR scripts | A-KR1 (both daily scans logged), A-KR2 (entry check, with planted bad rows), A-KR3 (24-case sizing matrix) | `kr.py` |

### Alpha key results (October 5 to 16)

| Key result | Result | Band | Output |
| --- | --- | --- | --- |
| A-KR1 both daily scans complete | 7 of 10 trading days | D | [`docs/results/a-kr1.md`](docs/results/a-kr1.md) |
| A-KR2 proposals that fail an entry check | 0 of 13; 8 of 8 planted bad rows caught | A | [`docs/results/a-kr2.md`](docs/results/a-kr2.md) |
| A-KR3 sizing matrix | 24 cases, 0 violations | A | [`docs/results/a-kr3.md`](docs/results/a-kr3.md) |

Bands come from the grading table in the final proposal. The current OKRs and grading
table, with the revised Beta, RC and Stretch KRs, are in [`docs/okrs.md`](docs/okrs.md). A-KR1 is missing October 5 to 7,
before the cloud schedule started. October 16 counts on the end-of-day scan from the second log;
[`docs/results/a-kr1.md`](docs/results/a-kr1.md) says how the two logs were combined.

### Rules v2 (October 20, signed off by Jonathan)

The SPX backtests on OptionsDX data (2010 to 2023) changed what the engine builds: 60 DTE instead of 45,
no iron condor, naked puts and wide put verticals only when the SPX 50-day is above the 200-day, and a
fill-cost guard on thin structures. Evidence and the end-to-end comparison: [`docs/results/rules-v2.md`](docs/results/rules-v2.md).

Only the current rule set is in the code. The retired rules are in the git history, and the backtest
scripts and raw data that produced the evidence are on the [`research` branch](https://github.com/2004aaron/spx-quant/tree/research).

## Beta release (v0.7-beta, November 16, 2026)

Beta is the notification milestone: every scan's result is emailed with the quotes it was built
on and two timestamps, the investor answers by replying, and the log feeds a daily, a weekly and
a Monday email. It ran on a schedule from October 30 for two users at once: the pilot, and an
autonomous paper account ($250,000 Reg-T) that takes every proposal and closes at the 50% profit target.

One change from the proposal: at Beta the scans ran on GitHub Actions with an encrypted log in a private
runner repo, started on time by cron-job.org, instead of a rented VM with cron. Since December 2 they run
on AWS Lambda, started by EventBridge Scheduler ([`docs/operations.md`](docs/operations.md)).

### Beta key results (October 30 to November 13)

| Key result | Result | Band | Output |
| --- | --- | --- | --- |
| B-KR1 alerts delivered within 5 minutes of the scan | 21 of 21 (100%) | A | [`docs/results/b-kr1.md`](docs/results/b-kr1.md) |
| B-KR2 scheduled scans that sent a message | 21 of 22 | B | [`docs/results/b-kr2.md`](docs/results/b-kr2.md) |
| B-KR3 alerts with quotes, trend line and both timestamps | 21 of 21 (100%) | A | [`docs/results/b-kr3.md`](docs/results/b-kr3.md) |

The one miss is the October 30 13:25 scan, which GitHub started after its slot. Bands come from the
grading table in [`docs/okrs.md`](docs/okrs.md).

| Story | What it does | Module |
| --- | --- | --- |
| US-07 alerts | each scan queues one message in the log, plain text plus an HTML card; Gmail (through the scheduled run) or Discord sends it; delivery recorded with retries | `notify.py`, `alert.py`, `htmlmail.py` |
| US-08 append-only log | scan, alert, delivery, mark, feedback and event tables; updates and deletes refused | `store.py` |
| US-09 daily marks | every open proposal marked at the closing quotes; flags the 50% profit target (the only exit rule); settlement at expiration | `mark.py` |
| US-10 decisions | accepted, declined, modified N or closed, from the buttons in each email (recorded on the site), an email reply or the CLI | `decisions.py`, `actions.py` |
| US-11, US-12 weekly report | advisor book vs your book, predicted vs realized worst case, failures and anomalies | `report.py` |
| Monday outlook and Friday close emails (issue #63) | open positions on Monday morning (the 10 closest to expiry and the 10 with the largest stated worst case) and the week's closed contracts on Friday, for the book you took or the paper book | `digest.py` |
| US-13 remaining buying power (stretch) | sizes against buying power left after open positions | `sizing.py` |
| Settings site (issue #63) | email-code sign-in, a profile API, a settings page and a portfolio view on AWS | `cloud/app/` |
| Runner on AWS | scans, marks, take-profit checks, replies and the daily and weekly emails for every site user and the autonomous account, started by EventBridge Scheduler; logs in a private bucket; setup, cost and removal in `docs/operations.md` | `cloud/runner/` |
| Shadow logs | the frictionless SPX benchmark and the $150,000 funded XSP account, daily after the close | `cloud/shadow/` |
| Beta and RC KR scripts | B-KR1 to B-KR3 with their grading bands, RC-KR1 to RC-KR3, S-KR1 | `kr.py` |

## Run it

Python 3.11 or newer. No third-party packages, no install step.

```bash
git clone https://github.com/2004aaron/spx-quant.git
cd spx-quant
python -m unittest discover -s tests -t . -v        # 305 tests, under a minute

python -m spx_quant profile set --net-liq 150000 --margin portfolio --bp-cap 0.08 --max-worst-case 0.05
python -m spx_quant profile show

python -m spx_quant regime            # VIX term structure -> regime and gate
python -m spx_quant scan              # full scan, logged to ~/.spx-quant/quant.db
python -m spx_quant log --from 2026-10-05
python -m spx_quant kr a1             # A-KR1: both scans on every trading day, Oct 5-16
python -m spx_quant kr a2 --plant     # A-KR2: entry check, with the planted-row proof
python -m spx_quant kr a3             # A-KR3: sizing matrix
python -m spx_quant kr b2             # B-KR2: scheduled scans that sent a message (b1, b3 likewise)
```

Global options go before the command: `--profile PATH`, `--db PATH`, `--params PATH`.
Each user gets their own profile and database; two users can scan at the same time
(see "Two users at once" in [`docs/operations.md`](docs/operations.md)).

A live `scan` reads tastytrade when `TASTYTRADE_CLIENT_SECRET` and `TASTYTRADE_REFRESH_TOKEN` are set.
Without them it falls back to Cboe's delayed feed, which has refused requests since November 20.
Outside market hours the feed is stale and `scan` answers NO ADVICE. To see a
full proposal any time, replay the recorded September 28 close:

```bash
python -m spx_quant scan --slot 13:25 \
  --replay tests/data/cboe-2026-09-28-close.json.gz --now 2026-09-28T20:25:00+00:00
```

The output is in [`docs/sample-alert.txt`](docs/sample-alert.txt). Scheduling and the
evidence commands are in [`docs/operations.md`](docs/operations.md).

## Layout

```
spx_quant/
  __main__.py      CLI
  profile.py       account profile                                US-01
  regime.py        classifier and stand-down gate                 US-02, US-04
  data/tastytrade.py  live quotes (real-time REST)                US-06
  data/cboe.py     payload parser, replay, freshness check        US-06
  data/vixcalc.py  VIX3M from SPX options by Cboe's VIX method
  strategies.py    strangle, naked put, put vertical builders     US-03
  trend.py         SPX 50-day vs 200-day filter (rules v2)        US-03
  margin.py        Reg-T and portfolio-margin buying power        US-03
  sizing.py        inclusive BP cap, delta:theta guardrail        US-01, US-03
  greeks.py        Black-Scholes pricing and greeks
  analytics.py     risk block                                     US-05
  engine.py        one scan, pure: returns a ScanResult
  alert.py         alert id and plain-text output                 US-03 to US-06, QR-6
  htmlmail.py      HTML body of each email (card layout)          US-07
  notify.py        delivery: email over SMTP or Discord           US-07
  outbox.py        queued Gmail route for alerts                  US-07
  actions.py       signed one-tap answers from email buttons      US-10
  decisions.py     the investor's decision on each proposal       US-10, US-13
  mark.py          daily marks at the closing quotes              US-09
  takeprofit.py    take-profit by GTC order: checks and closes
  report.py        weekly report                                  US-11, US-12
  digest.py        Monday outlook, end-of-day and Friday close    issue #63
  store.py         append-only SQLite scan log                    A-KR1, A-KR2
  pipeline.py      scan -> log
  kr.py            key-result checks, Alpha to RC                 section 6
  params.py        tagged parameter loading
  synthetic.py     synthetic boards for tests and A-KR3
  clock.py         Eastern/Pacific time and the NYSE calendar without tzdata
config/params.toml every parameter with a validation tag and a source
cloud/             AWS (docs/operations.md): app/ settings site, runner/ scans and emails, sched/ digests,
                   shadow/ shadow logs, template.yaml and bootstrap.yaml
deploy/            log carrier (logdoc: SQL dump plus checksum)
docs/              build notes, backtest findings, story map, operations, KR results
tests/             unittest suite; tests/data holds the recorded session
```

## Scope and disclaimer

Advisory only. No broker access, no order execution. Outputs are model estimates with
tagged assumptions, not investment advice. The historical evidence for regime timing
is negative (see `docs/backtest-findings.md`) and most parameters are still tagged
unvalidated.

## License

MIT, see [LICENSE](LICENSE).
