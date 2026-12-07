# Operations

## How it runs (AWS, from December 2026)

Everything runs in one AWS account, region `us-east-2` (Ohio), from the stack `stormglass-site`
(`cloud/template.yaml`). EventBridge Scheduler starts each job on Pacific time, so daylight saving needs
nothing. Weekends and NYSE holidays log a `market_closed` scan and send nothing; the early-close days are
the engine's to handle (below).

| Job (Lambda) | When (PT) | What it does |
| --- | --- | --- |
| `stormglass-runner` `10:30` | weekdays 10:30 | scan each user, autopilot, take-profit check |
| `stormglass-runner` `13:25` | weekdays 13:25 | replies, take-profit check and close-out, scan, `mark` at the closing quotes, broker marks, autopilot, daily paper-book email |
| `stormglass-runner` `check` | weekdays :05 and :35, 6:30 to 13:15 | `tp check` for each user |
| `stormglass-runner` `report` | Fridays 14:07 | weekly report email |
| `stormglass-runner` `actions` | right after a button tap | records the tapped answers |
| `stormglass-digests` | Mondays 06:00, Fridays 17:00 | Monday outlook, Friday close |
| `stormglass-shadow` | weekdays 13:30 | the two shadow logs |

Quotes come from tastytrade's real-time REST API (`spx_quant/data/tastytrade.py`), read-only, with the
OAuth refresh token in Parameter Store. VIX9D and VIX3M are not quoted there, so the engine builds them
from SPX options with Cboe's VIX method.

Users are every invited email that saved settings on the site, plus the autonomous account: $250,000
Reg-T, no email, a shadow trader that takes every new proposal and closes on the exit signal
(`cloud/runner/autopilot.py`). Each user has a log in the private bucket, `logs/<email>.sql` and
`logs/auto.sql`, in `logdoc.py dump` format: a SQL dump that ends with a sha256 line, so a damaged copy is
refused instead of loaded. The bucket keeps every overwritten version for 180 days. A run loads the logs it
needs into SQLite files in `/tmp`, runs the engine's own commands on them (`python -m spx_quant ...`) and
writes them back. A lock object, `lock/run`, written with a conditional put, keeps two runs off the same
logs: a scan waits up to 10 minutes for it, a check skips. A lock older than 15 minutes is taken over.
A step that fails prints a line and the run goes on; a log that cannot be saved fails the run, which
EventBridge retries once.

Until the pilot saves settings on the site, the runner uses the pilot's email, net liq and margin type from
Parameter Store (`/stormglass/pilot/*`). The deploy copies them there from the runner repo's secrets.

Decisions come back from the buttons in each email. "I took it", "I passed" and "Took fewer" on a
proposal, and "It filled" / "Not filled" on a take-profit question, open the settings site with a signed
link (`spx_quant/actions.py`: the user, the alert and the answer, HMAC-SHA256 with the key in
`/stormglass/actions/key`, good for 60 days). The page says what will be recorded and asks for one more
tap, because mail scanners open links but never press buttons; "Took fewer" asks for the lots, and a
fill price is optional. The API (`POST /api/act`, no sign-in: the signature is the proof) queues the
answer under `actions/<email>/` and starts the runner, which records it within a minute with
`reply ID TEXT --source site`, the same path as an email reply, and deletes it once the log is saved.
A second tap on the same answer is recorded once. Replying to the email with ACCEPTED, DECLINED,
MODIFIED <contracts>, CLOSED, FILLED or NOT FILLED as the first word still works: the 13:25 run reads the
alert inbox over IMAP and records each reply from the user's own address. A failed send is recorded with
its error and retried up to three times; after that a `delivery_failed` event goes into the weekly report.

