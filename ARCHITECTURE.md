# AI Coach v1: How the System Works

A self-hosted, multi-agent endurance coach. It pulls training data from Intervals.icu,
health data straight from Garmin, weight from Withings and names from Strava into a
Postgres database. Specialist
AI agents reason over that data. Results reach the athlete in three places: a web
dashboard, a Telegram bot, and coach notes written into Strava activity descriptions.

This document explains the overall design, the logic behind the main decisions, and then
lists **every file in the project** with what it does and how it affects the whole.
Where each training rule comes from (research, coaching practice or the athlete's own data), and
the rules that depart from expert practice, is in `EVIDENCE.md`.

---

## 1. The big picture

```
 Garmin ──► Intervals.icu ──┐                      ┌──► Web dashboard (React, /)
 Garmin (health) ───────────┤                      │
 Withings ──────────────────┼──► ingest/ ──► Postgres ◄──┤
 Strava (names) ◄──────────►┘    (sync)    athlete_twin_v2 ├──► Telegram bot (briefing + chat)
                                              ▲            └──► Strava descriptions (coach notes)
                                              │
                              core/ (deterministic logic: metrics, readiness,
                              injury checks, plan, simulators, race planner)
                                              │
                              graph.py (LangGraph): preprocessor ─► supervisor ─► one agent
                                              │
                              agents/ (Gemini in the cloud, or the local Ollama model)
```

### Processes that run

| What | How it runs | Purpose |
|---|---|---|
| `app.py` | systemd `ai-coach-v1.service` (port 8000) | FastAPI: dashboard, JSON API, chat streaming, `/sync-data` |
| `telegram_bot.py` | systemd `ai-coach-telegram.service` | Morning briefing and check-in, today's workouts with Push to Intervals.icu, session feedback, chat, `/week`, `/workout`, `/strava` note editor |
| Data sync | coach's crontab, every 30 min: `POST /sync-data` (curl `--max-time 900`) | Pulls the last 5 days of activities and fitness from Intervals.icu and health data from Garmin |
| Strava notes | `ai-coach-strava-notes.timer`, every 10 min | Writes a coach note into each new activity's Strava description |
| Intervals.icu health | `ai-coach-intervals-health.timer`, every 15 min | Sends a Telegram alert when the API goes down or recovers |
| Self-heal | `ai-coach-heal.timer`, every 10 min | Finds what quietly went wrong (calendar, a step after a new activity, stuck work, hangs) and fixes what is safe (§4.23) |
| Sync check | `ai-coach-sync-check.timer`, 03:30 nightly | Re-imports the last 15 days from Garmin, then finds and imports any Intervals.icu records of the last 15 days the 5-day sync missed |
| Adaptive plan | `ai-coach-plan.timer`, 04:00 nightly | Recomputes `training_blocks` from the training done; Telegram message when this week's phase changes |
| Strava name sync | `ai-coach-strava-names.timer`, 04:15 nightly | Copies activity names from Strava (last 6 months) to Intervals.icu and the database |

### External services

- **Intervals.icu**: the source of truth for activities, fitness/fatigue (CTL/ATL),
  eFTP, VO2max, FTP/LTHR, and the race calendar.
- **Garmin Connect Personal API**: the only source of health data: sleep (score,
  stages, timing), HRV and HRV status, resting/sleeping HR, stress, Body Battery,
  respiration, SpO2, steps and daily activity, Fitness Age. Read-only; a personal API
  key (`GARMIN_PERSONAL_API_KEY`) is exchanged for a 24 h token. Garmin rate-limits
  token requests, so the token is shared by every process through
  `state/garmin_token.json` and renewed only shortly before it expires. The key itself expires (30 days to 1 year, chosen
  when it was created) and must then be re-created in Garmin Connect.
- **Gemini** (`gemini-pro-latest`): the cloud model for the AI Coach, Athlete Twin,
  Racing Strategy and Strava-note text.
- **Ollama** (`qwen3:8b` on a GTX 1070 in another LXC): the local model for routing,
  injury narration and "Local only" mode.
- **Claude** (Claude Code via the Claude Agent SDK on the athlete's subscription,
  `CLAUDE_CODE_OAUTH_TOKEN`): the default for the Coach, Twin, Racing and History chat answers.
  Same chat tools as Gemini (`core/claude_agent.py`). Gemini can be picked per chat, steps in when a Claude call
  fails, and is used whenever no Claude token is set.
- **Strava**: activity names (read), coach notes in descriptions (write) and the athlete's weight (write, `profile:write`).
- **Withings**: body weight - the last weigh-in is the weight everywhere and is sent on to Intervals.icu and Strava (`core/weight.py`).
- **Open-Meteo**: race-day weather (free, no key).
- **Telegram**: the bot API.

---

## 2. Core design principles

These recurring ideas explain most of the code:

1. **Numbers come from code, words from the LLM.** Everything quantitative is computed
   deterministically: readiness, injury risk, CTL/ATL projections, ride-time physics,
   race pacing and fuelling, session classification, the facts block on Strava. The
   LLMs only explain, prioritise and phrase the result. This stops models from
   inventing numbers and lets a small local model do useful work.
2. **One source per fact, shared everywhere.** The dashboard, the Telegram briefing,
   the chat agents and the Strava notes all read the same modules (`core/overview.py`,
   `core/readiness.py`, `core/next_session.py`). They can't contradict each other.
3. **Intervals.icu's own models are trusted.** CTL/ATL/ramp rate are read from
   Intervals.icu rather than re-derived locally. The simulators use the same
   42-day/7-day model so projections line up with what Intervals.icu shows.
4. **Local first, cloud when it pays off.** The local model handles routing and
   narration of finished reports. Gemini handles open-ended multi-tool reasoning and
   anything that needs current world knowledge. Any front-end can force "Local only".
5. **Never lose the athlete's own data.** The full raw API payload is stored as JSONB
   next to the mapped columns. A Strava note replaces only its own earlier text in a
   description. `#nocoach` opts an activity out. The nightly sync check reports
   records that vanished upstream but never deletes them.

---

## 3. Data flow in detail

### 3.1 Ingest

- `ingest/import_intervals.py` and `ingest/import_wellness.py` fetch from the
  Intervals.icu REST API. `ingest/field_map*.py` maps payloads onto table rows.
  Rows are upserted on `(source, external_id)` for activities and on `day` for
  wellness. The wellness import writes only the fitness model, VO2max, blood pressure,
  body and subjective fields, never the health columns.
- `ingest/import_garmin.py` is the only writer of the health columns of `daily_metrics`
  (sleep, HRV, resting HR, stress, Body Battery, respiration, SpO2, steps, calories,
  intensity minutes). Garmin's values match what Intervals.icu used to relay, so the
  HRV/sleep baselines carry on. Per day: user summary, HR samples (for the average
  sleeping HR) and SpO2; sleep and HRV come in 28-day ranges. A day Garmin has no data
  for is never written, so older history stays. A Garmin failure doesn't stop the
  Intervals.icu sync.
- `ingest/import_profile.py` syncs FTP, LTHR, max HR, resting HR and the latest
  eFTP into `athlete_profile`, so these values are edited in one place (Intervals.icu).
- **Weight** (`core/weight.py`, since 2026-12-04): the athlete weighs in on a Withings scale every
  week or two, so the last weigh-in is the weight until the next one.
  - `ingest/import_withings.py` stores the weigh-ins of the last 30 days in `daily_metrics.weight_kg`
    (the athlete's local day) and writes the last one into `athlete_profile.weight_kg`.
    `import_profile` uses it too; Intervals.icu's own weight is only the fallback with no weigh-in.
  - Each new weigh-in is sent once to Intervals.icu (that day's wellness weight; Intervals.icu then
    updates its athlete weight) and the last one to Strava (`PUT /athlete`, needs `profile:write`
    from `ingest/strava_auth.py`). What was sent is in `state/weight_push.json`; a failed send is
    retried on the next sync.
  - The Intervals.icu wellness import never blanks a weigh-in (most days have no weight there).
    Before this fix, every sync overwrote the recent weigh-ins with empty values, so the coach
    only saw them between the 04:00 Withings sync and the next sync.
  - The Withings access token is reused while valid and refreshed under a lock: the refresh token
    rotates, and the bot, dashboard and nightly job sync at different times.
- `core/chat.run_sync()` runs all five (Withings included) in-process. It is called by `/sync-data` (cron),
  the dashboard and Telegram `/sync` buttons, and before the morning briefing.
- `scripts/check_intervals_sync.py` reconciles the last 15 days every night (`--full` for the whole history). Late
  uploads (a holiday synced a week later) fall outside the 5-day window otherwise.
- `scripts/sync_strava_names.py` treats Strava as the source of truth for names: you
  rename on Strava, and the name is written to Intervals.icu and the database. It only
  checks the last 6 months (`--full` for everything) to keep Strava calls down.
- Activities that only ever existed on Strava (Zwift, TrainingPeaks Virtual, old
  devices) were pushed to Intervals.icu once by `scripts/backfill_strava_history.py`
  (streams rebuilt as TCX, `external_id = strava_<id>`) and imported from there.

### 3.2 Database (`athlete_twin_v2`, Postgres 16 + TimescaleDB, separate container)

| Table | Holds |
|---|---|
| `activities` | One row per activity: about 50 mapped metrics, `raw_payload` JSONB, Strava id/note/note context, the next-session decision |
| `daily_metrics` | One row per day: Garmin health (sleep and stages, HRV and status, resting/sleeping HR, stress, Body Battery, respiration, SpO2, steps, `garmin_payload` JSONB), Intervals.icu CTL/ATL/ramp rate, eFTP, VO2max, Withings weight |
| `athlete_profile` | A single row: FTP, LTHR, max/resting HR, weight, eFTP, W′, peak power |
| `training_blocks` | One row per calendar week: phase, deload flag, target load range, focus, planned session mix |
| `athlete_settings` | Key/value choices made in the dashboard (the training focus) |
| `api_calls` | One row per outgoing call (Gemini, Ollama, Intervals.icu, Garmin, Strava, Telegram, Open-Meteo, Withings) with process, reason, duration, tokens and estimated cost |

The schema is defined only by `db/migrations/*.sql`, applied in order by
`scripts/create_database.py`.

### 3.3 The context every agent sees

`core/metrics.load_athlete_metrics()` builds one dict, `metrics_context`, containing the
profile, latest wellness, CTL/ATL/TSB/ramp, the last 5 activities and this week's
training block. Gym sessions carry a `gym_focus` label (see §4.6). `graph.py`'s
preprocessor then adds the local time, the `readiness` verdict and the stored
`next_session_decided`.

---

## 4. The decision logic

### 4.1 Routing (`graph.py`)

Every chat message goes through a LangGraph pipeline:

1. **Preprocessor** loads `metrics_context` (above).
2. **Supervisor** (local model, structured output) picks exactly one agent. It sees the
   recent conversation, so follow-ups like "and tomorrow?" stay with the same agent:
   - `racing_strategy`: real, scheduled races (pacing, fuelling, taper, race week,
     post-race review).
   - `injury_prevention`: pain, overtraining, current recovery, HRV/sleep/drift questions.
   - `history_analyst`: reports on any past period (HRV/sleep/CTL trends, what built
     fitness, records, past races and pacing). Numbers come from local calculators;
     Gemini only picks them and interprets. SQL fallback runs as the read-only
     `coach_reader` role. No local-only version.
   - `athlete_twin`: what-ifs, CTL/ATL projections, climb times, playful
     extrapolations.
   - `kom`: Strava segments and KOMs (held, gained/lost, gap to the KOM, targets, attempts).
     A separate project, `/opt/kom` (its own service on 127.0.0.1:8010, its own SQLite
     database and Strava sync, always Claude); `agents/kom.py` only forwards the question and
     the recent conversation with the shared `KOM_API_TOKEN`. Messages that mention a KOM, QOM,
     Local Legend or segment go there by keyword, without the routing model.
     **Start / pause / stop from Telegram** (2026-12-13 on/off, 2026-12-19 three modes): `/kom start`,
     `/kom pause`, `/kom stop` (or the buttons under `/kom`; `on`/`off` still mean start/stop) write
     `state/kom_switch.json` (`core/kom_switch.py`, `{"on", "mode"}`). Start runs everything; pause
     keeps the sync and the answers but sends no alerts (`/opt/kom` `kom/switch.py`, read by its
     `scripts/sync.py`: KOMs gained/lost wait and arrive in one message after start, weather windows
     are dropped); stop turns it off. The bot runs as `coach` and can't start services, so the
     root-owned `ai-coach-kom-switch.path` watches that file and runs `scripts/kom_switch.py`, which
     enables (start, pause) or disables (stop) exactly `kom-api.service` and `kom-sync.timer`. The file
     only chooses on or off for it. While stopped the chat answers "stopped".
   - `ai_coach`: everything else. It is the default and the fallback if routing fails.
   - (`life_optimization`: Google Calendar. Disabled until Calendar is set up.)
   A front-end can skip the supervisor by forcing an agent (Telegram `/twin` and `/kom`, the
   dashboard's agent picker; the next-session decision forces `ai_coach`).
3. **The agent** answers. With `local_only` set, the Coach, Twin and Racing nodes
   switch to their local versions in `agents/local.py`. With `use_claude` set (the chat default
   when a Claude token exists), the Coach,
   Twin, Racing and History nodes keep their prompts but answer through
   `core/claude_agent.py`: Claude Code with exactly the tools the agent passes (as Gemini gets them,
   including proposals and availability in a live chat turn), every built-in tool off, no settings or CLAUDE.md loaded, an empty
   working directory and its own config dir (`state/claude`). If the Claude call fails, the
   agent's own Gemini call answers with the same prompt and tools, prefixed with a
   one-line note (`claude_or_gemini`). The other way round - the chat set to Gemini, and background
   jobs (workout review, notes, the interval matcher, the pinned-session converter) - a Gemini credits
   or quota error (402/429, RESOURCE_EXHAUSTED) switches to Claude with the same prompt and tools
   (`gemini_or_claude`, `core/llm.write_text`), and `state/gemini_down.json` keeps every process on
   Claude for the next 60 min (`GEMINI_DOWN_MIN`) before Gemini is tried again. Other Gemini errors
   still fail as before.

### 4.2 The AI Coach's rules (`agents/ai_coach.py`)

A Gemini ReAct agent with tools (injury check, history search, interval detail).
Its prompt holds a ranked rulebook. In short:

- One definitive session, never a menu. Gym can share a day with a ride.
- **Gym sessions:** only a session whose title names legs counts as leg work, and that
  blocks hard leg work the next day. Other gym sessions never justify going easier.
- **Graded return to training** (`return_to_training`, computed by
  `core/periodization.return_status()`): 3–6 days off → a normal endurance session,
  then back to the plan; 7–13 → 2 easy sessions, then the plan at ~75% for that week;
  14+ → 3 easy sessions, then the (stepped-back) plan. One poor night (score < 70 or under
  6.5 h, `SLEEP_MIN_HOURS`) keeps the planned session with a warm-up test; 2+ poor nights in a
  row (or under 5 h) is a recovery signal in readiness.
- **Periodization:** follow the current training block's focus and weekly load range.
  A deload week never contains intervals. Base allows a weekly VO2 touch or sprints
  (under 10 min hard, inside an endurance ride); full VO2max sessions are Build-only.
  When the week runs short (`sessions_remaining` vs `days_left_this_week`), keep the key
  sessions (quality + long) and drop filler; never cram missed load.
- **Readiness adjusts the plan:** red means rest or easy only; amber keeps the planned
  session, quality included, ~20% shorter with a warm-up test (15 min easy + the first
  interval: normal HR and legs → carry on, otherwise half the reps or endurance); green is
  the full plan. `readiness.running` limits running only, so the hard work moves to the bike.
- **The 7-day plan** (`week_ahead`, §4.6b): the next session is its first day, unless
  readiness, feedback or the athlete's request says otherwise.
- The injury-risk tool must be called before prescribing anything hard.
- **Push experiments** (§4.7b) may raise the week's top load to `push.week_ceiling`; they never change the plan.
- Stick to the already-decided next session unless something new justifies a change.
  Say "next session", not "tomorrow".
- The athlete's explicit "easy / hard / rest / short / long" overrides the logic.

### 4.3 Readiness (`core/readiness.py`)

A green/amber/red traffic light. Since 2026-11-22 single signals **adjust** the session
instead of cancelling it (what coaches do on "meh" days):

- **green:** the full plan.
- **amber:** the planned session stays, quality included, ~20% shorter, with a warm-up test.
- **The morning check holds for the day:** right after the morning sync the bot stores the
  verdict (`state/readiness_morning.json`, `readiness.freeze_morning()`), before the briefing
  and the re-decided next session. For the rest of the day the level is never better than it:
  a later sync can re-score the numbers (a resting-HR change in Intervals.icu moved TSB from
  −20 to −18 on 2026-11-26) without turning the 60 min run back into 77 min. It can still get
  worse (a check-in answer, a session's feedback): the worse of the two wins.
- **It waits for last night's data** (`readiness.night_data()`) and the check-in (§4.5b):
  from `BRIEFING_TIME` (07:00) the bot syncs every 15 min and decides once today's sleep and
  HRV are stored (and, when the watch's resting HR is there, Intervals' resting HR is within
  2 bpm of it) **and** the morning check-in is answered; at `BRIEFING_CUTOFF` (08:00, the
  athlete's choice since 2026-12-02) it decides anyway, and the message names what was missing.
  Today's resting HR doesn't hold the morning up any more (`pending`): Garmin often filled it in
  only in the afternoon (still empty at 13:00 on 1 and 2 Dec, so the old 10:00 cutoff decided
  without data two days running). A `/briefing` before that is a preview: it fixes nothing and
  sends no queued workout. A restart during the wait picks it up again.
- **Measured at 13:00** (`readiness.log_midday()`, `state/readiness_log.jsonl`): the morning
  verdict next to a fresh one without the hold, with TSB and both resting HRs. It changes
  nothing; it shows how often the morning decision would have come out differently.
- **A steady resting HR in Intervals.icu** (`core/resting_hr.py`, `state/resting_hr_set.json`):
  Mondays and Thursdays right after the 13:00 log, the bot sets the profile's resting HR to the
  median of the watch's last 7 readings (from Garmin directly; at least 4), only when it
  differs. Between the two days the HR-based loads aren't re-scored, and `night_data()` treats
  a profile still holding that value as settled (a high-RHR morning doesn't make it wait).
  Intervals.icu itself no longer takes resting HR from Garmin: since 2026-11-26 the athlete's
  `icu_garmin_wellness_keys` lists every wellness option except `restingHR` (set via the API;
  the option names are the wellness field names, except sleep time = `sleep`; the previous
  setting, all options, is in `state/intervals_settings_backup.json`). The app reads resting HR
  from Garmin directly, so it loses nothing; only Intervals' own wellness chart stops showing it.
- **red:** rest or easy only. It needs a hard stop or a cluster:
  - hard stops: ill (check-in or a sick day), TSB −30 or below, 7-day HRV "low", a HIGH
    non-running injury finding;
  - a cluster: 2+ **recovery** signals at once (7-day HRV "below", 2+ poor nights in a row
    or one under 5 h, a Recovery or Subjective caution such as resting HR up, the
    athlete's own amber feedback: very sore, sore + low motivation, "a bit off", a poor night
    + high life stress, sore legs after the last hard session).
- Load cautions (form, ACWR, monotony...) and single recovery signals are amber.
- **Planned fatigue isn't a warning** (approved by the athlete 2026-11-26, a milestone:
  `EVIDENCE.md` findings 1-2). A steady ramp of r CTL/week holds form near −5r by design, so in a
  loading week (Base, Build, race prep) the form lines sit below that
  (`periodization.form_lines()`): amber 10 under it, red 15 under, never above the fixed −20 / −30.
  At the +5 comeback ramp form ~−25 is expected, amber is −35 and red −40; Base +2 keeps −20 / −30;
  recovery, taper and race weeks keep −20 / −30. The ACWR lines follow the same form (ACWR = 1 − TSB/CTL)
  when that's wider. Heavy but planned form shows as an info finding. **Monotony** over 2.0 is a
  caution only when the last 7 days' load is above the week's plan maximum (Foster: monotony with
  high strain); otherwise it's info. **4-5 weeks without a recovery week** doesn't trim the day
  when the plan has its recovery week this week or next (approved 2026-12-02): the plan has already
  answered it, and the evidence puts deloads in the plan and day-to-day trims on acute signals (HRV
  within the normal range keeps the hard sessions in the HRV-guided studies). It stays on the Watch
  list as "N loading weeks - recovery week planned from …"; without a planned one it is amber, and
  6+ weeks are red.
- One poor night is only a note (`sleep.note`): keep the session, start with the warm-up test.
- **Illness early warning** (`core/illness.py`, `illness_warning` in the context). Last night's
  numbers are compared with the 28 nights before, skipping the last 2:
  - overnight heart rate up (≥ +3 bpm and 2 SD);
  - HRV down (≥ 5 ms and 1.5 SD) or Garmin sleep stress up (≥ 8 and 2 SD). These two count as
    one "autonomic" signal;
  - breathing rate while asleep up (≥ +1/min and 2 SD).

  The levels are:
  - **watch:** 2 of the 3 systems, or the autonomic signal 2 nights running. It is amber, as a
    load-type signal, so it isn't counted twice with the HRV check in a cluster.
  - **red:** "watch" together with the "a bit off" check-in, or a **warning**: all 3 systems, or
    watch 2 nights running with heart or breathing still off.

  Missing data (the watch off the wrist) only drops that signal. A 13-month backtest gave about
  10 watch days a year, mostly after heavy blocks or short nights, and flagged a real illness
  on its first day.
- **Running findings never set the level.** `running_limit()` turns them into
  `running.limit`: `no_hard_run` (caution: easy runs, no extra running) or `easy_short`
  (high: easy runs of at most 30 min, or a ride instead).

The briefing, the coach's context, the local coach, push experiments, the 7-day plan and
(privately, for tone) the Strava notes all use the same verdict.

### 4.4 Injury and overreaching checks (`core/injury_checks.py`)

Each check is judged against **the athlete's own baselines**, not textbook constants:

- **Load:** ACWR, TSB, ramp rate, monotony, weeks without recovery.
- **Recovery:** HRV, resting HR, sleep versus baseline.
- **Cardio drift:** decoupling on steady rides, efficiency-factor trend.
- **Biomechanics:** cadence versus usual for that ride type, L/R balance.
- **Subjective:** feel/RPE versus objective data.
- **Running:** volume progression and single-run spikes. A run is compared with the
  longest run of the 30 days before it, but never with less than 8 km
  (`RUN_SPIKE_FLOOR_KM`), so short recent runs don't make a normal run a "spike".
- **Impact load** (`core/mechanical.py`): a second load stream next to the cardio one (TSS).
  Running, hills and leg day load bones and tendons; riding hardly does, so ride TSS can hide a
  running spike. Impact is counted in km-equivalents:
  - a run counts its km × (1 + share of time in HR Z4+), plus 1 per 100 m climbed;
  - a leg gym session counts RPE × min / 30;
  - a walk counts a quarter.

  The impact ACWR is the 7-day EWMA divided by the 28-day EWMA (only from a 10 km-eq/week base).
  At 1.5 or above it is a `caution` in area Running. That limits running only
  (`readiness.running_limit`: no hard run), never the bike or the readiness level. The finding
  shows the cardio ratio beside it, so "legs spiking, engine calm" is visible.
- **During a comeback** (`core/periodization.comeback`, CTL under 50) the ACWR thresholds
  widen from 1.3/1.5 to 1.7/2.0: at a low CTL the plan's own ramp puts ATL at ~1.5× CTL.
  The ramp-rate check and the recovery signals still watch the absolute progression.
- A single-night HRV dip is `info` (warm-up test), not a caution.

The result is a structured report with severities (high/caution/ok/info). The injury
agent narrates it, the coach calls it as a tool, and the dashboard renders it.

### 4.5 Next session: one decision shared everywhere (`core/next_session.py`)

After the most recent activity a `Session: …` / `Why: …` pair is stored on that activity row.
Since 2026-12-02 the **session line comes from code** (`code_session()`): the next day with
training in the 7-day plan - today's locked plan (§4.5b) while it has sessions left - with
readiness, return to training and pinned sessions already applied, word for word. The coach
(forced to `ai_coach`) only writes the one-line **why**; it can't re-word, trim or replace the
session (on 2026-12-02 the plan said 3x10, the coach 2x10 and the workout 3x10). The dashboard
card, the briefing and the chat context all read the stored decision. Rules:

- Only the latest activity has a decision.
- **It never just waits to be done.** `refresh()` decides again after every sync once it
  is 24 h old without a new activity, every morning before the briefing when it was made
  before last night, and whenever the plan's session differs from the stored one (a new
  version of today's plan, an applied change).
- The dashboard card decides automatically when there is none; before the morning check it
  is marked provisional and "Refresh" looks again; once today is locked it shows the version.

**Changing it from a chat, with approval.** When the athlete explicitly asks in a chat
("update my plan", "save that ride as my next session", "move the run to Friday"), the coach
calls `propose_next_session_change` (the next training day) or `plan_session` (a date; a swap is
two calls). Both only store a **pending** row in `next_session_proposals` (with its `day`,
migration 019); nothing the athlete sees changes yet. **Apply pins it to that day**
(`availability` "planned"), applying every day of that chat turn together, then re-plans: the
7-day plan, the workouts, today's locked plan and the next session all follow. On 2026-12-02 a
chat request to push the 2x10 version saved a pin directly and dropped the gym "at the athlete's
request", which they never made; pins now always go through Apply, at full dose (readiness is
applied on the day), and only for the session the athlete named.

- Telegram shows Apply / Discard buttons under the reply; the dashboard chat shows a
  card with the same buttons (`POST /api/next-session/proposals/{id}/apply|discard`).
- Apply is refused when the proposal is over 24 h old, its day is past, or it was already
  resolved.
- Only live chat turns get the tool (they pass a `turn_id` into the graph state). The
  briefing and the automatic decisions never can. Local only mode has no tools, so it
  tells the athlete to switch it off to save a change.

### 4.5b The morning: one decision, one message (`core/today.py`, `telegram_bot.py`)

Before 2026-12-02 one day's session reached the athlete in five versions within a few hours
(the briefing's plan line, the coach's own trim, the workout messages, a re-plan after the
check-in, a chat change), because each step wrote the session again and sent a message. Now:

- **Check-in first.** From `BRIEFING_TIME` the check-in goes out as soon as last night's data
  is in (the athlete is up and the watch synced), or 30 min before the cutoff at the latest -
  then with a line asking to open Garmin Connect so the watch syncs. The athlete can say ill,
  unwell (a bit off) or very tired after a rough night before anything is decided (§4.11).
- **One decision** (`today.decide()`): once the night is in and the check-in answered, or at
  `BRIEFING_CUTOFF` (08:00). Today's sessions are day 1 of the 7-day plan (code: the real data
  and the plan towards the goals) with that morning's readiness applied in the text (amber: one
  rep fewer / ~20% fewer minutes / gym ~20% lighter; red: easy). Stored as version 1 in
  `state/today/<date>.json`.
- **One message:** the facts, "Today" with each workout's steps and a Push / Skip button per
  workout (`tp:` buttons; the athlete keeps pushing by hand), and the coach's why.
- **Locked for the day.** `schedule.build()` keeps today's locked sessions word for word, so
  the workouts, the dashboard, `/week`, the next session and the coach's context all name the
  same session. It changes only on a real event (`today.check()`, run after every sync, every
  10 min by the bot, and after a check-in answer, session feedback or an applied change):
  readiness WORSE than at the lock, or today's availability changed (sick, limited, an applied
  pin). Then today is laid out again; only if the sessions really differ the version goes up,
  `history` says why, the morning message is **edited in place** and one short line says what
  changed (with "tap Update" when a pushed workout changed). Better numbers later in the day
  change nothing.

### 4.5c The evening before: tomorrow on Intervals.icu (`core/evening.py`, `core/today.py`)

Since 2026-12-08, at the athlete's request: the session can be seen on Intervals.icu (and the watch)
the evening before, and the morning doesn't re-decide it.

- **21:05** (`ai-coach-evening.timer`, after the 21:00 self-check): `today.decide_evening` locks
  tomorrow from the evening's data. Readiness is read fresh, without that day's morning floor. A hard
  session planned for today counts even if it isn't done yet, so tomorrow isn't hard too. Then
  tomorrow's workouts go to Intervals.icu: a new event, or the same event updated. A skipped workout
  stays skipped. One Telegram line says what is there.
  - **Held back** when tonight's self-check found a problem on tomorrow or with the plan as a whole;
    the morning sends it as before.
  - **Never after midnight** (from 18:00 only), since a late run would lock the wrong day.
- **The 7-day plan keeps tomorrow's lock word for word** (`schedule._freeze_ahead`), unless its
  availability changed since; then the morning lays it out again. Readiness no longer shapes the day
  after a locked one.
- **The morning only makes it easier** (`review_morning`, from `decide` at the morning check):
  - red (a check-in such as ill, a hard stop) and availability changes apply at once, and the same
    event is updated (`workouts.morning_sync`);
  - amber, when the evening was green, is a **proposal**: the morning message shows the shorter
    version with **Shorten it** / **Keep as planned**. Shorten applies it and updates the event at once
    (`workouts.send_changed`). Keep holds the day, and the lock takes the level, so amber doesn't ask again;
  - the same or a better level: unchanged ("as sent last evening, confirmed this morning").
  - Before the morning check, a night sync can't change the evening lock through readiness.
- **During the day** an amber step-down of any locked day is a proposal too, sent once as a reply to
  the morning message; red still applies at once.
- **The athlete can override today's trim from the chat** (2026-12-21: 3x10 asked for and applied,
  still shown and pushed as the amber 2x10). A chat change applied for today itself is saved with
  `as_is` (`next_session._resolve` -> `availability.add(..., as_is=True)`): the athlete decided with
  today's readiness known, like Keep. `schedule.build` then applies no amber trim to it (the note says
  "kept as you asked", warm-up test included; red and tests behave as before), and `as_is` is part of
  `today._availability_key`, so applying the same text again still re-lays today out. A pin applied
  for a later day is trimmed by that day's readiness as before.
