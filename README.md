# North Pole Ops Elf

A personal agent that lives on a Fly.io Sprite and watches your Fly.io
fleet so you don't have to. Built during Hack-mas 2026 by Vexor.

## What it does

- Patrols your Fly.io apps and machines through a **Sprites connector**
  (custom connector to `api.machines.dev`). The Machines API token stays
  in the connector — it never enters the Sprite, so nothing the agent
  runs can leak it.
- Journals every patrol to the Sprite's persistent disk
  (`state/journal.jsonl`) and diffs against the previous snapshot:
  machines that appeared, vanished, or changed state.
- Prices every machine from Fly.io's published list prices (docs
  checked 2026-12-27): size, region factor, state, rootfs rent while
  stopped, volume rent even while stopped. The brief gives a fleet
  run-rate in $/month and savings with numbers — e.g. auto-stop on the
  Singapore example machine saves $2.74/month if it idles. Excludes
  egress/snapshots; unknown-region estimates are labelled floors.
- Serves a gloriously tacky sweater dashboard (`/`) and JSON endpoints:
  - `GET /api/brief` — latest patrol: fleet, changes, and a
    plain-language brief (fleet size, what's stuck, what changed since
    last patrol, what to do about it — not log soup).
  - `GET /api/history` — the last 20 patrols from the journal
    (time, source, changes).
  - `GET /healthz` — `{"ok": true}`.
- **Alerts:** every state change and action becomes a deduped alert in
  `state/alerts.jsonl`, shown as a badge + history on the dashboard and
  the latest alert in the brief.
- **Idle action, safely gated:** a started allowlisted machine with no
  state change observed for `ELF_IDLE_SECONDS` (default 900; the elf
  has no traffic data and says so) is flagged with its $/month saving.
  Default mode is dry-run. Proven 2026-12-27: the connector is
  read-only — a stop POST through it returns HTTP 403 — so the elf
  *requests* the stop in its brief/journal and `elf-operator.py`,
  running outside the Sprite where flyctl is authenticated, re-checks
  the allowlist and executes it. Full real cycle verified that day:
  idle 128s detected, operator stopped the machine, next patrol
  journaled `started -> stopped`, run-rate $2.97 -> $0.23/month.
  Nothing outside the allowlist can be stopped; nothing can be deleted.
- Honest about its source: if no connector is reachable it serves
  built-in sample data and says `DEMO DATA` in the brief and on the
  dashboard instead of pretending the sample fleet is real.

## Status (honest)

- The agent code is complete and tested locally (stdlib only, see
  below). Demo mode and the dashboard run anywhere Python 3.10+ runs.
- **Deployed and verified live on 2026-12-27** inside the `hackmas`
  Sprite (org `vexordev`) as the `elf` service on port 8080.
  **Public read-only dashboard (no login needed):**
  https://elf--hackmas--default--vexordev.sprites.app — it serves the
  last patrol snapshot and only re-patrols when stale, so public
  traffic cannot spam the connector or journal; no token is exposed.
  Inside the Sprite, `sprite-env connectors find api.machines.dev`
  returns `match: connected`, and `python3 agent.py once` prints a
  brief with source `Sprites connector -> Machines API`.
- **Real fleet verified 2026-12-27:** example app
  `vexor-elf-workshop` now holds two real machines — shared-cpu-1x/
  256MB in `sin` and shared-cpu-1x/512MB in `iad` (auto-stop) — plus
  a 1GB volume. Patrol brief with one started: fleet run-rate
  **$2.97/month**; after stopping everything to save credit:
  **$0.23/month** (rootfs + volume rent), journaled
  `started -> stopped`. `demo-real.png` / `demo-real.mp4` (33s, TTS
  narration labelled in the video) show that real fleet and its
  prices; `demo-dashboard.png` / `demo.mp4` show labelled sample data.
- No token, key, or state file is committed to this repo. The Machines
  API token lives only in the Sprites connector.

## Run it

```bash
python3 agent.py once    # one patrol, print the brief
python3 agent.py serve   # dashboard on :8080 (PORT env to change)
python3 agent.py demo    # sample data, no connector needed
python3 test_agent.py    # tests
```

Standard library only — nothing to install on the Sprite.

Environment variables (all optional):