The Monday outlook is one email of the open positions: four totals, the 10 positions closest to expiry and
the 10 with the largest stated worst case, with buying power next to it. It reads one of two books, chosen
on the site. `taken` holds the proposals you accepted or modified, at the lots you took, until you close
them or they expire; `paper` holds every proposal at full size until the first daily mark that flags the
profit target or settles. The Friday close lists the week's closed contracts and their P/L. A marker in
the bucket (`sent/<kind>/<date>/<email>`) keeps a retried start from sending twice.

```bash
python -m spx_quant digest monday --book paper                 # print today's outlook
python -m spx_quant digest friday --date 2026-12-04 --html close.html --out close.txt
```

Watching it: each function prints its run to CloudWatch (`/aws/lambda/stormglass-runner` and so on). The
runner repo's `site.yml` has `invoke` (run a function now and print what it returned) and `compare` (below).

Early closes (November 27 and December 24, 2026): SPX options stop at 10:15 PT, so the 13:25 scan answers
NO ADVICE (stale); the mark accepts any board updated within 20 minutes of that day's close, so it still runs.

### When something fails (added 2026-12-07)

Every scheduled function (runner, digests, shadow) names `stormglass-alarm` as its on-failure destination, so a
run that raises, times out or runs out of memory emails the pilot "[StormGlass] Run failed: ..." with the error
and the payload to run it again. The runner saves every log first, then fails the run if any of these happened:
an alert or email did not arrive, a step (replies, daily P/L, weekly report, broker marks) raised, an engine
command exited with an error, a site answer was rejected (kept under `rejected/actions/...`), or a 10:30 or 13:25
slot was skipped because another run held the logs. A scan that crashes is tried once more a minute later, and an
`error` scan no longer counts as logged, so invoking the slot again retries it. The runner and shadow are never
retried by Lambda (a retry could email or log twice); the digests are retried twice (a marker keeps them to one
send). To see what a run logged and delivered: stormglass-ops `site.yml`, action `audit`, date = since.

### Two users at once

Every user's scan in a run starts at the same moment from the same code and the same quotes (the
tastytrade answers are cached for 3 minutes and shared). Nothing else is shared except
`config/params.toml`, which a scan only reads. `tests/test_two_users.py` checks that on the recorded
September 28 board: each log holds only its own scan and alert, the same board is sized per account (1 XSP
strangle for $150,000 portfolio margin, 2 for $250,000 Reg-T), each user's outbox addresses only that user,
and alert IDs are counted per log.

### Shadow logs

`cloud/shadow/` keeps two append-only JSONL logs in the bucket. `shadow/shadow-log.jsonl` is the
frictionless benchmark: one SPX lot a day at mid, no account. `shadow/shadow-log-funded.jsonl` runs the
same signals through a $150,000 XSP account with Reg-T margin, slippage and commissions. Both follow rules
v2, record the regime gate without obeying it, and take profit at 50%. Through 2026-11-19 they read Cboe's
delayed-quote CDN, which refused every request from November 20; on AWS they read tastytrade quotes. The
days in between are missing, and a `note` line in each log marks the switch. A missing log
is an error, never a fresh start. They do not count toward any key result.

### Cutover from GitHub Actions (December 2026)

