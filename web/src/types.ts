export type Severity = "high" | "caution" | "ok" | "info";

export interface Finding {
  severity: Severity;
  area: string;
  title: string;
  detail: string;
}

export interface InjuryReport {
  date: string;
  overall: "high" | "caution" | "ok";
  counts: Partial<Record<Severity, number>>;
  findings: Finding[];
  checked: string[];
  data_gaps: string[];
}

export interface NextRace {
  id: number | string;
  name: string;
  date: string;
  days_until: number;
  priority: string;
  type: string;
  distance_km: number | null;
  elevation_m: number | null;
  location: string | null;
  goal: string | null;
  missing: string[];
  predicted_hours?: number;
  target_np?: number;
  projected_tsb?: number;
  target_tsb?: [number, number];
  weather?: string;
}

export interface Overview {
  today: string;
  athlete: {
    /** The FTP targets are built on: the set FTP, or eFTP after 8 weeks without an FTP test. */
    ftp: number | null;
    ftp_set: number | null;
    ftp_source: "set" | "eftp" | null;
    lthr: number | null;
    weight_kg: number | null;
    wkg: number | null;
    eftp: number | null;
    max_hr: number | null;
    ftp_drift: { pct: number; status: "below" | "above" | "ok" | "due"; message: string } | null;
    synced_at: string | null;
  };
  fitness: { day: string; ctl: number; atl: number; tsb: number; ramp_rate: number | null; ctl_change_7d: number | null } | null;
  hrv: { avg7: number; baseline: number; sd: number; latest: number; status: "normal" | "below" | "low" } | null;
  week: { start: string; load: number; hours: number; activities: number };
  block: {
    phase: string;
    start_date: string;
    end_date: string;
    target_weekly_load_min: number;
    target_weekly_load_max: number;
    primary_focus: string;
    is_deload: boolean;
    load_so_far_this_block: number;
  } | null;
  injury: { overall: InjuryReport["overall"]; counts: InjuryReport["counts"]; top: Finding[] } | null;
  next_race: NextRace | null;
  last_sync: string | null;
}

export interface PmcPoint {
  day: string;
  ctl: number;
  atl: number;
  tsb: number;
  load: number;
  /** That day's activities, biggest load first (absent in the demo). */
  activities?: { id: string; name: string; type: string; load: number | null }[];
}

/** The model the chat answers with (Coach, Twin, Racing, History). */
export type ChatModel = "gemini" | "claude" | "local";

export interface WellnessPoint {
  day: string;
  hrv: number | null;
  resting_hr: number | null;
  sleep_h: number | null;
  sleep_score: number | null;
  weight_kg: number | null;
  spo2: number | null; // overnight (sleep) average, %
}

export interface WeekPoint {
  week: string;
  load: number;
  hours: number;
  by_sport: Record<string, number>;
  target_min: number | null;
  target_max: number | null;
  phase: string | null;
}

export interface Activity {
  id: string;
  start: string;
  type: string;
  group: string;
  name: string;
  distance_km: number | null;
  hours: number | null;
  elevation_m: number | null;
  avg_power: number | null;
  np: number | null;
  if: number | null;
  load: number | null;
  avg_hr: number | null;
  decoupling: number | null;
  ef: number | null;
  cadence: number | null;
  race: boolean;
  feel: number | null;
  /** Rides/runs can carry a coach note in their Strava description. */
  strava_note_ok: boolean;
  strava_url: string | null;
  strava_note_at: string | null;
}

export interface StravaNoteStatus {
  note: string | null;
  context: string | null;
  strava_url: string | null;
  posted_at: string | null;
}

export interface ChatMessage {
  role: "user" | "assistant";
  content: string;
  agent?: string;
  /** Which model wrote the answer: local (Ollama), gemini, claude, or none (computed without an LLM). */
  model?: "local" | "gemini" | "claude" | "none";
  error?: boolean;
  /** A next-session change the coach proposed in this answer, waiting for the athlete's Apply/Discard. */
  proposal?: SessionProposal;
  /** The server's chat job this answer came from (core/chat_jobs.py) - an answer is added only once. */
  job?: string;
}

export interface SessionProposal {
  id: number;
  session: string;
  why: string | null;
  /** Set once resolved here; `note` explains a refusal (e.g. a newer activity was logged). */
  status?: "applied" | "discarded" | "failed";
  note?: string;
}

