"""
Record a real day, replay it later (2026-12-08): the tests used made-up weeks, so the bugs the
athlete found came from real combinations nobody had written down. A recording keeps everything
the plan read at that moment - every database answer and the state files - so the same day can be
laid out again offline, with the clock frozen, after any change to the code.

    record(name, note)   ->  state/golden/<name>/   (meta.json, db.json, state/...)
    with replay(path):   ->  the database answers come from db.json, state/ is a temp copy of the
                             recorded one, the clock is frozen at the recorded moment, no network.

Recordings hold the athlete's own data, so they live in state/ (private, in the nightly backup,
never in git or the public copy). scripts/self_check.py records one by itself whenever it finds
a problem; `scripts/self_check.py --record NAME` records one on demand (a day worth keeping).

Matching is by the SQL text and its parameters. When the code later asks the database something
the recording doesn't have, replay raises ReplayMiss naming the query: the recording predates
that query (re-record a similar day, or add the answer to db.json by hand).
"""
import base64
import datetime as dt
import decimal
import json
import os
import shutil
import sys
import tempfile
from contextlib import contextmanager

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
STATE = os.path.join(ROOT, "state")
GOLDEN_DIR = os.path.join(STATE, "golden")
# State not needed to lay out a day, or secret: never copied into a recording.
SKIP = ("golden", "claude", "claude-empty", "chat_jobs", "telegram_outbox", "selfcheck", "weekly_reviews", "reviews")
SKIP_FILES = ("token", ".pickle", ".lock", ".tmp", ".csv", "backup", "intervals_settings")


class ReplayMiss(KeyError):
    """The code asked the database something the recording doesn't hold."""


# --- values <-> JSON ---

def _enc(v):
    if isinstance(v, dt.datetime):
        return {"__dt__": v.isoformat()}
    if isinstance(v, dt.date):
        return {"__d__": v.isoformat()}
    if isinstance(v, dt.timedelta):
        return {"__td__": v.total_seconds()}
    if isinstance(v, decimal.Decimal):
        return {"__dec__": str(v)}
    if isinstance(v, (bytes, memoryview)):
        return {"__b__": base64.b64encode(bytes(v)).decode()}
    if isinstance(v, (set, tuple)):
        return list(v)
    raise TypeError(f"can't record {type(v).__name__}")


def _dec(o):
    if isinstance(o, dict) and len(o) == 1:
        (k, v), = o.items()
        if k == "__dt__":
            return dt.datetime.fromisoformat(v)
        if k == "__d__":
            return dt.date.fromisoformat(v)
        if k == "__td__":
            return dt.timedelta(seconds=v)
        if k == "__dec__":
            return decimal.Decimal(v)
        if k == "__b__":
            return base64.b64decode(v)
    return o


def _canon(v):
    """Lists of strings sorted: code passes sets as lists (`= ANY(%s)`), and a set's order differs
    from one process to the next."""
    if isinstance(v, (list, tuple, set)):
        items = [_canon(x) for x in v]
        return sorted(items) if items and all(isinstance(x, str) for x in items) else items
    return v


def _key(sql: str, params) -> str:
    return " ".join(sql.split()) + " || " + json.dumps(_canon(params), default=_enc, sort_keys=True)


def _is_read(sql: str) -> bool:
    return sql.lstrip().lower().startswith(("select", "with"))


# --- recording ---

class _RecCursor:
    def __init__(self, cur, log):
        self._cur, self._log, self._sql = cur, log, None

    def __enter__(self):
        return self

    def __exit__(self, *a):
        self._cur.close()

    def execute(self, sql, params=None):
        self._sql = (sql, params)
        return self._cur.execute(sql, params)

    def fetchall(self):
        rows = [dict(r) for r in self._cur.fetchall()]
        if self._sql and _is_read(self._sql[0]):
            self._log[_key(*self._sql)] = rows
        return rows

    def fetchone(self):
        row = self._cur.fetchone()
        if self._sql and _is_read(self._sql[0]):
            self._log[_key(*self._sql)] = [dict(row)] if row is not None else []
        return row

    def __iter__(self):
        return iter(self.fetchall())

    def __getattr__(self, name):
        return getattr(self._cur, name)


class _RecConn:
    def __init__(self, conn, log):
        self._conn, self._log = conn, log

    def cursor(self, *a, **k):
        return _RecCursor(self._conn.cursor(*a, **k), self._log)

    def __enter__(self):
        return self

    def __exit__(self, *a):
        self._conn.__exit__(*a)

    def __getattr__(self, name):
        return getattr(self._conn, name)


@contextmanager
def recording():
    """Every database answer read inside the block, as {key: rows}."""
    import psycopg2
    log, real = {}, psycopg2.connect
    psycopg2.connect = lambda *a, **k: _RecConn(real(*a, **k), log)
    try:
        yield log
    finally:
        psycopg2.connect = real


def _copy_state(dst: str):
    for dirpath, dirnames, filenames in os.walk(STATE):
        rel = os.path.relpath(dirpath, STATE)
        if rel.split(os.sep)[0] in SKIP:
            dirnames[:] = []
            continue
        dirnames[:] = [d for d in dirnames if d not in SKIP]
        for f in filenames:
            if any(s in f for s in SKIP_FILES):
                continue
            os.makedirs(os.path.join(dst, rel), exist_ok=True)
            shutil.copy2(os.path.join(dirpath, f), os.path.join(dst, rel, f))


def _also_read():
    """Reads the plan may need on other branches (another kind of session, another readiness),
    so a replay with changed code still finds its answers."""
    from core import progression, schedule, selfcheck
    with selfcheck.read_only():
        for fn in (lambda: progression.levels(), lambda: progression.current(),
                   *(lambda lvl=lvl: schedule.build(readiness={"level": lvl}) for lvl in ("green", "amber", "red"))):
            try:
                fn()
            except Exception:
                pass


