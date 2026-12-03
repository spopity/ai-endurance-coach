import { useEffect, useRef, useState } from "react";
import ReactMarkdown from "react-markdown";
import remarkGfm from "remark-gfm";
import { Asterisk, Bot, Check, Cloud, Cpu, Loader2, MessageSquarePlus, SendHorizontal, Sparkles, Square, User, X } from "lucide-react";
import { api, cancelChat, ChatGoneError, resumeChat, streamChat } from "../api";
import type { ChatEvent } from "../api";
import type { ChatMessage, ChatModel, SessionProposal } from "../types";
import { AGENT_META } from "../lib/colors";

const STORAGE_KEY = "ai-coach-chat-v1";
// v2: Claude became the default, so an earlier saved choice (always "gemini" then) is not carried over.
const MODEL_KEY = "ai-coach-model-v2";
// The answer being written (server job id + the next event number): kept until it is in, so a
// dropped connection - a phone's screen turning off, a reload - picks it up instead of failing.
const PENDING_KEY = "ai-coach-chat-pending-v1";
const RECONNECTING = "Connection lost - the coach keeps working on your answer. Picking it up...";
// Matches the server's history window (core/history.py) - older turns are kept for display only.
const HISTORY_SENT = 6;

const AGENT_OPTIONS = [
  { value: "", label: "Auto (supervisor)" },
  { value: "ai_coach", label: "AI Coach" },
  { value: "athlete_twin", label: "Athlete Twin" },
  { value: "racing_strategy", label: "Racing Strategy" },
  { value: "injury_prevention", label: "Injury & Recovery" },
  { value: "kom", label: "KOM Agent" },
];

const SUGGESTIONS = [
  "What should I do for training tomorrow?",
  "Am I recovered enough for intervals?",
  "Where will my CTL be after 4 weeks at 350 TSS/week?",
  "How did my last ride go?",
];

const MODEL_BADGE = {
  local: { label: "Local", icon: Cpu, className: "bg-emerald-500/10 text-emerald-300" },
  gemini: { label: "Gemini", icon: Cloud, className: "bg-sky-500/10 text-sky-300" },
  claude: { label: "Claude", icon: Asterisk, className: "bg-orange-500/10 text-orange-300" },
} as const;

const MODEL_OPTIONS: { value: ChatModel; label: string; title: string }[] = [
  { value: "claude", label: "Claude", title: "Coach, Twin, Racing and History use Claude on your subscription and can save next-session changes and availability. Gemini steps in if Claude fails." },
  { value: "gemini", label: "Gemini", title: "Coach, Twin, Racing and History use Gemini and can save next-session changes and availability." },
  { value: "local", label: "Local", title: "Answers come from the local model on your GPU - free, but less thorough." },
];

function loadModel(): ChatModel {
  try {
    const saved = localStorage.getItem(MODEL_KEY);
    return saved === "gemini" || saved === "claude" || saved === "local" ? saved : "claude";
  } catch {
    return "claude";
  }
}

type Pending = { job: string; after: number };

function loadPending(): Pending | null {
  try {
    const p = JSON.parse(localStorage.getItem(PENDING_KEY) ?? "null");
    return p && typeof p.job === "string" ? p : null;
  } catch {
    return null;
  }
}

function savePending(p: Pending | null) {
  try {
    if (p) localStorage.setItem(PENDING_KEY, JSON.stringify(p));
    else localStorage.removeItem(PENDING_KEY);
  } catch {
    /* storage unavailable - a reload then can't pick the answer up, a screen-off still can */
  }
}

/** A new job id for the server (core/chat_jobs.py) - made here, so the page knows which answer to
 * pick up even if the connection drops before the first reply (getRandomValues works over plain
 * http too, unlike randomUUID). */
function newJobId(): string {
  return Array.from(crypto.getRandomValues(new Uint8Array(12)), (b) => b.toString(16).padStart(2, "0")).join("");
}

/** Resolves once the page is visible and online again, after `ms` - or right away when the screen
 * comes back on, the network returns, or the athlete presses Stop ("chat-stop"). */
