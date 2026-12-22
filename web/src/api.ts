import type { Activity, LastWorkout, PersonalRecords, PrRange, ChatMessage, ChatModel, SessionProposal, FocusMode, InjuryReport, NextSession, Overview, PlanWeek, PmcPoint, StravaNoteStatus, TrainingFocus, Usage, WeekAhead, LastWeek, WorkoutDay, WeekPoint, WellnessPoint, GoalsStatus, GearStatus, Knowledge } from "./types";

/** Not logged in (core/web_auth.py): go to the login page. */
function checkLogin(res: Response) {
  if (res.status === 401) location.href = "/login";
}

async function get<T>(path: string): Promise<T> {
  const res = await fetch(path);
  checkLogin(res);
  if (!res.ok) throw new Error(`${path}: ${res.status} ${res.statusText}`);
  return res.json() as Promise<T>;
}

async function post<T>(path: string, body: unknown): Promise<T> {
  const res = await fetch(path, { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) });
  checkLogin(res);
  const data = await res.json().catch(() => ({}));
  if (!res.ok) throw new Error((data as { detail?: string }).detail ?? `${res.status} ${res.statusText}`);
  return data as T;
}

export const api = {
  overview: () => get<Overview>("/api/overview"),
  pmc: (days: number) => get<PmcPoint[]>(`/api/pmc?days=${days}`),
  wellness: (days: number) => get<WellnessPoint[]>(`/api/wellness?days=${days}`),
  weekly: (weeks: number) => get<WeekPoint[]>(`/api/weekly?weeks=${weeks}`),
  plan: (weeks: number) => get<PlanWeek[]>(`/api/plan?weeks=${weeks}`),
  weekAhead: () => get<WeekAhead>("/api/week-ahead"),
  lastWeek: () => get<LastWeek>("/api/last-week"),
  goals: () => get<GoalsStatus>("/api/goals"),
  workouts: (day?: string) => get<WorkoutDay>(`/api/workouts${day ? `?day=${day}` : ""}`),
  workoutAction: (day: string, kind: string, action: "push" | "skip" | "remove") =>
    post<WorkoutDay>(`/api/workouts/${day}/${kind}/${action}`, {}),
  prs: (range: PrRange) => get<PersonalRecords>(`/api/prs?range=${range}`),
  knowledge: () => get<Knowledge>("/api/knowledge"),
  lastWorkout: () => get<LastWorkout>("/api/last-workout"),
  reviewLastWorkout: (redo: boolean) => post<LastWorkout>("/api/last-workout", { redo }),
  nextSession: () => get<NextSession>("/api/next-session"),
  decideNextSession: (redo: boolean) => post<NextSession>("/api/next-session", { redo }),
  resolveProposal: (id: number, action: "apply" | "discard") =>
    post<NextSession>(`/api/next-session/proposals/${id}/${action}`, {}),
  gear: () => get<GearStatus>("/api/gear"),
  recordGear: (id: string, part: "chain" | "tyres", day: string, note: "replaced" | "checked") =>
    post<GearStatus>(`/api/gear/${id}/${part}`, { day, note }),
  focus: () => get<TrainingFocus>("/api/focus"),
  setFocus: (mode: FocusMode) => post<TrainingFocus>("/api/focus", { mode }),
  activities: (limit: number) => get<Activity[]>(`/api/activities?limit=${limit}`),
  injury: () => get<InjuryReport>("/api/injury"),
  usage: (days: number) => get<Usage>(`/api/usage?days=${days}`),
  stravaNote: (id: string) => get<StravaNoteStatus>(`/api/strava-note/${id}`),
  stravaNotePreview: (id: string, context: string) =>
    post<{ preview_id: string; note: string }>(`/api/strava-note/${id}/preview`, { context }),
  stravaNotePost: (id: string, previewId: string) =>
    post<{ strava_url: string; posted_at: string }>(`/api/strava-note/${id}`, { preview_id: previewId }),
  sync: async (): Promise<string> => {
    const res = await fetch("/api/sync", { method: "POST" });
    const body = await res.json();
    if (!res.ok) throw new Error(body.detail ?? "Sync failed");
    return body.message as string;
  },
};

/** Every event carries the server's job id and its number (core/chat_jobs.py), so a page that lost
 * the connection (a phone's screen turning off) can fetch the rest with resumeChat(). */
export type ChatEvent = { job?: string; i?: number } & (
  | { type: "status"; content: string }
  | { type: "route"; agent: string; content: string }
  | { type: "final"; agent: string; model?: "local" | "gemini" | "claude" | "none"; content: string }
  | { type: "proposal"; proposal: SessionProposal }
  | { type: "end" }
);

/** The chat answer is gone from the server (over 2 days old, or the dashboard restarted mid-answer). */
export class ChatGoneError extends Error {}

/** Streams one chat turn (server-sent events over a POST response). */
export async function streamChat(
  message: string,
  history: ChatMessage[],
  agent: string | null,
  model: ChatModel,
  onEvent: (e: ChatEvent) => void,
  signal?: AbortSignal,
  job?: string,
): Promise<void> {
  const res = await fetch("/api/chat", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({
      job,
      message,
      agent,
      local_only: model === "local",
      use_claude: model === "claude",
      history: history.filter((m) => !m.error).map(({ role, content, agent }) => ({ role, content, agent })),
    }),
    signal,
  });
  if (!res.ok || !res.body) throw new Error(`Chat failed: ${res.status}`);
  await readEvents(res, onEvent);
}

/** The rest of a chat turn, from event number `after` on (the job keeps running on the server). */
export async function resumeChat(job: string, after: number, onEvent: (e: ChatEvent) => void, signal?: AbortSignal) {
  const res = await fetch(`/api/chat/${job}?after=${after}`, { signal });
  checkLogin(res);
  if (res.status === 404) throw new ChatGoneError("That answer is no longer available - please ask again.");
  if (!res.ok || !res.body) throw new Error(`Chat failed: ${res.status}`);
  await readEvents(res, onEvent);
}

export async function cancelChat(job: string) {
  await fetch(`/api/chat/${job}/cancel`, { method: "POST" }).catch(() => undefined);
}

async function readEvents(res: Response, onEvent: (e: ChatEvent) => void) {
  const reader = res.body!.getReader();
  const decoder = new TextDecoder();
  let buffer = "";
  for (;;) {
    const { done, value } = await reader.read();
    if (done) break;
    buffer += decoder.decode(value, { stream: true });
    let idx: number;
    while ((idx = buffer.indexOf("\n\n")) >= 0) {
      const chunk = buffer.slice(0, idx);
      buffer = buffer.slice(idx + 2);
      const line = chunk.split("\n").find((l) => l.startsWith("data: "));
      if (line) onEvent(JSON.parse(line.slice(6)) as ChatEvent);
    }
  }
}