| Variable | Default | Meaning |
|---|---|---|
| `FLY_ORG` | `vexordev` | Fly.io org slug to patrol |
| `ELF_STATE_DIR` | `./state` | journal + snapshot directory |
| `ELF_POLL_SECONDS` | `900` | background patrol interval in `serve` |
| `PORT` | `8080` | dashboard port |
| `GATEWAY_BASE_URL` | unset | connector gateway base URL override |
| `ELF_TOKEN` | unset | if set, dashboard/API require `X-Elf-Token` header or `?key=`; also gates `POST /api/action/stop` (disabled when unset) |
| `ELF_ALLOW_APPS` | `vexor-elf-workshop` | comma list; only these apps can ever be idle-stopped |
| `ELF_IDLE_SECONDS` | `900` | started with no state change this long = idle candidate |
| `ELF_ACTION_MODE` | `dry-run` | `armed` attempts the stop through the connector (read-only: HTTP 403) |

## How the connector is found

1. `$GATEWAY_BASE_URL` if set, else
2. `sprite-env connectors find api.machines.dev` inside the
   Sprite, using `connector.gateway_base_url` when `match` is
   `connected`, else
3. labelled demo data (`DEMO DATA (no connector found)`).

Calls go to `{gateway}/v1/apps?org_slug=vexordev` and
`{gateway}/v1/apps/{app}/machines` with **no Authorization header** —
the gateway identifies the Sprite and attaches the stored token.

## Deploy to the Sprite

Copy `agent.py` into the `hackmas` Sprite and run `python3 agent.py
serve`. The connector (Machines API, read-only, name prefix `hackmas`)
must grant this Sprite access in its policy. State (`state/`) belongs
on the Sprite's persistent disk so the journal survives restarts; it
is gitignored and never committed.

## Round 4 — significant jump (2026-12-27)

- **Real-traffic idle:** the elf reads each allowlisted app's own request
  counter (`GET /count` -> `{"external": n, "elf_probe": n}`) and probes
  `/` with its own User-Agent, so external traffic is measured separately
  from elf probes. A machine with external traffic since the last patrol
  is never idle, however old its state is. No counter -> traffic unknown,
  idle falls back to state age and says so.
- **Alerts leave the dashboard:** Atom feed at `/api/alerts.xml`
  (subscribable), optional `ELF_ALERT_WEBHOOK` POST per fresh alert,
  dedupe unchanged, no secrets in the feed.
- **Scheduled operator:** `elf-operator.py --armed` runs on a 15-minute
  runtime cron (`hackmas-elf-operator`), allowlist-only stop, silent
  unless it stops something or fails. Disable/remove that cron to stop it.
- **Cost history + rightsizing:** `/api/costs` daily run-rate from the
  journal, `/history` page for judges, and rightsizing suggestions with
  dollar savings (e.g. 512MB -> 256MB).

## Round 5 — large scale (2026-12-27)

- **Traffic for every app, confidence-labelled:** `known` when the app
  exposes `/count` (external requests measured apart from elf probes),
  `estimated` when it only answers a generic probe (response fingerprint:
  status, bytes, etag, server, last-modified; a changed fingerprint
  blocks idle, and is never presented as a request count), `unknown`
  when unreachable. Machine events from the Machines API ride along.
  Proven live on a two-app fleet: `vexor-elf-workshop` [known] and
  `vexor-elf-toyshop` [estimated] (plain nginx, no counter), 3 machines
  across sin/iad/fra.
- **Weekly savings report:** scheduled inside the agent
  (`ELF_REPORT_SECONDS`, default 7 days), stored on the Sprite disk,
  announced via the Atom feed/webhook, shareable at `/report`, JSON at
  `/api/report`. Live proof: run-rate peak $5.50/month -> $0.27/month,
  realized saving $5.23/month over 38 patrols.
- **Cost chart + try-it page:** inline SVG run-rate chart on the
  dashboard and report (no JS/CDN), and `/try` — read-only buttons that
  call the elf's live API (brief, report, costs, alerts, history).
  Nothing on that page can stop, delete, or change anything.
- **Live-cycle demo:** machine start -> external traffic -> idle
  detected (110s, delta 0) -> alert -> operator stop -> run-rate falls,
  recorded from the real dashboard with labelled TTS narration.

## Round 6 — reliability, anomaly intelligence, judge UX (2026-12-27)

- **Patrol reliability:** the Sprite sleeps when idle, so patrols gap.
  A gap over `ELF_GAP_SECONDS` (default 1.5x the poll interval) is
  journaled as a labelled catch-up patrol. Connector fetches retry
  with exponential backoff (`ELF_RETRY_ATTEMPTS`, default 3). A failed
  patrol keeps the previous fleet, labels the source `STALE`, records
  the error in `state/health.json` + journal, and never overwrites the
  snapshot timestamp — stale data cannot pose as fresh. Self-health
  (last patrol, last success, consecutive failures, last gap, connector
  attempts, last error) shows on the dashboard, in the brief, and at
  `GET /api/health`. Proven in the Sprite with isolated state: a
  simulated 3h gap journaled `patrol gap 10801s ... catch-up patrol`,
  and a dead gateway produced `STALE (connector fetch failed after
  retries)` with the failure recorded.