def record(name: str, note: str = "", run=None, at: dt.datetime | None = None) -> str:
    """Runs `run()` (default: the self-check) while recording, then saves the recording as
    state/golden/<name>/. Returns its path."""
    from core.overview import clear_cache
    at = at or dt.datetime.now(dt.timezone.utc)
    path = os.path.join(GOLDEN_DIR, name)
    tmp = path + ".part"
    shutil.rmtree(tmp, ignore_errors=True)
    os.makedirs(tmp)
    _copy_state(os.path.join(tmp, "state"))   # first: what the run reads is what was copied
    clear_cache()
    if run is None:
        from core import selfcheck
        run = lambda: selfcheck.run(at)   # noqa: E731
    import time_machine
    with recording() as log, time_machine.travel(at, tick=False):   # replay freezes the same moment
        result = run()
        _also_read()
    with open(os.path.join(tmp, "db.json"), "w") as f:
        json.dump(log, f, default=_enc, indent=0)
    with open(os.path.join(tmp, "meta.json"), "w") as f:
        json.dump({"name": name, "at": at.isoformat(), "note": note, "recorded": dt.datetime.now(dt.timezone.utc)
                   .isoformat(timespec="seconds"), "result": result}, f, indent=1, default=str)
    shutil.rmtree(path, ignore_errors=True)
    os.replace(tmp, path)
    return path


def recordings() -> list[str]:
    try:
        return sorted(os.path.join(GOLDEN_DIR, d) for d in os.listdir(GOLDEN_DIR)
                      if os.path.exists(os.path.join(GOLDEN_DIR, d, "meta.json")))
    except FileNotFoundError:
        return []


# --- replay ---

class _FakeCursor:
    def __init__(self, db):
        self._db, self._rows, self.rowcount = db, [], 0

    def __enter__(self):
        return self

    def __exit__(self, *a):
        pass

    def execute(self, sql, params=None):
        if not _is_read(sql):            # writes go nowhere
            self._rows, self.rowcount = [], 0
            return
        key = _key(sql, params)
        if key not in self._db:
            raise ReplayMiss(f"not in the recording: {key[:300]}")
        self._rows = [dict(r) for r in self._db[key]]
        self.rowcount = len(self._rows)

    def fetchall(self):
        rows, self._rows = self._rows, []
        return rows

    def fetchone(self):
        return self._rows.pop(0) if self._rows else None

    def __iter__(self):
        return iter(self.fetchall())

    def close(self):
        pass


class _FakeConn:
    autocommit = False

    def __init__(self, db):
        self._db = db

    def cursor(self, *a, **k):
        return _FakeCursor(self._db)

    def commit(self):
        pass

    def rollback(self):
        pass

    def close(self):
        pass

    def __enter__(self):
        return self

    def __exit__(self, *a):
        pass


def _redirect_state(new_state: str) -> list:
    """Points every module-level path under state/ to `new_state`. Returns what to put back."""
    # STATE read once: core.replay's own STATE is among the paths moved, and comparing against the
    # moved one left every module listed after it on the live state/ (2026-12-22: alone, the golden
    # days read - and saved - the live availability.json; in the full suite the import order hid it).
    state = STATE
    undo = []
    for mod in list(sys.modules.values()):
        name = getattr(mod, "__name__", "") or ""
        if not name.split(".")[0] in ("core", "agents", "ingest", "telegram_bot", "dashboard_api", "app"):
            continue
        for attr, val in list(vars(mod).items()):
            if isinstance(val, str) and (val == state or val.startswith(state + os.sep)) and attr.isupper():
                undo.append((mod, attr, val))
                setattr(mod, attr, new_state + val[len(state):])
    return undo


def _import_all():
    """Every core module, so their state paths can be redirected before they are used."""
    import importlib
    import pkgutil
    import core
    for m in pkgutil.iter_modules(core.__path__):
        if m.name not in ("replay",):
            try:
                importlib.import_module(f"core.{m.name}")
            except Exception:
                pass


def _env_or_empty(load) -> dict:
    try:
        return dict(load())
    except Exception:
        return {}


@contextmanager
def replay(path: str):
    """Inside: the recorded day. Yields its meta."""
    import psycopg2
    import requests
    import time_machine
    from core.overview import clear_cache
    with open(os.path.join(path, "meta.json")) as f:
        meta = json.load(f)
    with open(os.path.join(path, "db.json")) as f:
        db = json.load(f, object_hook=_dec)
    _import_all()
    work = tempfile.mkdtemp(prefix="replay-")
    shutil.copytree(os.path.join(path, "state"), os.path.join(work, "state"))
    undo = _redirect_state(os.path.join(work, "state"))
    real_connect, real_request = psycopg2.connect, requests.Session.request

    def no_network(*a, **k):
        raise RuntimeError("no network in a replay")
    psycopg2.connect = lambda *a, **k: _FakeConn(db)
    requests.Session.request = no_network
    from core import db as core_db
    real_env = core_db.load_env
    core_db.load_env = lambda *a, **k: {**_env_or_empty(real_env), "DATABASE_URL": "replay"}
    clear_cache()
    try:
        with time_machine.travel(dt.datetime.fromisoformat(meta["at"]), tick=False):
            yield meta
    finally:
        psycopg2.connect, requests.Session.request = real_connect, real_request
        core_db.load_env = real_env
        for mod, attr, val in undo:
            setattr(mod, attr, val)
        clear_cache()
        shutil.rmtree(work, ignore_errors=True)
