#!/usr/bin/env python3
"""Agent Session Board — a localhost dashboard to triage active + past AI coding-agent sessions.

Covers Claude Code (~/.claude) and Kiro-cli (~/.kiro), read-only. Your own metadata
(priority / resolved / note) lives in a separate SQLite DB and is NEVER written back into either.

Run:   python3 ~/bin/session-board/server.py         # index + serve on 127.0.0.1:8787
       python3 ~/bin/session-board/server.py --reindex   # full reindex, print stats, exit
Env:   CSB_PORT (default 8787)
"""
import os, sys, re, glob, json, time, calendar, secrets, shutil, sqlite3, subprocess, urllib.parse, threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

HOME     = os.path.expanduser("~")
CLAUDE   = os.path.join(HOME, ".claude")
PROJECTS = os.path.join(CLAUDE, "projects")
SESSIONS = os.path.join(CLAUDE, "sessions")
KIRO_DIR = os.path.join(HOME, ".kiro", "sessions", "cli")   # Kiro-cli sessions: <sid>.json (meta) + <sid>.jsonl (transcript) + <sid>.lock (live)
DATA_DIR = os.path.join(os.environ.get("XDG_DATA_HOME", os.path.join(HOME, ".local", "share")),
                        "claude-session-board")
os.makedirs(DATA_DIR, exist_ok=True)
DB_PATH  = os.path.join(DATA_DIR, "board.db")
HERE     = os.path.dirname(os.path.abspath(__file__))
INDEX    = os.path.join(HERE, "index.html")
PORT     = int(os.environ.get("CSB_PORT", "8787"))
TOKEN    = os.environ.get("CSB_TOKEN") or secrets.token_urlsafe(18)
GIT_TTL  = 30  # seconds

ANSI_RE = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]")
CTRL_RE = re.compile(r"[\x00-\x1f\x7f]")
SKIP_PREFIXES = ("<command-", "<local-command", "<system-reminder", "Caveat:", "<bash-")


def clean(s, n=200):
    """Sanitize any transcript-derived text: strip ANSI/control chars, collapse ws, truncate."""
    if not s:
        return ""
    if not isinstance(s, str):
        s = str(s)
    s = ANSI_RE.sub("", s)
    s = CTRL_RE.sub(" ", s)
    s = re.sub(r"\s+", " ", s).strip()
    return (s[:n].rstrip() + "…") if len(s) > n else s


def epoch_utc(ts):
    """Parse an ISO-8601 UTC timestamp (…Z) to epoch seconds. None on failure.

    Transcript timestamps are UTC; time.mktime would wrongly read them as local.
    """
    if not ts:
        return None
    try:
        return calendar.timegm(time.strptime(ts[:19], "%Y-%m-%dT%H:%M:%S"))
    except Exception:
        return None


def ms_to_iso(ms):
    """Epoch milliseconds (live session <pid>.json) -> ISO-8601 UTC string, or None."""
    if not ms:
        return None
    try:
        return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(ms / 1000))
    except Exception:
        return None


# ---------------------------------------------------------------- transcript parsing
def _user_text(o):
    if o.get("isMeta"):
        return None
    m = o.get("message") or {}
    c = m.get("content")
    txt = None
    if isinstance(c, str):
        txt = c
    elif isinstance(c, list):
        parts = []
        for p in c:
            if not isinstance(p, dict):
                continue
            if p.get("type") in ("tool_result", "tool_use", "image"):
                return None  # not a human prompt turn
            if p.get("type") == "text" and p.get("text"):
                parts.append(p["text"])
        txt = " ".join(parts) if parts else None
    if not txt:
        return None
    ts = txt.strip()
    if any(ts.startswith(p) for p in SKIP_PREFIXES):
        return None
    return ts


def _assistant_text(o):
    """Assistant text blocks only (skip tool_use/thinking); '' if none."""
    m = o.get("message") or {}
    c = m.get("content")
    if isinstance(c, str):
        return c
    if isinstance(c, list):
        return " ".join(p["text"] for p in c
                        if isinstance(p, dict) and p.get("type") == "text" and p.get("text"))
    return ""


CONTENT_CAP = 120000  # chars of conversation text indexed per session (bounded for FTS)


def parse_session(path):
    sid = cwd = branch = slug = None
    ai_titles = []   # ordered, de-duped history of aiTitle values (Claude regenerates it as topics shift)
    custom_title = None  # a name you gave the session (/rename); beats any AI title
    first_user = last_prompt = started = last = last_msg = version = None
    msg_count = user_msgs = 0
    content_parts, content_len = [], 0
    try:
        with open(path, "r", errors="replace") as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                try:
                    o = json.loads(line)
                except Exception:
                    continue
                sid = o.get("sessionId") or o.get("session_id") or sid
                if o.get("cwd"):        cwd = o["cwd"]
                if o.get("gitBranch"):  branch = o["gitBranch"]
                if o.get("version"):    version = o["version"]
                if o.get("aiTitle") and (not ai_titles or ai_titles[-1] != o["aiTitle"]):
                    ai_titles.append(o["aiTitle"])
                if "customTitle" in o:   # latest wins; an empty one means you cleared the name
                    custom_title = (o.get("customTitle") or "").strip() or None
                if o.get("slug") and not slug: slug = o["slug"]
                if o.get("lastPrompt"): last_prompt = o["lastPrompt"]
                ts = o.get("timestamp")
                if ts:
                    if started is None:
                        started = ts
                    last = ts
                t = o.get("type")
                if t in ("user", "assistant"):
                    msg_count += 1
                    if ts:            # true conversational recency (ignores trailing system/pr-link/attachment entries)
                        last_msg = ts
                if t == "user":
                    txt = _user_text(o)
                    if txt:
                        user_msgs += 1
                        if first_user is None:
                            first_user = txt
                        if content_len < CONTENT_CAP:
                            content_parts.append(txt)
                            content_len += len(txt)
                elif t == "assistant" and content_len < CONTENT_CAP:
                    atxt = _assistant_text(o)
                    if atxt:
                        content_parts.append(atxt)
                        content_len += len(atxt)
    except Exception:
        pass
    sid = sid or os.path.splitext(os.path.basename(path))[0]
    if custom_title:
        title, src = custom_title, "custom"
    elif ai_titles:
        title, src = ai_titles[-1], "ai"
    elif first_user:
        title, src = first_user, "prompt"
    elif slug:
        title, src = slug.replace("-", " "), "slug"
    else:
        title, src = "(untitled)", "none"
    title = clean(title, 180)
    # earlier aiTitles this session outgrew, most-recent-first — so a name we outgrew is never lost
    prev_titles, seen = [], {title}
    for t in reversed(ai_titles if custom_title else ai_titles[:-1]):   # with your name, every AI title is an "aka"
        t = clean(t, 180)
        if t and t not in seen:
            seen.add(t); prev_titles.append(t)
    return dict(
        session_id=sid, cwd=cwd or "", branch=branch or "",
        title=title, title_source=src, prev_titles=prev_titles[:6],
        started=started, last=last, last_msg=last_msg, msg_count=msg_count, user_msgs=user_msgs,
        version=version or "", last_prompt=clean(last_prompt or first_user or "", 220),
        content=clean(" ".join(content_parts), CONTENT_CAP),
        source="claude",
    )