- **A re-laid day keeps what is done** (`today.check`): the new version is the sessions already done
  today (from the lock) plus the fresh layout of what is left - the lock is the day's record, which
  the "Last 7 days" card grades (2026-12-21: re-laid out after the ride, today showed as rest with
  the ride as an extra).
- **Measured:** the self-check checks that tomorrow = its evening lock, and gives a notice when more
  than 2 mornings in 7 days changed the evening's session. `night_arrival` takes the morning check's
  time as the decision time for evening locks.

### 4.6 Training plan and focus (`core/plan.py`, `core/focus.py`, `core/gym.py`)

- `training_blocks` is an **adaptive** plan (`core/periodization.py`), not a fixed calendar.
  `scripts/update_plan.py` (nightly 04:00) replays every closed week since 2026-01-05 and
  rewrites the table:
  - Each closed week gets a verdict against its target: completed (≥85% of the target
    minimum and ≥3 training days), partial, missed (<50% or ≤1 day), or recovery.
  - Base comes first; Build unlocks after 6 completed Base weeks **within the last 10** - or,
    from 3 completed on, once the aerobic base is measured (heart-rate drift under 5% on the last
    2 steady long rides within 3 weeks, `core/durability.aerobic_ready`; Friel's test).
    Partial and missed weeks don't count but cost nothing (a week off costs little
    fitness). The only step back is CTL falling 25%+ below the phase peak: about one
    base week to redo per 10% of CTL lost (from Build: back to Base with that many to redo).
  - A recovery week comes when form or HRV call for it after at least 2 loading weeks
    (TSB < -25, HRV 7-day "low", or "below" with TSB < -15 - the readiness formula,
    `hrv_trend()`), and at the latest after 4. Only a week at or above ~7×CTL (the load
    that holds fitness) is a loading week; a missed week counts as rest.
  - Targets come from the current CTL: ~7×CTL holds fitness, plus a CTL ramp of
    2/week in Base and 3/week in Build; recovery weeks are 50-70% of 7×CTL.
  - **Comeback** (`comeback()`, from 2026-11-23): while CTL is under 50, loading weeks ramp
    at +5 CTL/week, capped at the athlete's top weeks (p90) at that CTL in 2022-24, and never
    below the normal ramp. Earlier weeks keep the targets they were judged by. The weekly review
    (§4.17) can change the ramp to 4, 5 or 6 from the next Monday, once approved: a dated history
    (`ramp_history()`, `athlete_settings` key `comeback_ramp`), so replayed weeks keep theirs. A push
    experiment sits 1-2 CTL/week above whatever the plan's ramp is.
  - Future weeks are a projection assuming completion (this week: actual load so far
    plus the days left; deloads every 3 loading weeks, since future HRV is unknown).
    `notes` says why each week has its phase (shown on the plan card and given to the
    coach); hand edits are overwritten.
  - **Races anchor the plan** (Intervals.icu RACE_A/B events, past ones included so the
    replay knows a race happened). A race: race-specific "Race prep" 2–6 weeks out
    (Build starts early within 12 weeks, from 3/6 base weeks), "Taper" the week before
    (70–85% of the holding load, intensity kept), the "Race" week with openers (55–80%),
    then a recovery week; within 3 weeks of it the taper replaces a calendar deload. B race: a
    mini-taper in its own week. C races are hard sessions.
    - **Run A race** (`mix_kind`): race prep becomes run-first, with 2 runs a week 6-4 weeks out and 3 in the last 3 (even with the cycling focus). The taper cuts run volume but keeps race pace.
    - **Bike A race in dual focus:** race prep keeps 2 runs instead of 3 (`core/focus.py`).
    **No A/B race:** the plan
    works towards fitness and FTP (`GOAL_NO_RACE`, `current_training_block.goal`).
  - **Days off from the availability file** (§4.11) scale that week's targets pro rata;
    with at most 2 days available the week is "away" (rest, nothing lost, not counted
    in the base window).
  - Base keeps a little intensity: early Base a weekly sprint/VO2 touch inside an
    endurance ride, late Base adds a tempo session.
- Completed sessions are classified from Intervals.icu zone times:
  - Rides are VO2 (≥8 min in power Z5+Z6: 80% of a 5x2, whose ramps sit in Z4), sweet spot (≥20 min SS or ≥15 min Z4), or endurance.
  - Runs, weights, and other types are counted separately.
- **Training focus** (dashboard toggle):
  - `cycling`: FTP first, running is maintenance.
  - `dual`: the winter block, with bike and run both primary.
  The dual setting is applied when the plan is *read*, so switching back restores the
  stored plan exactly. It replaces the session mix with 2-3 runs, 3-4 rides and 2-3 gym
  sessions (`adjust_sessions`): loading weeks get 4 rides, 3 runs and 2 gym sessions (3 in
  Base), deloads get 3 rides, 2 runs and 2 gym sessions. The bike quality sessions from the
  cycling plan stay, capped at 2, so a week never holds more than 3 hard sessions
  including the quality run. Race and taper weeks keep their own mix. The coach's dual
  rule (`running_rule`) describes how to lay out the week: hard days hard and easy days
  easy, heavy leg gym on a hard day after the quality session, the long ride and long run
  at the weekend, and progressing one variable at a time.
