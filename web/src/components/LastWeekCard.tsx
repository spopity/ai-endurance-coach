import { useEffect, useState } from "react";
import { Bike, Dumbbell, Footprints, History, Plus } from "lucide-react";
import { api } from "../api";
import type { LastWeek, PastGrade, PastSession, WeekSport } from "../types";
import { Card, Skeleton } from "./Card";

const SPORT: Record<WeekSport, typeof Bike> = { ride: Bike, run: Footprints, gym: Dumbbell };

/** The colour of each grade (core/last_week.py). */
const GRADE: Record<PastGrade, { label: string; box: string; chip: string; dot: string; hint: string }> = {
  done: { label: "Done", box: "border-emerald-400/40 bg-emerald-500/[0.08]", chip: "bg-emerald-500/20 text-emerald-200", dot: "bg-emerald-400", hint: "80-130% of the plan" },
  more: { label: "More", box: "border-sky-400/40 bg-sky-500/[0.08]", chip: "bg-sky-500/20 text-sky-200", dot: "bg-sky-400", hint: "over 130% of the plan" },
  partial: { label: "Partly", box: "border-amber-400/40 bg-amber-500/[0.08]", chip: "bg-amber-500/20 text-amber-200", dot: "bg-amber-400", hint: "50-79% of the plan" },
  short: { label: "Short", box: "border-orange-400/40 bg-orange-500/[0.08]", chip: "bg-orange-500/20 text-orange-200", dot: "bg-orange-400", hint: "under half of the plan" },
  easier: { label: "Easier", box: "border-violet-400/40 bg-violet-500/[0.08]", chip: "bg-violet-500/20 text-violet-200", dot: "bg-violet-400", hint: "an easy session instead of the hard one" },
  pending: { label: "To do", box: "border-slate-400/40 bg-white/[0.03]", chip: "bg-slate-500/25 text-slate-300", dot: "bg-slate-400", hint: "later today" },
  skipped: { label: "Skipped", box: "border-red-400/40 bg-red-500/[0.08]", chip: "bg-red-500/20 text-red-200", dot: "bg-red-400", hint: "nothing of that sport done" },
};
const ORDER: PastGrade[] = ["done", "more", "partial", "easier", "short", "skipped", "pending"];

function dayLabel(iso: string) {
  const d = new Date(iso + "T00:00:00");
  return `${d.getDate()}.${d.getMonth() + 1}.`;
}

function how(s: PastSession) {
  if (s.how === "intervals") return "Intervals.icu compliance";
  if (s.how === "kind" || s.how === "sport") return s.planned_min ? "minutes vs plan" : "session done";
  return "";
}

function Session({ s }: { s: PastSession }) {
  const g = GRADE[s.grade];
  const Icon = SPORT[s.sport] ?? Bike;
  const mins = s.done.reduce((a, x) => a + (x.minutes ?? 0), 0);
  const plan = s.planned_min ? (s.planned_min[0] === s.planned_min[1] ? `${s.planned_min[0]}` : `${s.planned_min[0]}-${s.planned_min[1]}`) : null;
  return (
    <li className={`rounded-lg border-l-2 px-2 py-1.5 text-xs leading-snug ${g.box}`} title={s.detail}>
      <div className="flex items-start gap-1.5 font-medium text-slate-200">
        <Icon size={13} className="mt-px shrink-0 text-slate-400" />
        <span>{s.title}</span>
      </div>
      <span className={`mt-1 inline-block rounded px-1.5 py-px text-[10px] font-semibold ${g.chip}`} title={`${g.hint}${how(s) ? ` · ${how(s)}` : ""}`}>
        {g.label}
        {s.pct != null && s.grade !== "skipped" ? ` ${Math.round(s.pct)}%` : ""}
      </span>
      <p className="mt-0.5 text-[11px] text-slate-400">
        {s.done.length ? `${mins} min` : s.grade === "pending" ? "Not done yet" : "Not done"}
        {plan ? ` of ${plan} min` : ""}
        {s.done.length === 1 && s.done[0].as && s.done[0].as !== s.title ? ` · done as ${s.done[0].as.toLowerCase()}` : ""}
      </p>
    </li>
  );
}