# ---------------------------------------------------------------- Kiro-cli parsing
# Kiro stores each session as <sid>.json (metadata sidecar) + <sid>.jsonl (transcript of
# {version,kind,data} records; kind ∈ Prompt / AssistantMessage / ToolResults). The sidecar
# already carries the descriptive title, cwd and created/updated times, so most fields come
# from there; the .jsonl is walked only for message counts + searchable content.
def _kiro_text(content):
    """Join the plain-text blocks of a Kiro message's content list (skip thinking/tool/image)."""
    if not isinstance(content, list):
        return ""
    parts = []
    for b in content:
        if isinstance(b, dict) and b.get("kind") == "text" and isinstance(b.get("data"), str) and b["data"]:
            parts.append(b["data"])
    return " ".join(parts)


def _kiro_mtime(json_path):
    """Freshness of a Kiro session = newest mtime of its .json sidecar and .jsonl transcript."""
    m = 0.0
    for p in (json_path, os.path.splitext(json_path)[0] + ".jsonl"):
        try:
            m = max(m, os.path.getmtime(p))
        except OSError:
            pass
    return m


def parse_kiro_session(json_path):
    """Parse one Kiro-cli session (.json sidecar + sibling .jsonl) into the same dict shape as
    parse_session, tagged source='kiro'. Returns None for an empty session (no title, no messages)."""
    try:
        meta = json.load(open(json_path))
    except Exception:
        return None
    sid = meta.get("session_id") or os.path.splitext(os.path.basename(json_path))[0]
    cwd = meta.get("cwd") or ""
    title = clean(meta.get("title") or "", 180)
    jsonl = os.path.splitext(json_path)[0] + ".jsonl"
    msg_count = user_msgs = 0
    first_user = last_user = None
    content_parts, content_len = [], 0
    try:
        with open(jsonl, "r", errors="replace") as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                try:
                    o = json.loads(line)
                except Exception:
                    continue
                kind = o.get("kind")
                data = o.get("data") if isinstance(o.get("data"), dict) else {}
                if kind == "Prompt":
                    txt = _kiro_text(data.get("content"))
                    if txt:
                        msg_count += 1
                        user_msgs += 1
                        if first_user is None:
                            first_user = txt
                        last_user = txt
                        if content_len < CONTENT_CAP:
                            content_parts.append(txt); content_len += len(txt)
                elif kind == "AssistantMessage":
                    msg_count += 1
                    if content_len < CONTENT_CAP:
                        atxt = _kiro_text(data.get("content"))
                        if atxt:
                            content_parts.append(atxt); content_len += len(atxt)
    except OSError:
        pass
    if not title and msg_count == 0:
        return None  # freshly-created / empty session — nothing to show
    if title:
        src = "ai"
    elif first_user:
        title, src = clean(first_user, 180), "prompt"
    else:
        title, src = "(untitled)", "none"
    started = meta.get("created_at")
    last = meta.get("updated_at") or started
    return dict(
        session_id=sid, cwd=cwd, branch="",
        title=title, title_source=src, prev_titles=[],
        started=started, last=last, last_msg=last,
        msg_count=msg_count, user_msgs=user_msgs,
        version="", last_prompt=clean(last_user or first_user or "", 220),
        content=clean(" ".join(content_parts), CONTENT_CAP),
        source="kiro",
    )


# ---------------------------------------------------------------- db
def db():
    c = sqlite3.connect(DB_PATH, timeout=10)
    c.row_factory = sqlite3.Row
    return c


def init_db(c):
    c.executescript("""
    CREATE TABLE IF NOT EXISTS session(
      id INTEGER PRIMARY KEY AUTOINCREMENT,
      session_id TEXT UNIQUE, project TEXT, cwd TEXT, title TEXT, title_source TEXT,
      git_branch TEXT, started_at TEXT, last_activity TEXT, last_msg TEXT,
      msg_count INTEGER, user_msgs INTEGER, version TEXT,
      last_prompt TEXT, file_path TEXT, file_mtime REAL, source TEXT DEFAULT 'claude'
    );
    CREATE TABLE IF NOT EXISTS meta(
      session_id TEXT PRIMARY KEY, priority INTEGER, resolved INTEGER DEFAULT 0,
      resolved_at TEXT, note TEXT, updated_at TEXT
    );
    CREATE TABLE IF NOT EXISTS gitcache(
      cwd TEXT PRIMARY KEY, is_repo INTEGER, branch TEXT, dirty INTEGER, ahead INTEGER, checked_at REAL
    );
    CREATE TABLE IF NOT EXISTS session_content(
      session_id TEXT PRIMARY KEY, content TEXT
    );
    CREATE VIRTUAL TABLE IF NOT EXISTS session_fts USING fts5(
      title, last_prompt, project, content, tokenize='porter'
    );
    -- Focus triage (triage.py). urgent/important are 'yes'|'no'|'unsure'. Never touches meta.
    CREATE TABLE IF NOT EXISTS ai_triage(
      session_id TEXT PRIMARY KEY, urgent TEXT, important TEXT, state TEXT, reason TEXT,
      next_action TEXT, judged_at TEXT, judged_mtime REAL, judged_status TEXT, model TEXT
    );
    -- Your explicit urgent/important calls, append-only (latest row per session wins; a row with
    -- both NULL = "let the AI decide again"). Also the triager's memory: it learns from these.
    CREATE TABLE IF NOT EXISTS label_log(
      id INTEGER PRIMARY KEY AUTOINCREMENT, session_id TEXT, at TEXT, urgent TEXT, important TEXT,
      ai_urgent TEXT, ai_important TEXT, ai_reason TEXT, title TEXT, project TEXT
    );
    -- Rules the triager distilled from your labels, versioned so you can see how it changed.
    CREATE TABLE IF NOT EXISTS ai_lessons(
      version INTEGER PRIMARY KEY AUTOINCREMENT, at TEXT, text TEXT, label_upto INTEGER
    );
    CREATE TABLE IF NOT EXISTS notify_seen(key TEXT PRIMARY KEY, at TEXT);
    -- sessions seen as "reopened" while recent; they stay in view past the window while still important/urgent
    CREATE TABLE IF NOT EXISTS reopened_seen(session_id TEXT PRIMARY KEY, first_seen TEXT);
    CREATE TABLE IF NOT EXISTS triage_run(
      id INTEGER PRIMARY KEY AUTOINCREMENT, started TEXT, finished TEXT, ok INTEGER,
      judged INTEGER, cost REAL, error TEXT
    );
    """)
    # migrate older DBs that predate a column (ADD COLUMN is a no-op error if it exists)
    for col, decl in (("last_msg", "TEXT"), ("prev_titles", "TEXT"), ("source", "TEXT DEFAULT 'claude'")):
        try:
            c.execute("ALTER TABLE session ADD COLUMN %s %s" % (col, decl))
        except Exception:
            pass
    c.commit()