- **A scheduled focus change** (2026-12-08, the athlete's decision: dual-sport until mid-January,
  bike priority from Monday 18 Jan 2027): `focus.schedule_focus(mode, from)` stores
  `next = {mode, from}` in the same setting. `get_focus(day)` gives the focus on a day, so
  `week_block`, the 8-week view (`upcoming_plan`, per week, with `mode`) and the lever's weeks lay
  out each week with the focus it will have; the coach's text names the coming change, and the
  dashboard toggle shows it ("From 18 Jan: cycling focus (scheduled)"). The toggle keeps a schedule
  that is still ahead.
- **One run a week** (the cycling focus) is maintenance: an easy run, never the week's quality run
  or a long run (`schedule._todo`).
- **Gym in the cycling focus:** at most 2 a week, heavy legs and upper body/core
  (`CYCLING_GYM_MAX`, the athlete's choice on 2026-12-08); the stored plan's 3-4 are capped when read.
- **Gym sessions:** the athlete titles each gym session after the muscles worked.
  `core/gym.gym_focus()` marks a session as leg work only if the title says so ("legs",
  "lower body", "full body", "squat", "deadlift", "lunge"). Anything else is treated as
  upper body/core with no effect on leg freshness.

### 4.6b The rolling 7-day plan (`core/schedule.py`)

What to do on each of the next 7 days, laid out in code (no LLM). It is **stateless**:
every read re-derives the week from what was actually done, so it adapts by itself after
every sync.

- **Input:** the week's session mix (`week_block`, with the dual focus applied), the
  sessions done this week (classified: bike quality, long ride ≥ 110 min, easy ride;
  quality run = 15+ min in HR Z3 or above, long run ≥ 60 min, easy run; leg / other gym),
  the availability file (days off, limited days, pinned sessions), and readiness.
- **Two sessions on one day:** once a session of today is done, today is no longer
  re-laid out. The morning's plan for today is kept in `state/plan_today.json` (fallback:
  today's `state/workouts/<date>.json`); what isn't done yet stays on today (the heavy legs
  gym after the VO2max), counts toward the week and is not placed again. A done session takes
  the planned one of its sport (an easy ride instead of the VO2max still keeps the gym); after
  an endurance session no second one is kept, and nothing new is added to today. Red/amber
  readiness adds its note to the kept session.
- **What's still to do:** planned minus done. A skipped session is still to do and moves
  to another day. A hard session cut short counts when it reached the quality threshold;
  otherwise it stays to do.
- **Layout:** pinned sessions take their day. `schedule.pin_sessions` reads the pin's text:
  - the first sport named decides, and a negated one doesn't count ("... No gym.");
  - a named test is the test: "FTP test", "ramp test", "20 min test" are `ftp_test`, "CS test"
    is `run_test` ("no FTP test today" names none);
  - a gym add-on after the main session ("... + Gym - light full body", "Later in the day,
    optional add-on: light strength") is a second pinned session with its own part of the text;
    "light / nothing heavy" makes it a light gym session, not heavy legs;
  - a pinned test is that week's test (the test calendar adds none) and isn't trimmed on an
    amber morning (a note says it needs fresh legs); the coach's `plan_session` tool answers
    with how the plan reads the text.
  - **structured pins (2026-12-08):** a pin carries `parts` - `[{kind, text}]`, the main session
    and an optional gym add-on, each with its kind - and the plan uses them instead of reading
    the text (`schedule.pin_parts`). The coach's `plan_session` / `propose_next_session_change`
    must name the `kind` (and put a gym add-on in `addon`, `addon_kind`); a pin saved without
    them (the weekly review, older proposals) stores the text's reading when it is saved
    (`schedule.make_parts`), so the plan reads it as the Apply card showed it ("→ planned as:
    FTP ramp test + Gym - light"). Proposals keep them in `next_session_proposals.parts`
    (migration 020). Older pins without parts are still read from the text.

  2026-12-08: "FTP test ... + Gym - light full body" was planned as a heavy-legs gym day and the
  test was dropped. Then the key sessions (bike quality, run
  quality, long ride, long run; a second bike quality ranks below one quality session per
  sport) are placed by trying every assignment:
  - hard sessions never on consecutive days, nor the day after yesterday's hard one;
  - long sessions prefer the weekend and need a day with enough time;
  - a limited day only takes what fits.
  Easy sessions fill the remaining days, alternating sports. Heavy legs gym goes on a hard
  day; other gym on easy days.
- **When days run out,** the filler is dropped (easy rides, easy runs, the third gym
  session) and listed in `dropped`. Nothing is doubled up.
- **The last week in the window is laid out in full,** so its long sessions still find
  the weekend; only 7 days are shown.
- **Day 1 follows readiness, in the text itself:** red means nothing hard and at most 45 min;
  amber takes one rep off the main set of the hard session (`amber_text`, the biggest "N x M"
  block, never below the type's floor: VO2 3, tempo/hills 1, others 2) - pinned sessions
  included - and writes ~20% fewer minutes into an easy session (`amber_easy_text`); heavy legs
  gym gets "~20% lighter". The note says exactly what changed ("3x10 -> 2x10"). Running limits
  turn quality runs easy. Later days are never trimmed by today's readiness.
- **Return to training** (`periodization.return_status`, rule 6 of the coach, now in code):
  after a short break (3-6 days off) day 1 has no intervals; after a longer break or an illness
  it is easy and at most 60 min.
- **Today's locked plan** (§4.5b) is kept as it is once the morning check made it.
- **Targets:** watts from the training FTP, heart rates from the last run's HR zones, the
  measured thresholds (§4.6d: Zone 2 up to just under LT1, easy runs under the run LT1,
  quality runs sub-threshold at 94-97% of LTHR with 1-min jogs, plus a pace from critical
  speed once a CS test measured it), and sets/reps from the progression levels (§4.12): the week's phase picks the session type (tempo in late
  Base, sweet spot in Build 1-2, threshold in Build 3 and race prep, VO2max for the VO2 slot), the level
  picks the dose.
- **Tests** come from the test calendar (§4.6d), which picks the week from the long-term plan;
  the 7-day plan puts the test in place of that week's quality session of its sport (in a
  recovery week, in place of an easy ride, on Fri-Sun). Day-level rules: never within 14 days
  of an illness, never on an amber/red first day (a later day of the week is fine), the CS test
  not under a running limit. Both are recognised afterwards by the activity name
  (`FTP_TEST_NAME`, `RUN_TEST_NAME`: "FTP test", "CS test"; a newly set FTP counts as tested)
  and by the tests `core/fitness_tests.py` recorded, which also read the planned workout's name,
  so a test left as "Morning Run" counts (`_recorded_tests`, `_last_test`, 2026-12-21). A test
  recorded as not usable never counts as tested, even when named: it stays due (a retest).
- **The week's test as the plan decided it** (2026-12-21: the "This week" card showed a CS test the
  plan had held back under a running limit). Each week of `build()` carries `test`: `{test,
  planned}` when it is in the days (pinned too), `{test, held: why}` when the calendar put it there
  but a day-level rule kept it out (`_test_hold`: the running limit with its reason, an illness, no
  session to replace, no room; lost only because the first day is amber - a test needs fresh legs -
  it says "readiness is amber", 2026-12-22). For the current week the dashboard card (`plan._this_week_tests`),
  the coach's test calendar line and the Telegram plan show that decision: a held test is shown as
  held with why, and a calendar test the plan doesn't have isn't shown.
- **Long-ride progression:** 15 min over the longest ride of the last 30 days (30 min while the
  progress check asks for volume, §4.12), between 2 and 4 h; 75-90 min in a deload week. In Build
  and race prep it ends with 2x10 min sweet spot in the last 40 min (durability), and every 6
  weeks (green week, no other test, not within 14 days of an illness) it is a **durability test**:
  Zone 2 until 15 kJ/kg, then 20 min all-out (name it 'Durability test'). An amber/red first day
  drops the efforts.
- **Long-run progression:** the long run is ~10% over the longest run of the last 30 days
  (75% of it in a deload week), between 45 and 120 min. Single-run spikes are the injury
  risk (§4.4).
- **Planned vs done:** a session pushed to Intervals.icu (§4.6c) and done with ≥ 80%
  Intervals.icu compliance counts as that session, whatever the zone times say. Under 80%
  it counts as whatever the zones show, so an unfinished quality session stays to do.
  The week's compliances are in the plan (`planned_done`) and the coach's summary.
- **Where it's used:** `week_ahead` in the coach's context (rule 19: the next session is
  its first day), the local coach's plan summary, the dashboard (`/api/week-ahead`,
  `WeekAheadCard`) and Telegram `/week`.
