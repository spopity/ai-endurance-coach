import { useEffect, useState } from "react";
import { ClipboardCheck, MessageCircle, RefreshCw } from "lucide-react";
import { api } from "../api";
import type { LastWorkout, ReviewLevel } from "../types";
import { duration, timeAgo, weekday } from "../lib/format";
import { Card, Skeleton } from "./Card";

const LEVEL: Record<ReviewLevel, { label: string; dot: string; text: string; bg: string; ring: string; glow: string }> = {
  good: { label: "On track", dot: "bg-emerald-400", text: "text-emerald-300", bg: "bg-emerald-500/10", ring: "ring-emerald-500/25", glow: "from-emerald-400/70" },
  note: { label: "Worth knowing", dot: "bg-sky-400", text: "text-sky-300", bg: "bg-sky-500/10", ring: "ring-sky-500/25", glow: "from-sky-400/70" },
  watch: { label: "Heads-up", dot: "bg-amber-400", text: "text-amber-300", bg: "bg-amber-500/10", ring: "ring-amber-500/25", glow: "from-amber-400/70" },
};

/** "TrainingPeaks Virtual - Workout: Bike quality: Sweet spot (AI coach)" -> "Bike quality: Sweet spot". */
function cleanName(name: string): string {
  return name.replace(/^.*?-\s*Workout:\s*/i, "").replace(/\s*\(AI coach\)+\s*$/i, "").trim() || name;
}

export function LastWorkoutCard({ refreshKey, onAsk }: { refreshKey: number; onAsk: (q: string) => void }) {
  const [data, setData] = useState<LastWorkout | null>(null);
  const [failed, setFailed] = useState(false);
  const [reviewing, setReviewing] = useState(false);
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    api
      .lastWorkout()
      .then((lw) => {
        setData(lw);
        // No review yet (or the RPE came in after it): the coach writes one now - unless the
        // workout was only just imported and the timer will review it in a few minutes.
        if (lw.activity && lw.stale && !lw.settling) review(false);
      })
      .catch(() => setFailed(true));
  }, [refreshKey]);

  function review(redo: boolean) {
    setReviewing(true);
    setError(null);
    api
      .reviewLastWorkout(redo)
      .then(setData)
      .catch((e: Error) => setError(e.message))
      .finally(() => setReviewing(false));
  }

  const a = data?.activity;
  const rv = data?.review;
  const lv = rv ? LEVEL[rv.level] ?? LEVEL.note : null;
  const name = a ? cleanName(a.name) : "";

  return (
    <Card
      title="Last workout"
      icon={<ClipboardCheck size={15} className="text-sky-400" />}
      className="relative overflow-hidden"
      action={
        lv && !reviewing && (
          <span className={`inline-flex items-center gap-1.5 rounded-lg px-2.5 py-1 text-xs font-medium ring-1 ${lv.bg} ${lv.ring} ${lv.text}`}>
            <span className={`h-2 w-2 rounded-full ${lv.dot}`} />
            {lv.label}
          </span>
        )
      }
    >
      {lv && <div className={`pointer-events-none absolute inset-y-0 left-0 w-1 bg-gradient-to-b ${lv.glow} to-transparent`} />}

      {data === null ? (
        failed ? <p className="text-sm text-slate-500">Could not load the last workout.</p> : <Skeleton className="h-[56px]" />
      ) : !a ? (
        <p className="text-sm text-slate-400">No workouts yet.</p>
      ) : (
        <div className="flex flex-col gap-3 lg:flex-row lg:items-end lg:justify-between">
          <div className="min-w-0">
            <p className="truncate text-xs text-slate-400">
              <span className="font-medium text-slate-200">{name}</span>
              {" · "}{weekday(a.start_time)}
              {a.moving_time_sec ? ` · ${duration(a.moving_time_sec / 3600)}` : ""}
              {a.rpe !== null ? ` · RPE ${a.rpe}` : ""}
              {a.legs ? ` · legs ${a.legs}` : ""}
            </p>
            {reviewing ? (
              <div className="mt-1.5 flex items-center gap-2 text-sm text-slate-300">
                <RefreshCw size={15} className="animate-spin text-sky-400" />
                The coach is looking at how it went...
              </div>
            ) : rv ? (
              <>
                <p className="mt-1.5 text-sm leading-relaxed text-slate-200">{rv.text}</p>
                <p className="mt-2 text-[11px] text-slate-500">Coach's review, {timeAgo(rv.at)}</p>
              </>
            ) : (
              <p className="mt-1.5 text-sm text-slate-400">
                {data.settling ? "Just synced - the coach reviews it once Intervals.icu has matched it to the plan." : "No review yet."}
              </p>
            )}
            {!!data.pro?.length && (
              <div className="mt-2.5 flex flex-wrap gap-1.5">
                {data.pro.map((n) => (
                  <a key={n.label} href={`#knowledge/${n.topic}`} title="What this number means"
                    className="rounded-md bg-white/[0.04] px-2 py-0.5 text-[11px] text-slate-400 ring-1 ring-white/[0.06] transition hover:bg-white/[0.08] hover:text-slate-200">
                    {n.label} <span className="font-semibold tabular-nums text-slate-200">{n.value}</span>
                  </a>
                ))}
              </div>
            )}
          </div>
          <div className="flex shrink-0 gap-2">
            <button
              onClick={() => onAsk(`About my last workout (${name}, ${weekday(a.start_time)}): how did I execute it, and how does it fit my training?`)}
              className="inline-flex items-center gap-1.5 rounded-lg bg-sky-500/15 px-2.5 py-1.5 text-xs font-medium text-sky-200 ring-1 ring-sky-500/25 transition hover:bg-sky-500/25"
            >
              <MessageCircle size={13} /> Ask coach
            </button>
            <button
              onClick={() => review(!!rv)}
              disabled={reviewing}
              title={rv ? "Review it again with the latest data" : "Review it now"}
              className="inline-flex items-center gap-1.5 rounded-lg bg-white/[0.05] px-2.5 py-1.5 text-xs font-medium text-slate-300 ring-1 ring-white/10 transition hover:bg-white/10 disabled:opacity-50"
            >
              <RefreshCw size={13} /> {rv ? "Redo" : "Review"}
            </button>
          </div>
        </div>
      )}
      {error && <p className="mt-2 text-xs text-rose-400">{error}</p>}
    </Card>
  );
}