def project_name(cwd):
    if not cwd:
        return "(none)"
    base = os.path.basename(cwd.rstrip("/")) or cwd
    return base


def is_sidechain_file(path):
    """True for subagent/Task side-transcripts (named by a leaf uuid, not a real session).

    Every line of such a file has isSidechain=true; the first parseable line is enough.
    """
    try:
        with open(path, "r", errors="replace") as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                try:
                    return bool(json.loads(line).get("isSidechain"))
                except Exception:
                    continue
    except OSError:
        pass
    return False


def _upsert_session(c, s, path, mt):
    """Write one parsed session into the session + session_content tables (title, prev_titles, etc)."""
    prev_titles_json = json.dumps(s["prev_titles"], ensure_ascii=False) if s.get("prev_titles") else None
    c.execute("""INSERT INTO session
      (session_id,project,cwd,title,title_source,prev_titles,git_branch,started_at,last_activity,last_msg,
       msg_count,user_msgs,version,last_prompt,file_path,file_mtime,source)
      VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
      ON CONFLICT(session_id) DO UPDATE SET
       project=excluded.project,cwd=excluded.cwd,title=excluded.title,title_source=excluded.title_source,
       prev_titles=excluded.prev_titles,
       git_branch=excluded.git_branch,started_at=excluded.started_at,last_activity=excluded.last_activity,
       last_msg=excluded.last_msg,
       msg_count=excluded.msg_count,user_msgs=excluded.user_msgs,version=excluded.version,
       last_prompt=excluded.last_prompt,file_path=excluded.file_path,file_mtime=excluded.file_mtime,
       source=excluded.source""",
      (s["session_id"], project_name(s["cwd"]), s["cwd"], s["title"], s["title_source"], prev_titles_json, s["branch"],
       s["started"], s["last"], s["last_msg"], s["msg_count"], s["user_msgs"], s["version"], s["last_prompt"], path, mt,
       s.get("source", "claude")))
    c.execute("INSERT INTO session_content(session_id,content) VALUES(?,?) "
              "ON CONFLICT(session_id) DO UPDATE SET content=excluded.content",
              (s["session_id"], s["content"]))


_LIVE_PARSE_LOCK = threading.Lock()
_LIVE_PARSE_AT = {}          # session_id -> wall-clock of last parse-on-poll (rate-limit busy reparses)
LIVE_REFRESH_MIN_S = 20      # a continuously-busy session is reparsed at most this often on poll


def _refresh_live(c, live):
    """Parse-on-poll: bring the currently-live sessions' rows up to date so active cards show the
    real aiTitle (not the terse live 'name' fallback) even before the next full reindex. Cheap —
    only stats the ≤~20 live transcripts and reparses the ones whose mtime moved, and even then no
    more than once per LIVE_REFRESH_MIN_S per session (a busy transcript can be 100+ MB)."""
    known = {r["session_id"]: (r["file_path"], r["file_mtime"])
             for r in c.execute("SELECT session_id,file_path,file_mtime FROM session")}
    changed = False
    for d in live:
        sid = d.get("sessionId")
        if not sid:
            continue
        kiro = d.get("source") == "kiro"
        path = known[sid][0] if (sid in known and known[sid][0]) else None
        if not path:  # brand-new session never indexed — locate its transcript/sidecar
            if kiro:
                path = os.path.join(KIRO_DIR, sid + ".json")
            else:
                hits = glob.glob(os.path.join(PROJECTS, "**", sid + ".jsonl"), recursive=True)
                path = hits[0] if hits else None
        if not path or not os.path.exists(path):
            continue
        try:
            mt = _kiro_mtime(path) if kiro else os.path.getmtime(path)
        except OSError:
            continue
        if sid in known and known[sid][1] == mt:
            continue  # unchanged since last parse
        # transcript moved — throttle so a continuously-busy (large) session isn't reparsed every poll
        now = time.time()
        with _LIVE_PARSE_LOCK:
            if now - _LIVE_PARSE_AT.get(sid, 0) < LIVE_REFRESH_MIN_S:
                continue                       # parsed recently; skip (mtime stays stale → caught next window)
            _LIVE_PARSE_AT[sid] = now          # claim the slot before the slow parse so concurrent polls skip
        if not kiro and is_sidechain_file(path):
            continue
        s = parse_kiro_session(path) if kiro else parse_session(path)
        if s and s["session_id"]:
            _upsert_session(c, s, path, mt)
            changed = True
    if changed:
        c.commit()   # FTS not rebuilt here (search catches up on next reindex); titles are what matter live


def reindex(c, full=False):
    files = glob.glob(os.path.join(PROJECTS, "**", "*.jsonl"), recursive=True)
    known = {r["file_path"]: r["file_mtime"] for r in c.execute("SELECT file_path,file_mtime FROM session")}
    changed = 0
    scanned = 0
    for path in files:
        try:
            mt = os.path.getmtime(path)
        except OSError:
            continue
        if not full and known.get(path) == mt:
            continue
        if is_sidechain_file(path):
            continue  # subagent side-transcript, not a user-facing session
        scanned += 1
        s = parse_session(path)
        if not s["session_id"]:
            continue
        _upsert_session(c, s, path, mt)
        changed += 1
    # Kiro-cli sessions live in a flat dir as <sid>.json sidecars; freshness = newest of .json/.jsonl
    kiro_files = glob.glob(os.path.join(KIRO_DIR, "*.json"))
    for jp in kiro_files:
        mt = _kiro_mtime(jp)
        if not full and known.get(jp) == mt:
            continue
        s = parse_kiro_session(jp)
        if not s or not s["session_id"]:
            continue
        _upsert_session(c, s, jp, mt)
        changed += 1
    files = files + kiro_files
    if changed or full:
        c.execute("DELETE FROM session_fts")
        c.execute("INSERT INTO session_fts(rowid,title,last_prompt,project,content) "
                  "SELECT s.id, s.title||' '||COALESCE(s.prev_titles,''), s.last_prompt, s.project, COALESCE(sc.content,'') "
                  "FROM session s LEFT JOIN session_content sc ON sc.session_id=s.session_id")
    c.commit()
    return changed, len(files)