function reconnectWhenVisible(ms: number): Promise<void> {
  return new Promise((resolve) => {
    const events: [EventTarget, string][] = [[document, "visibilitychange"], [window, "online"], [window, "focus"], [window, "chat-stop"]];
    const finish = () => {
      window.clearTimeout(timer);
      events.forEach(([t, name]) => t.removeEventListener(name, wake));
      resolve();
    };
    const ready = () => document.visibilityState === "visible" && navigator.onLine !== false;
    const wake = (e?: Event) => {
      if (e?.type === "chat-stop" || ready()) finish();
    };
    const timer = window.setTimeout(() => (ready() ? finish() : undefined), ms);
    events.forEach(([t, name]) => t.addEventListener(name, wake));
  });
}

function load(): ChatMessage[] {
  try {
    return JSON.parse(localStorage.getItem(STORAGE_KEY) ?? "[]");
  } catch {
    return [];
  }
}

export function ChatPanel({
  ask,
  mobile = false,
  onAnswer,
  onPlanChanged,
}: {
  ask: { text: string; id: number } | null;
  mobile?: boolean;
  /** Called when an answer arrives (the phone layout shows an unread dot). */
  onAnswer?: () => void;
  /** Called after a proposed next-session change is applied (the dashboard reloads it). */
  onPlanChanged?: () => void;
}) {
  const [messages, setMessages] = useState<ChatMessage[]>(load);
  const [input, setInput] = useState("");
  const [agent, setAgent] = useState("");
  const [model, setModel] = useState<ChatModel>(loadModel);
  const [busy, setBusy] = useState(false);
  const [status, setStatus] = useState<string[]>([]);
  const abortRef = useRef<AbortController | null>(null);
  const pendingRef = useRef<Pending | null>(loadPending());
  const stoppedRef = useRef(false);
  const endRef = useRef<HTMLDivElement>(null);
  const lastAsk = useRef<number | null>(null);

  useEffect(() => {
    try {
      localStorage.setItem(STORAGE_KEY, JSON.stringify(messages.slice(-50)));
    } catch {
      /* storage unavailable - chat still works for this session */
    }
  }, [messages]);

  useEffect(() => {
    try {
      localStorage.setItem(MODEL_KEY, model);
    } catch {
      /* storage unavailable - setting lasts for this session */
    }
  }, [model]);

  useEffect(() => {
    endRef.current?.scrollIntoView({ behavior: "smooth", block: "end" });
  }, [messages, status]);

  useEffect(() => {
    if (ask && ask.id !== lastAsk.current && !busy) {
      lastAsk.current = ask.id;
      void send(ask.text);
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [ask]);

  const gotFinal = useRef(false);

  function handle(e: ChatEvent) {
    if (e.job !== undefined && e.i !== undefined) {
      pendingRef.current = { job: e.job, after: e.i + 1 };
      savePending(pendingRef.current);
    }
    if (e.type === "status" || e.type === "route") {
      setStatus((s) => (s[s.length - 1] === e.content ? s : [...s.slice(-3), e.content]));
    } else if (e.type === "final") {
      gotFinal.current = true;
      onAnswer?.();
      setMessages((m) => (e.job && m.some((x) => x.role === "assistant" && x.job === e.job) ? m
        : [...m, { role: "assistant", content: e.content, agent: e.agent, model: e.model, error: e.agent === "error", job: e.job }]));
    } else if (e.type === "proposal") {
      // Attach to the answer that proposed it; the athlete applies or discards it there.
      setMessages((m) => {
        const at = e.job ? m.findIndex((x) => x.role === "assistant" && x.job === e.job) : m.length - 1;
        return m.map((msg, i) => (i === at && msg.role === "assistant" ? { ...msg, proposal: e.proposal } : msg));
      });
    } else if (e.type === "end") {
      pendingRef.current = null;
      savePending(null);
    }
  }

  /** Streams one answer to its end. A dropped connection is not an error: the server keeps
   * writing the answer (core/chat_jobs.py), so once the page is visible and online again the rest
   * is fetched from where it stopped - like Telegram, the answer is there when you look again. */
  async function run(first: ((signal: AbortSignal) => Promise<void>) | null) {
    setBusy(true);
    stoppedRef.current = false;
    gotFinal.current = false;
    let failedAlready = false;
    const failed = (content: string) => {
      failedAlready = true;
      setMessages((m) => [...m, { role: "assistant", agent: "error", error: true, content }]);
    };
    try {
      for (let attempt = 0; ; attempt += 1) {
        const controller = new AbortController();
        abortRef.current = controller;
        try {
          const p = pendingRef.current;
          if (first && attempt === 0) await first(controller.signal);
          else if (p) await resumeChat(p.job, p.after, handle, controller.signal);
          if (!pendingRef.current) break;            // the answer is in ("end")
        } catch (err) {
          if (stoppedRef.current) break;
          if (err instanceof ChatGoneError || !pendingRef.current) {
            failed(err instanceof ChatGoneError ? err.message : `Something went wrong: ${(err as Error).message}`);
            break;
          }
        }
        if (stoppedRef.current) break;
        setStatus([RECONNECTING]);
        await reconnectWhenVisible(Math.min(15000, 1000 * 2 ** Math.min(attempt, 4)));
        if (stoppedRef.current) break;
      }
    } finally {
      if (stoppedRef.current) {
        if (pendingRef.current) void cancelChat(pendingRef.current.job);
        failed("Stopped.");
      } else if (!gotFinal.current && !failedAlready) {
        failed("No answer came back - please try again.");
      }
      pendingRef.current = null;
      savePending(null);
      setBusy(false);
      setStatus([]);
      abortRef.current = null;
    }
  }

  function stop() {
    stoppedRef.current = true;
    abortRef.current?.abort();
    window.dispatchEvent(new Event("chat-stop"));
  }

  // An answer that was still being written when the page was closed or reloaded: pick it up.
  useEffect(() => {
    if (pendingRef.current && !busy) {
      setStatus(["Picking up the answer you were waiting for..."]);
      void run(null);
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  async function send(text: string) {
    const question = text.trim();
    if (!question || busy) return;
    const history = messages.slice(-HISTORY_SENT);
    setMessages((m) => [...m, { role: "user", content: question }]);
    setInput("");
    setStatus(["Supervisor is routing your question..."]);
    pendingRef.current = { job: newJobId(), after: 0 };
    savePending(pendingRef.current);
    const job = pendingRef.current.job;
    await run((signal) => streamChat(question, history, agent || null, model, handle, signal, job));
  }

  async function resolve(index: number, p: SessionProposal, action: "apply" | "discard") {
    const update = (patch: Partial<SessionProposal>) =>
      setMessages((m) => m.map((msg, i) => (i === index && msg.proposal ? { ...msg, proposal: { ...msg.proposal, ...patch } } : msg)));
    try {
      await api.resolveProposal(p.id, action);
      update({ status: action === "apply" ? "applied" : "discarded", note: undefined });
      if (action === "apply") onPlanChanged?.();
    } catch (err) {
      update({ status: "failed", note: (err as Error).message });
    }
  }

  return (
    <aside className={`flex h-full flex-col bg-ink-900/70 backdrop-blur-xl ${mobile ? "bg-ink-950" : "border-l border-white/[0.06]"}`}>
      <header className={`flex items-center justify-between gap-2 border-b border-white/[0.06] px-4 pb-3 ${mobile ? "pt-[max(0.75rem,env(safe-area-inset-top))]" : "pt-3"}`}>
        <div className="flex items-center gap-2">
          <div className="rounded-xl bg-gradient-to-br from-sky-500 to-violet-500 p-1.5 shadow-lg shadow-sky-900/40">
            <Sparkles size={16} className="text-white" />
          </div>
          <div>
            <h2 className="text-sm font-semibold text-white">Coach chat</h2>
            <p className="text-[11px] text-slate-500">Remembers the last {HISTORY_SENT / 2} exchanges</p>
          </div>
        </div>
        <button
          onClick={() => !busy && setMessages([])}
          title="New conversation"
          className="rounded-lg p-2 text-slate-400 transition hover:bg-white/5 hover:text-white disabled:opacity-40"
          disabled={busy || messages.length === 0}
        >
          <MessageSquarePlus size={17} />
        </button>
      </header>

      <div className="flex-1 space-y-4 overflow-y-auto px-4 py-4">
        {messages.length === 0 && (
          <div className="mt-6 text-center">
            <p className="text-sm text-slate-300">Ask your coaching team anything.</p>
            <p className="mt-1 text-xs text-slate-500">The supervisor picks the right specialist.</p>
            <div className="mt-5 space-y-2">
              {SUGGESTIONS.map((s) => (
                <button key={s} onClick={() => send(s)}
                  className="block w-full rounded-xl border border-white/[0.06] bg-white/[0.02] px-3 py-2 text-left text-xs text-slate-300 transition hover:border-sky-500/30 hover:bg-sky-500/5">
                  {s}
                </button>
              ))}
            </div>
          </div>
        )}

        {messages.map((m, i) =>
          m.role === "user" ? (
            <div key={i} className="flex justify-end gap-2">
              <div className="max-w-[85%] break-words rounded-2xl rounded-tr-sm bg-gradient-to-br from-sky-600 to-blue-700 px-3.5 py-2 text-[13.5px] text-white shadow-lg shadow-blue-950/40">
                {m.content}
              </div>
              <div className="mt-1 rounded-full bg-white/5 p-1 text-slate-400"><User size={13} /></div>
            </div>
          ) : (
            <div key={i} className="flex gap-2">
              <div className="mt-1 h-fit rounded-full p-1" style={{ background: `${AGENT_META[m.agent ?? "ai_coach"]?.color ?? "#64748b"}22`, color: AGENT_META[m.agent ?? "ai_coach"]?.color }}>
                <Bot size={13} />
              </div>
              <div className="min-w-0 max-w-[92%]">
                {m.agent && AGENT_META[m.agent] && (
                  <div className="mb-1 flex items-center gap-1.5 text-[11px] font-semibold" style={{ color: AGENT_META[m.agent].color }}>
                    {AGENT_META[m.agent].label}
                    {m.model && m.model !== "none" && <ModelBadge model={m.model} />}
                  </div>
                )}
                <div className={`prose-chat rounded-2xl rounded-tl-sm border px-3.5 py-2 ${m.error ? "border-red-500/20 bg-red-500/5" : "border-white/[0.06] bg-white/[0.03]"}`}>
                  <ReactMarkdown remarkPlugins={[remarkGfm]}>{m.content}</ReactMarkdown>
                </div>
                {m.proposal && <ProposalCard proposal={m.proposal} onResolve={(action) => resolve(i, m.proposal!, action)} />}
              </div>
            </div>
          ),
        )}

        {busy && (
          <div className="flex gap-2">
            <div className="mt-1 h-fit rounded-full bg-sky-500/15 p-1 text-sky-300"><Loader2 size={13} className="animate-spin" /></div>
            <div className="space-y-1 rounded-2xl rounded-tl-sm border border-white/[0.06] bg-white/[0.02] px-3.5 py-2">
              {status.map((s, i) => (
                <p key={i} className={`text-xs ${i === status.length - 1 ? "text-slate-200" : "text-slate-500"}`}>{s}</p>
              ))}
            </div>
          </div>
        )}
        <div ref={endRef} />
      </div>

      <footer className="border-t border-white/[0.06] p-3">
        <div className="mb-2 flex flex-wrap items-center gap-x-3 gap-y-1.5 text-[11px] text-slate-500">
          <label className="flex items-center gap-2">
            Route to
            <select value={agent} onChange={(e) => setAgent(e.target.value)}
              className="rounded-md border border-white/10 bg-ink-800 px-1.5 py-0.5 text-[11px] text-slate-200 outline-none focus:border-sky-500/50">
              {AGENT_OPTIONS.map((o) => <option key={o.value} value={o.value}>{o.label}</option>)}
            </select>
          </label>
          <label className="flex items-center gap-2" title={MODEL_OPTIONS.find((o) => o.value === model)?.title}>
            Model
            <select value={model} onChange={(e) => setModel(e.target.value as ChatModel)}
              className="rounded-md border border-white/10 bg-ink-800 px-1.5 py-0.5 text-[11px] text-slate-200 outline-none focus:border-sky-500/50">
              {MODEL_OPTIONS.map((o) => <option key={o.value} value={o.value}>{o.label}</option>)}
            </select>
          </label>
        </div>
        <div className="flex items-end gap-2 rounded-2xl border border-white/10 bg-ink-800/80 p-2 focus-within:border-sky-500/40">
          <textarea
            value={input}
            onChange={(e) => setInput(e.target.value)}
            onKeyDown={(e) => {
              if (e.key === "Enter" && !e.shiftKey) {
                e.preventDefault();
                void send(input);
              }
            }}
            rows={Math.min(5, Math.max(1, input.split("\n").length))}
            placeholder="Ask about training, recovery, races..."
            className={`max-h-32 flex-1 resize-none bg-transparent px-1.5 py-1 text-white placeholder:text-slate-500 focus:outline-none ${mobile ? "text-base" : "text-[13.5px]"}`}
          />
          {busy ? (
            <button onClick={stop} title="Stop"
              className="rounded-xl bg-white/10 p-2 text-slate-200 transition hover:bg-white/15">
              <Square size={16} />
            </button>
          ) : (
            <button onClick={() => send(input)} disabled={!input.trim()} title="Send (Enter)"
              className="rounded-xl bg-gradient-to-br from-sky-500 to-violet-500 p-2 text-white shadow-lg shadow-sky-900/40 transition hover:brightness-110 disabled:opacity-30">
              <SendHorizontal size={16} />
            </button>
          )}
        </div>
      </footer>
    </aside>
  );
}

function ProposalCard({ proposal: p, onResolve }: { proposal: SessionProposal; onResolve: (action: "apply" | "discard") => Promise<void> }) {
  const [working, setWorking] = useState(false);
  const run = (action: "apply" | "discard") => {
    setWorking(true);
    void onResolve(action).finally(() => setWorking(false));
  };
  return (
    <div className="mt-2 rounded-xl border border-violet-500/25 bg-violet-500/[0.07] px-3 py-2.5">
      <p className="text-[11px] font-semibold uppercase tracking-wide text-violet-300">Change next session?</p>
      <p className="mt-1 text-[13px] font-medium text-white">{p.session}</p>
      {p.why && <p className="mt-0.5 text-xs text-slate-400">{p.why}</p>}
      {p.status === "applied" ? (
        <p className="mt-2 flex items-center gap-1 text-xs text-emerald-300"><Check size={13} /> Applied - dashboard, briefing and Strava use it now.</p>
      ) : p.status === "discarded" ? (
        <p className="mt-2 flex items-center gap-1 text-xs text-slate-400"><X size={13} /> Discarded - next session unchanged.</p>
      ) : (
        <>
          {p.note && <p className="mt-2 text-xs text-rose-400">{p.note}</p>}
          <div className="mt-2 flex gap-2">
            <button onClick={() => run("apply")} disabled={working}
              className="inline-flex items-center gap-1.5 rounded-lg bg-violet-500/20 px-2.5 py-1 text-xs font-medium text-violet-100 ring-1 ring-violet-500/30 transition hover:bg-violet-500/30 disabled:opacity-40">
              {working ? <Loader2 size={13} className="animate-spin" /> : <Check size={13} />} Apply
            </button>
            <button onClick={() => run("discard")} disabled={working}
              className="inline-flex items-center gap-1.5 rounded-lg bg-white/[0.05] px-2.5 py-1 text-xs font-medium text-slate-300 ring-1 ring-white/10 transition hover:bg-white/10 disabled:opacity-40">
              <X size={13} /> Discard
            </button>
          </div>
        </>
      )}
    </div>
  );
}

function ModelBadge({ model }: { model: keyof typeof MODEL_BADGE }) {
  const { label, icon: Icon, className } = MODEL_BADGE[model];
  return (
    <span className={`inline-flex items-center gap-1 rounded px-1.5 py-px text-[10px] font-medium ${className}`}>
      <Icon size={10} />
      {label}
    </span>
  );
}