export type SessionKind = "endurance" | "sst" | "vo2" | "run" | "weights";

export interface PlanWeek {
  week: string;
  phase: string | null;
  is_deload: boolean;
  focus: string | null;
  target_min: number | null;
  target_max: number | null;
  sessions: Record<SessionKind, number> | null;
  why: string | null;
  current: boolean;
  done: Record<SessionKind, number> | null;
  load: number | null;
  races: { name: string | null; date: string; priority: string | null }[];
  tests?: { test: string; title: string; why: string; held?: string }[];
}

export type FocusMode = "cycling" | "dual";

export interface TrainingFocus {
  mode: FocusMode;
  since: string | null;
  options: Record<FocusMode, string>;
  next: { mode: FocusMode; from: string; label: string } | null;
}

export type ReadinessLevel = "green" | "amber" | "red";

export interface NextSession {
  readiness: { level: ReadinessLevel; verdict: string } | null;
  decision: {
    after_activity: string;
    after_activity_id: string;
    decided_at: string;
    /** "athlete" when the athlete applied a change agreed in chat. */
    decided_by: "coach" | "athlete";
    decision: string;
    session: string;
    why: string | null;
  } | null;
  /** Today's plan (core/today.py): locked at the morning check, changed only by a real event. */
  plan: {
    /** True before the morning check of the session's day: the session may still change then. */
    provisional: boolean;
    date: string | null;
    version: number | null;
    decided_at: string | null;
    changed: { at: string; reason: string } | false | null;
  } | null;
}

/** "Personal records" card (GET /api/prs, core/bests.py). */
export type PrRange = "7d" | "1m" | "6m" | "12m" | "all";
export interface PrItem {
  /** Seconds (ride) or metres (run). */
  key: number;
  label: string;
  /** Watts (ride) or seconds (run); null when nothing in the window. */
  value: number | null;
  /** Also the all-time best. */
  all_time: boolean;
  activity: { id: string; name: string; type: string; date: string; url: string } | null;
}
export interface PersonalRecords {
  range: PrRange;
  ride: PrItem[];
  run: PrItem[];
}

/** "Last workout" card (GET /api/last-workout, core/workout_review.py): the head coach's private
 * note on how the latest workout was executed and how it fits the training. */
export type ReviewLevel = "good" | "note" | "watch";
export interface LastWorkout {
  activity: {
    id: string;
    name: string;
    type: string;
    start_time: string;
    moving_time_sec: number | null;
    rpe: number | null;
    legs: string | null;
  } | null;
  review: { level: ReviewLevel; text: string; at: string } | null;
  /** No review yet, or the athlete's RPE came in after it: the card asks for one (POST). */
  stale: boolean;
  /** Just imported - Intervals.icu may still be pairing it with the planned workout. */
  settling: boolean;
  /** The numbers beyond time and distance, each linked to its Knowledge topic. */
  pro?: ProNumber[];
}

export interface ProNumber { label: string; value: string; topic: string }

/** Knowledge page (GET /api/knowledge, core/knowledge.py): what each technical number is, what
 * the pros look at in it, how to read it - and the athlete's own value and trend. */
export type KnowledgeStatus = "good" | "ok" | "watch";
export interface KnowledgeTopic {
  id: string;
  group: string;
  title: string;
  what: string;
  pros: string;
  read: string;
  yours: {
    value: string;
    sub?: string | null;
    status?: KnowledgeStatus | null;
    verdict?: string | null;
    trend?: [string, number][];
    trend_label?: string;
  } | null;
}
export interface Knowledge {
  generated: string;
  groups: { id: string; title: string }[];
  topics: KnowledgeTopic[];
}

/** System page (GET /api/usage): external calls logged in api_calls. */
export interface UsageCall {
  ts: string;
  service: string;
  operation: string | null;
  component: string | null;
  trigger: string | null;
  process: string;
  model: string | null;
  status: number | null;
  ok: boolean;
  duration_ms: number | null;
  input_tokens: number | null;
  output_tokens: number | null;
  thinking_tokens: number | null;
  cost_usd: number | null;
  error: string | null;
}