# ---------------------------------------------------------------- git + liveness
def compute_git(cwd):
    if not cwd or not os.path.isdir(cwd):
        return dict(is_repo=0, branch="", dirty=0, ahead=0)

    def run(args):
        try:
            return subprocess.run(["git"] + args, cwd=cwd, capture_output=True,
                                  text=True, timeout=5).stdout.strip()
        except Exception:
            return ""
    if run(["rev-parse", "--is-inside-work-tree"]) != "true":
        return dict(is_repo=0, branch="", dirty=0, ahead=0)
    branch = run(["rev-parse", "--abbrev-ref", "HEAD"])
    dirty = len([l for l in run(["status", "--porcelain"]).splitlines() if l.strip()])
    ahead_raw = run(["rev-list", "--count", "@{u}.."])
    ahead = int(ahead_raw) if ahead_raw.isdigit() else 0
    return dict(is_repo=1, branch=branch, dirty=dirty, ahead=ahead)


def git_for(c, cwds):
    """Return {cwd: git-dict}, refreshing gitcache (TTL) for the given cwds."""
    now = time.time()
    out = {}
    for cwd in set(x for x in cwds if x):
        row = c.execute("SELECT * FROM gitcache WHERE cwd=?", (cwd,)).fetchone()
        if row and now - row["checked_at"] < GIT_TTL:
            out[cwd] = dict(is_repo=row["is_repo"], branch=row["branch"],
                            dirty=row["dirty"], ahead=row["ahead"])
            continue
        sig = compute_git(cwd)
        c.execute("INSERT OR REPLACE INTO gitcache(cwd,is_repo,branch,dirty,ahead,checked_at) "
                  "VALUES(?,?,?,?,?,?)",
                  (cwd, sig["is_repo"], sig["branch"], sig["dirty"], sig["ahead"], now))
        out[cwd] = sig
    c.commit()
    return out


def proc_alive(pid):
    """(alive, starttime) — starttime is field 22 of /proc/<pid>/stat, robust to spaces in comm."""
    try:
        with open("/proc/%d/stat" % int(pid)) as fh:
            data = fh.read()
        rest = data[data.rfind(")") + 2:].split()
        return True, rest[19]  # field 22 (starttime); rest[0] == field 3 (state)
    except Exception:
        return False, None


def _kiro_proc_alive(pid):
    """A Kiro lock is live iff its pid is running AND is a kiro process (guards PID reuse)."""
    try:
        with open("/proc/%d/cmdline" % int(pid), "rb") as fh:
            cmd = fh.read().replace(b"\x00", b" ").decode("utf-8", "replace")
    except Exception:
        return False
    return "kiro" in cmd.lower()


KIRO_LIVE_MAX_IDLE_S = 8 * 3600  # a Kiro chat's .lock lingers while its terminal stays open;
                                 # treat it as "active" only if the transcript changed this recently


def read_kiro_live():
    """Live Kiro sessions = those with a <sid>.lock whose pid is a running kiro process AND
    whose transcript changed within KIRO_LIVE_MAX_IDLE_S. Kiro has no idle/busy heartbeat and
    its lock outlives real activity (it survives as long as the chat terminal is open), so the
    process-alive check alone flags long-idle sessions as active; the recency gate fixes that.
    Kiro exposes no busy/waiting signal, so status is reported as a neutral 'idle'."""
    out = []
    for lock in glob.glob(os.path.join(KIRO_DIR, "*.lock")):
        try:
            info = json.load(open(lock))
        except Exception:
            continue
        pid = info.get("pid")
        if not pid or not _kiro_proc_alive(pid):
            continue
        jp = os.path.splitext(lock)[0] + ".json"
        if time.time() - _kiro_mtime(jp) > KIRO_LIVE_MAX_IDLE_S:
            continue  # process alive but chat untouched for hours -> not "active"
        try:
            meta = json.load(open(jp))
        except Exception:
            continue
        sid = meta.get("session_id") or os.path.splitext(os.path.basename(jp))[0]
        upd_ms = int((epoch_utc(meta.get("updated_at")) or 0) * 1000)
        out.append(dict(
            sessionId=sid, name=clean(meta.get("title") or "", 60),
            cwd=meta.get("cwd") or "", status="idle", pid=pid,
            updatedAt=upd_ms, statusUpdatedAt=upd_ms, source="kiro",
        ))
    return out


BG_STALE_S = 7 * 86400   # blocked this long with no transcript change = a leftover that never exited


def bg_status(state, idle_s, resolved=False):
    """Status for a background session from agent view. A blocked session writes nothing while it
    waits, so 'no recent change' alone can't tell a real ask from a leftover: it stays 'waiting'
    (needs you) unless you've resolved that session or it has been blocked for over BG_STALE_S."""
    st = (state or "").lower()
    if st == "blocked":
        return "stale" if (resolved or (idle_s is not None and idle_s > BG_STALE_S)) else "waiting"
    return "idle" if st == "idle" else "busy"


BG_DONE_STATES = {"done", "failed", "stopped", "completed", "cancelled", "canceled", "killed", "exited"}
_BG_CACHE = {"at": 0.0, "rows": []}
_BG_LOCK = threading.Lock()


def _claude_bin():
    return shutil.which("claude") or os.path.join(HOME, ".local", "bin", "claude")


def read_background():
    """Background Claude sessions (dispatched via agent view) have no ~/.claude/sessions/<pid>.json,
    so ask `claude agents --json` (fast: talks to the local daemon). Cached 10s. 'blocked' = needs you."""
    with _BG_LOCK:
        if time.time() - _BG_CACHE["at"] < 10:
            return list(_BG_CACHE["rows"])
        _BG_CACHE["at"] = time.time()
        rows = []
        try:
            r = subprocess.run([_claude_bin(), "agents", "--json"], capture_output=True, text=True, timeout=8)
            for x in json.loads(r.stdout or "[]"):
                if x.get("kind") != "background" or not x.get("sessionId"):
                    continue
                st = (x.get("state") or x.get("status") or "").lower()
                if st in BG_DONE_STATES:
                    continue
                tp = glob.glob(os.path.join(PROJECTS, "*", x["sessionId"] + ".jsonl"))
                mt = os.path.getmtime(tp[0]) if tp else None
                rows.append(dict(sessionId=x["sessionId"], name=clean(x.get("name") or "", 60),
                                 cwd=x.get("cwd") or "", status=bg_status(st, time.time() - mt if mt else None),
                                 bg_state=st, kind="background", startedAt=x.get("startedAt"), source="claude",
                                 updatedAt=int(mt * 1000) if mt else None))
        except Exception:
            pass
        _BG_CACHE["rows"] = rows
        return list(rows)


def demote_resolved_bg(c, live):
    """A blocked background session you've already resolved is a leftover, not a live ask."""
    bg = [d for d in live if d.get("kind") == "background" and d.get("status") == "waiting"]
    if bg:
        mm = meta_map(c, [d["sessionId"] for d in bg])
        for d in bg:
            if mm.get(d["sessionId"], {}).get("resolved"):
                d["status"] = bg_status(d.get("bg_state"), None, resolved=True)
    return live


