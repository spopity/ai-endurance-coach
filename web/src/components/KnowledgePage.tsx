import { useEffect, useMemo, useState } from "react";
import { BookOpen, ChevronDown, Search } from "lucide-react";
import type { EChartsOption } from "echarts";
import { api } from "../api";
import type { Knowledge, KnowledgeStatus, KnowledgeTopic } from "../types";
import { timeAgo } from "../lib/format";
import { C } from "../lib/colors";
import { Card, Skeleton } from "./Card";
import { Chart } from "./Chart";

// The technical ideas the coach trains with (core/knowledge.py): what each is, what professional
// coaches look at in it, how to read it - with your own number and trend. #knowledge/<topic>
// (e.g. from a number on the Last workout card) opens that topic.

const STATUS: Record<KnowledgeStatus, { dot: string; text: string }> = {
  good: { dot: "bg-emerald-400", text: "text-emerald-300" },
  ok: { dot: "bg-sky-400", text: "text-sky-300" },
  watch: { dot: "bg-amber-400", text: "text-amber-300" },
};

const topicFromHash = () => decodeURIComponent(window.location.hash.split("/")[1] ?? "");

function Spark({ trend, label }: { trend: [string, number][]; label?: string }) {
  const option: EChartsOption = {
    grid: { left: 4, right: 4, top: 6, bottom: 4 },
    xAxis: { type: "time", show: false },
    yAxis: { type: "value", show: false, scale: true },
    tooltip: {
      trigger: "axis",
      formatter: (p: unknown) => {
        const [x] = p as { value: [string, number] }[];
        const [y, m, d] = x.value[0].slice(0, 10).split("-");
        return `${d}.${m}.${y}<br/><b>${x.value[1]}</b>${label ? ` · ${label}` : ""}`;
      },
    },
    series: [{
      type: "line", data: trend, showSymbol: trend.length < 16, symbolSize: 4, smooth: true,
      lineStyle: { width: 1.6, color: C.ctl }, itemStyle: { color: C.ctl },
      areaStyle: { color: "rgba(56,189,248,0.08)" },
    }],
  };
  return <Chart option={option} height={64} />;
}

function TopicCard({ t, open, onToggle, highlight }: {
  t: KnowledgeTopic; open: boolean; onToggle: () => void; highlight: boolean;
}) {
  const y = t.yours;
  const st = y?.status ? STATUS[y.status] : null;
  return (
    <div id={`topic-${t.id}`}
      className={`scroll-mt-20 rounded-xl bg-white/[0.02] p-3 ring-1 transition ${
        highlight ? "ring-sky-400/50" : "ring-white/[0.06]"}`}>
      <h3 className="text-sm font-semibold text-slate-100">{t.title}</h3>
      {y ? (
        <>
          <div className="mt-1.5 flex items-baseline gap-2">
            {st && <span className={`h-2 w-2 shrink-0 translate-y-[-2px] rounded-full ${st.dot}`} />}
            <span className="text-lg font-semibold tabular-nums text-white">{y.value}</span>
          </div>
          {y.sub && <p className="mt-0.5 text-xs text-slate-400">{y.sub}</p>}
          {y.verdict && <p className={`mt-1 text-xs ${st ? st.text : "text-slate-300"}`}>{y.verdict}</p>}
          {y.trend && y.trend.length >= 3 && (
            <div className="mt-2">
              <Spark trend={y.trend} label={y.trend_label} />
              {y.trend_label && <p className="text-[10px] uppercase tracking-wider text-slate-500">{y.trend_label}</p>}
            </div>
          )}
        </>
      ) : (
        <p className="mt-1.5 text-xs text-slate-500">Not enough data for your number yet.</p>
      )}
      <button onClick={onToggle}
        className="mt-2 flex items-center gap-1 text-xs font-medium text-sky-300 transition hover:text-sky-200">
        <ChevronDown size={13} className={`transition ${open ? "rotate-180" : ""}`} />
        {open ? "Less" : "What it means"}
      </button>
      {open && (
        <dl className="mt-2 space-y-2 text-xs leading-relaxed">
          <div><dt className="font-semibold text-slate-300">What it is</dt><dd className="text-slate-400">{t.what}</dd></div>
          <div><dt className="font-semibold text-slate-300">What the pros look at</dt><dd className="text-slate-400">{t.pros}</dd></div>
          <div><dt className="font-semibold text-slate-300">How to read it</dt><dd className="text-slate-400">{t.read}</dd></div>
        </dl>
      )}
    </div>
  );
}