export interface Usage {
  days: number;
  bucket: "hour" | "day";
  logging_since: string | null;
  totals: { service: string; calls: number; errors: number; avg_ms: number | null }[];
  gemini: {
    calls: number;
    input_tokens: number;
    output_tokens: number;
    thinking_tokens: number;
    cost: number;
    avg_cost_per_call: number | null;
    projected_month: number | null;
    price: { model: string; input_per_m: number; output_per_m: number; cached_per_m: number };
  };
  timeline: { t: string; calls: Record<string, number>; cost: number }[];
  components: { service: string; component: string; calls: number; errors: number; input_tokens: number; output_tokens: number; cost: number; avg_ms: number | null }[];
  triggers: { trigger: string; calls: number; cost: number }[];
  flows: { process: string; trigger: string; service: string; calls: number }[];
  by_hour: { hour: number; calls: Record<string, number> }[];
  recent: UsageCall[];
}


export type WeekSport = "ride" | "run" | "gym";

export interface WeekSession {
  kind: string;
  sport: WeekSport;
  title: string;
  detail: string;
  hard: boolean;
  key: boolean;
  pinned: boolean;
  note: string | null;
}

export interface DayFuel {
  g_per_kg: [number, number];
  grams: [number, number];
  protein: [number, number];
  why: string;
  text: string;
}

export interface WeekDay {
  date: string;
  weekday: string;
  status: string;
  max_minutes: number | null;
  sessions: WeekSession[];
  rest: boolean;
  fuel?: DayFuel | null;
  weather?: DayWeather | null;
}

export interface DayWeather {
  verdict: "outdoor" | "marginal" | "indoor";
  text: string;
  reasons: string[];
  kit: string | null;
  sport: string;
}

export interface Goal {
  goal: string;
  status: string;
  text: string;
}

export interface GoalsStatus {
  goals: { today?: string; ftp?: Goal | null; half_marathon?: Goal | null };
  energy: { level: "ok" | "watch" | "unknown"; text: string } | null;
}

export interface WeekAhead {
  generated: string;
  focus: FocusMode;
  readiness: ReadinessLevel;
  running_limit: string;
  done_today: string[];
  weeks: { monday: string; phase: string | null; deload: boolean | null; mix: Record<string, number> | null }[];
  days: WeekDay[];
  dropped: { week: string; session: string }[];
}

/** core/last_week.py: done 80-130%, more >130%, partial 50-79%, short 1-49%, skipped 0, easier (easy instead
 * of hard), pending (today, not done yet). */
export type PastGrade = "done" | "more" | "partial" | "short" | "skipped" | "easier" | "pending";

export interface PastActivity {
  name: string | null;
  sport: WeekSport | null;
  minutes: number | null;
  kind: string | null;
  as: string | null;
}

export interface PastSession {
  kind: string;
  sport: WeekSport;
  title: string;
  detail: string;
  hard: boolean;
  done: PastActivity[];
  pct: number | null;
  grade: PastGrade;
  how: "intervals" | "kind" | "sport" | null;
  planned_min: [number, number] | null;
}

export interface PastDay {
  date: string;
  weekday: string;
  today: boolean;
  source: "plan" | "workouts" | null;
  status: string | null;
  off: boolean;
  sessions: PastSession[];
  extra: PastActivity[];
  minutes_done: number;
}

export interface LastWeek {
  from: string;
  to: string;
  days: PastDay[];
  counts: Partial<Record<PastGrade, number>>;
  planned: number;
  done: number;
  extra: number;
}

export type WorkoutStatus = "draft" | "queued" | "pushed" | "skipped";

export interface Workout {
  kind: string;
  sport: WeekSport;
  title: string;
  name: string;
  type: string;
  description: string;
  plan_detail: string;
  pinned?: boolean;
  moving_time_sec: number | null;
  structured: boolean;
  status: WorkoutStatus;
  event_id: number | null;
  pushed_at: string | null;
  changed: boolean;
  in_plan: boolean;
}

export interface WorkoutDay {
  date: string;
  weekday?: string;
  status: string;
  readiness?: ReadinessLevel;
  workouts: Workout[];
}

export interface GearPart {
  part: "shoes" | "chain" | "tyres";
  km: number;
  since: string | null;
  level: "ok" | "due" | "over";
  limit: number;
  max: number;
  note: string | null;
  outdoor_only?: boolean;
  text: string;
}

export interface GearItem {
  id: string;
  name: string;
  kind: "bike" | "shoe";
  brand: string | null;
  model: string | null;
  last_used: string | null;
  total_km: number;
  items: GearPart[];
}

export interface GearStatus {
  items: GearItem[];
  synced: string | null;
  limits: { shoes: [number, number]; chain: number; tyres: number };
}
