import { useEffect, useState } from "react";
import { Bike, Footprints, Link2, Wrench } from "lucide-react";
import { api } from "../api";
import type { GearItem, GearPart, GearStatus } from "../types";
import { timeAgo } from "../lib/format";
import { Card, Skeleton } from "./Card";

// Gear from the gear set on each Strava activity (core/gear.py): running shoes by Strava's total,
// chain and tyres by the distance since their last change. "Replaced" / "Checked" record a change.

const LEVEL = {
  ok: { bar: "bg-emerald-400/70", text: "text-emerald-300", label: "OK" },
  due: { bar: "bg-amber-400/80", text: "text-amber-300", label: "Due" },
  over: { bar: "bg-rose-500/80", text: "text-rose-300", label: "Overdue" },
} as const;

const PART_LABEL = { shoes: "Shoes", chain: "Chain", tyres: "Tyres" } as const;

const today = () => new Date().toLocaleDateString("sv-SE"); // YYYY-MM-DD, local

function fmtDate(iso: string | null) {
  if (!iso) return "";
  const [y, m, d] = iso.slice(0, 10).split("-");
  return `${d}.${m}.${y}`;
}

function Bar({ p }: { p: GearPart }) {
  const pct = Math.min(100, (p.km / p.max) * 100);
  const mark = (p.limit / p.max) * 100;
  return (
    <div className="relative mt-1.5 h-2 rounded-full bg-white/[0.06]">
      <div className={`h-2 rounded-full ${LEVEL[p.level].bar}`} style={{ width: `${Math.max(pct, 1.5)}%` }} />
      <div className="absolute top-[-3px] h-[14px] w-px bg-white/40" style={{ left: `${mark}%` }} title={`${p.limit} km`} />
    </div>
  );
}

function PartRow({ item, p, onRecord, busy }: {
  item: GearItem;
  p: GearPart;
  onRecord: (part: "chain" | "tyres", day: string, note: "replaced" | "checked") => void;
  busy: boolean;
}) {
  const [day, setDay] = useState(today());
  const [open, setOpen] = useState(false);
  const part = p.part as "chain" | "tyres";
  const since = p.since ? `since ${fmtDate(p.since)}${p.note && p.note !== "replaced" ? ` (${p.note})` : ""}` : "";
  return (
    <div className="rounded-xl bg-white/[0.02] p-2.5 ring-1 ring-white/[0.05]">
      <div className="flex items-baseline justify-between gap-2 text-sm">
        <span className="font-medium text-slate-200">{PART_LABEL[p.part]}</span>
        <span className={`text-xs font-medium ${LEVEL[p.level].text}`}>{LEVEL[p.level].label}</span>
      </div>
      <div className="mt-0.5 flex items-baseline justify-between gap-2 text-xs text-slate-400">
        <span>
          <span className="text-base font-semibold tabular-nums text-white">{p.km}</span> km
          {p.outdoor_only ? " outdoors" : ""} {since}
        </span>
        <span className="tabular-nums">{p.part === "shoes" ? `${p.limit}–${p.max} km` : `check at ${p.limit} km`}</span>
      </div>
      <Bar p={p} />
      {p.part === "shoes" ? (
        p.level !== "ok" && (
          <p className="mt-2 text-[11px] text-slate-500">
            New pair? Add it in Strava and set it on your runs; retire these there and they drop off here.
          </p>
        )
      ) : !open ? (
        <button onClick={() => setOpen(true)} disabled={busy}
          className="mt-2 flex items-center gap-1.5 rounded-lg bg-white/[0.06] px-2.5 py-1 text-xs font-medium text-slate-200 ring-1 ring-white/10 transition hover:bg-white/10 disabled:opacity-50">
          <Wrench size={13} /> Record a change
        </button>
      ) : (
        <div className="mt-2 flex flex-wrap items-center gap-2">
          <input type="date" value={day} max={today()} onChange={(e) => setDay(e.target.value)}
            className="rounded-lg bg-ink-950/60 px-2 py-1 text-xs text-slate-200 ring-1 ring-white/10 [color-scheme:dark]" />
          <button disabled={busy || !day}
            onClick={() => { if (confirm(`${PART_LABEL[p.part]} replaced on ${item.name}, ${fmtDate(day)}? The count starts again.`)) { onRecord(part, day, "replaced"); setOpen(false); } }}
            className="rounded-lg bg-sky-500/20 px-2.5 py-1 text-xs font-medium text-sky-200 ring-1 ring-sky-400/30 transition hover:bg-sky-500/30 disabled:opacity-50">
            Replaced
          </button>
          {part === "chain" && (
            <button disabled={busy || !day}
              onClick={() => { if (confirm(`Chain checked on ${item.name}, ${fmtDate(day)} - still fine? The count starts again.`)) { onRecord(part, day, "checked"); setOpen(false); } }}
              className="rounded-lg bg-white/[0.06] px-2.5 py-1 text-xs font-medium text-slate-200 ring-1 ring-white/10 transition hover:bg-white/10 disabled:opacity-50">
              Checked, still fine
            </button>
          )}
          <button onClick={() => setOpen(false)} className="px-1 text-xs text-slate-500 hover:text-slate-300">Cancel</button>
        </div>
      )}
    </div>
  );
}