- **Anomaly intelligence with dollars:** restart flapping (>=4 journaled
  transitions), orphan volumes still billed, suspended apps still
  renting rootfs/volume, expensive-region premium vs iad, long-stopped
  machines, and run-rate spikes — each with severity and $/month where
  it applies, on the dashboard, in the brief, in `/report`, and in
  `/api/health`. Live proof on the real fleet: machine
  `185d015b569068` changed state 11 times in the journal window; volume
  `elf_toys` (1GB, sin) is attached to no machine yet billed
  $0.15/month; both example apps are suspended yet rent $0.23 + $0.04
  per month; sin carries a +$0.59/month region premium on that machine.
- **Judge UX:** one nav across dashboard / try / report / history /
  alerts feed, full-width 52px buttons on phones, reliability history
  (gaps + failed patrols) on `/history`, anomalies on `/report`, and an
  "Elf health + anomalies" button on `/try`. Desktop + mobile (390px)
  screenshots audited before shipping; demo video re-recorded from the
  round-6 dashboard with labelled TTS narration.

## Architecture

```text
  Fly.io Machines API (api.machines.dev)
            ^  token attached by the gateway, never by the elf
            |
  Sprites connector (read-only, policy grants only this Sprite)
            ^  sprite-env connectors find api.machines.dev
            |  match=connected -> gateway_base_url, no Authorization header
  +---------------------------------------------------------------+
  | Sprite "hackmas" (persistent disk)                            |
  |                                                               |
  |  agent.py serve                                               |
  |    patrol every ELF_POLL_SECONDS (default 900s)               |
  |      fetch fleet (retry + backoff) -> diff vs snapshot        |
  |      price machines -> anomalies -> traffic probes            |
  |      idle check vs policy.json -> would-stop request          |
  |      forecast + weekly report -> journal/alerts/health        |
  |    state/  journal.jsonl  alerts.jsonl  reports.jsonl         |
  |            traffic.jsonl  policy-history.jsonl  health.json   |
  |            snapshot.json                                      |
  |    HTTP :8080  dashboard + read-only JSON/Atom (public)       |
  |                POST /api/action/stop (off unless ELF_TOKEN)   |
  |                POST /api/policy -> 405 (public read-only)     |
  +---------------------------------------------------------------+
            |  idle stop REQUEST in /api/brief (connector is
            |  read-only: stop POST through it returns HTTP 403)
            v
  elf-operator.py (outside the Sprite, flyctl authenticated there)
    reads /api/policy + /api/brief, intersects allowlists,
    checks min saving + quiet hours, stops via flyctl. Stop only,
    never delete. Runs on a 15-minute runtime cron.
```

Security boundary, in one paragraph: the Machines API token lives only
in the Sprites connector and is attached by its gateway; the elf sends
no Authorization header and cannot leak a token it never sees. The
connector is read-only, so the only write in the whole system is the
operator's `fly machine stop`, gated by two independent allowlists
(env + policy, intersected), a minimum-saving floor, and quiet hours.
Nothing anywhere can delete a machine, app, or volume. Public pages
serve the last patrol snapshot and re-patrol only when stale, so
public traffic cannot spam the connector or the journal.

## Run locally / demo (no Sprite needed)

```bash
python3 agent.py demo     # sample fleet, clearly labelled DEMO DATA
python3 agent.py once     # one patrol (demo fallback without connector)
PORT=18080 python3 agent.py serve   # dashboard at http://127.0.0.1:18080
python3 test_agent.py     # full test suite, stdlib only
python3 elf-operator.py   # dry-run: what the operator would stop
```

Endpoints: `/` dashboard, `/try` read-only judge buttons, `/report`
weekly savings, `/policy` savings policy + change journal, `/history`
daily costs + reliability + alerts, `/api/brief`, `/api/forecast`,
`/api/policy`, `/api/report`, `/api/costs`, `/api/history`,
`/api/health`, `/api/alerts.xml` (Atom), `/healthz`,
`/whatif` + `/api/whatif` simulator, `/api/export.json` +
`/api/export/{journal,alerts,costs}.csv` judge export,
`/budget` + `/api/budget` budget guard, `/timeline` +
`/api/timeline` judge timeline.

## Round 7 — forecast, policy, judge docs (2026-12-27)

