import { useEffect, useState } from "react";
import { Bike, Footprints, Trophy } from "lucide-react";
import { api } from "../api";
import type { PersonalRecords, PrItem, PrRange } from "../types";
import { Card, Segmented, Skeleton } from "./Card";

const RANGES: { label: string; value: PrRange }[] = [
  { label: "7d", value: "7d" },
  { label: "1m", value: "1m" },
  { label: "6m", value: "6m" },
  { label: "12m", value: "12m" },
  { label: "All", value: "all" },
];

/** 1202 -> "20:02", 6914 -> "1:55:14". */
function clock(sec: number): string {
  const h = Math.floor(sec / 3600);
  const m = Math.floor((sec % 3600) / 60);
  const s = Math.round(sec % 60);
  const mm = h ? String(m).padStart(2, "0") : String(m);
  return `${h ? `${h}:` : ""}${mm}:${String(s).padStart(2, "0")}`;
}

function longDate(iso: string): string {
  return new Date(`${iso}T12:00:00`).toLocaleDateString(undefined, { day: "numeric", month: "short", year: "numeric" });
}

function Row({ item, unit, showTrophy }: { item: PrItem; unit: "W" | "time"; showTrophy: boolean }) {
  // The tooltip opens towards the inside of the card: left-aligned in the bike column, right in the run one.
  const side = unit === "W" ? "left-0" : "right-0";
  const value =
    item.value === null ? "–" : unit === "W" ? <>{item.value}<span className="ml-0.5 text-[11px] text-slate-500">W</span></> : clock(item.value);
  const inner = (
    <>
      <span className="text-xs text-slate-400">{item.label}</span>
      <span className="flex items-center gap-1 font-semibold tabular-nums text-slate-100">
        {showTrophy && item.all_time && <Trophy size={11} className="text-amber-400" aria-label="All-time best" />}
        {value}
      </span>
    </>
  );
  const a = item.activity;
  if (!a) return <div className="flex items-center justify-between rounded-md px-2 py-1">{inner}</div>;
  return (
    <a
      href={a.url}
      target="_blank"
      rel="noreferrer"
      className="group relative flex items-center justify-between rounded-md px-2 py-1 transition hover:bg-white/[0.06]"
    >
      {inner}
      {/* Hover: where the record was set. */}
      <span className={`pointer-events-none absolute bottom-full ${side} z-30 mb-1 hidden w-max max-w-[240px] rounded-lg bg-ink-950 px-2.5 py-1.5 text-[11px] leading-snug text-slate-200 shadow-xl ring-1 ring-white/10 group-hover:block`}>
        <span className="block truncate font-medium">{a.name}</span>
        <span className="text-slate-400">
          {longDate(a.date)}
          {item.all_time && " · all-time best"}
        </span>
      </span>
    </a>
  );
}

export function PersonalRecordsCard({ refreshKey }: { refreshKey: number }) {
  const [range, setRange] = useState<PrRange>("12m");
  const [data, setData] = useState<PersonalRecords | null>(null);
  const [failed, setFailed] = useState(false);

  useEffect(() => {
    setFailed(false);
    api.prs(range).then(setData).catch(() => setFailed(true));
  }, [range, refreshKey]);

  const current = data && data.range === range ? data : null;

  return (
    <Card
      title="Personal records"
      icon={<Trophy size={15} className="text-amber-400" />}
      action={<Segmented options={RANGES} value={range} onChange={setRange} />}
    >
      {failed ? (
        <p className="text-sm text-slate-500">Could not load the records.</p>
      ) : !current ? (
        <Skeleton className="h-[150px]" />
      ) : (
        <div className="grid grid-cols-2 gap-x-3">
          <div>
            <p className="mb-1 flex items-center gap-1.5 px-2 text-[11px] font-medium uppercase tracking-wider text-slate-500">
              <Bike size={12} className="text-violet-400" /> Peak power
            </p>
            {current.ride.map((it) => <Row key={it.key} item={it} unit="W" showTrophy={range !== "all"} />)}
          </div>
          <div>
            <p className="mb-1 flex items-center gap-1.5 px-2 text-[11px] font-medium uppercase tracking-wider text-slate-500">
              <Footprints size={12} className="text-emerald-400" /> Fastest run
            </p>
            {current.run.map((it) => <Row key={it.key} item={it} unit="time" showTrophy={range !== "all"} />)}
          </div>
        </div>
      )}
    </Card>
  );
}