def read_live():
    live = []
    for f in glob.glob(os.path.join(SESSIONS, "*.json")):
        try:
            d = json.load(open(f))
        except Exception:
            continue
        pid = d.get("pid")
        if not pid:
            continue
        alive, pstart = proc_alive(pid)
        if not alive:
            continue
        if d.get("procStart") and pstart and str(d["procStart"]) != str(pstart):
            continue  # PID was reused by another process
        d.setdefault("source", "claude")
        live.append(d)
    seen = {d.get("sessionId") for d in live}
    live += [b for b in read_background() if b["sessionId"] not in seen]
    live += read_kiro_live()
    return live


# ---------------------------------------------------------------- state builders
def meta_map(c, ids=None):
    if ids is None:
        rows = c.execute("SELECT * FROM meta").fetchall()
    else:
        rows = []
        for chunk in [list(ids)[i:i + 400] for i in range(0, len(ids), 400)]:
            q = "SELECT * FROM meta WHERE session_id IN (%s)" % ",".join("?" * len(chunk))
            rows += c.execute(q, chunk).fetchall()
    return {r["session_id"]: dict(priority=r["priority"], resolved=r["resolved"],
                                  note=r["note"] or "", resolved_at=r["resolved_at"]) for r in rows}


def build_active(c):
    live = demote_resolved_bg(c, read_live())
    _refresh_live(c, live)   # parse-on-poll so new/renamed live sessions show their real aiTitle
    ids = [d.get("sessionId") for d in live if d.get("sessionId")]
    idx = {r["session_id"]: r for r in c.execute(
        "SELECT * FROM session WHERE session_id IN (%s)" % ",".join("?" * len(ids)), ids)} if ids else {}
    mm = meta_map(c, ids)
    gm = git_for(c, [d.get("cwd") for d in live])
    fm = focus_map(c, ids, {d.get("sessionId"): d.get("status") for d in live},
                   {sid: r["last_msg"] for sid, r in idx.items()})
    out = []
    for d in live:
        sid = d.get("sessionId") or ""
        row = idx.get(sid)
        cwd = d.get("cwd") or (row["cwd"] if row else "")
        m = mm.get(sid, {})
        out.append(dict(
            session_id=sid,
            source=d.get("source", "claude"),
            name=clean(d.get("name") or "", 60),
            title=(row["title"] if row else clean(d.get("name") or "", 120)),
            prev_titles=(_prev_titles(row) if row else []),
            cwd=cwd, project=project_name(cwd),
            status=d.get("status") or "unknown",
            pid=d.get("pid"),
            last_activity=(row["last_activity"] if row else None),
            last_msg=(row["last_msg"] if row else None),
            updated_at=ms_to_iso(d.get("updatedAt")),
            status_since=ms_to_iso(d.get("statusUpdatedAt")),
            priority=m.get("priority"), resolved=m.get("resolved", 0), note=m.get("note", ""),
            git=gm.get(cwd, dict(is_repo=0, dirty=0, ahead=0, branch="")),
            kind=d.get("kind", "interactive"), focus=fm.get(sid),
            blocked_since=(ms_to_iso(d.get("updatedAt")) if d.get("bg_state") == "blocked" else None),
        ))
    # "waiting" = blocked on human input (permission prompt / question / plan approval) — surface it first
    order = {"waiting": 0, "busy": 1, "idle": 2, "stale": 4}
    def _recent(r):  # tie-break within a status/priority group by last update, most-recent first
        return -(epoch_utc(r.get("updated_at") or r.get("status_since") or r.get("last_activity") or "") or 0)
    # no explicit priority sorts the same as High (1) in the active list — an untriaged live session
    # is assumed important until you say otherwise.
    out.sort(key=lambda r: (order.get(r["status"], 3), (r["priority"] or 1), _recent(r), r["name"]))
    waiting = sum(1 for r in out if r["status"] == "waiting")
    busy = sum(1 for r in out if r["status"] == "busy")
    stale = sum(1 for r in out if r["status"] == "stale")
    return dict(active=out, stats=dict(active=len(out), waiting=waiting, busy=busy, stale=stale,
                                       idle=len(out) - waiting - busy - stale))


# ---------------------------------------------------------------- focus (urgent / important)
FOCUS_WINDOW_DAYS = 14        # sessions newer than this are judged first in a run
URGENT_LABEL_TTL_S = 3 * 86400  # your "urgent" call lapses after this, or as soon as the session moves on
RUN_STALE_S = 45 * 60         # no successful triage run for this long = show a warning


def _ts_epoch(ts):
    """Epoch for our mixed timestamps: '...Z' is UTC; a bare one was written in local time (old set_meta)."""
    if not ts:
        return None
    if ts.endswith("Z") or "+" in ts[10:]:
        return epoch_utc(ts)
    try:
        return time.mktime(time.strptime(ts[:19], "%Y-%m-%dT%H:%M:%S"))
    except Exception:
        return None


def _still_matters(ai, lab):
    """Important or urgent per your call, else per the triager."""
    for ax in ("important", "urgent"):
        v = lab.get(ax) if lab and lab.get(ax) in ("yes", "no") else (ai or {}).get(ax)
        if v == "yes":
            return True
    return False


def triage_scope(c, record=False):
    """Sessions the triager owns: unresolved ones (any age), and resolved ones you went back to.
    A reopened session counts while its new activity is recent (FOCUS_WINDOW_DAYS), and after that
    for as long as you or the triager still mark it important or urgent; an old session resumed
    briefly months ago (never seen as reopened while recent) stays resolved.
    record=True (the triage run) remembers newly seen reopened sessions. Returns {sid: (row, reopened)}."""
    out = {}
    recent = time.time() - FOCUS_WINDOW_DAYS * 86400
    seen = {r["session_id"] for r in c.execute("SELECT session_id FROM reopened_seen")}
    ai = {r["session_id"]: dict(r) for r in c.execute("SELECT session_id, urgent, important FROM ai_triage")}
    labs = latest_labels(c)
    newly = []
    for r in c.execute("SELECT s.*, m.resolved AS m_resolved, m.resolved_at AS m_resolved_at "
                       "FROM session s LEFT JOIN meta m USING(session_id)"):
        sid = r["session_id"]
        if not r["m_resolved"]:
            out[sid] = (r, False)
            continue
        ra, lm = _ts_epoch(r["m_resolved_at"]), epoch_utc(r["last_msg"] or "")
        if not (ra and lm and lm > ra + 300):
            continue                      # still closed: nothing new since you resolved it
        if lm >= recent:
            out[sid] = (r, True)          # reopened: you came back to it after closing it
            if sid not in seen:
                newly.append(sid)
        elif sid in seen and _still_matters(ai.get(sid), labs.get(sid)):
            out[sid] = (r, True)          # reopened a while ago and still important/urgent: keep it
    if record and newly:
        c.executemany("INSERT OR IGNORE INTO reopened_seen(session_id, first_seen) VALUES(?,?)",
                      [(sid, time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())) for sid in newly])
        c.commit()
    return out