- **Last 7 days** (`core/last_week.py`, `/api/last-week`, `LastWeekCard`, since 2026-12-04): each
  past day's planned sessions against what was done, coloured by how much.
  - **The plan of a past day:** the locked plan's last version (`state/today/<date>.json`, kept
    since 2026-12-03), else the workouts pushed or skipped that day (`state/workouts/<date>.json`,
    since 2026-11-23; a queued one never went out and doesn't count), else "no plan on record".
  - **Matching:** a pushed workout paired with an activity uses Intervals.icu's compliance %
    (and the workout's own length); otherwise an activity of the same kind, then of the same
    sport, measured in minutes against the planned range (inside it = 100%). All activities of a
    sport count together when the day has one planned session of it (a ride saved as two files).
  - **Grades:** done 80-130% (green), more >130% (blue), partly 50-79% (amber), short 1-49%
    (orange), skipped (red), easier (violet: an easy session of the sport instead of the hard
    one). Activities that match nothing show as extra.
  - **Today** joins as the last day (the window then starts a day later) once something was done
    today; a session of today not done yet is "to do" (grey), never skipped.

### 4.6d Thresholds and the test calendar (`core/thresholds.py`, `core/testing.py`)

**Thresholds from the athlete's own data** (nightly, `scripts/update_plan.py`):

- **LT1 from DFA-alpha1.** Intervals.icu keeps the beat-to-beat (RR) intervals of every
  activity recorded with a chest strap (the `hrv` stream). Each activity is cut into 2-min
  windows (from minute 10, every 60 s); a window counts when it is stationary (both halves
  within 4 bpm) and clean (at most 3% artifacts, dropped). The windows of the last 90 days
  are pooled per sport and binned by heart rate (and power on the bike); LT1 is where the
  binned median alpha1 first falls through 0.75 (Rogers et al. 2021). Quality gate: the
  curve must start at 1.0 or more and must not climb back over 0.9 after the crossing -
  noisy RR does that, and such data is reported as unreliable, not used. Runs: heart rate
  locks to the step rate when the two are close (cardiolocomotor coupling - at ~160
  steps/min exactly the threshold range), so run windows within 20 bpm of the step rate are
  dropped, and a run LT1 more than 5 bpm under the bike LT1 isn't trusted. Per-activity
  windows are cached (`state/dfa_windows.json`); indoor rides without RR are counted, and
  Telegram says when the first indoor ride with RR arrives (e.g. a new indoor app).
- **Zone 2** goes up to 95% of the LT1 power, kept within 70-82% of FTP; without a measured
  LT1 power it stays 56-75% (the plan's watts, and the workouts' % steps 3 points below).
  Easy runs stay under the run LT1 when it's measured, else under the top of HR Z2.
- **Critical speed (run)** from a CS test: the most distance in 3 and in 9 min, each inside its own
  effort as found by the session analysis (§4.24, `fitness_tests`), CS = (D9 - D3) / 360 s,
  D' = D3 - CS x 180 s; the day's pace curve only when the test wasn't analysed (it can take the
  3-min best from inside the 9 min). Implausible results (D' outside 50-450 m) are told with the
  reason in numbers, not used. A test is found by its planned workout's name as well as the
  activity's (Strava's name sync renames "CS test 3+9 min" to "Morning Run"). Without a test, Intervals.icu's CS
  model of the last 90 days of training runs is shown as a floor (not all-out, so too low)
  and gives no paces.
- `state/thresholds.json` holds the result; the plan context gets a "Thresholds" line, and
  Telegram is told when Zone 2 moves; a test's result, usable or not, by `core/fitness_tests.py`.

**The test calendar** places the tests by the long-term plan (training_blocks), so a test
lands where it is worth most and moves with the plan when a recovery week moves:

- **FTP test** (20 min, its warm-up a 4-step ramp at 55/65/72/80% FTP that also feeds LT1): at
  the **end of a recovery week** - fresh legs, and the new FTP sets the next block's watts.
- **CS test** (15 min easy + strides, 3 min all-out, 20 min easy, 9 min all-out): the quality
  run of the **first loading week after a recovery week**.
- Due at a slot when the last test is 35+ days old (about every second recovery week), or 21+
  days when the next block starts a new phase (Base -> Build -> Race prep). Never tested: the
  first slot. A missed slot is caught up the following week as its quality session; past 63
  days (FTP: the 8-week eFTP rule plus one recovery week) / 70 days (CS) it no longer waits
  for a recovery week. Never in a taper or race week; one test a week (FTP first).
- The 7-day plan asks `week_tests()` per week, projected from the current week; `calendar()`
  shows the next weeks on the dashboard plan card, in the coach's context and as "🧪 Next tests"
  under Telegram `/week`.

### 4.6c Structured workouts on Intervals.icu (`core/workouts.py`)

Each session of a plan day becomes a structured workout in Intervals.icu's workout-builder
text, and goes onto the Intervals.icu calendar **only when the athlete taps Push**.

- **When:** in the morning message (§4.5b), each of today's workouts with **Push** / **Skip**.
  `/workout [date]` and the
  dashboard's `WorkoutCard` (`GET /api/workouts`, `POST /api/workouts/{day}/{kind}/{push|skip|remove}`)
  show the same workouts with the same buttons.
- **Text:** rides use % of FTP (Intervals' own FTP setting) with cadence cues; runs use
  Intervals' run HR zones (`Z2 HR`, `Z4 HR`). Sets and reps follow the plan's
  description (sweet spot 3x12/3x15, threshold 3x10, VO2max 5x3/5x4, tempo 2x15, sprints,
  tempo/threshold runs, hill repeats). Gym becomes a `WeightTraining` event with the
  prescription as text.
- **Pinned tests** are built by code, not converted: the 20-min FTP test, the ramp test
  (when the pin says "ramp": LT1 steps, 5 min easy, then 1-min steps in watts from the pin's
  "ramp from 120 W +20 W" up to 160% FTP - the athlete stops when they can't hold one) and
  the CS test.
- **Pinned sessions** (the athlete's own words) are converted to steps by Gemini
  (temperature 0), keeping exactly what was written. Watts become % FTP, and bpm becomes the HR zone
  that contains it, because Intervals doesn't read absolute bpm. Code checks the result:
  - every step needs a duration and a target;
  - every "N x M" in the text must come back as an N-rep block with an M-long step;
  - the total must fit any total the text states.

  A result that fails stays plain text, like a "Zwift race". Conversions are cached in
  `state/workouts/pinned.json`, and a failure is retried after an hour. The preview shows
  the athlete's text above the steps.
- **Planned vs done:** Intervals.icu pairs each activity with the planned workout of its
  day and reports a compliance % (`paired_event_id`, `compliance`). `workouts.match()` finds
  the pushed workout behind an activity:
  - the 7-day plan counts ≥ 80% as done (§4.6b);
  - the Strava note shows "📋 Plan: <workout> · N% done", and the comment compares the steps
    with what was done.
- **Fueling:** every workout starts with a `Fuel:` line from `core/nutrition.py`, worked out
  from duration, intensity, sport and the athlete's weight. It sits above the steps, so it shows
  on Intervals.icu, Garmin, Telegram and the dashboard.
  - Before: ~1.5 g/kg carbs 2-3 h before a hard or 90+ min session, otherwise a normal meal.
  - During: water under 60 min, 30 g/h at 60-90 min (none for easy sessions under 75 min),
    60 g/h at 90-150 min (75 g/h when hard), and 90 g/h over 150 min (75 g/h running).
    Electrolyte fluids (750-1000 ml/h: the athlete sweats heavily) are added from 90 min.
  - After: ~0.3 g/kg protein (0.4 after gym), plus ~1 g/kg carbs within the hour after hard or
    long sessions.

  The steps carry no fuel cues of their own, and the durability test's carbs/h come from the same rule.
  The Strava note's plan comparison (§4.7) gets the steps without this line (`nutrition.without_fuel`):
  the note is public and the grams come from body weight.
- **Readiness and time:** readiness comes with the session from the plan (`adjust`, day 1
  only): the plan's text already has one rep fewer or ~20% fewer minutes, so the workout is
  built as written (minutes from the text, the name too) plus the warm-up test - pinned
  sessions included, whose trimmed text goes to the converter. A "max N min" day takes the reps
  last, and not below the type's floor while anything else can go (`_interval_session`): the long
  warm-up and cool-down first, the extra block, then the separate cool-down (the easy part after the
  last rep becomes it), then the easy parts between reps (to 3/5, at least 2 min; never a hill's jog
  down); only a limit the floor can't fit drops reps below it, and then the full easy parts and
  cool-down come back if they fit.
- **Built = name = plan** (2026-12-24: amber had made "3x12" the floor "2x12", and a 45 min day sent
  1x12 to Intervals.icu still named "2x12" - 10 + 2x(12+5) = 44 min fitted without the extra cool-down;
  the athlete rode it from the watch). A rep the limit drops is in the name and in a note
  ("only 45 min today: 1 rep fewer (2x12 -> 1x12)", `_reps_as_built`). `main_set_problems(w)` checks a
  built or pushed workout: every "N x M" of its name and plan text must be N reps of M in its steps,
  unless its notes say why ("2x12 -> 3x12"); `build_workout` logs a mismatch, the self-check reports
  it (`workout = plan`: built today and tomorrow, and every pushed or queued workout of those days,
  done or not), self-heal sends it again (§4.23).
- **Push timing:** a workout reaches Intervals.icu only after the morning check of its day.
  Push for a later day (or for today before the check) **queues** it; the briefing job runs
  `morning_sync()` after the re-decided next session and sends the queued workouts, built with
  that morning's readiness. A workout already on Intervals whose steps or duration changed
  since (e.g. amber overnight) is updated there, same event, so the watch gets the new version
  and nothing has to be deleted. `state/workouts/morning-<date>` marks the check as done; after
  it, Push sends straight away.
- **Push:** `POST /api/v1/athlete/{id}/events` with category `WORKOUT` and `external_id`
  `aicoach-<date>-<kind>`. Intervals parses the text into steps, so the workout syncs on to
  Garmin or Zwift like any planned workout, and can be downloaded as .zwo/.fit/.mrc.
  Remove deletes the event.
- **State:** `state/workouts/<date>.json` (kept for 30 days) holds the pushed text,
  the event id and the status (draft / queued / pushed / skipped).
  - The workout is rebuilt from the plan on every read.
  - If the plan or the workout itself (name, duration, steps - not the fuel line) changes
    after a push, the workout is marked `changed`, and Push becomes **Update**, which PUTs the
    same event; the next morning check does it on its own.
  - If a pushed session is no longer in the plan, it can only be removed.

### 4.7 Strava coach notes (`core/strava_notes.py`)

Every 10 minutes the timer looks for activities of **any type** that are at least
20 min long, less than 2 days old, at least 15 min past import, and not yet noted.

- **Text:** a facts block computed in code (session type, intervals, duration/distance,
  NP/IF or pace, TSS, kJ, temperature, fitness change, achievements), plus the coach's
  comment: the dashboard's Last workout review (4.7a), reworded by Gemini for the public, a bit funny
  (`public_comment`: RPE, legs, wellness, readiness, injury, weight and FTP tests become neutral
  wording or are dropped). Walks, hikes, or no review (coach unreachable): Gemini writes one or
  two sentences of the same kind from the facts (`write_comment`). The comment never says what
  comes next (that is on the dashboard and Telegram), but the timer still triggers the
  next-session decision. A review rewritten later (the RPE came in) doesn't re-post the note.
  When Gemini fails (its prepaid credits ran out on 19.12.2026) the same prompt goes to Claude
  (`core/llm.write_text`, flat-rate subscription, no tools). If neither answers, the facts are posted
  alone and the note stays pending (`has_comment`: no blank line before the signature): the timer
  adds the comment once a model answers, within the 2 days, without re-posting facts-only notes.
- **The 🔬 line and "Behind the numbers"** (2026-12-22; called "Nerd note" until 12-23): the session's pro numbers from code
  (`pro_line`, from `core/knowledge.for_activity`, §4.25) - rides: HR drift, EF, the kJ before the hard
  part with its fade, carbs burned per hour, easy/mid/hard split; runs: HR drift, GAP, cadence, step,
  split. Public-safe: no W/kg (it reveals weight), no FTP tests, no readiness. With a 🔬 line both
  comment prompts end with one short, funny "Behind the numbers:" sentence (`NERD_LABEL`) explaining one of those numbers
  (`NERD`, `_nerd`), put on a line of its own (`_tidy`).
- **The 🎯 line:** the session type, and the planned type ("Threshold run", "VO2max") when it was
  done from a pushed workout. Rides add Intervals.icu's detected intervals. Runs don't, because
  that detection misses heart-rate reps; they show the time in HR Z3+ ("16m30s Z4 + 6m28s Z3 HR")
  or, for easy runs, the share in Z1-2 (`run_target`).
- **What was planned** (`planned_for`): the session pinned to that day, else the next
  session that stood when the day started (decided after the last activity of an earlier
  day). Walks and hikes have no plan (a "bonus outing"). Other sessions of the same day are
  passed along so a ride + gym day isn't called "skipped".
- **Privacy:** Strava descriptions are public, so the notes never mention HRV, sleep,
  readiness, injuries, weight or FTP tests. Readiness is passed to the model privately,
  only to steer the tone.
- **Description handling:** the note is appended below the athlete's own text. A
  re-post replaces only the previous note. `#nocoach` in the description skips the
  activity.
- **Manual posting:** Telegram `/strava [date] [context]` and the dashboard dialog
  preview a note, allow a rewrite with extra context, and post it. Manual posts
  override `#nocoach`.

### 4.7a Last workout review (`core/workout_review.py`)

The dashboard's **Last workout** card, under Next training: a private note from the head coach on
how the latest workout (walks, hikes and outings under 10 min don't count) was executed against
its plan and how it fits the week, the block and the goals - or what to be aware of.

- **Facts from code:** the Strava note's facts block and context, `planned_for(a, hint=False)`,
  the athlete's RPE / legs, and `checks()`: compliance of the pushed workout (tests excepted),
  IF above Zone 2 or quality zones on an easy ride, HR drift over 5% (judged lightly on quality),
  an easy run with quality HR time, RPE 9+ outside a test, heavy/sore legs; and a fitness test's
  verdict (`test_checks`, from `fitness_tests` - the session is analysed first if the 30-min sync
  hasn't yet), so an unusable test is never praised (the 18.12.2026 CS test was).
- **The coach** (`ai_coach`, with its full context) answers two lines: `Verdict: good|note|watch`
  and one or two sentences. It never names or changes the next session.
- **Stored** on the activity (`review`, `review_level`, `review_at`, migration 023). The
  Strava-notes timer writes it for fresh workouts 15 min after import (`ensure_latest`, backing off
  an hour after a failure); the dashboard writes it when there is none, or when the RPE came in
  after it (`stale`). `GET/POST /api/last-workout` (`redo` writes it again).

### 4.7c Personal records (`core/bests.py`)

The dashboard's **Personal records** card, beside Next training / Last workout: peak power
(5 s, 1 min, 5 min, 20 min, 1 h) and the fastest 5k / 10k / half / marathon, over 7 days, a month,
6 or 12 months or all time. A 🏆 marks a value that is also the all-time best; hovering shows the
activity and its date, a click opens it on Strava (Intervals.icu without a Strava id).

- **More for the coach** (2026-12-19): 15 s, 30 s, 3, 8, 10, 30 min and 2 h of power and the fastest
  400 m, 1 km, mile, 3k, 15k and 30k are stored too (`EXTRA_*`, not on the card); the coach's
  `get_best_efforts` tool lists the top N per duration with activity and date (`bests.best_efforts`).
- **Data:** `activity_bests` (migration 024): each activity's best effort per duration / distance,
  found inside the activity by Intervals.icu (`activity-power-curves`, `activity-pace-curves`).
  Refreshed for the synced days after every sync (`bests.sync`); the whole history once with
  `scripts/backfill_bests.py`. `GET /api/prs?range=7d|1m|6m|12m|all` reads only the database.
- **Plausibility:** power over 2500 W is a spike; a run segment faster than 6.3 m/s is a GPS glitch;
  a "run" with a vehicle's top speed (over 54 km/h) and over 4 m/s on average was a ride or a skate.
  Only ride types (no e-bikes) and run types count; superseded double recordings don't.

### 4.7b Push experiments (`core/push.py`)

The athlete says "I can do more" in chat and the coach may go above the plan for a short window.
The plan doesn't change: `training_blocks`, its targets and verdicts are untouched, and the coach
gets `push` in its context (rule 18).

- `start_push` / `stop_push` are chat tools, saved in `athlete_settings` (key `push`). A push
  lasts up to 14 days (7 by default) and ends by itself.
- **The ceiling** is the load for a CTL ramp of 4/week (level 1) or 5/week (level 2) - 6 and 7 during a
  comeback, when the plan itself already ramps at 5 (`push.comeback`) - never above the
  90th percentile of what the athlete did at this CTL in the benchmark years (`BENCHMARK_YEARS`),
  scaled for days off and never below the plan's own maximum.
- **Checked every day.** Off, with reasons in `blocked_because`, only on hard stops: a red verdict, a HIGH
  injury finding, illness, a recovery/taper/race week, or while easing back in after a break. An amber
  verdict or a caution about load, recovery, biomechanics or how sessions felt keeps the extra volume and
  only holds the extra intensity (`intensity_held_because`). A running caution only sets
  `no_extra_running`. Intensity also needs a Build or race-prep week.
- **Each push is judged when it ends:** `absorbed` (more load than the plan, no warning) opens level 2,
  `too_much` (warning, illness, or the athlete says so) goes back to level 1 after a 7-day cooldown,
  `no_extra` changes nothing, and a push stopped within 3 days doesn't count.

### 4.8 Race planning (`core/race_planner.py`, `core/races.py`, `core/weather.py`)

- **Races:** read from the Intervals.icu calendar (RACE_A/B/C events). Distance,
  elevation, location and goal are parsed from the event description.
- **The planner is fully deterministic:**
  - **Course model:** climb, flat and descent split.
  - **Pacing:** target IF by duration, power for climb/flat/descent, HR caps, iterated
    with the physics model until intensity and duration agree. Heat lowers the targets.
  - **Fuelling:** carbs per hour, fluid and sodium for a heavy sweater, caffeine in
    mg/kg for a habitual user.
  - **Taper:** sized by race priority, with CTL/ATL/TSB projected to race morning.
  - **Race week:** a day-by-day plan.
  - **Post-race review:** compares the race against the same model.
- **Weather:** the Open-Meteo forecast within 15 days; for later dates, 5-year
  climatology for that calendar date.

### 4.9 Call logging and cost (`core/api_log.py`, `core/usage.py`)

Every outgoing call is written to `api_calls`, without changing any call site:
- **LLMs:** the factories in `core/llm.py` attach a callback that records tokens
  (including Gemini's thinking tokens, which are billed as output), duration and an
  estimated cost from the `PRICES` table (Gemini 3.1 Pro: $2/M in, $12/M out).
- **HTTP:** `requests.Session.send` is wrapped once per process (from `core/db.py`), so
  Intervals.icu, Garmin, Strava, Telegram notifications, Open-Meteo and Withings are counted.
  Paths are normalised (ids and the bot token replaced by `{id}`). The Telegram bot's own
  traffic uses httpx and is not counted.
- **Who and why:** each row stores the process (`app`, `telegram_bot`, a timer script) and
  a reason set with `api_log.trigger(...)`: chat, briefing, next_session, strava_note,
  sync, health_check, sync_check, name_sync.

`core/usage.py` aggregates the table for the dashboard's **System** page (`#system`):
cost and a monthly projection, calls over time, spend by component, a process → reason →
service flow chart, busy hours, per-component token table, and the latest calls.

### 4.10 Front-ends

- **Dashboard** (`web/` → built to `web/dist`, served at `/`): KPI row, next-session
  card, PMC chart, wellness chart, weekly load, plan card with the focus toggle, injury
  card, race card, activities table with a Strava-note dialog, and a streaming chat
  panel with Local-only mode. A **System** button (a tab on phones) opens the call log
  and Gemini cost page (§4.9). Reachable remotely through Tailscale. A minimal legacy
  chat page is still at `/classic`.
  - **Chat answers don't need the page** (`core/chat_jobs.py`, since 2026-12-03): each question
    runs on the server as a job, with an id the page makes, so the answer is written even if the
    connection drops - before, a phone's screen turning off cancelled the answer and showed an
    error. The page keeps the job id until the answer is in; when it is visible and online again
    (screen on, network back, a reload) it fetches the rest from the event it stopped at
    (`GET /api/chat/{job}?after=N`), like Telegram delivers. Finished answers are kept 2 days in
    `state/chat_jobs/` (they survive a dashboard restart); Stop cancels the job.
- **Telegram:**
  - **The morning** (§4.5b): from `BRIEFING_TIME` the check-in, then one message once last
    night's data is in and the check-in answered (`BRIEFING_CUTOFF`, 08:00, at the latest):
    facts, today's workouts with Push buttons, the coach's why - edited in place if the day
    changes.
  - **The coach knows what it sent** (`core/outbox.py`, since 2026-12-03): every message the
    athlete gets is recorded in `state/telegram_outbox/<date>.jsonl` - the bot's own sends and
    edits (`RecordingBot`), the scripts' notifications (`core/notify.py`) and the KOM service's
    alerts (`/opt/kom`, same file). With each chat message the agents get the notifications of the
    last 12 h (not the chat answers, which are in the history; at most 5, ~6000 chars) and, when the
    athlete used Telegram's **Reply**, the full text of that message (and the quoted part) - any
    message, however old. A reply to a KOM alert is routed to the KOM agent. Before, only the dialog
    was remembered: "why do I get this message only now?" about a device check was answered with no
    idea which message was meant.
  - **Chat** (with 3 h conversation memory), `/twin`, `/kom` (the KOM agent), `/claude`, `/gemini`, `/local`, `/strava`, `/briefing`,
    `/week` (the 7-day plan, §4.6b), `/workout` (structured workouts with Push to
    Intervals.icu, §4.6c; today's are in the morning message), `/gym` (log lifts,
    §4.11), `/sync`, `/reset`.
  - **Feedback** (§4.11): RPE and legs after each hard, long or gym session (checked every
    10 min, not between 22:00 and 07:00), and the morning check-in before the day is decided.
  - Only user ids listed in `TELEGRAM_ALLOWED_USER_IDS` get answers.

### 4.11 FTP, feedback and availability (`core/metrics.py`, `core/feedback.py`, `core/availability.py`)

- **Training FTP** (`metrics.training_ftp()`): targets use the set FTP while it is
  fresh. "Updated" is the later of the first ride with the current FTP (Intervals.icu
  stamps `ftp_at_time` on each activity) and the last ride named like an FTP test. The
  athlete's rule: a tested FTP is used for 8 weeks; over 6 weeks old → `ftp_check` says a
  test is due; over 8 weeks without one → targets use eFTP (`ftp_source = "eftp"`, the dashboard
  says "FTP (from eFTP)") until the next test. The same profile feeds the coach, simulators
  and race planner; the Intervals.icu workouts scale their % targets to it (Intervals reads %
  of its own set FTP); and `metrics.ftp_history()` applies the same rule to every past ride, so
  progression and the progress check judge each ride against the FTP of that day.
- **Morning check-in** (migrations 018, 019): body (fresh / normal / sore / very sore / very
  tired after a rough night / unwell (a bit off) / ill), the night (good / ok / poor), life
  stress (low / normal / high: work, family) and motivation. It is a short Hooper-style
  well-being check, four taps, sent BEFORE the day is decided (§4.5b).
  - "Ill" saves a sick day: no training, and the day is decided right away.
  - "Unwell" is the athlete's half of the illness early warning (§4.3).
  - "Very tired (rough night)" saves the night as poor and is a recovery signal of its own:
    amber, red together with another one (HRV below normal, poor nights...).
  - A poor night together with high stress trims the day; either one alone is context for the
    coach only.
  - An answer after the decision can only make the day easier: today's plan is re-checked and
    the morning message edited if it changed.
- **Feedback** (tables `session_feedback`, `daily_checkin`, migration 016 - kept apart
  from `activities.rpe/feel`, which Intervals.icu overwrites): Telegram buttons only,
  so no number comes from a model. RPE and legs are asked after **hard, long and gym
  sessions** (`feedback.asks_rpe()`):
  - hard means `is_hard()`: rides classified sweet spot / VO2, runs with 10+ min in HR Z4+ or
    25+ min in Z3+, FTP tests, races;
  - long means a ride of 110+ min or a run of 60+ min.

  Easy sessions are covered by the next morning's check-in, which names them. The RPE is also
  written to the activity on Intervals.icu (`icu_rpe`), where it gives the session an RPE ×
  minutes load (`session_rpe`). That is the only real load of a gym session, whose
  heart-rate load is near zero; the coach sees it as `gym_last_14_days`.
- **Gym log** (`core/gym_log.py`, table `gym_sets`, migration 017): `/gym squat 80x5x3,
  rdl 60x8x3, pull-up bwx8x3` (kg × reps × sets, `bw` = bodyweight) stores the main lifts.
  The plan's gym sessions then prescribe the next step from the last log of each exercise
  (6 weeks back at most):
  - +2.5 kg for lower-body lifts and +1 kg for upper-body lifts, when that session was RPE 8
    or below (or not rated);
  - the same weight after RPE 9-10;
  - one more rep for bodyweight exercises.

  After a gym session's legs answer the bot shows the `/gym` format. It feeds readiness (§4.3) and
  `athlete_feedback` in the coach's context. An answer that changes things (ill, very
  sore, sore legs) re-plans and sends the updated next session; "Ill" also saves a sick day.
- **Availability** (`state/availability.json`): the coach's `record_availability` /
  `cancel_availability` tools (live chat turns, Telegram and dashboard) save what the
  athlete says - sick / away / unavailable / limited (`max_minutes`) - as exact dates
  ("3 days" = today and the next 2). **Planned** entries (`plan_session`, one per date -
  a swap is two) pin a session to a day: the coach prescribes exactly that on the day
  unless readiness is red, the athlete is ill or a HIGH injury flag says no. A later
  no-training entry on that date removes it (the coach says so and offers to re-pin it);
  a session can't be pinned onto a no-training day. **Restricted** entries (`without`: ride / run /
  gym - "no bike from the 27th to the 3rd", "no gym access") say a sport isn't possible: the 7-day
  plan places only the other sports there (`_fits`, the gym placement, the weekend weather swap),
  moves the rest to days that allow them or drops them, and shows "[no bike]". A restriction sits
  beside the day's availability (a day can be limited to 45 min AND without the bike) and only a
  newer restriction replaces it; a change re-locks the day like any availability change. Added
  2026-12-20: before, "no bike, running only" couldn't be saved and the coach offered to pin 8 days
  by hand. A restriction saved for today after training has started also takes the sport out of
  today's kept sessions (`build`: `keep_today` minus `without`), and `today.check` re-lays out a
  lock that still holds a sport the day is without - the dropped workout then leaves Intervals.icu
  (`workouts.remove_dropped`). 2026-12-21: "I won't manage the gym today" after the ride left heavy
  legs on the dashboard and Intervals.icu. Gym also counts against a limited day's minutes
  (`GYM_NEEDS`: legs 40, upper 30, core 25 min, on top of the endurance `NEEDS`): heavy legs had gone
  on the 45-min Christmas Day next to the sweet spot ride. The supervisor sends every such message to
  `ai_coach`. Every read moves fully past entries to `history` (kept 400 days for the
  replay and the after-illness return), so normal training resumes by itself. A change
  re-plans the week and the next session (`next_session.replan()`). The coach never
  plans training on a no-training day, fits limited days into `max_minutes`, and after
  an illness the first 2 sessions are easy (`return_to_training` "after_illness").
- **Intensity distribution** (`injury_checks.check_intensity()`): the last 28 days'
  time in zone (power Z1–2 / Z3–4 / Z5+, HR zones without power) against a pyramidal
  split - over 25% moderate, under 70% easy or over 12% hard is a caution finding; also
  `intensity_distribution` in the coach's context.

### 4.12 Progress check and progression levels (`core/progress.py`, `core/progression.py`)

The plan ramps the load and readiness checks it is absorbed; these two close the loop on the
*output*: is the athlete getting faster, and is each session the right size? Numbers only, no LLM.

- **Progression levels** (`core/progression.py`, stateless like the plan): every quality type
  (tempo, sweet spot, threshold, VO2max, run tempo, run threshold, hills) has a ladder of doses
  (e.g. sweet spot 3x10 → 3x12 → 2x20 → 3x15 → 2x25 → 3x20 → 2x30). Every read replays the last
  180 days of sessions:
  - rides are measured from Intervals.icu's interval detection (`interval_summary`, "3x 9m54s
    254w" → 3 reps at 90% of that day's FTP: sweet spot); runs from HR-zone time (lag-corrected,
    and only when the hard time is a real share of the run, so an easy run drifting into Z3 isn't
    a tempo run); a workout pushed from the plan counts as its named dose × compliance;
  - ≥ 95% of the level's work at RPE ≤ expected + 1 (or unrated) → one level up (two for 130%+);
    RPE expected + 2 → repeat; partial → repeat; two partials under 75% of *pushed* workouts →
    one level down (an unplanned ride with a few efforts can't); 28 days without the type → one
    level down per 28 days; an RPE 3+ under the expected one isn't a quality dose.
  - `schedule.bike_type` / `run_type` pick the type, `progression.dose` the size; the workout
    builder reads the reps from the plan text, so the Intervals.icu workout matches.
- **Progress check** (`core/progress.py`, nightly from `scripts/update_plan.py`, written to
  `state/progress.json`): four 28-day windows of markers - best 5/20-min power (Intervals.icu
  power curves, one API call), eFTP at the window's end, aerobic efficiency (median power:HR in
  Zone 2), durability (`core/durability.py`: median heart-rate drift on steady long rides - 90+
  min, VI ≤ 1.10, endurance IF - lower is better; and the best 20-min power after 15 kJ/kg from
  the power stream, cached in `state/durability.json`, as a share of that day's training FTP,
  counted only when it was a real effort ≥ 80%), easy-run economy (metres per heartbeat,
  grade-adjusted). Every ride is judged against the training FTP of its day (§4.11). Each is up / flat / down
  against the window before (smallest worthwhile change 1.5-2%), or up on a slow 8-week climb;
  best-effort power can only be "down" when the window had a session that would show it.
  - Verdict per sport by majority (improving / flat / declining / mixed); diagnosis in order:
    progressing, after_illness (sick in the last 4 weeks), fatigued (red readiness),
    inconsistent (< 2 of the last 3 loading weeks completed - the load is the lever), stalled.
  - **Stalled → a new stimulus for 21 days** (`athlete_settings` key `progress`): bike in Build
    more threshold (sweet spot becomes threshold), then a VO2max block (one quality ride a week
    becomes VO2max), then volume; in Base only volume (the long ride grows 30 min instead of 15);
    run: rotate the quality run (threshold / hills / tempo). One tried in the last 12 weeks goes
    last. When it ends it is judged (helped / no change) and Telegram says so. The plan's phase,
    targets and session mix never change.
  - Shown in Telegram `/progress`, `GET /api/progress`, and the coach's context (`progress`,
    `progression`, rule 20).

### 4.13 Fuelling for the day and the low-energy check (`core/nutrition.py`, `core/energy.py`)

- **Daily carbs:** each day of the 7-day plan gets carbs and protein for the whole day
  (`daily_carbs`, "fuel for the work required"). The sessions' minutes are read from their text.
  - **Carbs by the day's training:**
    - rest 3-4 g/kg; gym only 4-5;
    - easy under 60 min 4-5;
    - about an hour, or a hard session, 5-7;
    - 90-150 min, or hard and over 75 min, 6-8;
    - over 150 min 8-10.
  - **Day before a long or hard session:** +1 g/kg.
  - **Protein:** 1.6-2.0 g/kg every day.
  - **Where it shows:** the `fuel` field of each day, a 🍝 line in `/week` and on the dashboard.
- **Low-energy check (`energy.check`):**
  - **Weight trend:** the median of the weigh-ins of the last 21 days vs the 42 days before, with 2+ weigh-ins in each.
  - **Load:** CTL now vs 28 days ago.
  - **Flag ("watch"):** weight down 1.5%+ while CTL rose 3+, or down 2.5%+ alone. HRV under its normal is added as a second sign, never as a trigger.
  - **What a flag does:** the daily carbs move to the top of their range, a Telegram message goes out when the flag starts and when it clears (state in `state/energy.json`), and the coach sees it. Readiness is untouched.
  - **Weigh-ins:** synced from Withings with every sync and nightly (`ingest/import_withings.py`, last 30 days, §3).

### 4.14 Goals (`core/goals.py`)

- **Where they live:** `state/goals.json` holds the goals (personal: never in code or in the public copy). Both are optional.
  - **FTP goal:** a target by a date, with the starting FTP.
  - **Half-marathon goal:** a target pace, kept ready rather than tied to a race date.
- **FTP goal:**
  - **The path:** a straight line from the starting FTP to the target on the date.
  - **What's measured:** the FTP rule's value (the tested FTP for 8 weeks, then eFTP). A tested FTP is judged against the path on the day of the test.
  - **Status:** reached / ahead / on track / behind (±1.5%), plus the W/week still needed and eFTP as the day-to-day signal.
- **Half marathon:**
  - **Predicted pace:** the faster of two estimates:
    - Riegel (exponent 1.06) from the best 3 km+ efforts of the last 90 days (Intervals.icu pace curve);
    - 93% of critical speed, when a CS test measured it.
  - **Endurance:** the longest run of the last 6 weeks vs 85% of the race time at the target pace.
  - **Status:** ready (within 3 s/km and endurance there) / close (within 15 s/km) / building.
- **Cycling focus:** the half-marathon goal goes "on maintenance": tracked, but never pushed (1 run a week, for bone health).
- **Races:** an A/B run race of 15-25 km gives the half-marathon goal its date.
- **Priorities** (in the coach's "Goals" line and its rule 16):
  - an A race first; its sport shapes the race-specific weeks;
  - then the goals by `priority`: FTP first, half marathon second.
  - Both goals are kept through a race season:
    - before a bike race: Build blocks and the post-race FTP test for the FTP goal, 2 runs in dual-focus race prep for the run goal;
    - before a run race: the run-race weeks.
- **Nightly:** `update()` writes `state/goals_status.json` and sends Telegram when a status changes.
- **Where it shows:** `/progress`, `GET /api/goals` (the dashboard's plan card), and the coach's context ("Goals" line). The coach quotes the status and doesn't change the plan to chase it.
- **The goal-gap lever (2026-12-08):** when the FTP goal is behind its path today AND 14 days ago (each
  day judged by the FTP rule of that day, `goals.ftp_on_day`), the weekly review gets a proposal made by
  code, not the AI: for 4 weeks one easy ride becomes a bike quality session ("sst": the phase picks its
  type) in the loading weeks that have fewer than the cap (dual sport 2, cycling 3); recovery, race and
  taper weeks are left alone, the number of rides stays the same. It is offered only when it would change a
  week, and never while one runs. Apply stores it in `athlete_settings.goal_lever` from the next Monday;
  `plan.week_block` (so the 7-day plan) and the 8-week view apply it (`goals.apply_lever`); the coach sees
  it (`goal_lever` in its context). It ends by itself; the next review may offer it again if the gap is
  still there. The AI can't propose it, but sees `goal_gap` / `goal_lever` in its facts. A goal that falls
  behind only because a tested FTP aged out into a lower eFTP gets no lever until it has stayed behind.

### 4.15 Adjustment log and quarterly review (`core/adjustments.py`)

- **Markers snapshot:** one line a night in `state/markers.jsonl`:
  - training FTP and eFTP, CTL;
  - critical speed and the predicted half-marathon pace;
  - weight median and 7-day HRV.
- **Adjustment log:** `state/adjustments.jsonl` gets one line for each change the coach makes on its own:
  - the week's phase adapted;
  - a progress-check stimulus started or ended;
  - a threshold change;
  - a new set FTP (found by comparing with the previous snapshot);
  - a goal status change;
  - the low-energy flag.
- **Quarterly review:** on the first night of a quarter, `state/reviews/<year>-Q<n>.md` and Telegram (on demand: `/review`). It covers:
  1. each adjustment of the quarter with the marker changes 4 weeks later;
  2. the results of the progress-check stimuli;
  3. the load the athlete absorbs: the weeks of the last year grouped by CTL ramp, with the next week's HRV vs its 4-week normal, and the highest ramp that kept HRV within -3%;
  4. the goals.

### 4.17 Weekly review (`core/weekly_review.py`)

Once a week the AI steps back from the day-to-day decisions and asks whether the plan itself
still fits; the athlete approves each change.

- **When:** Sundays at 19:00 (Telegram), or `/weekly` on demand. A run on another day reviews the
  last full Monday-Sunday week.
- **Facts from code:** the coach's full context (`graph.global_preprocessor`) plus the week: the
  plan's target and verdict, each session with load and RPE/legs, the check-ins, the readiness log
  (morning vs 13:00), the comeback ramp, the guidance in force and the previous review's decisions.
- **Judgment from the AI** (Claude, Gemini as fallback): a 3-5 sentence summary and at most 3
  proposals, each from a fixed menu that existing code applies. The prompt keeps the athlete's
  choices (pushed above the plan, max 3 runs, no CTL-ramp cap, relaxed readiness) and asks for
  trends over 2-4 weeks, with the numbers quoted:
  - `guidance`: a note the daily coach follows for 7 days (`weekly_guidance` in its context, rule
    21); never over readiness, illness, injury or the athlete's own request;
  - `comeback_ramp`: 4, 5 or 6 CTL/week from the next Monday (§4.6);
  - `push`: a push experiment (§4.7b), with its own blocks;
  - `pin`: a session on a day of the next 7 (availability, §4.11).
- **Code validates** each proposal (on the menu, values in range, not a no-training day, not
  already the setting) and drops the rest; **Apply / Discard** buttons under each. Apply re-checks,
  runs it, re-plans, and logs it in the adjustment log (kind `review`), so the quarterly review
  shows what followed. A new review expires the last one's open proposals.
- **State:** `state/weekly_reviews/<date>.json`; the guidance in `athlete_settings` (`weekly_guidance`).

### 4.18 Self-check and recorded days (`core/selfcheck.py`, `core/replay.py`, `scripts/self_check.py`)

Since 2026-12-08. Until then the athlete found a bug almost every second day: two places that
disagreed (a 70 and a 60 min run both on the dashboard), or a rule the plan broke (an FTP test
planned as a heavy-legs gym day). The self-check looks for these first.

- **What it checks** (read-only: nothing is saved, no model asked, nothing sent):
  - the 7-day plan builds, and twice in a row the same;
  - today's locked sessions = the plan's today, word for word; the stored next session (dashboard
    card, briefing, coach) = the plan's next session, once it is 45 min old (the sync re-decides
    every 30 min);
  - nothing still current sits in the availability history (checked again after tomorrow's preview);
  - tomorrow = its evening lock, word for word; a notice when mornings changed the evening's session more than twice in 7 days;
  - every pinned session is on its day with its kinds (but a part whose sport a later restriction
    rules out, e.g. "no gym today" over a pinned heavy legs, 2026-12-22); and, independent of the plan's reading,
    the pin's own words against it (the words name a test or a sport the reading lacks = misread);
  - no session on a no-training day, at most one endurance session a day, no hard days back to
    back unless the athlete pinned one, no test dropped (one held by readiness is a decision, not a
    loss), no empty or broken text (`None`, `{}`);
  - every session of today and tomorrow builds a workout; a workout on Intervals.icu the plan has
    since changed is a notice (the morning message asks to tap Update);
  - /week, the plan summary, today's line, the next session and the last 7 days render, and none
    says a session title twice ("Gym - heavy legs: Gym - heavy legs: ..."; `schedule.session_text`
    drops a title the detail already starts with, as a pinned part the coach wrote often does);
  - tomorrow as the morning check would lay it out (green, from what is known tonight) keeps the
    same rules. Green keeps tonight's running limit (it comes from the weeks' run volume, not the
    night): without it the preview placed a CS test the plan holds, found no room and called it
    dropped (2026-12-21).
  A check that crashes is a problem of its own. `problems` are bugs; `notices` are worth knowing.
- **When:** 21:00 Bratislava time (`ai-coach-selfcheck.timer`, `--notify`: Telegram for problems
  and notices not reported yet, once each), and after every commit (`deploy/post-commit`, prints
  only). Log: `logs/selfcheck.log`; last result `state/selfcheck/last.json`.
- **Recorded days** (`core/replay.py`): a recording keeps every database answer the plan read and
  the state files, at one moment. `with replay(path)` lays that day out again offline: database
  answers from the recording (writes go nowhere), a temp copy of its state (every module-level
  state/ path moved to it, `_redirect_state`; 2026-12-22: comparing against replay's own moved STATE
  left most modules on the live state/, so the golden days run alone read and saved the live
  availability.json - the full suite's import order hid it), the clock frozen at
  its moment (time-machine), no network. A recording also reads the branches the code may take
  later (other readiness levels, progression levels). The keys sort lists of strings (a set's
  order changes between processes). A query the recording doesn't have raises `ReplayMiss`.
  - The self-check records the day by itself when it finds a problem (`state/golden/auto-<date>-<time>`,
    the last 20 kept); `scripts/self_check.py --record NAME --note "..."` records one on demand.
  - `tests/test_golden_days.py` replays each recording with today's code: it must pass the
    self-check and its own `expect` in meta.json (`{"<date>": {"has": [...], "not": [...],
    "exactly": [...]}}`). A day recorded with something already wrong in its files (what went to
    Intervals.icu) names the self-check problems it must find, and only those: `"expect_problems":
    ["workout = plan"]` (`selfcheck-pushed-reps-lost`, 2026-12-24). `auto-` recordings are expected to fail until fixed; renamed without
    `auto-`, they become regression tests.
  - Recordings hold the athlete's own data: they live in `state/golden/` (private, in the nightly
    backup, never in git or the public copy). On a fresh clone the test skips.
  - First recording: `2026-12-08-pinned-ramp-test` (Thursday's pinned ramp test + light gym, Fri-Sun
    off). Replayed with the parser from before 5e1d731, the self-check reports the pin misread.

### 4.19 When last night's data arrives (`core/night_arrival.py`)

Since 2026-12-08. From the 08:00 cutoff (2026-12-02) on, every morning decision was made without
last night's sleep and HRV, although the night had ended by 06:40-09:30. Before changing the cutoff
we measure: after every sync, `note()` stores the first time today's sleep, HRV and resting HR were
in the database, when the sleep ended and when the morning decision was made
(`state/night_arrivals.json`, 60 days). `summary()` (in the weekly review's facts) says on how many
days the night was in before the decision, the median arrival time and the delay after waking.

### 4.20 Weather for training (`core/training_weather.py`)

Since 2026-12-08. Open-Meteo hourly at home (`HOME_LOCATION`, as the race planner), 8 days, cached in
`state/training_weather.json` for 60 min (a failed fetch waits 15 min; a forecast up to 12 h old is still
used). The KOM agent reads the same source per segment.

- **Outlook of a session** (rides and runs, within 6 days; not tests): the best window of the day - rides
  in daylight, runs 06-21 h - its conditions, a verdict and the kit.
  - **Indoor (ride):** ice (at or below 1 °C with rain or snow in the window or the 18 h before), snow, rain
    >= 1 mm in the window (or 70%+ with some), gusts >= 55 or wind >= 35 km/h, feels-like <= -8 °C,
    thunder, or not enough daylight left. **A run** goes indoor only on ice, thunder or gusts >= 70 km/h.
  - **Marginal (ride):** 40%+ chance of rain, gusts >= 40 km/h, feels-like <= -3 °C.
  - **Kit** by the coldest feels-like of the window (+ rain shell, windproof, lights in the dark).
- **Where it shows:** next to the session, never in it - `/week`, the morning message (each ride/run of
  today), the dashboard's 7-day card (`days[].weather`). A new forecast doesn't change the locked plan.
- **The weekend long ride** (`schedule._weather_weekend`, inside `build`): when its day says indoor and the
  other weekend day says outdoor, the two days swap - only if no hard days end up back to back (Fri-Sat,
  Sat-Sun, Sun-Mon), neither day is pinned, off, limited below a long ride or already fixed, and within 6
  days. The long ride's note says why. The move is kept in `state/weather_moves.json` and holds until the
  new day turns indoor itself, so the plan doesn't flip with each forecast update.

### 4.21 Gear: shoes, chains, tyres (`core/gear.py`)

Since 2026-12-08. The gear the athlete sets on each **Strava** activity is the source of truth
(Intervals.icu's gear field isn't used).

- **Sync** (`scripts/sync_gear.py`, 18:30 - never at night): Strava activities of the last
  30 days (183 on Sundays; `--full` for the whole history) go into `gear_activities` with their gear,
  Strava's distance and an indoor flag. Each item in use is then refreshed from Strava's `/gear/{id}`
  (name, Strava's total, retired) into `gear` (migration 021).
- **What needs doing** (`status()`):
  - **Running shoes:** shoes used for a run in the last 120 days, by Strava's total: plan a new pair
    from 600 km, replace from 800 km. Walking and hiking shoes aren't tracked.
  - **Chain:** check the wear every 2,500 km since its last record. Every ride counts, the trainer too.
  - **Tyres:** look at them every 3,000 km of outdoor riding since their last record.
  - Without a record a part counts from 2026-12-08 ("since tracking started").
  - Two Strava entries for one bike (e.g. the bike on the trainer under its own name) are linked in
    `state/gear.json` (`--link ALIAS MAIN`) and counted together.
- **Dashboard:** the Gear tab (`#gear`, `GET /api/gear`) - each bike's chain and tyres and each running
  shoe with a bar to its limit; "Record a change" takes a date and Replaced (or, for the chain,
  Checked, still fine) - `POST /api/gear/{id}/{part}`.
- **Records:** Telegram `/gear` shows the status with Chain done / Tyres done buttons;
  `/gear chain <bike> [YYYY-MM-DD] [checked]` records a past date. Also `sync_gear.py --record`.
  A record restarts that part's count (`gear_service`).
- **Alerts:** one Telegram per item and level (due, over), told again after the next record
  (`state/gear_alerts.json`). The coach sees what's due (`gear_due` in its context).

### 4.22 Quiet hours (`core/notify.py`)

Since 2026-12-08, the athlete's rule: no notifications at night. From 22:00 to 07:00 local time every
script notification (`notify_telegram`: health checks, the Strava name sync, backups, gear, ...) is
held in `state/notify_held.jsonl`. After 07:00 it goes out as one "🌙 Overnight" message, sent by the
Telegram bot every 10 minutes (`job_flush_held`) or before the day's next notification. The bot's
own session questions already keep the same hours.

### 4.22 Indoor app FTP and duplicate recordings (`core/indoor.py`, after every sync)

Added on 2026-12-08, before a possible switch to MyWhoosh in February 2027:

- **Indoor app FTP:** MyWhoosh and TrainingPeaks Virtual scale a workout's % targets by their own FTP,
  while the coach writes them against the FTP set in Intervals.icu (rescaled when training on eFTP).
  So the app's FTP must equal the Intervals.icu set FTP, never eFTP. When the set FTP changes,
  `ftp_watch()` sends one Telegram with the number to enter. State: `state/indoor_ftp.json`; the first
  run only records the value.
- **Duplicate recordings:** two rides (or two runs) overlapping by at least 60% of the shorter one
  are one session recorded twice, for example the app's upload and the Edge.
  - **What counts:** the better recording is kept: power and heart rate first, then a head unit or
    watch over an app (for the strap's beat-to-beat data), then the longer one. The other gets
    `superseded_by`, so every coach query counts it once.
  - **Telegram:** asks once per pair, in the daytime (`job_duplicates`): delete the copy on
    Intervals.icu (its own fitness numbers count both until then), or keep both, which un-marks it
    and is never asked again. State: `state/duplicates.json`.
- **Gear:** the same applies to Strava gear. A ride uploaded twice has its copy (without gear, or
  shorter) flagged `gear_activities.duplicate`, and its km don't count for the chain or tyres
  (migration 022).

### 4.16 Device check (`core/devices.py`, in `scripts/check_health.py`)

- **The watch:**
  - **Overnight:** heart rate (resting / sleeping / min HR), HRV or sleep missing for 2 synced nights, when it was there on 70%+ of the 4 weeks before the gap began. A long gap doesn't become the normal, and a night that hasn't synced yet doesn't count.
  - **Daytime:** under 500 steps on 2 full days.
- **Activities (last 3 days):** a ride or run without heart rate, or a ride without power, when the same kind (sport, indoor / outdoor) usually has it.
- **The scale:** no weigh-in for 14 days by someone who weighs in.
- **Messages:** a Telegram message of its own ("Please check your devices", with what to check), once per problem, and "✅ Recording again" when the watch or scale records again. A single activity can't come back, so it gets no "recording again".

---

### 4.23 Self-heal (`core/heal.py`, `scripts/self_heal.py`, `core/watchdog.py`)

Since 2026-12-19, the athlete's request: checks that find what has quietly gone wrong, and fix what
is safe to fix. Every 10 minutes (`ai-coach-heal.timer`, `--notify`); log `logs/heal.log`, state and
the last result `state/heal/state.json`, every fix in `state/heal/repairs.jsonl`.

- **The Intervals.icu calendar** (yesterday, today and tomorrow) against the workouts we pushed
  (`state/workouts/`): the same workout there twice → the extra copies deleted (ours only:
  `external_id` `aicoach-<date>-<kind>`); re-created under a new id → followed; deleted there →
  marked skipped here, as Remove does (otherwise the next Update would quietly put it back);
  a workout the day's lock dropped (a skip, a changed availability), not done and not paired with an
  activity, 15 min after the change → deleted there and told (2026-12-19: a gym session skipped by an
  availability change on 12-18 stayed on Intervals.icu; `workouts.remove_dropped` now removes it when
  the plan changes - with the bot's "plan changed" message and in the morning sync - and this is the net);
  today's queued workout 15 min after the morning check, or tomorrow's 15 min after the 21:05 evening
  lock, still not there → pushed again; ours there but no longer in the plan → told, never deleted;
  ours there (today, tomorrow; not done, not paired) whose steps don't match its name or the plan
  (`workouts.main_set_problems`, on the event as it is there) → built again from the plan and sent,
  told "sync the watch" (`calendar.steps`, 2026-12-24).
- **What automation may delete** (`workouts.delete_planned_event`, the only calendar delete in the
  code - a test keeps it so): a planned workout the coach pushed itself (category WORKOUT,
  `external_id` `aicoach-...`) that no activity is paired with - Intervals.icu's pairing (only the
  events list carries it) or `activities.planned_event_id`; a pairing that can't be looked up counts
  as done. Activities are never deleted by automation: an extra, unplanned session (a bonus gym
  session) is never touched, and neither are the athlete's own calendar entries. The one activity
  delete is the duplicate copy the athlete taps "Delete the copy" for (§ indoor duplicates). When
  what was done that day can't be read, no dropped workout is removed.
- **After a new activity:** every activity of the last 2 days on Intervals.icu is in the database
  40 min after it was first seen missing (else a sync is run); the latest workout has its review
  (§4.7a), rides with power and runs of 5 km+ have best efforts (§4.7c), the latest activity has its
  next session, 45 min after import; a Strava note unposted 2 h after import is posted, then told.
- **Stuck work:** a database session idle inside a transaction for 10+ min is ended (it can hold
  locks), a query running 30+ min cancelled; notifications held overnight still unsent after 07:15
  are sent; a timer that isn't active, or a job running for 2 h+, is told. The oneshot units have a
  `TimeoutStartSec` (a hung run used to block its timer for ever); a dashboard chat turn stops after
  15 min (`chat_jobs.MAX_MINUTES`); the availability lock gives up after 30 s instead of hanging both
  processes; the sync cron's curl has `--max-time 900`.
- **Hangs:** `Restart=on-failure` only catches a crash. The dashboard and the bot now ping the
  systemd watchdog from their event loop (`core/watchdog.py`, `WatchdogSec=300`): a hung loop is
  killed and restarted. Self-heal also asks the dashboard's `/healthz` (event loop, a worker thread and
  the database; local calls only, no login) and reads the bot's heartbeat
  (`state/heal/telegram`, written every minute), and tells when systemd restarted either
  (`NRestarts`).
- **The rules:**
  - What is only derived (review, records, next session, a sync) is fixed silently; what touches
    Intervals.icu is fixed and told; what would change training or delete something of the athlete's
    is only told.
  - Checked again after the fix: still wrong = told, not retried.
  - **A fix that keeps coming back is a bug:** the same kind of fix needed more than twice in 7 days
    isn't made again - it is told once as a bug ("🐞 Not fixed again"), to be fixed in the code
    (record the day first, §4.18).
  - A problem is told once while it lasts, not again within a day if it comes back; a check that
    fails (an API down) is told after 3 runs in a row. Messages go through `core/notify.py`
    (nothing 22:00-07:00).
- `scripts/self_heal.py --dry-run` shows what it would fix; `--only calendar,liveness` runs some checks.
- Also: a ride or run of the last 2 days still without its real intervals (§4.24) 75 min after
  import is analysed (silent).

### 4.24 Real intervals, tests, history and chat memory (`core/session_analysis.py`, `core/fitness_tests.py`, `core/chat_log.py`)

Since 2026-12-19: the athlete reviewed 3 weeks of "I don't have that information" answers. The
coach couldn't say the pace of an all-out effort, why a test was discarded, a 1-min best, the
marathon's time, why a session was "73%", or what it had said a week before.

- **Real intervals, not watch laps.** The watch's laps mix the workout's steps with automatic 1 km
  splits (the CS test's 9 min came out as 1000 m + 998 m + 30 m). `session_analysis.analyze` takes the
  planned workout (the Intervals.icu event the activity is paired with, or the day's only workout of
  that sport; from Nov 2026), its steps with repeats expanded, and lays it over the effort second by
  second (speed for a run, power for a ride, heart rate otherwise):
  - **Gemini** (`session_aligner`, temperature 0; Claude when Gemini fails) reads the steps and a 10-s
    profile and says where each step really started and ended - asked only when the code candidates
    score under `AI_BELOW` 0.85 (one call cost ~$0.09; most sessions score 0.9-1.0 without it).
  - **Code** does the same on its own: all work steps placed together (dynamic programming on a 5-s
    grid), each scored by how far its effort stands above the session's easy level times its length,
    with a penalty for gaps far from the plan's.
  - Both are scored (contrast of the work steps against the 30 s around them, share found, lengths
    against the plan); the better one is kept, and each work step's edges are moved to where the
    effort really rises and drops. A model answer is never used unchecked; nothing needs the model.
  - No plan: the clear efforts (sustained above the halfway mark between the easy level and the top)
    are kept; a steady or too-variable session has none.
  - Stored: `activity_intervals` (kind, planned step, distance, speed, pace in s/km, HR avg/max, power,
    NP, cadence in steps/min for runs) and `activity_analysis` (method, score, kJ, kJ before the first
    work interval, decoupling of the longest steady stretch only, HR drift and output fade from the
    first to the last rep of the same length). The activity row gets the planned workout: name,
    load, duration, steps, compliance (migration 025).
  - When: after every sync (sessions imported 20+ min ago, max 6 per sync), the heal check (§4.23),
    on demand when the coach opens an older activity, and `scripts/backfill_sessions.py`.
- **Fitness tests** (`fitness_tests`): recognised by the planned name first; cs, ramp (best 1 min,
  75% of it, shown beside the FTP set on Intervals.icu - which stays the training FTP), ftp20 (95% of the 20 min), durability (the all-out after the pre-load, kJ before it, share
  of the best fresh 20 min of the 90 days before). Every result kept with its inputs and, when not
  usable, the reason in numbers ("the 3 min (684 m, 4:23/km) was barely faster than the 9 min (2031 m,
  4:26/km) ... D' 11 m") and what the test still says. Told once by Telegram if the test is from the
  last 3 days (a backfill never sends old ones). `thresholds.cs_status` reads it first.
- **Coach tools** (agents/tools.py): `search_historical_activities` (sport, distance, dates, name incl.
  the planned name, races by flag or name, sort by date/distance/duration/load/pace/power; name, time,
  pace, HR, power, load vs planned, RPE, id); `get_activity_details` (planned workout and steps, the
  real intervals, in-session numbers, test result, kJ / kJ above FTP / W' depletion / carbs, RPE and
  feel, GAP, cadence, stride, weather, zone times; the watch laps only labelled as such);
  `get_best_efforts`; `search_past_conversations`. The history agent's SQL guide lists the new tables.
- **Chat memory:** every Telegram and dashboard turn goes to `chat_log` (question, answer, agent,
  model); before, the dashboard's were kept 48 h and Telegram's only in memory.
- **`pace_sec_per_km`** held Intervals.icu's `pace`, which is m/s (2.754 for the marathon); now true
  seconds per km (`ingest/field_map.py`; old rows converted by migration 025).

### 4.25 Knowledge page (`core/knowledge.py`, `GET /api/knowledge`, `#knowledge`)

The technical ideas the coach trains with, each with the athlete's own number - requested 2026-12-22:
"amateurs look at FTP, speed and distance; the pros look at different things". 22 topics in six groups
(fitness & load, power, heart rate & efficiency, durability & fuelling, running, recovery): FTP and W/kg,
CTL/ATL/TSB, ramp rate, Foster monotony and strain, TSS/NP/IF/VI, sweet spot, CP and W', W' balance (the
deepest dip as % of W'), power curve, cadence and L/R balance, heart-rate drift (decoupling), efficiency
factor, interval fade and HR creep, LT1 from DFA alpha 1, intensity distribution (80/20), durability
(best 20 min after 15 kJ/kg as % of FTP), carbohydrate burn per hour, critical speed and D', running
economy (m per heartbeat), running cadence/step/GAP, HRV against its baseline, resting HR and breathing rate.
- Each topic: what it is, what the pros look at, how to read it (static text in `TOPICS`), and the
  athlete's number from code (`YOURS`): value, context line, status good / ok / watch with a verdict,
  and a trend. No LLM, no network. Sources: activities and their Intervals.icu payload (zone times,
  carbs used, W' depletion, rolling eFTP and W'), `activity_analysis` (steady drift, fade), daily
  metrics, the nightly progress report (late power, run economy, best 20 min, Zone 2 power/HR) and
  thresholds (LT1, CS). A failing topic is shown without a number, never breaks the page. Cached 5 min.
- The Last workout card shows the session's own "pro numbers" (`knowledge.for_activity`, in
  `workout_review.payload()["pro"]`): IF, VI, EF, drift, kJ, the kJ before the hard part, W' used, carbs
  per hour, L/R, cadence, fade, easy/mid/hard split - runs: drift, GAP, cadence, step. Each links to
  its topic (`#knowledge/<id>` opens and scrolls to it).

## 5. Every file in the project

### Root

| File | What it contains | Role in the system |
|---|---|---|
| `.env.example` | The names of every environment variable (DB URLs, Intervals.icu, Garmin, Gemini, Ollama, Withings, Strava, Telegram, optional settings) with no values | The template for the real `.env`; documents what must be configured |
| `.gitignore` | Excludes secrets, tokens, `logs/`, `state/`, `venv/`, `web/node_modules`, `web/dist` | Keeps credentials and runtime data out of GitHub |
| `ARCHITECTURE.md` | This document | The map of the system |
| `tests/` | pytest suite (341 tests): the 7-day plan (spacing, adapting, two sessions on one day, readiness, availability, tests, long-run growth, compliance), readiness/target/injury rules, the morning wait for last night's data, today's locked plan (decided once, changed only by worse readiness or availability, the message version) and the readiness trim written into the plan's text, the midday log, the twice-weekly resting HR, the weekly review (menu, validation, apply once, expiry), the dated comeback ramp, the plan-relative form lines and strain-gated monotony, workout text, queued pushes after the morning check and the pinned-session checker and pinned tests / gym add-ons, the gym log, progression levels, the progress check, durability, the aerobic Build gate and the FTP rule, workout fueling, impact load, the Strava facts line, the illness early warning and the check-in, the Telegram outbox (notifications and replies in the coach's context), dashboard chat jobs (an answer survives a dropped connection), the test calendar and the thresholds (DFA-alpha1, LT1, Zone 2, critical speed), daily carbs, the low-energy check, the weight (last weigh-in, each sent once), goals, the adjustment review and the device check, the last 7 days (planned vs done, grades). structured pins, the self-check rules, replay keys, the night-arrival log, the goal-gap lever, training weather (verdicts, kit, the weekend move), the evening lock and push, gear levels and alerts, the indoor app FTP reminder and duplicate recordings, the KOM on/off switch; and the recorded real days in `state/golden/` replayed through the self-check (`test_golden_days.py`, skipped without recordings). Everything else the code would read is patched in - no database, files or APIs | Changing one rule can't quietly break another; run before every commit |
| `requirements-dev.txt` | pytest | Test runner only |
| `requirements.txt` | Pinned Python dependencies (FastAPI, LangGraph/LangChain, Ollama + Gemini bindings, psycopg2, python-telegram-bot…) | Makes the `venv` reproducible |
| `app.py` | The FastAPI app: serves the React dashboard and PWA files, the `/classic` chat page, `/chat` SSE streaming and `/sync-data`; includes the `/api` router and the login (`core/web_auth.py`) | The main web process and the target of the 30-min sync cron |
| `dashboard_api.py` | The `/api/*` JSON endpoints: overview, PMC, wellness, weekly load, plan, focus get/set, next session, activities, Strava-note preview/post, injury report, races, usage (System page), chat, sync | Everything the dashboard shows or does goes through here |
| `graph.py` | The LangGraph workflow: preprocessor (metrics + readiness + next session), local-model supervisor router, agent nodes, local/cloud switch | The brain: decides which agent answers and what context it gets |
| `telegram_bot.py` | The Telegram bot: access control, chat with memory, one `COMMANDS` list that builds both `/help` (every command, grouped, with its usage) and the "/" menu, `/twin`, `/kom`, `/claude`/`/gemini`/`/local` model choice, `/strava` preview/post buttons, `/briefing`, `/sync`, `/reset`, `/progress`, `/review`, `/week`, `/workout`, `/gym`, the daily briefing job, session-feedback and check-in buttons | The mobile front-end, the daily push message and the athlete's feedback |
| `logging_config.py` | Logging setup: daily-rotated files in `logs/` (14 days) plus stdout, quiets noisy libraries | Consistent logs for every process |

### `agents/`: the specialists

| File | What it contains | Role in the system |
|---|---|---|
| `__init__.py` | Empty package marker | Makes `agents` importable |
| `ai_coach.py` | The head coach: Gemini ReAct agent, the full coaching rulebook (scheduling, gym, readiness, periodization, sleep, weather, overrides), tools | Produces training advice and every next-session decision |
| `injury.py` | The injury agent: the local model narrates the precomputed report; also builds the `check_injury_risk` tool used by the coach | Answers injury/recovery questions; gates hard sessions |
| `racing.py` | The race strategist: Gemini ReAct agent with race-plan, race-review, upcoming-races, simulator and history tools | Race pacing, fuelling, taper, race week, post-race reviews |
| `history.py` | The History Analyst: Gemini ReAct agent that only chooses and interprets: wellness/training summaries, fitness-gain windows, race history and pacing are calculated locally (`core/history_stats.py`), read-only SQL as a last resort; plus a per-metric data-coverage summary | Reports and trends over any past period |
| `kom.py` | The KOM agent's node: forwards the question and recent conversation to the separate KOM service (`KOM_URL`, `X-Kom-Token`), logs the call as service `kom` | Strava segment and KOM questions, answered by `/opt/kom` with Claude |
| `twin.py` | The Athlete Twin: Gemini ReAct agent with the load-projection and ride-time simulators | What-if scenarios and fitness projections |
| `local.py` | "Local only" versions of the Coach, Twin and Racing agents: code gathers the data and runs the simulators, the local model only writes the answer; compact text context builder | Lets everything run free on the home GPU; also the local coach rules |
| `tools.py` | Shared LangChain tool wrappers (history search, read-only SQL, wellness trend, power pacing, activity detail, load projection, ride time, upcoming races, race plan, race review, next-session proposal, availability record/cancel, planned sessions) | One implementation of each tool for every agent |
| `life.py` | Google Calendar read-only lookup | Life/schedule agent, currently disabled |

### `core/`: shared logic

| File | What it contains | Role in the system |
|---|---|---|
| `__init__.py` | Empty package marker | Makes `core` importable |
| `db.py` | `.env` loader and Postgres connection helper; installs the HTTP call logger | Every database access starts here; every process imports it |
| `metrics.py` | Builds `metrics_context` (profile with the training FTP, wellness, PMC, recent activities with gym focus, training block with sessions left and goal, return to training, availability, feedback, intensity distribution); history search with filters; wellness history by date range; full activity detail with the real intervals (§4.24); best efforts; FTP-vs-eFTP drift | The data every agent reasons over |
| `history_query.py` | Read-only SQL for the history analyst (as `coach_reader`, read-only transaction, timeout, row cap), the schema guide given to the model, per-metric data coverage | Lets chat answer any question about past data safely |
| `history_stats.py` | Local calculators for the history analyst: wellness stats/series/period comparison, training volume and workout-type mix (steady vs variable by IF/VI), biggest CTL-gain windows, race detection + pacing | Every history number is computed here, not by the LLM |
| `pacing.py` | Power fade/pacing per quarter from Intervals.icu watts streams (cached) | "Did my power hold to the end?" |
| `overview.py` | The shared overview (form, HRV status, week load vs plan, next race), a small TTL cache, the read-only query helper | Keeps the dashboard and briefing numbers identical |
| `illness.py` | Illness early warning: last night's heart rate, HRV / sleep stress and breathing rate vs the athlete's own 28-night normal; watch / warning | Catches an infection before training on it |
| `readiness.py` | The green/amber/red verdict from TSB, the HRV trend, sleep, the injury findings and the athlete's feedback (single signals trim, clusters stop); the running limit | The single "can I train hard?" answer |
| `mechanical.py` | Impact load: running, hills and leg day in km-equivalents, its acute:chronic EWMA ratio next to the cardio ratio | The second load stream; limits running, not riding |
| `injury_checks.py` | Deterministic risk checks (load, intensity distribution, recovery, drift, biomechanics, subjective, running) against personal baselines, plus text/Markdown renderers | Injury agent, coach tool, dashboard card, readiness input |
| `feedback.py` | Session RPE/legs and the morning check-in: what to ask, saving taps, readiness signals, coach context | The athlete's own voice in readiness and the plan |
| `availability.py` | `state/availability.json`: days off / limited days / sport restrictions (no bike, no gym) / planned sessions as exact dates, self-expiring into history (housekeeping by the real date only, never a day ahead - 2026-12-08); day status, unavailable days, last illness, coach context | Plans around sickness, travel and busy days, and resumes by itself |
| `next_session.py` | The one shared next-session decision: the session from the plan in code, the coach's why; `refresh()` re-decides a stale one (24 h without an activity, every morning, the plan's session changed); chat changes as proposals that Apply pins to their day | Keeps Strava, the dashboard, the briefing and chat consistent, and never lets a skipped session sit there |
| `periodization.py` | Adaptive phase engine: replays closed weeks (completed/partial/missed), rolling Base→Build gate, CTL-drop step-back, form/HRV-timed deloads, CTL-based targets, projection; `hrv_trend()` and the graded `return_status()` | Decides what phase each week is and why, and how to come back after days off |
| `plan.py` | Session classification (endurance/SST/VO2/run/weights; runs as quality/long/easy), planned vs done per week, plan summary for prompts (with the 7-day plan) | The plan card and the coach's view of "what's left this week" |
| `progression.py` | Progression levels: dose ladders per quality type, the replay of sessions done (interval detection, HR zones, compliance, RPE), the next dose | Sizes every quality session from what was actually done |
| `nutrition.py` | Fueling per workout (carbs before, per hour during, protein and carbs after) and per day (`daily_carbs`: g/kg carbs by the day's training, protein), §4.13 | The `Fuel:` line on every workout, the 🍝 line on every day |
| `energy.py` | Low-energy check: weight trend (Withings) vs CTL, §4.13 | Catches under-eating for the load before performance stalls |
| `goals.py` | The athlete's goals (`state/goals.json`): FTP path to a target date, half-marathon pace readiness; the goal-gap lever (one more bike quality session for 4 weeks when the FTP goal stays behind), §4.14 | On track / behind from the numbers, and a lever when it lasts |
| `adjustments.py` | Nightly markers snapshot, the adjustment log, the quarterly review, §4.15 | Learns what works for this athlete |
| `devices.py` | Device gaps: watch measurements, activities without HR / power, weigh-ins, §4.16 | Asks the athlete to check a device before the coach runs blind |
| `durability.py` | Durability: steady-ride heart-rate drift, the aerobic-base test for Build, best power after 15 kJ/kg from the power stream (cached) | Fatigue resistance as a marker, and when Build can start |
| `progress.py` | The progress check: 4-week performance markers, trends, verdict and diagnosis per sport, the stimulus change when progress stalls, its judgement; `state/progress.json` | Makes sure the training produces progress, not just load |
| `push.py` | Push experiments: time-boxed load above the plan, the ceiling from a CTL ramp and the benchmark years, a daily check against readiness and the injury checks, a result per push | Lets the athlete try more without changing the plan |
| `focus.py` | Cycling vs dual-sport focus: goals, running rule, session-mix and focus-text adjustments, saved in `athlete_settings` | Switches the whole coaching doctrine for winter |
| `gym_log.py` | Parses `/gym` lift logs into `gym_sets` and prescribes the next weights (double progression from the last session's RPE) | Makes the gym progressive instead of "some gym" |
| `web_auth.py` | Dashboard login: `DASHBOARD_TOKEN` entered once at `/login`, kept as an HttpOnly cookie; local calls and the PWA files stay open | A second lock behind the firewall and Tailscale |
| `gym.py` | `gym_focus()`: a gym session counts as leg work only if its title names legs | Stops upper-body/core sessions from limiting bike/run work |
| `simulators.py` | CTL/ATL/TSB forward projection (Intervals.icu model); cycling physics for speed and time on climbs/segments | Numbers for the Twin and the race planner |
| `race_planner.py` | Deterministic race plan (course, pacing, fuelling, caffeine, taper, race week) and post-race review | Racing agent output; the dashboard race card |
| `races.py` | Races from the Intervals.icu calendar (`fetch_races` for any range, `fetch_upcoming_races`; with description parsing) and past races from history | Race lists for the agents, briefing, dashboard and the race-anchored plan |
| `weather.py` | Open-Meteo geocoding, forecast and 5-year climatology | Race-day conditions for pacing and fuelling |
| `training_weather.py` | Training weather: outside or trainer, the best window, the kit; the weekend long ride moved to the better day (§4.20) | Sessions fit the weather without changing the locked plan |
| `llm.py` | LLM factories: `local_llm` (Ollama `qwen3:8b`, thinking off, 8k context, 30 min keep-alive) and `gemini_llm` (`gemini-pro-latest`), each tagged with the component using it | One local model for everything (the GPU never reloads); every LLM call is logged |
| `claude_agent.py` | `claude_or_gemini` / `gemini_or_claude` / `ask_claude`: answers one agent's question with Claude Code (Claude Agent SDK) on the subscription - the agent's own prompt, the tools it passes as an in-process MCP server, no built-in tools, settings or CLAUDE.md; logged to `api_calls` as `claude` (cost 0) | The default chat model, with Gemini as fallback |
| `api_log.py` | Records every outgoing call into `api_calls`: LangChain usage callback (tokens, cost estimate, price table), `requests` hook for HTTP services, `trigger()` reason tags | Source data for the System page and Gemini cost tracking |
| `usage.py` | Aggregates `api_calls` for `/api/usage`: totals, timeline, cost projection, components, flows, busy hours, recent calls | Feeds the dashboard's System page |
| `chat.py` | Shared front-end helpers: `ask_supervisor` (async/sync), SSE `stream_reply`, `run_sync`, agent display names | The web UI, Telegram and timers talk to the graph the same way |
| `chat_jobs.py` | Dashboard chat turns as server jobs: finished without the page, picked up from event N after a dropped connection, kept 2 days, stopped after 15 min | A phone's screen turning off no longer loses the answer |
| `history.py` | Conversation memory: the last 6 messages, the format the supervisor sees | Makes follow-up questions work |
| `briefing.py` | The morning message: computed facts (readiness, HRV, load vs plan, warnings, race countdown) plus "Today": the locked plan as workouts, with the coach's why | The one daily Telegram message |
| `today.py` | The day's plan, locked the evening before (`decide_evening`) or at the morning check (`state/today/<date>.json`); the morning and `check()` only make it easier: red / availability at once, amber as a Shorten / Keep proposal (§4.5b, §4.5c) | Every channel shows the same session all day, and Intervals.icu has it the evening before |
| `gear.py` | Gear from Strava: shoes by Strava's total, chain and tyres by distance since their last record (tyres outdoors only), alerts once per level (§4.21) | Shoes and drivetrain replaced on time |
| `knowledge.py` | The Knowledge page: 22 technical topics (what it is, what the pros look at, how to read it) with the athlete's own number and trend; a session's pro numbers for the Last workout card (§4.25) | Understanding the numbers the pros train by |
| `indoor.py` | After each sync: a reminder to set the indoor app's FTP when the Intervals.icu FTP changes, and one session recorded twice counted once, with a Telegram to delete the copy (§4.22) | MyWhoosh / TPV targets right, load not counted double |
| `kom_switch.py` | The KOM agent's start/pause/stop switch: writes `state/kom_switch.json` (`on`, `mode`), reads whether the two KOM units run, waits for the root path unit to follow | `/kom start` / `pause` / `stop` from Telegram |
| `heal.py` | Self-heal: the Intervals.icu calendar against the pushed workouts, every new activity imported, reviewed, with best efforts, next session and Strava note, stuck database sessions, stopped timers, hangs; fixes what is safe, tells the rest, a fix needed more than twice a week = a bug (§4.23) | Quiet failures are found and mended within 10 minutes |
| `watchdog.py` | sd_notify without a dependency: the systemd watchdog ping from the dashboard's and the bot's event loops (§4.23) | A hung process is restarted, not only a crashed one |
| `evening.py` | 21:05: tomorrow locked and its workouts pushed to Intervals.icu, held back on a self-check problem; one Telegram line (§4.5c) | The session is on Intervals.icu without opening Telegram |
| `selfcheck.py` | The self-check: today = lock, next session = plan, pins on their day and read right, no day-off training, no back-to-back hard days, no dropped test, workouts build, texts render, tomorrow's layout; read-only (§4.18) | Finds the disagreements the athlete used to report |
| `replay.py` | Records a real day (every database answer + state files) and replays it offline at its own moment (§4.18) | Bugs are tested on the real day they happened |
| `night_arrival.py` | When last night's sleep/HRV first reached the database, against waking and the morning decision (§4.19) | Data for choosing the morning cutoff |
| `strava.py` | A minimal Strava client: token refresh, list/get/update activities, scope check | Used by name sync and coach notes |
| `workouts.py` | Turns a plan day's sessions into Intervals.icu workout text (power % FTP, HR zones, reps trimmed for amber / short days) and pushes, updates or removes them on the Intervals.icu calendar; tomorrow's go up by themselves at 21:05 (§4.5c) | Workouts on the watch / Zwift the evening before |
| `weight.py` | The last weigh-in as the profile weight; sends new weigh-ins to Intervals.icu (wellness) and Strava (athlete), once each | One weight everywhere, measured not typed |
| `weekly_review.py` | The weekly review: facts from code, a summary and up to 3 proposals from a fixed menu by the AI, applied only on the athlete's tap, §4.17 | The plan itself gets a weekly second look, with the athlete deciding |
| `resting_hr.py` | Sets the Intervals.icu resting HR to the watch's 7-day median on Mondays and Thursdays, §4.3 | HR-based loads (and form) stop being re-scored daily |
| `testing.py` | The test calendar: FTP test at the end of a recovery week, CS test as the first quality run after it, by the long-term plan (§4.6d) | Tests land where they are worth most and move with the plan |
| `thresholds.py` | LT1 from DFA-alpha1 (chest-strap RR data), Zone 2 from it, critical speed from a CS test; `state/thresholds.json` (§4.6d) | Zones from the athlete's own physiology, not fixed % of FTP |
| `last_week.py` | The last 7 days: each planned session against what was done, with a grade (§4.6b) | The dashboard's planned-vs-done view |
| `schedule.py` | The rolling 7-day plan: lays out what's left of the week's session mix around availability, readiness (written into day 1's text), return to training and the hard/easy rules, with concrete targets; keeps today's locked plan | One day-by-day plan for the coach, dashboard and Telegram; adapts after every sync |
| `bests.py` | Personal records: per-activity best efforts from Intervals.icu into `activity_bests`, and the best per window; more durations for the coach (`best_efforts`) | The Personal records card, the coach's best-efforts tool |
| `session_analysis.py` | The real intervals of a ride/run: the planned workout laid over the effort (Gemini and a code matcher, checked and trimmed by code), unplanned efforts, in-session numbers; `activity_intervals`, `activity_analysis`, the planned workout on the activity (§4.24) | Pace / power / HR of every interval, not of watch laps |
| `fitness_tests.py` | CS, ramp, 20-min and durability tests read from the real intervals, kept with inputs and the reason when not usable, told once (§4.24) | Specific test results; CS for the run paces |
| `chat_log.py` | Every chat turn kept in `chat_log`, and the search behind `search_past_conversations` (§4.24) | The coach remembers past conversations |
| `workout_review.py` | The "Last workout" note: code checks + the head coach's verdict (good / note / watch) and one or two sentences, stored on the activity | How the last session went, privately |
| `strava_notes.py` | Builds, merges and posts Strava coach notes for every activity type (facts with the 🔬 pro numbers + the Last workout review reworded for the public, ending in a "Behind the numbers" sentence), with privacy rules and `#nocoach` | The public coach voice on Strava |
| `notify.py` | Sends a plain Telegram message from scripts and timers, recorded in the outbox | Alerts from the health check, sync check and name sync |
| `outbox.py` | Every Telegram message the athlete gets (bot, scripts, KOM service), and what the coach sees with a chat message: the recent notifications and the message replied to | The coach always knows which message the athlete answers |
| `telegram_format.py` | Markdown → Telegram HTML conversion, splitting long messages | Correct formatting of bot messages |

### `ingest/`: getting data in

| File | What it contains | Role in the system |
|---|---|---|
| `field_map.py` | Maps an Intervals.icu activity payload to an `activities` row (with notes on units, e.g. IF stored as a ratio) | Correctness of every stored activity metric |
| `field_map_wellness.py` | Maps an Intervals.icu wellness record to a `daily_metrics` row (no health fields) | Correctness of CTL/ATL/eFTP data |
| `import_intervals.py` | Fetch and upsert activities (`sync_activities`); runnable as a backfill | Activity sync |
| `import_wellness.py` | Fetch and upsert Intervals.icu wellness days (`sync_wellness`); runnable as a backfill | Fitness-model sync |
| `import_garmin.py` | Garmin Personal API: shared token from the API key, fetch, map (`map_day`) and upsert health days (`sync_garmin`), committed per 28-day chunk; `--days N` or `--start YYYY-MM-DD` backfills and resumes | Every health metric (sleep, HRV, RHR, stress, Body Battery, SpO2...) |
| `import_profile.py` | Sync FTP/LTHR/max HR/resting HR and the latest eFTP into `athlete_profile`; weight is the last weigh-in, Intervals.icu's only without one | One place to edit thresholds |
| `import_withings.py` | Fetch Withings weigh-ins into `daily_metrics.weight_kg`, make the last one the profile weight and send new ones to Intervals.icu / Strava (`--no-push` to skip) | Body-weight history and the one current weight |
| `withings_auth.py` | One-time interactive Withings OAuth that writes `state/withings_tokens.json` | Setup only |
| `strava_auth.py` | One-time Strava OAuth (read_all, activity write and profile write scopes) that writes `state/strava_tokens.json` | Setup only; required for names, notes and the weight |
| `_sample_wellness.json` | A synthetic example Intervals.icu wellness payload | Reference for the wellness field mapping |

### `scripts/`: maintenance and timers

| File | What it contains | Role in the system |
|---|---|---|
| `create_database.py` | Creates `athlete_twin_v2` if missing and applies any migration not yet recorded in `schema_migrations` | Database setup and upgrades |
| `setup_readonly_role.py` | Enables login for `coach_reader` with a random password and writes `READONLY_DATABASE_URL` to `.env` (re-run to rotate) | Run once after migration 014 |
| `update_plan.py` | Recomputes the adaptive plan, measures the thresholds (LT1, critical speed), syncs Withings weigh-ins, runs the low-energy check, the goals and the markers snapshot / adjustment log (quarterly review on the first night of a quarter), then the progress check (`--dry-run` to preview, `--notify` for Telegram on a phase change or a stimulus starting/ending) | Keeps `training_blocks` in step with the training done |
| `post_strava_notes.py` | CLI: post pending notes, `--dry-run`, `--activity` for one activity | Run by the Strava-notes timer |
| `sync_strava_names.py` | Matches Strava (last 6 months, `--full` for all) to local activities and pushes Strava names to Intervals.icu and the database | Run by the nightly name timer |
| `backfill_bests.py` | Fills `activity_bests` with the whole history, a year at a time; re-runnable | Run once by hand (2026-12-18, again 12-19 for the extra durations) |
| `backfill_sessions.py` | The real intervals of past rides and runs (`--since`, `--redo`, `--no-ai`); re-runnable | Run once by hand (2026-12-19) |
| `backfill_strava_history.py` | One-time: uploads Strava-only activities to Intervals.icu (TCX from streams), links double recordings, re-imports the DB; re-runnable, report in `state/strava_backfill_report.txt` | Run once by hand (2026-10-11) |
| `check_intervals_sync.py` | Reconciliation of activities and wellness over the last 15 days (`--days N`, `--full`), `--fix`, `--notify` | Run by the nightly sync-check timer |
| `backup.py` | Nightly encrypted backup: `pg_dump` (custom format) and `state/`, AES-256 with `BACKUP_PASSPHRASE`, each verified by decrypting and reading it back, into `/var/backups/ai-coach` (14 daily + 8 weekly), then mirrored to the NAS over SMB (`smbprotocol`; `NAS_*` in `.env`, folder `<NAS_SHARE>/ai-coach`, each upload read back and SHA-256-checked; SMB 3 encryption when offered, else a signed SMB 2 session - the files are encrypted anyway); `--nas-only` re-mirrors; restore steps in its docstring | Data survives losing the container, the database or the whole server |
| `check_health.py` | Hourly: any service with 3+ failures making half its calls in 3 h, any credits/billing/login error, a backup (or its NAS copy) older than 30 h, no Garmin HRV for 2 days, a failed ai-coach unit, device gaps (§4.16, their own message); Telegram on new problems and on recovery (an API problem is resolved only by a successful call after its last failure, `still_failing` - not by failures ageing out of the 3 h) | Fallbacks no longer hide outages (e.g. Gemini credits running out) |
| `sync_gear.py` | 18:30: gear from Strava, Telegram for what's newly due; `--full`, `--link`, `--record` (§4.21) | Shoe and service reminders |
| `kom_switch.py` | Runs as root from `ai-coach-kom-switch.path`: reads `state/kom_switch.json` (only true/false; a symlink is refused) and enables or disables `kom-api.service` + `kom-sync.timer` | The KOM agent on or off from Telegram |
| `evening_plan.py` | 21:05: `core/evening.run`, the Telegram line with `--notify` (§4.5c) | Tomorrow on Intervals.icu the evening before |
| `self_heal.py` | Every 10 min: runs the self-heal checks and fixes (§4.23); `--dry-run`, `--only`, `--notify` | Fixes quiet failures |
| `self_check.py` | 21:00 and after every commit: runs the self-check, Telegram once per new problem/notice (`--notify`), records a problem day; `--record NAME` keeps today as a test day (§4.18) | Problems reach the coach's maintainer before the athlete |
| `check_intervals_api.py` | One-request API health probe; alerts only on a state change | Run by the 15-min health timer |

### `db/migrations/`: schema history (applied in order)

| File | What it changes |
|---|---|
| `001_init_schema.sql` | Initial `athlete_profile`, `daily_metrics`, `activities` (unique `(source, external_id)`, raw JSONB payloads, indexes) |
| `002_wellness_schema.sql` | Recreates `daily_metrics` with the full Intervals.icu wellness field set |
| `003_training_blocks.sql` | The `training_blocks` table (one row per week of the rolling plan) |
| `004_profile_sync.sql` | Profile columns synced from Intervals.icu (max/resting HR, eFTP, W′, peak power, source, sync time) |
| `005_strava_names.sql` | `activities.strava_id` and `name_before_strava` (undo for renames) |
| `006_block_sessions.sql` | `training_blocks.sessions`, the planned session mix per week |
| `007_strava_notes.sql` | `activities.strava_note` and `strava_note_at` |
| `008_strava_note_context.sql` | `activities.strava_note_context` (the athlete's extra context, reused on re-posts) |
| `009_athlete_settings.sql` | The `athlete_settings` key/value table (training focus) |
| `010_next_session.sql` | `activities.next_session` and `next_session_at` (the shared decision) |
| `011_api_calls.sql` | The `api_calls` log table with time and service indexes |
| `012_adaptive_blocks.sql` | `training_blocks.status`, the verdict on each closed week |
| `013_next_session_proposals.sql` | `next_session_proposals` (chat changes awaiting Apply) and `activities.next_session_source` |
| `014_readonly_role.sql` | The `coach_reader` role: SELECT on `activities`, `daily_metrics`, `training_blocks`, `athlete_profile` only; read-only, 15 s timeout |
| `015_garmin_health.sql` | Garmin health columns on `daily_metrics` (sleep stages/timing, HRV status and baseline, stress, Body Battery, respiration, SpO2, daily activity, Fitness Age, `garmin_payload`) |
| `016_athlete_feedback.sql` | `session_feedback` (RPE, legs per activity) and `daily_checkin` (body, motivation per day), readable by `coach_reader` |
| `018_checkin_sleep_stress.sql` | `daily_checkin`: `sleep` and `stress` answers, body option `off` ("a bit off") |
| `019_morning_lock.sql` | `daily_checkin`: body option `tired` (very tired after a rough night); `next_session_proposals.day` / `note`: a chat change is a session for a day, pinned on Apply |
| `017_gym_sets.sql` | `gym_sets`: logged lifts (exercise, kg, reps, sets) per day, linked to that day's gym activity |
| `025_session_detail.sql` | The planned workout on `activities` (`planned_*`, `compliance_pct`); `activity_intervals`, `activity_analysis`, `fitness_tests`, `chat_log`; `pace_sec_per_km` converted from m/s to s/km (§4.24) |

### `deploy/`: systemd units (copied to `/etc/systemd/system/`)

| File | What it runs |
|---|---|
| `ai-coach-v1.service` | `app.py`, the web dashboard and API (restart on failure) |
| `ai-coach-telegram.service` | `telegram_bot.py` (a separate process, so a bot crash never takes down the web UI) |
| `ai-coach-strava-notes.service` / `.timer` | `post_strava_notes.py` every 10 min |
| `ai-coach-intervals-health.service` / `.timer` | `check_intervals_api.py --notify` every 15 min |
| `ai-coach-backup.service` / `.timer` | Nightly at 02:45: `scripts/backup.py --notify`, then the NAS copy (writes only `/var/backups/ai-coach`, `state/` and `logs/`) |
| `ai-coach-health.service` / `.timer` | Hourly at :07: `scripts/check_health.py --notify` |
| `logrotate-ai-coach` | Copied to `/etc/logrotate.d/ai-coach`: weekly rotation for the logs of short-lived jobs (`intervals_health`, `health`, `backup`) and `sync-cron.log`, which Python's own daily rotation never rotates |
| `pre-commit` | Git hook: runs `pytest tests` before every commit (`cp deploy/pre-commit .git/hooks/`) |
| `post-commit` | Git hook: the self-check on the live plan after every commit, informational (`cp deploy/post-commit .git/hooks/`) |
| `ai-coach-heal.service` / `.timer` | Every 10 min (:05): `scripts/self_heal.py --notify` (§4.23) |
| `ai-coach-selfcheck.service` / `.timer` | 21:00 Bratislava time: `scripts/self_check.py --notify` (§4.18) |
| `ai-coach-gear.service` / `.timer` | 18:30 Bratislava time: `scripts/sync_gear.py --notify` (§4.21) |
| `ai-coach-kom-switch.path` / `.service` | Root: when `state/kom_switch.json` changes (`/kom start` / `pause` / `stop`), `scripts/kom_switch.py` enables (start, pause) or disables (stop) `kom-api.service` + `kom-sync.timer` |
| `ai-coach-evening.service` / `.timer` | 21:05 Bratislava time: `scripts/evening_plan.py --notify` (§4.5c) |
| `ai-coach-sync-check.service` / `.timer` | Nightly at 03:30: `import_garmin.py --days 15` (a failure doesn't stop the next step), then `check_intervals_sync.py --fix --notify` (last 15 days) |
| `ai-coach-strava-names.service` / `.timer` | `sync_strava_names.py --notify` nightly at 04:15 |

### `web/`: the React dashboard

| File | What it contains | Role in the system |
|---|---|---|
| `.gitignore` | Ignores `node_modules` and `dist` | Keeps build output out of git |
| `index.html` | The HTML shell: dark theme, PWA/iOS home-screen meta, favicon | The entry page Vite builds from |
| `package.json` / `package-lock.json` | Dependencies (React 19, ECharts, lucide icons, react-markdown, Tailwind 4, Vite, TypeScript) and scripts | Reproducible frontend build (`npm run build`) |
| `tsconfig.json` | TypeScript compiler settings | Type checking at build time |
| `vite.config.ts` | Vite with React and Tailwind; the dev server proxies `/api` to port 8000 | Build and dev workflow |
| `public/manifest.webmanifest` | PWA manifest (name, colours, icons) | "Add to home screen" as an app |
| `public/icon-192.png`, `public/icon-512.png`, `public/apple-touch-icon.png` | App icons | Home-screen icon on Android and iOS |
| `src/main.tsx` | Mounts `<App/>` | React entry point |
| `src/App.tsx` | Page layout (desktop grid / mobile tabs), header with System and Sync buttons, `#system` page switch, chat side panel, refresh wiring | Arranges every card and page |
| `src/api.ts` | Typed fetch functions for every `/api` endpoint plus the SSE chat stream parser, resume and cancel | The only place the UI talks to the backend |
| `src/types.ts` | TypeScript types mirroring the API responses | Keeps the UI and API in step |
| `src/index.css` | Tailwind import, theme colours, fonts, base styles | The dark, colourful look |
| `src/components/Card.tsx` | The shared `Card`, `Segmented` toggle and `Skeleton` loader | Consistent card styling |
| `src/components/Chart.tsx` | A tree-shaken ECharts wrapper | Small bundle for every chart |
| `src/components/KpiRow.tsx` | Top tiles: fitness, fatigue, form, FTP (with eFTP drift), 7-day HRV, this week's load | At-a-glance status |
| `src/components/PersonalRecordsCard.tsx` | Peak power and fastest runs over a chosen window; hover = activity and date, click = the activity | Personal records |
| `src/components/LastWorkoutCard.tsx` | The head coach's review of the latest workout with a good / note / watch badge; Ask coach and Redo buttons; the session's pro numbers, each linking to its Knowledge topic | How the last session went |
| `src/components/KnowledgePage.tsx` | The Knowledge page (`#knowledge[/topic]`): topics by group with your value, verdict and sparkline, "What it means" text, search (§4.25) | Learning what the numbers mean |
| `src/components/NextSessionCard.tsx` | The shared next-session decision with its reason; "decide again" button | Shows the coach's one decision |
| `src/components/PmcChart.tsx` | CTL/ATL/TSB chart with a range toggle | Fitness trend |
| `src/components/WellnessChart.tsx` | HRV, resting HR, sleep and overnight SpO2 chart against the baseline | Recovery trend |
| `src/components/WeeklyChart.tsx` | Weekly load by sport against the plan target | Load versus plan |
| `src/components/WorkoutCard.tsx` | The next training day's structured workouts with Push / Skip / Remove (Intervals.icu) | Send a workout to the calendar from the dashboard |
| `src/components/WeekAheadCard.tsx` | The next 7 days: sessions per day with targets, pinned and hard sessions marked, dropped filler | The day-by-day plan |
| `src/components/LastWeekCard.tsx` | The last 7 days: each planned session coloured by how much of it was done, extras dashed, a legend | What was done of the plan, at a glance |
| `src/components/PlanCard.tsx` | Upcoming weeks: phase, load range, planned vs done sessions, cycling/dual focus toggle | The training plan view and focus switch |
| `src/components/InjuryCard.tsx` | Injury findings by severity, expandable, "ask about this" | Risk visibility |
| `src/components/RaceCard.tsx` | Next race: countdown, course, weather, predicted time, goal | Race focus |
| `src/components/ActivitiesTable.tsx` | Recent activities with sport icons, metrics, Strava link and note button | Activity log and the Strava-note entry point |
| `src/components/StravaNoteDialog.tsx` | Preview → add context → rewrite → post dialog for a Strava note | Manual note editing from the dashboard |
| `src/components/SystemPage.tsx` | The System page: cost KPIs, calls-over-time chart with a Gemini cost line, spend donut, process → reason → service Sankey, busy-hours chart, model table, recent-calls log | Shows how the system operates and what Gemini costs |
| `src/components/ChatPanel.tsx` | Streaming chat with agent badges, Markdown, Local-only toggle, history | Talking to the agents from the web |
| `src/hooks/useMediaQuery.ts` | `useMediaQuery` / `useIsMobile` hooks | The mobile layout switch |
| `src/lib/colors.ts` | The colour palette: sports, session kinds, severities, agents, shared chart styling | Visual consistency |
| `src/lib/format.ts` | Number, duration, date, "time ago" and form-zone formatters | Consistent text formatting |

### Not in git (present on the server only)

| Path | What it is |
|---|---|
| `.env` | Real secrets and settings (see `.env.example`) |
| `credentials.json`, `token.json` | Google Calendar OAuth (life agent) |
| `state/strava_tokens.json`, `state/withings_tokens.json` | OAuth tokens written by the auth scripts and refreshed by the app |
| `state/` | `telegram_bot.pickle` (chat memory, previews, settings), `intervals_health.json` (last API state), `garmin_token.json` (the current 24 h Garmin token, chmod 600), `availability.json` (days off / limited days, §4.11), `plan_today.json` (today's sessions, kept once training starts, §4.6b), `today/<date>.json` (today's locked plan, its versions and the Telegram message showing it, §4.5b), `telegram_outbox/<date>.jsonl` (every Telegram message sent, 3 days, §4.10), `chat_jobs/<id>.json` (finished dashboard chat answers, 2 days, §4.10), `readiness_morning.json` (the morning verdict that holds for the day, §4.3), `readiness_log.jsonl` (morning vs 13:00 verdict, §4.3), `resting_hr_set.json` (the resting HR last set in Intervals.icu, §4.3), `goals.json` + `goals_status.json` (§4.14), `energy.json` (§4.13), `weight_push.json` (weigh-ins sent to Intervals.icu / Strava, §3), `markers.jsonl` + `adjustments.jsonl` + `reviews/` (§4.15), `workouts/<date>.json` (workouts pushed to Intervals.icu, §4.6c), `workouts/pinned.json` (pinned sessions converted to steps), `health_alerts.json` (open problems of the hourly health check), `thresholds.json` + `dfa_windows.json` (LT1 / critical speed and the per-activity DFA-alpha1 windows, §4.6d), `backup_nas.json` (last copy to the NAS), `daily_metrics_health_before_garmin.csv` (the Intervals.icu health values replaced by Garmin on 2026-10-25) |
| `logs/` | Rotating logs for each process, plus `sync-cron.log` |
| `venv/` | The Python virtualenv |
| `/var/backups/ai-coach/` | Encrypted nightly backups (`db-*.dump.enc`, `state-*.tar.gz.enc`), coach-only (0600) |
| `web/node_modules/`, `web/dist/` | Frontend dependencies and the built dashboard (rebuild with `cd web && npm install && npm run build`) |

---

## 6. Common operations

```bash
# restart after code changes
systemctl restart ai-coach-v1 ai-coach-telegram
# rebuild the dashboard after editing web/
cd web && npm run build
# preview Strava notes without posting
venv/bin/python scripts/post_strava_notes.py --dry-run
# apply new migrations
venv/bin/python scripts/create_database.py
# check data completeness against Intervals.icu
venv/bin/python scripts/check_intervals_sync.py          # last 15 days; --full for everything
# re-import Garmin health data by hand (the nightly job covers the last 15 days)
venv/bin/python ingest/import_garmin.py --days 30
# tests (no database or API needed; also run by the pre-commit hook)
venv/bin/python -m pytest -q tests
# backup now / health check now
sudo systemctl start ai-coach-backup.service ai-coach-health.service
# dependency audit (every few months; pip-audit in its own venv, not the app's)
python3 -m venv /tmp/audit && /tmp/audit/bin/pip install -q pip-audit && \
  PIPAPI_PYTHON_LOCATION=$PWD/venv/bin/python /tmp/audit/bin/pip-audit -l
```