- **End-of-month forecast** (`/api/forecast`, dashboard, report,
  brief): accrued cost is step-integrated from the real journal over
  the observed window only — cost before the first patrol is unknown
  and excluded, never invented. Remaining days are priced at each
  scenario's run-rate over a 30-day month: **stay**, **idle-stop**
  (allowlisted idle machines), **rightsize** (started machines over
  256MB shrunk to 256MB), and **trend** (least-squares slope of
  journal run-rates). Confidence is labelled from journal span; a
  sub-day journal says so instead of dressing up start/stop examples
  as a trend.
- **Savings policy** (`policy.json` on the Sprite, `GET /policy` +
  `/api/policy` read-only for the public, `POST` returns 405):
  idle threshold, allowlist, minimum worthwhile saving, quiet hours
  (UTC), action mode. Invariants no policy file can break: the
  effective allowlist is the intersection of policy and env lists
  (narrow only, never widen), idle threshold clamps to [60s, 24h],
  and `armed` in policy still requires armed env (de-escalate only).
  Every policy fingerprint change is journaled to
  `state/policy-history.jsonl` and announced in the patrol changes.
  `elf-operator.py` reads the same policy, intersects it with its own
  env allowlist, and honours min saving + quiet hours.
- **Judge docs:** architecture diagram + security boundary + local
  run/demo instructions above; tests extended to round 7 (forecast
  scenarios, policy intersection/clamps/quiet/min-saving, policy
  journal dedupe).

## Round 8 — what-if simulator, live quiet hours, judge export (2026-12-27)

- **What-if simulator** (`/whatif` page, `/api/whatif` JSON with
  `?action=stop|region|rightsize|volume`, `?app=`, `?id=`): pure
  arithmetic over the last patrol snapshot of the real fleet. Stopping
  a machine, moving it to iad, rightsizing to 256MB, or deleting an
  orphan volume are each priced in $/month with assumptions printed.
  Nothing calls the connector or changes anything; volume deletion is
  simulation only (the elf has no delete verb anywhere).