def git_owners(c, live_ids=()):
    """A folder's git state (uncommitted / unpushed) belongs only to the most recent session in that
    folder, plus any live one there. Older sessions in the same repo didn't leave that work behind."""
    owners = set(live_ids)
    for r in c.execute("SELECT session_id FROM (SELECT session_id, ROW_NUMBER() OVER (PARTITION BY cwd "
                       "ORDER BY COALESCE(last_msg, last_activity) DESC) rn FROM session) WHERE rn=1"):
        owners.add(r["session_id"])
    return owners


def latest_labels(c, ids=None):
    """sid -> your latest explicit call {urgent, important} ('yes'|'no'|None). Clear rows drop out."""
    rows = c.execute("SELECT l.* FROM label_log l JOIN (SELECT session_id, MAX(id) mid FROM label_log "
                     "GROUP BY session_id) x ON l.id = x.mid").fetchall()
    out = {}
    for r in rows:
        if ids is not None and r["session_id"] not in ids:
            continue
        if r["urgent"] is None and r["important"] is None:
            continue
        out[r["session_id"]] = dict(urgent=r["urgent"], important=r["important"], at=r["at"])
    return out


def _effective(ai, lab, status, last_msg=None):
    """Combine AI call, your label and live status into one verdict.
    Your call wins, except an urgent call lapses once the session has moved on (new messages after it)
    or after URGENT_LABEL_TTL_S, since urgency is time-bound; importance calls stick.
    A session blocked on you right now is urgent by definition (live, no need to wait for triage)."""
    out = {"urgent_expired": False}
    lab = dict(lab) if lab else None
    if lab and lab.get("urgent") in ("yes", "no"):
        la, lm = epoch_utc(lab.get("at") or ""), epoch_utc(last_msg or "")
        if la and ((lm and lm > la + 120) or time.time() - la > URGENT_LABEL_TTL_S):
            out["urgent_expired"] = lab["urgent"]
            lab["urgent"] = None
    for ax in ("urgent", "important"):
        if lab and lab.get(ax) in ("yes", "no"):
            out[ax], out[ax + "_by"] = lab[ax], "you"
        elif ax == "urgent" and status == "waiting":
            out[ax], out[ax + "_by"] = "yes", "live"
        elif ai and ai.get(ax) in ("yes", "no", "unsure"):
            out[ax], out[ax + "_by"] = ai[ax], "ai"
        else:
            out[ax], out[ax + "_by"] = None, None
    u, i = out["urgent"], out["important"]
    known = lambda v: v in ("yes", "no")
    # one axis 'yes' and the other unknown: file it under what we DO know and ask about the rest inline
    if u is None and i is None:
        group = "pending"                       # not triaged yet
    elif u == "yes" and i == "yes":
        group = "ui"
    elif u == "yes" and (i == "no" or not known(i)):
        group = "u"
    elif i == "yes" and (u == "no" or not known(u)):
        group = "i"
    elif not known(u) or not known(i):
        group = "ask"                           # nothing known to be yes: you decide
    else:
        group = "rest"
    out["group"] = group
    out["asks"] = [ax for ax in ("urgent", "important") if not known(out[ax])]
    if ai:
        out.update(state=ai.get("state"), reason=ai.get("reason") or "", next_action=ai.get("next_action") or "",
                   judged_at=ai.get("judged_at"), ai_urgent=ai.get("urgent"), ai_important=ai.get("important"))
    return out


def focus_map(c, ids, status_by_sid=None, last_msg_by_sid=None):
    ids = [i for i in ids if i]
    if not ids:
        return {}
    status_by_sid = status_by_sid or {}
    last_msg_by_sid = last_msg_by_sid or {}
    ai = {}
    for chunk in [ids[i:i + 400] for i in range(0, len(ids), 400)]:
        for r in c.execute("SELECT * FROM ai_triage WHERE session_id IN (%s)" % ",".join("?" * len(chunk)), chunk):
            ai[r["session_id"]] = dict(r)
    labs = latest_labels(c, set(ids))
    return {sid: _effective(ai.get(sid), labs.get(sid), status_by_sid.get(sid), last_msg_by_sid.get(sid))
            for sid in ids}