function GearCard({ item, onRecord, busy }: {
  item: GearItem;
  onRecord: (id: string, part: "chain" | "tyres", day: string, note: "replaced" | "checked") => void;
  busy: boolean;
}) {
  const linked = item.name.includes(" (+ ");
  const Icon = item.kind === "bike" ? Bike : Footprints;
  return (
    <Card
      title={<span className="normal-case tracking-normal text-slate-100">{item.name}</span>}
      icon={<Icon size={15} className={item.kind === "bike" ? "text-sky-300" : "text-pink-300"} />}
      action={<span className="text-xs text-slate-500">{item.total_km.toLocaleString()} km in all{item.last_used ? ` · last used ${fmtDate(item.last_used)}` : ""}</span>}
    >
      {linked && (
        <p className="-mt-1 mb-2 flex items-center gap-1 text-[11px] text-slate-500">
          <Link2 size={12} /> Two Strava entries, one bike: counted together
        </p>
      )}
      <div className="grid gap-2 sm:grid-cols-2">
        {item.items.map((p) => (
          <PartRow key={p.part} item={item} p={p} busy={busy} onRecord={(part, day, note) => onRecord(item.id, part, day, note)} />
        ))}
      </div>
    </Card>
  );
}

export function GearPage({ refreshKey }: { refreshKey: number }) {
  const [data, setData] = useState<GearStatus | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);

  useEffect(() => {
    api.gear().then((d) => { setData(d); setError(null); }).catch((e) => setError(String(e)));
  }, [refreshKey]);

  async function record(id: string, part: "chain" | "tyres", day: string, note: "replaced" | "checked") {
    setBusy(true);
    try {
      setData(await api.recordGear(id, part, day, note));
      setError(null);
    } catch (e) {
      setError((e as Error).message);
    } finally {
      setBusy(false);
    }
  }

  if (error && !data) return <p className="text-sm text-rose-300">Gear couldn't be loaded: {error}</p>;
  if (!data) return <Skeleton className="h-64" />;
  const shoes = data.items.filter((g) => g.kind === "shoe");
  const bikes = data.items.filter((g) => g.kind === "bike");
  return (
    <div className="mx-auto max-w-[1200px] space-y-3 lg:space-y-4">
      <div className="flex flex-wrap items-baseline justify-between gap-2 px-1">
        <h2 className="text-lg font-semibold text-white">Gear</h2>
        <p className="text-xs text-slate-500">
          From the gear on your Strava activities · synced {timeAgo(data.synced)} · chain counts every ride (trainer too), tyres only outdoor rides
        </p>
      </div>
      {error && <p className="rounded-xl border border-rose-500/20 bg-rose-500/10 p-2.5 text-sm text-rose-200">{error}</p>}
      {shoes.length > 0 && (
        <div className="grid gap-3 lg:grid-cols-2 lg:gap-4">
          {shoes.map((g) => <GearCard key={g.id} item={g} onRecord={record} busy={busy} />)}
        </div>
      )}
      <div className="grid gap-3 lg:grid-cols-2 lg:gap-4">
        {bikes.map((g) => <GearCard key={g.id} item={g} onRecord={record} busy={busy} />)}
      </div>
      {!data.items.length && <p className="text-sm text-slate-500">No gear in use on Strava yet.</p>}
    </div>
  );
}