- **Quiet hours, minute precision + proven live:** policy quiet hours
  accept `"HH:MM"` UTC (legacy int hour still works). During quiet
  hours the elf journals exactly what it is holding ("quiet hours:
  holding stop request for … would save $X/month") and the outside
  operator refuses to stop; after the window the same idle machine is
  requested and stopped. Proven live 2026-12-27 with a 3-minute quiet
  window on the example fleet, then the safe policy (idle 900s, no
  quiet hours) was restored and journaled.
- **Judge export** (`/api/export.json`, `/api/export/journal.csv`,
  `/api/export/alerts.csv`, `/api/export/costs.csv`): the same journal,
  alerts, and costs already shown on the public dashboard, as
  downloadable JSON/CSV. No tokens or secrets — they never enter the
  Sprite and are not in these records.

## Round 9 — budget guard, judge timeline, resilience (2026-12-27)

- **Budget guard** (`budget_month` in `policy.json`, `/budget` page,
  `/api/budget` JSON): staged warnings at 50% (notice), 80% (warning)
  and 100% (exceeded) of the monthly budget. The level uses the higher
  of current run-rate/budget and forecast stay-total/budget, with both
  ratios printed, headroom in $/month, the next threshold, and priced
  recommendations (idle-stop first, then top what-if scenarios).
  Journal + alert fire only on level/budget change, so a steady notice
  cannot flood either. Budget pressure never widens the stop allowlist
  and never deletes anything. Proven live on the real fleet
  (run-rate $0.27/month): $0.50 budget = 54% notice, $0.30 = 90%
  warning, $0.25 = 108% exceeded, then restored to $0.50.
- **Judge timeline** (`/timeline` page, `/api/timeline` JSON with
  `?app=`, `?kind=journal|alert|action|cost`, `?limit=`): one
  chronological merge of journal changes, alerts, elf actions and
  daily cost points, newest first, filterable by app and kind, capped
  for phones. Journal/alert twins are deduped in the unfiltered view;
  a `kind=alert` filter still shows every alert.
- **Resilience:** patrols are serialized with a lock (scheduler +
  stale-request triggers cannot double-journal or race the snapshot,
  which is now written atomically), and the heavy read-only endpoints
  (what-if/export/timeline) are rate-limited per IP
  (`ELF_RATE_LIMIT_PER_MIN`, default 60/min, HTTP 429 + Retry-After;
  rejected count in `/api/health`). Proven live: 40 concurrent mixed
  requests all returned 200 with the journal unchanged, and an
  80-request what-if burst returned 43x 200 + 37x 429.

## Round 10 — submit readiness, latency, accessibility (2026-12-27)

- **Submission package** (`SUBMIT.md`): copy-paste answers for every
  real field of the official Hack-mas form (checked 27 Dec 2026),
  with only the X-post link pending. Nothing is submitted until the
  owner approves and posts; deadline 2 Jan 2027 15.00 WIB.
- **Latency:** public GET responses are cached in memory for 30s
  (`ELF_RESPONSE_CACHE_SECONDS`, far below the 900s patrol interval),
  gzipped when the client accepts it, and carry `ETag` (conditional
  requests get 304), `Cache-Control: public, max-age=30,
  stale-while-revalidate=60`, `Age` and `X-Elf-Cache: hit|miss`, so
  cached data can never masquerade as a fresh patrol. `/healthz` is
  `no-store` and never cached.
- **Accessibility:** skip-to-content link, `<main>` landmark and
  `lang=en` on every page, visible `:focus-visible` outlines,
  table caption + `scope=col`, chart `aria-label` with the actual
  peak/low/now values, `aria-live` on the try-page output, and
  `prefers-reduced-motion` support. Measured contrast: body text
  14.09:1, headings 10.32:1 / 8.60:1, nav 8.60:1, badge/button
  7.13:1 — all above WCAG AAA 7:1 for normal text.

## Round 11 — security audit, design contract, captions (2026-12-27)

- **Security audit of the public surface** (black-box probes first,
  fixes second). Found and fixed: prefix route matching
  (`/healthzXYZ`, `/api/briefXYZ` answered 200; unknown paths served
  the dashboard), `?limit=abc` crashing the timeline handler,
  `HEAD` returning 501, the default `Server: BaseHTTP/... Python/x.y`
  banner, no security headers, token accepted via `?key=` query
  string, unbounded POST bodies, and CSV formula injection through
  fleet-controlled names in exports. Now: exact route table with 404
  JSON for anything else, validated/clamped params, HEAD support,
  405 for other methods, CSP + nosniff + frame-deny + referrer and
  permissions policies on every response, header-only constant-time
  token compare, 16 KiB POST cap, and `'`-prefixed dangerous CSV
  cells. The stop action is unchanged: default off, allowlist only,
  nothing deletable.
- **Design contract** (`DESIGN.md`): palette, type, radii, motion and
  voice locked, with the 10-signal AI-design audit scored 0.5/10.
  Dollar figures now use tabular numerals so columns do not jitter.
- **Strict CSP:** all CSS/JS moved to `/assets/elf.css` and
  `/assets/try.js`; no inline scripts, styles, style attributes or
  event handlers anywhere, so the policy is `script-src 'self';
  style-src 'self'` with no `unsafe-inline`.
- **Status page:** `/status` + `/api/status`, one screen: last
  patrol age, fleet run-rate, budget level, anomalies, consecutive
  patrol failures.
- **Captions:** `demo-real.srt` is now a sentence transcript of the
  exact narration script fed to the TTS, timed from the measured
  duration of each synthesized sentence, labelled `[TTS narration]`.
- **API docs that cannot drift:** `/api` index page plus
  `/api/openapi.json` (OpenAPI 3.1) generated from the exact route
  table the elf serves; a test asserts spec paths == served routes.
- **Journal retention:** past `ELF_JOURNAL_MAX_LINES` (default 5000)
  the oldest journal lines compact into `state/archive.json`
  aggregates (patrol count, span, peak run-rate, changes, failures);
  newest lines stay raw. Nothing real has compacted yet.
- **Measured coverage:** `/api/status` reports journal coverage of
  the observed window (patrols, gaps, uncovered seconds, percent) —
  gap time while the Sprite slept counts against it, out loud.

## Round 14 — hash-chain journal, doctor, share card (2026-12-27)

- **Tamper-evident journal:** every new patrol record carries a
  sequence number and a SHA-256 hash chained to the previous record.
  `/verify` + `/api/verify` recompute the chain over the raw journal
  file; editing a hashed patrol after the fact breaks its hash, and
  pre-round-14 lines are counted as legacy, not silently trusted.
- **Elf doctor:** `/doctor` + `/api/doctor` run read-only
  self-diagnosis — connector source, patrol freshness, failures,
  journal coverage and integrity, policy allowlist narrowing, budget
  level, state disk, route table, anomalies — each pass/warn/fail
  with the measured value. Warn is honest, not broken.
- **Dynamic share card:** `/card.svg` is a 1200x630 sweater card
  generated from the live patrol numbers (peak, now, realized
  saving, coverage, fleet size), so the X post preview shows the
  same figures as the dashboard, nothing baked in.