def run_status(c):
    last_ok = c.execute("SELECT * FROM triage_run WHERE ok=1 ORDER BY id DESC LIMIT 1").fetchone()
    last = c.execute("SELECT * FROM triage_run ORDER BY id DESC LIMIT 1").fetchone()
    warn = None
    age = time.time() - (epoch_utc(last_ok["finished"]) or 0) if last_ok else None
    if last and not last["ok"] and last["finished"]:
        warn = "Last triage run failed: %s" % clean(last["error"] or "unknown error", 160)
    elif age is None or age > RUN_STALE_S:
        warn = "No successful triage run in %s. Check: systemctl --user status session-board-triage.timer" % (
            "ever" if age is None else "%d min" % (age // 60))
    return dict(last_run=(last_ok["finished"] if last_ok else None), warning=warn)


def build_focus(c):
    """The 'Do next' strip: urgent+important, urgent, important, then the ones only you can call,
    plus sessions the triager thinks are finished (close them out)."""
    live = {d.get("sessionId"): d for d in demote_resolved_bg(c, read_live()) if d.get("sessionId")}
    scope = triage_scope(c)
    ids = list(scope)
    fm = focus_map(c, ids, {sid: d.get("status") for sid, d in live.items()},
                   {sid: scope[sid][0]["last_msg"] for sid in ids})
    mm = meta_map(c, ids)
    owners = git_owners(c, set(live))
    gm = git_for(c, list({scope[sid][0]["cwd"] for sid in ids if fm[sid]["group"] != "pending" and sid in owners}))
    groups = dict(ui=[], u=[], i=[], ask=[], done=[])
    pending = 0
    for sid in ids:
        f, (r, reopened), d = fm[sid], scope[sid], live.get(sid)
        if f["group"] == "pending":
            pending += 1
            continue
        card = dict(
            session_id=sid, source=r["source"] if "source" in r.keys() else "claude",
            title=r["title"], project=r["project"], cwd=r["cwd"], reopened=reopened,
            live=bool(d), status=(d.get("status") if d else None), kind=(d.get("kind", "interactive") if d else None),
            last_msg=r["last_msg"], last_activity=r["last_activity"],
            priority=mm.get(sid, {}).get("priority"), focus=f,
            git=(gm.get(r["cwd"]) if sid in owners else None) or dict(is_repo=0, dirty=0, ahead=0, branch=""),
        )
        g = f["group"]
        if f.get("state") == "looks_done" and not d and g in ("rest", "u", "i"):
            g = "done"                    # finished per the triager: surface it to close, not to work on
        if g in groups:
            groups[g].append(card)
    def key(x):   # blocked on you first, then live, then most recent
        return (x["status"] != "waiting", not x["live"], -(epoch_utc(x["last_msg"] or x["last_activity"] or "") or 0))
    for g in groups.values():
        g.sort(key=key)
    lv = c.execute("SELECT version FROM ai_lessons ORDER BY version DESC LIMIT 1").fetchone()
    nlab = c.execute("SELECT COUNT(*) FROM label_log WHERE urgent IS NOT NULL OR important IS NOT NULL").fetchone()[0]
    return dict(groups=groups, pending=pending, lessons_version=(lv["version"] if lv else 0), labels=nlab,
                **run_status(c))


def add_label(c, sid, urgent=None, important=None, clear=False):
    """Record your explicit call. A missing axis keeps your previous call on that axis."""
    if not sid:
        return
    prev = latest_labels(c, {sid}).get(sid, {})
    if clear:
        urgent = important = None
    else:
        urgent = urgent if urgent in ("yes", "no") else prev.get("urgent")
        important = important if important in ("yes", "no") else prev.get("important")
    ai = c.execute("SELECT * FROM ai_triage WHERE session_id=?", (sid,)).fetchone()
    s = c.execute("SELECT title, project FROM session WHERE session_id=?", (sid,)).fetchone()
    c.execute("INSERT INTO label_log(session_id,at,urgent,important,ai_urgent,ai_important,ai_reason,title,project) "
              "VALUES(?,?,?,?,?,?,?,?,?)",
              (sid, time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), urgent, important,
               ai["urgent"] if ai else None, ai["important"] if ai else None, ai["reason"] if ai else None,
               s["title"] if s else None, s["project"] if s else None))
    c.commit()


def lessons_view(c):
    vs = [dict(r) for r in c.execute("SELECT version, at, text, label_upto FROM ai_lessons ORDER BY version DESC LIMIT 10")]
    labs = [dict(r) for r in c.execute("SELECT at, title, project, urgent, important, ai_urgent, ai_important "
                                       "FROM label_log ORDER BY id DESC LIMIT 25")]
    return dict(versions=vs, recent_labels=labs)


def _prev_titles(r):
    """Parse the stored JSON list of former names; [] on any missing/legacy/garbled value."""
    try:
        v = r["prev_titles"]
    except (IndexError, KeyError):
        return []
    if not v:
        return []
    try:
        out = json.loads(v)
        return out if isinstance(out, list) else []
    except Exception:
        return []


def _row_dict(r, m, git):
    return dict(
        session_id=r["session_id"], source=(r["source"] if "source" in r.keys() else "claude"),
        title=r["title"], title_source=r["title_source"],
        prev_titles=_prev_titles(r),
        project=r["project"], cwd=r["cwd"], branch=r["git_branch"],
        started_at=r["started_at"], last_activity=r["last_activity"], last_msg=r["last_msg"],
        msg_count=r["msg_count"], user_msgs=r["user_msgs"], version=r["version"],
        last_prompt=r["last_prompt"],
        priority=m.get("priority"), resolved=m.get("resolved", 0), note=m.get("note", ""),
        git=git.get(r["cwd"], dict(is_repo=0, dirty=0, ahead=0, branch="")),
    )


def build_history(c, filt="unresolved", sort="recent", limit=150, offset=0, include_active=False):
    all_rows = c.execute("SELECT * FROM session").fetchall()
    gm = git_for(c, [r["cwd"] for r in all_rows])
    mm = meta_map(c)
    live_ids = {d.get("sessionId") for d in read_live()}
    now = time.time()

    def is_recent(ts, days=7):
        t = epoch_utc(ts)
        return t is not None and (now - t) < days * 86400

    enriched = []
    for r in all_rows:
        m = mm.get(r["session_id"], {})
        d = _row_dict(r, m, gm)
        g = d["git"]
        d["live"] = r["session_id"] in live_ids
        d["attention"] = (not d["resolved"]) and (g["dirty"] > 0 or g["ahead"] > 0 or is_recent(r["last_activity"]))
        enriched.append(d)

    # By default History hides sessions that are currently live (they're already in the Active column);
    # the "include active" toggle brings them back. Drop before counts so tab numbers match the list.
    if not include_active:
        enriched = [d for d in enriched if not d["live"]]

    counts = dict(
        all=len(enriched),
        resolved=sum(1 for d in enriched if d["resolved"]),
        open=sum(1 for d in enriched if not d["resolved"]),
        attention=sum(1 for d in enriched if d["attention"]),
    )
    if filt == "unresolved":
        rows = [d for d in enriched if not d["resolved"]]
    elif filt == "attention":
        rows = [d for d in enriched if d["attention"]]
    elif filt == "resolved":
        rows = [d for d in enriched if d["resolved"]]
    else:
        rows = enriched

    # "recent"/"oldest" rank by last actual message; "updated" keeps the raw last-entry time
    def msg_ts(d):
        return d.get("last_msg") or d["last_activity"] or ""
    def upd_desc(d):  # last update (raw last-entry time), most-recent first — for tie-breaking
        return -(epoch_utc(d.get("last_activity") or d.get("last_msg") or "") or 0)
    if sort == "priority":
        rows.sort(key=lambda d: ((d["priority"] or 9), upd_desc(d)))
    elif sort == "oldest":
        rows.sort(key=lambda d: (msg_ts(d), upd_desc(d)))
    elif sort == "updated":
        rows.sort(key=lambda d: d["last_activity"] or "", reverse=True)
    else:  # recent — by last message
        rows.sort(key=lambda d: msg_ts(d), reverse=True)

    total = len(rows)
    page = rows[offset:offset + limit]
    return dict(rows=page, total=total, counts=counts,
                filtered_ids=[d["session_id"] for d in rows])


def search(c, q, limit=60):
    terms = re.findall(r"\w+", q or "")
    if not terms:
        return dict(rows=[])
    match = " ".join(t + "*" for t in terms)
    try:
        frows = c.execute(
            "SELECT rowid, bm25(session_fts) AS rank FROM session_fts "
            "WHERE session_fts MATCH ? ORDER BY rank LIMIT ?", (match, limit * 3)).fetchall()
    except sqlite3.OperationalError:
        return dict(rows=[])
    if not frows:
        return dict(rows=[])
    ids = [fr["rowid"] for fr in frows]
    srows = {r["id"]: r for r in c.execute(
        "SELECT * FROM session WHERE id IN (%s)" % ",".join("?" * len(ids)), ids)}
    gm = git_for(c, [srows[i]["cwd"] for i in ids if i in srows])
    mm = meta_map(c)
    now = time.time()
    scored = []
    for fr in frows:
        r = srows.get(fr["rowid"])
        if not r:
            continue
        # recency boost: penalize age so recent, well-matched sessions rank higher
        age_days = 0.0
        t = epoch_utc(r["last_activity"])
        if t is not None:
            age_days = max(0.0, (now - t) / 86400)
        scored.append((fr["rank"] + age_days * 0.03, r))
    scored.sort(key=lambda x: x[0])
    rows = [_row_dict(r, mm.get(r["session_id"], {}), gm) for _, r in scored[:limit]]
    return dict(rows=rows)


def set_meta(c, session_id, **kw):
    if not session_id:
        return
    row = c.execute("SELECT * FROM meta WHERE session_id=?", (session_id,)).fetchone()
    cur = dict(priority=row["priority"] if row else None,
               resolved=row["resolved"] if row else 0,
               note=row["note"] if row else None,
               resolved_at=row["resolved_at"] if row else None)
    now_iso = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    if "priority" in kw:
        cur["priority"] = kw["priority"]
    if "note" in kw:
        cur["note"] = kw["note"]
    if "resolved" in kw:
        newv = 1 if kw["resolved"] else 0
        if newv:
            cur["resolved_at"] = now_iso  # also on re-resolve: closes a session you'd reopened
        if not newv:
            cur["resolved_at"] = None
        cur["resolved"] = newv
    c.execute("INSERT INTO meta(session_id,priority,resolved,resolved_at,note,updated_at) "
              "VALUES(?,?,?,?,?,?) ON CONFLICT(session_id) DO UPDATE SET "
              "priority=excluded.priority,resolved=excluded.resolved,resolved_at=excluded.resolved_at,"
              "note=excluded.note,updated_at=excluded.updated_at",
              (session_id, cur["priority"], cur["resolved"], cur["resolved_at"], cur["note"], now_iso))
    c.commit()


# ---------------------------------------------------------------- http
class Handler(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def _host_ok(self):
        return self.headers.get("Host", "").split(":")[0] in ("127.0.0.1", "localhost")

    def _auth(self):
        return self.headers.get("X-Board-Token") == TOKEN

    def _send(self, code, body, ctype="application/json"):
        if isinstance(body, (dict, list)):
            body = json.dumps(body).encode()
        elif isinstance(body, str):
            body = body.encode()
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if not self._host_ok():
            return self._send(403, {"error": "bad host"})
        u = urllib.parse.urlparse(self.path)
        qs = urllib.parse.parse_qs(u.query)
        if u.path == "/":
            try:
                html = open(INDEX, encoding="utf-8").read().replace("__CSB_TOKEN__", TOKEN)
            except OSError:
                return self._send(500, "index.html missing", "text/plain")
            return self._send(200, html, "text/html; charset=utf-8")
        if not self._auth():
            return self._send(401, {"error": "unauthorized"})
        c = db()
        try:
            if u.path == "/api/active":
                return self._send(200, build_active(c))
            if u.path == "/api/history":
                return self._send(200, build_history(
                    c, qs.get("filter", ["unresolved"])[0], qs.get("sort", ["recent"])[0],
                    int(qs.get("limit", ["150"])[0]), int(qs.get("offset", ["0"])[0]),
                    include_active=qs.get("active", ["0"])[0] == "1"))
            if u.path == "/api/focus":
                return self._send(200, build_focus(c))
            if u.path == "/api/lessons":
                return self._send(200, lessons_view(c))
            if u.path == "/api/search":
                return self._send(200, search(c, qs.get("q", [""])[0]))
            return self._send(404, {"error": "not found"})
        finally:
            c.close()

    def do_POST(self):
        if not self._host_ok():
            return self._send(403, {"error": "bad host"})
        if not self._auth():
            return self._send(401, {"error": "unauthorized"})
        length = int(self.headers.get("Content-Length", "0") or "0")
        try:
            body = json.loads(self.rfile.read(length) or "{}")
        except Exception:
            return self._send(400, {"error": "bad json"})
        u = urllib.parse.urlparse(self.path)
        c = db()
        try:
            if u.path == "/api/meta":
                kw = {}
                for k in ("priority", "resolved", "note"):
                    if k in body:
                        kw[k] = body[k]
                if "note" in kw:
                    kw["note"] = clean(kw["note"], 500)
                set_meta(c, body.get("session_id"), **kw)
                return self._send(200, {"ok": True})
            if u.path == "/api/meta/bulk":
                ids = body.get("session_ids") or []
                val = 1 if body.get("resolved") else 0
                prev = [dict(session_id=sid, resolved=m.get("resolved", 0), resolved_at=m.get("resolved_at"))
                        for sid, m in ((sid, meta_map(c, [sid]).get(sid, {})) for sid in ids)]
                for sid in ids:
                    set_meta(c, sid, resolved=val)
                return self._send(200, {"ok": True, "count": len(ids), "prev": prev})
            if u.path == "/api/meta/restore":   # undo a bulk resolve: put resolved + resolved_at back exactly
                items = body.get("items") or []
                for it in items:
                    c.execute("UPDATE meta SET resolved=?, resolved_at=? WHERE session_id=?",
                              (1 if it.get("resolved") else 0, it.get("resolved_at"), it.get("session_id")))
                c.commit()
                return self._send(200, {"ok": True, "count": len(items)})
            if u.path == "/api/label":
                add_label(c, body.get("session_id"), body.get("urgent"), body.get("important"),
                          clear=bool(body.get("clear")))
                return self._send(200, {"ok": True})
            if u.path == "/api/triage/run":
                subprocess.Popen(["systemctl", "--user", "start", "--no-block", "session-board-triage.service"],
                                 stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                return self._send(200, {"ok": True})
            if u.path == "/api/rescan":
                changed, total = reindex(c)
                return self._send(200, {"ok": True, "changed": changed, "total": total})
            return self._send(404, {"error": "not found"})
        finally:
            c.close()


def main():
    c = db()
    init_db(c)
    t0 = time.time()
    changed, files = reindex(c, full="--reindex" in sys.argv)
    dt = time.time() - t0
    nsess = c.execute("SELECT COUNT(*) FROM session").fetchone()[0]
    print("scanned %d transcript files -> %d sessions (%d (re)parsed) in %.2fs" % (files, nsess, changed, dt))
    if "--reindex" in sys.argv:
        n = c.execute("SELECT COUNT(*) FROM session").fetchone()[0]
        by = c.execute("SELECT title_source,COUNT(*) FROM session GROUP BY title_source").fetchall()
        print("sessions in db: %d ; title sources: %s" % (n, {r[0]: r[1] for r in by}))
        c.close()
        return
    c.close()
    srv = ThreadingHTTPServer(("127.0.0.1", PORT), Handler)
    url = "http://127.0.0.1:%d/" % PORT
    print("\n  Agent Session Board")
    print("  %s" % url)
    print("  (localhost only, token-guarded; Ctrl-C to stop)\n")
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        print("\nbye")


if __name__ == "__main__":
    main()