The scans ran on GitHub Actions in the private repo `stormglass-ops` from October 30 to the cutover. For
the side-by-side check the stack is deployed with `Parallel=true`: the runner then sends nothing, still
loads `logs/` (the old runner's copies) and writes its result under `parallel/<date>/<slot>/`, and
`python cloud/runner/compare.py BUCKET DATE SLOT KEYS...` prints both scans of a slot next to each other.
MATCH needs the same outcome, structure, strikes and contracts, and credits within 10%. After matching
slots the stack is deployed with `Parallel=false` and the old runner is switched off.

Done 2026-12-02: 12 of 12 slots matched from November 30 to December 2, and the stack has run with
`Parallel=false` since. `stormglass-ops` keeps only the deploy workflow (`site.yml`); its `run.sh`
does nothing except `export` and `probe`, and `run.yml` has no schedule.

## Notification channels

Credentials are environment variables, never files in the repo (QR-5).

| Channel | Variables | Notes |
| --- | --- | --- |
| email | `SPX_QUANT_SMTP_HOST`, `SPX_QUANT_SMTP_PORT` (587 STARTTLS, 465 SSL), `SPX_QUANT_SMTP_USER`, `SPX_QUANT_SMTP_PASSWORD`, optional `SPX_QUANT_SMTP_FROM` | Gmail needs an app password (Google Account, Security, App passwords) |
| discord | `SPX_QUANT_DISCORD_WEBHOOK` | channel settings, Integrations, Webhooks, New Webhook, copy URL |
| gmail | none | queued in the log and sent by the cloud task's Gmail connector (`outbox`, `delivered`) |

`python -m spx_quant notify-test` sends one message on the profile's channel. The user
flow diagram shows email as the default and Discord as the alternative; confirm with
the mentor by October 9 (US-07).

## Email layout (changed 2026-11-12, every email on one card from 2026-11-30)

Every email carries two bodies. The plain text is the logged record (`alert.text`, QR-6) and the fallback
for clients that show no HTML. The HTML is one shared card (`htmlmail.page`): a navy band with a badge, a
headline, three key numbers, rows, then small print. Styles are inline because mail clients drop `<style>`
blocks. If an alert's HTML fails to build, the scan still logs and sends the plain text, and an
`html_failed` event records why.

| Email | When (PT) | Built by | Buttons |
| --- | --- | --- | --- |
| Scan alert, morning | weekdays 10:30 | `htmlmail.alert_html` | I took it, I passed, Took fewer; a link to the site |
| Scan alert, end of day | weekdays 13:25 | the same, with `digest.fill_question` on top when a take-profit touched | It filled, Not filled per touched trade; then the three answers |
| Stand down, no advice | either scan | `htmlmail.alert_html` | Open StormGlass |
| Daily P/L | after the 13:25 mark | `cloud/runner/daily.py` | Open StormGlass |
| Monday outlook | Mondays 06:00 | `digest.monday` | Open StormGlass |
| Friday close | Fridays 17:00 | `digest.friday` | Open StormGlass |
| Weekly report | Fridays 14:07 | `digest.weekly` (text: `report.weekly`) | the three answers for each proposal still waiting; a link to the site |
| Sign-in code | on request | `cloud/app/auth.py` | none: the code is the point |

An email has one primary action. With answer buttons in the body, the site link under them is a plain
link; alone, it is the solid button. The Monday outlook shows one list when the book holds 10 positions or
fewer (two top-ten lists would repeat every row), and the two lists above that. The runner's `samples` mode
sends six `[TEST]` emails to the pilot, each built by the function in the table.

A proposal email says nothing about the other positions you hold. When held positions cut the
size, the email says only "Sized down from 3 to 2 lots to fit your remaining buying power."
The list of held positions and the dollars left (US-13-AC1) stays in the log: `scan.detail.notes`.

## Take-profit by GTC order (added 2026-11-16)

StormGlass never places or closes trades, so the 50% exit lives at the investor's broker. Every
proposal says: after your fill, place a GTC buy-to-close for the whole order at half the credit
(`takeprofit.limit_price`, rounded down to a nickel). The site's confirm page takes an optional fill price
after "I took it" (a reply like `ACCEPTED @ 7.05` does the same), and the limit follows it.

| Step | When | What is logged |
| --- | --- | --- |
| `tp check` | every 30 min, 6:30 to 13:15 PT, plus the 10:30 scan and the closing mark | one `tp_check` row per taken position: cost to close (ask on shorts, bid on longs), limit, hit |
| the 13:25 alert | end of day | opens with "Did your take-profit fill?" and "It filled" / "Not filled" buttons when a touch is waiting |
| reply `FILLED` | next reply pass | `closed` decision with `price` = the limit; P/L in the taken book uses that price |
| reply `NOT FILLED` | next reply pass | `tp_unfilled` event; the position is asked about again on its next touch |
| `tp presume` | after the closing check | no answer 3 trading days after the first touch: `closed`, source `presumed`, at the limit |

A touch is not a fill: a 30-minute check can miss a short spike, and a limit can trade through without
filling. The buttons make the investor the
source of truth; the presumed close keeps buying power from staying tied up when nobody answers.
The paper book and the autonomous account still close at the closing mark's exit signal.

## Settings site (added 2026-11-15)

Account settings live on a web page instead of a file:

- A Cognito user pool, one Lambda serving the page and the profile API through an HTTP API, and a DynamoDB
  table `stormglass-users` with one row per email (`cloud/template.yaml`, AWS SAM, a CloudFormation dialect
  for serverless apps).
- Sign-in is an emailed 6-digit code (Cognito custom auth, `cloud/app/auth.py`). No passwords. Only invited
  emails exist in the pool, and an unknown email fails the same way a wrong code does. Three wrong codes end
  the attempt; a code works for 10 minutes.
- The API (`cloud/app/api.py`) takes the email from the signed-in token, never from the request, and checks
  every save with `spx_quant.profile.validate`, so the page and `profile set` accept the same values. The
  Portfolio tab reads the user's log from the bucket.
- The runner reads every row with saved settings before a run. With the alerts switch off a user's channel
  is `none`. A row that fails the check prints a line and that user is skipped.
- The page (`cloud/app/page.html`) is one file: a sign-in screen, a Portfolio tab (open P/L as the headline,
  one row per position with a bar toward the 50% target) and a Settings tab that shows what the limits come to
  in dollars as you type. Its three typefaces (Fraunces, Instrument Sans, IBM Plex Mono, all SIL Open Font
  License) are served from `GET /fonts/<file>`, so the page loads nothing from a third party and the content
  security policy stays `default-src 'none'` with `font-src 'self'`. On a phone the sign-in or confirm card
  comes first, so an email button lands on its Confirm.

## Deploy guide: AWS

Deploys run from GitHub Actions in the runner repo (`site.yml`), which signs in to AWS with OIDC (a
short-lived token GitHub issues per run) and the role `stormglass-deploy`. No AWS keys are stored anywhere.
"Variable" and "secret" mean the runner repo's Settings, Secrets and variables, Actions.

First time:

1. AWS console, region US East (Ohio). CloudFormation, Create stack, upload `cloud/bootstrap.yaml`, name it
   `stormglass-bootstrap`. It makes the OIDC trust for GitHub and the role `stormglass-deploy`, which only
   the main branch of the runner repo can take and which can only touch StormGlass resources. Copy its
   `RoleArn` output into the variable `AWS_ROLE_ARN`.
2. Secrets: `SPX_QUANT_SMTP_USER` and `SPX_QUANT_SMTP_PASSWORD` (the Gmail account and app password the
   alerts go out on), `TASTYTRADE_CLIENT_SECRET` and `TASTYTRADE_REFRESH_TOKEN` (a read-only OAuth grant),
   `STORMGLASS_EMAIL_TO`, `STORMGLASS_NET_LIQ` and `STORMGLASS_MARGIN` (the pilot's fallback profile).
3. Actions, "StormGlass settings site", Run workflow, action `deploy`. It copies the secrets into Parameter
   Store (encrypted, `/stormglass/smtp/*`, `/stormglass/tastytrade/*`, `/stormglass/pilot/*`), builds and
   deploys the stack and prints its outputs. `SiteUrl` is the page; `RunnerFunctionName` and
   `ShadowFunctionName` are the scheduled jobs.
4. Run it again with action `invite` and an email, then open `SiteUrl`, sign in with the emailed code and
   save the settings.
5. Action `invoke` with function `stormglass-runner` and payload `{"mode": "probe"}` checks the feed.

Updates: code changed on main, run `deploy` again. The stack updates in place; users, settings and logs
stay. New Gmail or tastytrade credentials: change the secrets and run `deploy`.

Cost (read November 19, 2026; check the Billing page after the first week). The account is on AWS's Free
plan: $100 of credits at sign-up, no charges unless you upgrade, and the account closes by itself 6 months
after it opened (about May 15, 2027) or when the credits run out. Usage is far inside the free allowances:
about 600 Lambda runs a month, the longest a few minutes at 1 GB (a high guess is 60,000 GB-seconds of
the 400,000 free), Cognito for 1 or 2 users (10,000 free), a handful of Parameter Store standard
parameters (free), and a DynamoDB table, an HTTP API and a bucket of a few megabytes (cents a month on the
Paid plan; not priced exactly).

Turning it off: empty the bucket `stormglass-logs-<account id>` (all versions), delete the stack
`stormglass-site`, delete the parameters under `/stormglass/`, the log groups that start with
`/aws/lambda/stormglass-`, the stack `aws-sam-cli-managed-default` after emptying its bucket, and last
`stormglass-bootstrap` and the variable `AWS_ROLE_ARN`.

## Repeat policy: short "no change" messages (decided 2026-09-28)

US-07-AC2 and the diagram (Part 4 screen 9, Part 5 notes) say an unchanged scan sends
no second message. B-KR2 says every scheduled scan sends one. The build follows
B-KR2 with `notify.repeat_policy = "brief"`: when a scan repeats the last delivered
decision, it sends a short NO CHANGE message instead of the full alert. The note still
carries the quotes, both timestamps and, for a proposal, each leg's bid and ask, so
B-KR3 holds. The log stores exactly the text that was sent, plus `repeat_of` pointing
at the earlier alert.

`repeat_policy = "suppress"` restores silence (and fails B-KR2).

Proposal wording to update so the documents agree:
* US-07-AC2: "then no second full alert is sent; a short no-change notice names the
  earlier alert."
* Diagram Part 5 note 2 and the log row "11-03 12:50 same, no alert" say the same
  thing the old way.
* Diagram Part 5 note 1 says skipped scans, no-fit results and unset assumptions send
  nothing. The build sends them as NO ADVICE or STAND DOWN messages, because B-KR2
  counts a "no advice" notice as a message.

## Evidence commands

```bash
python -m spx_quant kr a1                    # Oct 5-16 by default
python -m spx_quant kr a2 --plant            # includes the planted-row proof
python -m spx_quant kr a3 > docs/results/a-kr3.md
python -m spx_quant kr b1                    # Oct 30 - Nov 13 by default
python -m spx_quant kr b2
python -m spx_quant kr b3
python -m spx_quant kr rc1                   # Oct 5 - Dec 8: proposals that reached their worst case
python -m spx_quant kr rc2 --broker marks.csv  # engine marks vs your tastytrade marks
python -m spx_quant kr rc3                   # decisions on delivered proposals
python -m spx_quant kr s1                    # proposals over remaining buying power
python -m spx_quant report --end 2026-10-16  # the weekly report for any week
```

RC-KR2 needs the broker's numbers, which only you can see: for positions you took,
write the P/L tastytrade shows at the close into a CSV with the columns
`alert_id,market_date,broker_pnl`, one row per position per day you record.

Each prints a markdown table. Commit the output. The exit code is 0 only when the
target is met.

## Account tiers and limits (decided 2026-10-06)

These were waiting on the mentor. I set them myself so the Alpha window runs on real
defaults; every one is still tagged unvalidated and Jonathan can override any of them.

| Tier | Net liq | Margin | Delta:theta default | BP per position | Worst case per position |
|---|---|---|---|---|---|
| starter | under $100,000 | Reg-T only | 1:2 | 8% | 5% |
| standard | $100,000 to $999,999 | Reg-T or portfolio | 1:2 | 8% | 5% |
| large | $1,000,000 and up | Reg-T or portfolio | 1:7 | 8% | 5% |

Pilot profile: $150,000, portfolio margin (standard tier).

- **Delta is SPY-weighted.** Delta in the ratio is counted the way tastytrade
  beta-weights a portfolio: SPY deltas, the dollar P/L of a $1 move in SPY (SPY taken
  as SPX/10, beta 1). One XSP lot of a 0.16-delta put is about 16 SPY deltas; the same
  SPX lot is about 160. Before this the engine counted SPX-equivalent shares, which is
  ten times smaller. Reason: the mentor's numbers only make sense in SPY units. At
  1:2 in SPX shares a 1% index move would cost about 38 days of theta, which nobody
  selling premium for theta would call "theta as the primary income driver". At 1:2 in
  SPY deltas the same move costs about 4 days. tastylive uses the same unit and the
  same number: beta-weighted deltas, and a delta/theta ratio of about 0.5 (1:2) as the
  target for a short-delta book.
- **Delta:theta 1:2 under $1M, 1:7 at $1M and up.** From the August call: 1:2 "is the
  limit, I would not be more directional than that"; with millions 1:2 is "too much",
  so "we'll try to get closer to like 1:10, 1:7". 1:7 is the edge of his normal range
  for large accounts. On a day he wants to lean directional he said 1:4 or 1:5 is fine;
  that is a `--dt-limit 4` override, not the default.
- **Consequence:** a lone 16-delta naked put is about 1:0.7, so it is refused as too
  directional at every tier. Strangles, which the mentor called "our bread and
  butter", pass easily (about 1:59 on the September 28 close). Naked puts come back
  only with a looser `--dt-limit`.
- **Portfolio margin needs $100,000.** tastytrade requires $125,000 to open portfolio
  margin and $100,000 to keep it, so a portfolio profile under $100,000 is rejected
  with a message to use Reg-T. The starter tier exists to say that plainly. At an 8%
  cap, one XSP strangle under Reg-T (about $8,400 to $9,000 of buying power) does not
  fit until about $105,000 to $113,000 of net liq, so a starter account will mostly see
  stand-downs.
- **8% buying power per position (unchanged).** It is the value in US-01-AC1. At 8%,
  three to six positions fill 25% to 50% of net liq, the total buying-power range
  tastylive commonly cites (I have not pinned a page for that range yet).
- **5% worst case per position (was 10%).** The worst case is an instant 10% index
  drop with volatility up 10 points. At 10% per position, six open positions could
  lose 60% in that one event; at 5% the same book loses at most about 30%. On the
  September 28 close the pilot's strangle uses $3,935 of a $7,500 limit, so the change
  does not cut the pilot's size; it binds when buying power is loose (a 20% cap, or the
  elevated-volatility rows in A-KR3).
- **A-KR3 sizes moved** from $25k / $75k / $150k / $1.5M to $100k / $150k / $500k /
  $1.5M, because portfolio margin under $100,000 is no longer a valid profile. The
  matrix now runs on tier defaults instead of a hard-coded 1:2.

## Open decisions this build exposed

1. **Portfolio margin is a model.** The engine scans tastytrade's published range for
   equity indices (-15% to +10%), not the regulatory floor (-8% to +6%). The broker's
   number can differ.
2. **How A-KR2 reads "checked against the next 10:30 scan".** The script checks an
   end-of-day proposal's legs for listing, bids, liquidity and quote age on the next
   morning's board. The credit is checked against the quotes it was built on, not the
   next morning's: one night of theta moves a strangle's price by more than its whole
   bid-ask width, so an overnight credit check could never pass. Worth one sentence in
   the proposal's change log.
3. **Exit rules.** Since the 2026-10-19 rules pivot the 50% profit target is the only exit
   (`management.profit_target`; see docs/results/rules-pivot.md). The loss stop, 21-DTE
   exit and tested-strike exit were removed from the code on October 21.