export function KnowledgePage({ refreshKey }: { refreshKey: number }) {
  const [data, setData] = useState<Knowledge | null>(null);
  const [failed, setFailed] = useState(false);
  const [q, setQ] = useState("");
  const [open, setOpen] = useState<Set<string>>(() => new Set(topicFromHash() ? [topicFromHash()] : []));
  const [focus, setFocus] = useState(topicFromHash());

  useEffect(() => {
    api.knowledge().then((k) => { setData(k); setFailed(false); }).catch(() => setFailed(true));
  }, [refreshKey]);

  // #knowledge/<topic>: open it and scroll to it (again when the hash changes while here).
  useEffect(() => {
    const go = () => {
      const id = topicFromHash();
      setFocus(id);
      if (id) setOpen((o) => new Set(o).add(id));
    };
    window.addEventListener("hashchange", go);
    return () => window.removeEventListener("hashchange", go);
  }, []);
  useEffect(() => {
    if (data && focus) document.getElementById(`topic-${focus}`)?.scrollIntoView({ behavior: "smooth", block: "start" });
  }, [data, focus]);

  const shown = useMemo(() => {
    const s = q.trim().toLowerCase();
    return (data?.topics ?? []).filter((t) => !s || [t.title, t.what, t.pros, t.read].some((x) => x.toLowerCase().includes(s)));
  }, [data, q]);

  const toggle = (id: string) => setOpen((o) => {
    const n = new Set(o);
    if (n.has(id)) n.delete(id); else n.add(id);
    return n;
  });

  return (
    <div className="mx-auto max-w-[1600px] space-y-3 lg:space-y-4">
      <Card title="Knowledge" icon={<BookOpen size={15} />}
        action={data && <span className="text-[11px] text-slate-500">Your numbers as of {timeAgo(data.generated)}</span>}>
        <p className="max-w-3xl text-sm leading-relaxed text-slate-300">
          Distance, speed and FTP say what you did. Coaches look at how your body answered: how much heart rate
          drifts, how much power is left after hours of work, how deep the hard efforts go, how training time splits
          between easy and hard, and how you recover. Each topic below says what it is, what the pros look at - and
          shows your own number and trend.
        </p>
        <div className="mt-3 flex items-center gap-2 rounded-lg bg-ink-950/60 px-2.5 py-1.5 ring-1 ring-white/10 sm:max-w-sm">
          <Search size={14} className="text-slate-500" />
          <input value={q} onChange={(e) => setQ(e.target.value)} placeholder="Search: drift, W', sweet spot..."
            className="w-full bg-transparent text-sm text-slate-200 placeholder:text-slate-600 focus:outline-none" />
        </div>
      </Card>

      {!data ? (
        failed ? <p className="text-sm text-slate-500">Could not load the Knowledge page.</p> : <Skeleton className="h-[400px]" />
      ) : (
        data.groups.map((g) => {
          const ts = shown.filter((t) => t.group === g.id);
          return ts.length ? (
            <Card key={g.id} title={g.title}>
              <div className="grid gap-3 md:grid-cols-2 xl:grid-cols-3">
                {ts.map((t) => (
                  <TopicCard key={t.id} t={t} open={open.has(t.id)} onToggle={() => toggle(t.id)} highlight={focus === t.id} />
                ))}
              </div>
            </Card>
          ) : null;
        })
      )}
      {data && !shown.length && <p className="text-sm text-slate-500">Nothing matches "{q}".</p>}
    </div>
  );
}