/** The last 7 days: each planned session against what was done (core/last_week.py). Today joins
 * (as the last day) once something was done today. */
export function LastWeekCard({ refreshKey }: { refreshKey: number }) {
  const [data, setData] = useState<LastWeek | null>(null);
  const [failed, setFailed] = useState(false);

  useEffect(() => {
    api.lastWeek().then(setData).catch(() => setFailed(true));
  }, [refreshKey]);

  return (
    <Card
      title="Last 7 days"
      icon={<History size={15} className="text-orange-400" />}
      action={
        data && data.planned > 0 && (
          <span className="text-[11px] text-slate-500">
            {data.done} of {data.planned} planned sessions done
            {ORDER.filter((k) => k !== "done" && k !== "more" && data.counts[k]).map((k) => ` · ${data.counts[k]} ${GRADE[k].label.toLowerCase()}${k === "pending" ? " today" : ""}`).join("")}
            {data.extra ? ` · ${data.extra} extra` : ""}
          </span>
        )
      }
    >
      {failed ? (
        <p className="text-sm text-slate-500">The last 7 days couldn't be loaded.</p>
      ) : !data ? (
        <Skeleton className="h-40" />
      ) : (
        <>
          <div className="grid grid-cols-1 gap-2 sm:grid-cols-2 lg:grid-cols-4 xl:grid-cols-7">
            {data.days.map((d) => (
              <div
                key={d.date}
                className={`rounded-xl border p-2.5 ${
                  d.today ? "border-orange-400/30 bg-orange-500/[0.06]" : "border-white/[0.05] bg-white/[0.02]"
                } ${d.off ? "opacity-50" : ""}`}
              >
                <div className="mb-1.5 flex items-baseline justify-between gap-2">
                  <span className="text-xs font-semibold text-slate-200">
                    {d.today ? "Today" : d.weekday} <span className="font-normal text-slate-500">{dayLabel(d.date)}</span>
                  </span>
                  {d.minutes_done > 0 && <span className="text-[10px] text-slate-500">{d.minutes_done} min</span>}
                </div>
                {d.off ? (
                  <p className="text-xs text-slate-500">No training ({d.status})</p>
                ) : d.sessions.length ? (
                  <ul className="space-y-1.5">
                    {d.sessions.map((s, j) => <Session key={j} s={s} />)}
                  </ul>
                ) : (
                  <p className="text-xs text-slate-500">{d.source ? "Rest" : "No plan on record"}</p>
                )}
                {d.extra.length > 0 && (
                  <ul className="mt-1.5 space-y-1">
                    {d.extra.map((a, j) => {
                      const Icon = (a.sport && SPORT[a.sport]) || Plus;
                      return (
                        <li key={j} className="flex items-center gap-1.5 rounded-lg border border-dashed border-slate-500/30 px-2 py-1 text-[11px] text-slate-300" title={a.name ?? ""}>
                          <Icon size={12} className="shrink-0 text-slate-400" />
                          <span className="truncate">{a.as ?? a.name}</span>
                          <span className="ml-auto shrink-0 text-slate-500">{a.minutes} min · extra</span>
                        </li>
                      );
                    })}
                  </ul>
                )}
              </div>
            ))}
          </div>
          <div className="mt-2 flex flex-wrap gap-x-3 gap-y-1 text-[10px] text-slate-500">
            {ORDER.map((k) => (
              <span key={k} className="flex items-center gap-1" title={GRADE[k].hint}>
                <span className={`inline-block h-2 w-2 rounded-sm ${GRADE[k].dot}`} />
                {GRADE[k].label} <span className="text-slate-600">({GRADE[k].hint})</span>
              </span>
            ))}
            <span className="flex items-center gap-1">
              <span className="inline-block h-2 w-2 rounded-sm border border-dashed border-slate-500/60" />
              Extra (not in the plan)
            </span>
          </div>
        </>
      )}
    </Card>
  );
}
