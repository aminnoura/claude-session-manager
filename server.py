#!/usr/bin/env python3
"""Mobile-friendly manager for Claude Code & Antigravity projects and sessions.

Reads ~/.claude/projects and ~/.gemini/antigravity, lets you browse, search,
continue and start sessions for both Claude Code and Antigravity (agy).
Run:  python3 server.py   then open the printed URL.
Standard library only.
"""
import functools, glob, json, os, platform, queue, re, secrets, shutil, socket, sqlite3, subprocess, sys, threading, time, uuid
from http.server import ThreadingHTTPServer, BaseHTTPRequestHandler
from http.cookies import SimpleCookie
from pathlib import Path
from urllib.parse import urlparse, parse_qs, unquote

HOME = Path.home()
ROOT = HOME / ".claude" / "projects"
TRASH = HOME / ".claude" / "session-manager-trash"
AGY_HOME = HOME / ".gemini" / "antigravity"
AGY_CLI_HOME = HOME / ".gemini" / "antigravity-cli"
AGY_HOMES = [AGY_CLI_HOME, AGY_HOME]

HERE = Path(__file__).resolve().parent
PORT = int(os.environ.get("PORT", "8787"))
HOST = os.environ.get("HOST", "127.0.0.1")
TOKEN_FILE = HERE / ".token"
DATA_FILE = HERE / ".data.json"
if not TOKEN_FILE.exists():
    TOKEN_FILE.write_text(secrets.token_urlsafe(16))
    TOKEN_FILE.chmod(0o600)
TOKEN = TOKEN_FILE.read_text().strip()

PROVIDERS = ("claude", "agy")
SID_RE = re.compile(r"[0-9a-fA-F-]{36}")
MODEL_RE = re.compile(r"[A-Za-z0-9.\-\[\]_/:]{1,80}")
CLAUDE_MODES = {"auto", "acceptEdits", "plan", "dontAsk", "manual", "bypassPermissions"}
AGY_MODES = {"default", "auto", "accept-edits", "plan", "sandbox", "turbo"}
EFFORTS = {"low", "medium", "high", "xhigh", "max"}
IMG_TYPES = ("image/jpeg", "image/png", "image/gif", "image/webp")

SERVER_STARTED = time.time()
_cache = {}       # path -> (mtime, size, summary)
_agy_cache = {}   # (sid, mtime, size, db_mtime) -> summary
_agy_models_cache = {"ts": 0.0, "models": None}
_lock = threading.Lock()
_data_lock = threading.RLock()   # held across load_data() -> save_data()
_prompt_cache = {}  # path -> (mtime, size, [(ts, text)])


def _locked(fn):
    @functools.wraps(fn)
    def inner(*a, **kw):
        with _data_lock:
            return fn(*a, **kw)
    return inner


def _find_bin(name, extra_candidates=()):
    found = shutil.which(name)
    if found:
        return found
    for c in extra_candidates:
        p = Path(c).expanduser()
        if p.is_file() and os.access(p, os.X_OK):
            return str(p)
    for pattern in (str(HOME / ".nvm/versions/node/*/bin" / name),):
        matches = sorted(glob.glob(pattern), reverse=True)
        if matches:
            return matches[0]
    return str(Path(extra_candidates[0]).expanduser()) if extra_candidates else name


CLAUDE = _find_bin("claude", [
    "~/.local/bin/claude",
    "/opt/homebrew/bin/claude",
    "/usr/local/bin/claude",
])
AGY = _find_bin("agy", [
    "~/.gemini/bin/agy",
    "~/.local/bin/agy",
    "/opt/homebrew/bin/agy",
    "/usr/local/bin/agy",
])

JOBS = {}  # job id -> {...}


# ---------------------------------------------------------------- storage

def load_data():
    try:
        d = json.loads(DATA_FILE.read_text())
    except Exception:
        d = {}
    d.setdefault("pins", [])
    d.setdefault("snippets", [])
    d.setdefault("notes", {})        # "key/sid" (claude legacy) or "provider/key/sid" -> text
    d.setdefault("archived", [])     # "key/sid" or "provider/key/sid"
    d.setdefault("settings", {})     # {"append": "..."}
    d.setdefault("titles", {})       # "agy/key/sid" -> custom title
    d.setdefault("deleted_agy", [])  # [sid, ...]
    d.setdefault("tags", {})         # "provider/key/sid" -> [tag, ...]
    d.setdefault("schedules", [])    # see add_schedule()
    d.setdefault("agy_web", {})      # copies of VS Code sessions made here: new sid -> {"from": sid, "n": messages}
    return d


def save_data(d):
    with _lock:
        tmp = DATA_FILE.with_suffix(".tmp")
        tmp.write_text(json.dumps(d, indent=1))
        tmp.chmod(0o600)
        tmp.replace(DATA_FILE)


def _item_keys(provider, key, sid):
    """Return canonical key and legacy key (for Claude backward compatibility)."""
    canon = f"{provider}/{key}/{sid}"
    legacy = f"{key}/{sid}" if provider == "claude" else None
    return canon, legacy


def _in_set(coll, provider, key, sid):
    canon, legacy = _item_keys(provider, key, sid)
    return canon in coll or (legacy is not None and legacy in coll)


def _get_map(mapping, provider, key, sid, default=""):
    canon, legacy = _item_keys(provider, key, sid)
    if canon in mapping:
        return mapping[canon]
    if legacy is not None and legacy in mapping:
        return mapping[legacy]
    return default


def _toggle_list(lst, provider, key, sid):
    canon, legacy = _item_keys(provider, key, sid)
    present = canon in lst or (legacy is not None and legacy in lst)
    lst[:] = [x for x in lst if x != canon and x != legacy]
    if not present:
        lst.append(canon)
    return not present


def _norm_provider(p):
    if p in PROVIDERS:
        return p
    raise ValueError(f"unknown provider: {p}")


# ---------------------------------------------------------------- shared helpers

def project_name(dirname, cwd):
    return cwd or dirname.replace("-", "/")


def key_for_cwd(cwd):
    return re.sub(r"[^a-zA-Z0-9]", "-", cwd)


def _tool_summary(name, inp):
    if not isinstance(inp, dict):
        return ""
    for k in ("description", "command", "CommandLine", "file_path", "Path", "TargetFile",
              "pattern", "Query", "query", "url", "Url", "prompt", "Prompt", "skill", "path", "DirectoryPath"):
        val = inp.get(k)
        if val:
            return _unquote_str(str(val))[:200]
    return ""


def _tool_input(inp):
    try:
        s = json.dumps(inp, indent=1, ensure_ascii=False)
    except Exception:
        s = str(inp)
    return s[:4000]


def _unquote_str(s):
    if isinstance(s, str) and len(s) >= 2 and s[0] == '"' and s[-1] == '"':
        try:
            v = json.loads(s)
            if isinstance(v, str):
                return v
        except Exception:
            pass
    return s


def _clean_agy_args(args):
    if not isinstance(args, dict):
        return {}
    return {k: _unquote_str(v) if isinstance(v, str) else v for k, v in args.items()}


def _iter_jsonl(path):
    with path.open(encoding="utf-8", errors="replace") as f:
        for line in f:
            try:
                yield json.loads(line)
            except Exception:
                continue


def _decorate(s, pins, data=None):
    s = dict(s)
    prov = s.get("provider", "claude")
    data = data or load_data()
    s["pinned"] = _in_set(pins, prov, s["key"], s["id"])
    s["archived"] = _in_set(data["archived"], prov, s["key"], s["id"])
    s["note"] = _get_map(data["notes"], prov, s["key"], s["id"], "")
    s["tags"] = _get_map(data["tags"], prov, s["key"], s["id"], [])
    s["running"] = any(j["sid"] == s["id"] and j["provider"] == prov and not j["done"] for j in JOBS.values())
    return s


# ---------------------------------------------------------------- Claude parsing

def _text_of(content):
    if isinstance(content, str):
        return content
    out = []
    for b in content or []:
        if isinstance(b, dict) and b.get("type") == "text":
            out.append(b.get("text", ""))
    return "\n".join(out)


def _is_noise(text):
    t = text.lstrip()
    return (not t) or t.startswith("<system-reminder>") or t.startswith("<local-command") \
        or t.startswith("Caveat:") or t.startswith("[Request interrupted") \
        or t.startswith("<task-notification>")


def _clean_user(text):
    m = re.search(r"<command-name>(.*?)</command-name>", text, re.S)
    if m:
        args = re.search(r"<command-args>(.*?)</command-args>", text, re.S)
        return (m.group(1).strip() + " " + (args.group(1).strip() if args else "")).strip()
    return re.sub(r"<system-reminder>.*?</system-reminder>", "", text, flags=re.S).strip()


def _result_text(c):
    if isinstance(c, str):
        return c
    out = []
    for b in c or []:
        if isinstance(b, dict):
            if b.get("type") == "text":
                out.append(b.get("text", ""))
            elif b.get("type") == "image":
                out.append("[image]")
    return "\n".join(out)


def claude_summarize(path: Path):
    st = path.stat()
    c = _cache.get(path)
    if c and c[0] == st.st_mtime and c[1] == st.st_size:
        return c[2]
    s = {"id": path.stem, "key": path.parent.name, "provider": "claude",
         "title": None, "first": None, "last_prompt": None,
         "cwd": None, "start": None, "end": None, "messages": 0, "cost": None, "branch": None,
         "model": None, "tokens_in": 0, "tokens_out": 0, "tools": 0, "ctx": 0}
    custom = False
    for o in _iter_jsonl(path):
        t = o.get("type")
        if t == "ai-title" and o.get("aiTitle"):
            if not custom:
                s["title"] = o["aiTitle"]
        elif t == "custom-title" and o.get("customTitle"):
            s["title"] = o["customTitle"]
            custom = True
        elif t == "last-prompt":
            s["last_prompt"] = o.get("lastPrompt")
        elif t == "cost-state":
            s["cost"] = o.get("totalCostUSD")
        elif t in ("user", "assistant") and not o.get("isSidechain"):
            ts = o.get("timestamp")
            if ts:
                s["start"] = s["start"] or ts
                s["end"] = ts
            s["cwd"] = s["cwd"] or o.get("cwd")
            s["branch"] = o.get("gitBranch") or s["branch"]
            msg = o.get("message") or {}
            if t == "user" and not o.get("isMeta"):
                txt = _text_of(msg.get("content"))
                if txt and not _is_noise(txt):
                    s["messages"] += 1
                    if not s["first"]:
                        s["first"] = _clean_user(txt)[:300]
            elif t == "assistant":
                if msg.get("model") and not msg["model"].startswith("<"):
                    s["model"] = msg["model"]
                u = msg.get("usage") or {}
                turn_in = (u.get("input_tokens") or 0) + (u.get("cache_creation_input_tokens") or 0) \
                    + (u.get("cache_read_input_tokens") or 0)
                s["tokens_in"] += turn_in
                s["tokens_out"] += u.get("output_tokens") or 0
                if turn_in:
                    s["ctx"] = turn_in + (u.get("output_tokens") or 0)
                for b in msg.get("content") or []:
                    if isinstance(b, dict) and b.get("type") == "tool_use":
                        s["tools"] += 1
    if not s["start"]:
        s["end"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(st.st_mtime))
    s["mtime"] = st.st_mtime
    s["size"] = st.st_size
    _cache[path] = (st.st_mtime, st.st_size, s)
    return s


def claude_session_files():
    if not ROOT.is_dir():
        return []
    return [f for d in ROOT.iterdir() if d.is_dir() for f in d.glob("*.jsonl")]


def claude_safe_dir(key):
    d = (ROOT / key).resolve()
    if d.parent != ROOT.resolve() or not d.is_dir():
        raise FileNotFoundError
    return d


def claude_session_path(key, sid):
    if not SID_RE.fullmatch(sid or ""):
        raise FileNotFoundError
    p = claude_safe_dir(key) / f"{sid}.jsonl"
    if not p.exists():
        raise FileNotFoundError
    return p


def claude_load_session(key, sid):
    p = claude_session_path(key, sid)
    msgs, by_id, files = [], {}, {}
    for o in _iter_jsonl(p):
        t = o.get("type")
        if t not in ("user", "assistant") or o.get("isSidechain"):
            continue
        content = (o.get("message") or {}).get("content")
        ts = o.get("timestamp")
        if t == "user":
            if isinstance(content, list):
                for b in content:
                    if isinstance(b, dict) and b.get("type") == "tool_result" and b.get("tool_use_id") in by_id:
                        tool = by_id[b["tool_use_id"]]
                        tool["result"] = _result_text(b.get("content"))[:6000]
                        tool["error"] = bool(b.get("is_error"))
            if o.get("isMeta"):
                continue
            txt = _text_of(content)
            imgs = sum(1 for b in content if isinstance(b, dict) and b.get("type") == "image") \
                if isinstance(content, list) else 0
            if txt and not _is_noise(txt):
                msgs.append({"role": "user", "text": _clean_user(txt), "ts": ts, "images": imgs})
            continue
        for b in content or []:
            if not isinstance(b, dict):
                continue
            if b.get("type") == "text" and b.get("text", "").strip():
                msgs.append({"role": "assistant", "text": b["text"], "ts": ts})
            elif b.get("type") == "tool_use":
                tool = {"id": b.get("id"), "name": b.get("name"),
                        "detail": _tool_summary(b.get("name"), b.get("input")),
                        "input": _tool_input(b.get("input"))}
                by_id[b.get("id")] = tool
                inp = b.get("input") if isinstance(b.get("input"), dict) else {}
                fp = inp.get("file_path") or inp.get("notebook_path")
                if fp and b.get("name") in ("Edit", "Write", "MultiEdit", "NotebookEdit"):
                    f = files.setdefault(fp, {"path": fp, "edits": 0, "created": False})
                    f["edits"] += 1
                    f["created"] = f["created"] or b.get("name") == "Write" and f["edits"] == 1
                if msgs and msgs[-1]["role"] == "tools":
                    msgs[-1]["tools"].append(tool)
                else:
                    msgs.append({"role": "tools", "tools": [tool], "ts": ts})
    data = load_data()
    pins = set(data["pins"])
    return {"summary": _decorate(claude_summarize(p), pins, data), "messages": msgs,
            "files": sorted(files.values(), key=lambda f: f["path"])}


# ---------------------------------------------------------------- Antigravity parsing

def _agy_parse_uri(uris_json):
    try:
        uris = json.loads(uris_json or "[]")
    except Exception:
        return None
    for u in uris:
        if isinstance(u, str) and u.startswith("file://"):
            p = unquote(urlparse(u).path)
            if p:
                return p
    return None


def _agy_iso_to_ts(s):
    if not s:
        return 0.0
    # Handles "2026-11-19 12:03:14.959307+00:00" or "2026-11-19T12:03:14Z"
    m = re.match(r"(\d{4}-\d{2}-\d{2})[T ](\d{2}:\d{2}:\d{2})", str(s))
    if not m:
        return 0.0
    try:
        import calendar
        t = time.strptime(f"{m.group(1)}T{m.group(2)}", "%Y-%m-%dT%H:%M:%S")
        return float(calendar.timegm(t))
    except Exception:
        return 0.0


def _agy_clean_user(text):
    if not isinstance(text, str):
        return ""
    m = re.search(r"<USER_REQUEST>\s*(.*?)\s*</USER_REQUEST>", text, re.S)
    if m:
        return m.group(1).strip()
    t = re.sub(r"<ADDITIONAL_METADATA>.*?</ADDITIONAL_METADATA>", "", text, flags=re.S)
    t = re.sub(r"<USER_SETTINGS_CHANGE>.*?</USER_SETTINGS_CHANGE>", "", t, flags=re.S)
    t = re.sub(r"<SYSTEM_MESSAGE>.*?</SYSTEM_MESSAGE>", "", t, flags=re.S)
    return t.strip()


def _agy_transcript_path(sid):
    if not SID_RE.fullmatch(sid or ""):
        return None
    best = None
    best_mtime = -1.0
    for home in AGY_HOMES:
        logs = home / "brain" / sid / ".system_generated" / "logs"
        for name in ("transcript.jsonl", "transcript_full.jsonl"):
            p = logs / name
            if p.exists():
                mt = p.stat().st_mtime
                if mt > best_mtime:
                    best = p
                    best_mtime = mt
                break
    return best


def _agy_db_rows(only_deleted=False):
    """Read top-level Antigravity conversations from both antigravity-cli and antigravity DBs (read-only)."""
    deleted = set(load_data().get("deleted_agy") or [])
    by_id = {}
    for home in AGY_HOMES:
        db = home / "conversation_summaries.db"
        if not db.is_file():
            continue
        con = None
        try:
            con = sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=3)
            con.row_factory = sqlite3.Row
            cur = con.execute(
                "SELECT conversation_id, title, preview, step_count, last_modified_time, "
                "workspace_uris, status, parent_conversation_id, nesting_depth, last_user_input_time "
                "FROM conversation_summaries "
                "WHERE (nesting_depth IS NULL OR nesting_depth = 0) "
                "AND (parent_conversation_id IS NULL OR parent_conversation_id = '') "
                "ORDER BY last_modified_time DESC"
            )
            for r in cur:
                sid = r["conversation_id"]
                if not sid or (sid in deleted) != only_deleted or not SID_RE.fullmatch(sid):
                    continue
                cwd = _agy_parse_uri(r["workspace_uris"])
                if not cwd:
                    continue
                row = {
                    "id": sid,
                    "cwd": cwd,
                    "key": key_for_cwd(cwd),
                    "title": (r["title"] or "").strip() or None,
                    "preview": (r["preview"] or "").strip() or None,
                    "step_count": r["step_count"] or 0,
                    "last_modified_time": r["last_modified_time"] or "",
                    "status": r["status"] or "",
                }
                prev = by_id.get(sid)
                if prev is None:
                    by_id[sid] = row
                else:
                    # Keep the fresher row, preserving non-empty title/preview from either DB
                    if _agy_iso_to_ts(row["last_modified_time"]) >= _agy_iso_to_ts(prev["last_modified_time"]):
                        row["title"] = row["title"] or prev["title"]
                        row["preview"] = row["preview"] or prev["preview"]
                        by_id[sid] = row
                    else:
                        prev["title"] = prev["title"] or row["title"]
                        prev["preview"] = prev["preview"] or row["preview"]
        except Exception:
            continue
        finally:
            if con is not None:
                try:
                    con.close()
                except Exception:
                    pass
    # Also include any active/recent in-memory agy jobs whose DB row hasn't flushed yet
    for j in [] if only_deleted else list(JOBS.values()):
        if j["provider"] == "agy" and j["sid"] and j["sid"] not in by_id and j["sid"] not in deleted:
            if SID_RE.fullmatch(j["sid"]):
                by_id[j["sid"]] = {
                    "id": j["sid"],
                    "cwd": j["cwd"],
                    "key": j["key"],
                    "title": j["title"],
                    "preview": j["title"],
                    "step_count": 1,
                    "last_modified_time": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(j["created"])),
                    "status": "",
                }
    rows = list(by_id.values())
    rows.sort(key=lambda r: -_agy_iso_to_ts(r["last_modified_time"]))
    return rows


def agy_summarize(row, titles=None):
    sid = row["id"]
    p = _agy_transcript_path(sid)
    st = p.stat() if p else None
    mtime = st.st_mtime if st else _agy_iso_to_ts(row["last_modified_time"])
    size = st.st_size if st else 0
    cache_key = (sid, mtime, size, row["last_modified_time"], row["title"])
    cached = _agy_cache.get(sid)
    if cached and cached[0] == cache_key:
        s = dict(cached[1])
    else:
        s = {
            "id": sid, "key": row["key"], "provider": "agy",
            "title": row["title"], "first": row["preview"], "last_prompt": None,
            "cwd": row["cwd"], "start": None, "end": None,
            "messages": 0, "cost": None, "branch": None,
            "model": None, "tokens_in": 0, "tokens_out": 0, "tools": 0, "ctx": 0,
            "mtime": mtime, "size": size,
        }
        if p:
            for o in _iter_jsonl(p):
                t = o.get("type")
                ts = o.get("created_at")
                if ts:
                    s["start"] = s["start"] or ts
                    s["end"] = ts
                if t == "USER_INPUT" and o.get("source") == "USER_EXPLICIT":
                    txt = _agy_clean_user(o.get("content") or "")
                    if txt:
                        s["messages"] += 1
                        if not s["first"]:
                            s["first"] = txt[:300]
                        s["last_prompt"] = txt[:300]
                elif t == "PLANNER_RESPONSE":
                    if o.get("model"):
                        s["model"] = o["model"]
                    tin = (o.get("input_tokens") or 0) + (o.get("cache_read_tokens") or 0)
                    tout = o.get("output_tokens") or 0
                    s["tokens_in"] += tin
                    s["tokens_out"] += tout
                    if tin:
                        s["ctx"] = tin + tout
                    tcs = o.get("tool_calls") or []
                    s["tools"] += len(tcs)
        if not s["end"]:
            s["end"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(mtime)) if mtime else None
        if s["messages"] == 0 and row["step_count"] > 0:
            s["messages"] = 1
        _agy_cache[sid] = (cache_key, dict(s))
    if titles is None:
        titles = load_data().get("titles") or {}
    custom = titles.get(f"agy/{s['key']}/{sid}")
    if custom:
        s["title"] = custom
    return s


def _agy_find_row(key, sid):
    if not SID_RE.fullmatch(sid or ""):
        raise FileNotFoundError
    for r in _agy_db_rows():
        if r["id"] == sid and (not key or r["key"] == key):
            return r
    # Fallback: newly created session whose DB row may not be flushed yet
    p = _agy_transcript_path(sid)
    if p:
        cwd = None
        for j in JOBS.values():
            if j["sid"] == sid and j["provider"] == "agy":
                cwd = j["cwd"]
                break
        return {
            "id": sid, "cwd": cwd or str(HOME), "key": key or key_for_cwd(cwd or str(HOME)),
            "title": None, "preview": None, "step_count": 1, "last_modified_time": "", "status": "",
        }
    raise FileNotFoundError


def _agy_store(sid):
    """Data folder that holds a conversation. The VS Code extension uses "antigravity", the CLI "antigravity-cli"."""
    for home in AGY_HOMES:
        if (home / "conversations" / f"{sid}.db").exists():
            return home.name
    for home in AGY_HOMES:
        if (home / "brain" / sid).is_dir():
            return home.name
    return AGY_CLI_HOME.name


def _agy_in_vscode(sid, data=None):
    return _agy_store(sid) == AGY_HOME.name and sid not in (data or load_data())["agy_web"]


def _agy_stall(rows, running):
    """Describe a conversation that stopped on an error or an unanswered approval, else None."""
    last = next((o for o in reversed(rows) if o.get("type") not in ("SYSTEM_MESSAGE", "CHECKPOINT")), None)
    if not last:
        return None
    if last.get("type") == "ERROR_MESSAGE" or last.get("status") in ("ERROR", "INVALID"):
        txt = str(last.get("error") or last.get("content") or "Unknown error")
        denied = "permission" in txt.lower() and "denied" in txt.lower()
        return {"kind": "denied" if denied else "error", "text": txt[:1200]}
    if last.get("type") == "PLANNER_RESPONSE" and last.get("tool_calls") and running:
        t = last["tool_calls"][0]
        return {"kind": "waiting", "text": f"{t.get('name')} {_tool_summary(t.get('name'), _clean_agy_args(t.get('args')))}".strip()[:600],
                "ts": last.get("created_at")}
    return None


def agy_load_session(key, sid):
    row = _agy_find_row(key, sid)
    p = _agy_transcript_path(sid)
    msgs, files, tail = [], {}, []
    if p:
        pending_tools = []
        for o in _iter_jsonl(p):
            t = o.get("type")
            ts = o.get("created_at")
            tail = tail[-11:] + [o]
            if t == "USER_INPUT" and o.get("source") == "USER_EXPLICIT":
                pending_tools = []
                txt = _agy_clean_user(o.get("content") or "")
                if txt:
                    msgs.append({"role": "user", "text": txt, "ts": ts, "images": 0})
            elif t == "PLANNER_RESPONSE":
                pending_tools = []
                txt = (o.get("content") or "").strip()
                if txt:
                    msgs.append({"role": "assistant", "text": txt, "ts": ts})
                tcs = o.get("tool_calls") or []
                if tcs:
                    group_tools = []
                    for idx, tc in enumerate(tcs):
                        name = tc.get("name") or "tool"
                        args = _clean_agy_args(tc.get("args") or {})
                        tid = f"{o.get('step_index', 0)}-{idx}"
                        tool = {
                            "id": tid, "name": name,
                            "detail": _tool_summary(name, args),
                            "input": _tool_input(args),
                        }
                        group_tools.append(tool)
                        pending_tools.append(tool)
                        fp = args.get("Path") or args.get("TargetFile") or args.get("file_path")
                        if fp and name in ("edit_file", "write_file", "replace_file_content",
                                           "multi_replace_file_content", "write_to_file"):
                            f = files.setdefault(fp, {"path": fp, "edits": 0, "created": False})
                            f["edits"] += 1
                            f["created"] = f["created"] or (name in ("write_file", "write_to_file") and f["edits"] == 1)
                    if msgs and msgs[-1]["role"] == "tools":
                        msgs[-1]["tools"].extend(group_tools)
                    else:
                        msgs.append({"role": "tools", "tools": group_tools, "ts": ts})
            elif t == "GENERIC" and pending_tools:
                res_txt = (o.get("content") or "").strip()
                if res_txt:
                    # Attach output to the tool(s) in the preceding turn
                    if len(pending_tools) == 1:
                        pending_tools[0]["result"] = res_txt[:6000]
                        pending_tools[0]["error"] = False
                    else:
                        for pt in pending_tools:
                            if "result" not in pt:
                                pt["result"] = res_txt[:3000]
                                pt["error"] = False
                pending_tools = []
    data = load_data()
    pins = set(data["pins"])
    origin = data["agy_web"].get(sid)
    if origin:  # a copy's own transcript starts at the copy, so show the original's messages before it
        try:
            old = agy_load_session(key, origin["from"])["messages"][:origin["n"]]
            msgs = old + [{"role": "note", "text": "Continued here as a copy of the VS Code chat"}] + msgs
        except FileNotFoundError:
            pass
    return {
        "vscode": _agy_in_vscode(sid, data),
        "stall": None if _is_running("agy", sid) else _agy_stall(tail, "RUNNING" in row["status"]),
        "summary": _decorate(agy_summarize(row, data.get("titles")), pins, data),
        "messages": msgs,
        "files": sorted(files.values(), key=lambda f: f["path"]),
    }


def agy_list_models(refresh=False):
    now = time.time()
    if not refresh and _agy_models_cache["models"] is not None and now < _agy_models_cache["ts"]:
        return _agy_models_cache["models"]
    models = []
    if Path(AGY).is_file() or shutil.which("agy"):
        try:
            r = subprocess.run([AGY, "models"], capture_output=True, text=True, timeout=12)
            if r.returncode == 0:
                for line in r.stdout.splitlines():
                    line = re.sub(r"\x1b\[[0-9;]*[a-zA-Z]|\r", "", line).strip()
                    # Columns are tab-separated in current agy versions, space-padded in older ones
                    m = re.match(r"^([a-zA-Z0-9._-]+)(?:\s*\t\s*|\s{2,})(.+)$", line)
                    if m:
                        models.append({"value": m.group(1), "label": m.group(2).strip(), "desc": m.group(1)})
        except Exception:
            pass
    ttl = 600
    if not models:
        ttl = 30  # the CLI failed: use a short built-in list and try again soon
        models = [
            {"value": "gemini-4-neon-medium", "label": "Gemini Neon (Medium)", "desc": "gemini-4-neon-medium"},
            {"value": "gemini-4-neon-high", "label": "Gemini Neon (High)", "desc": "gemini-4-neon-high"},
            {"value": "gemini-4-carbon-medium", "label": "Gemini Carbon (Medium)", "desc": "gemini-4-carbon-medium"},
            {"value": "gemini-helium-medium", "label": "Gemini Helium (Medium)", "desc": "gemini-helium-medium"},
            {"value": "claude-opus-5-5-medium", "label": "Claude Opus 5.5 (Medium)", "desc": "claude-opus-5-5-medium"},
        ]
    _agy_models_cache["ts"] = now + ttl  # expiry
    _agy_models_cache["models"] = models
    return models


# ---------------------------------------------------------------- unified queries

def all_summaries(data=None):
    data = data or load_data()
    titles = data.get("titles") or {}
    out = [claude_summarize(f) for f in claude_session_files()]
    out += [agy_summarize(r, titles) for r in _agy_db_rows()]
    return [x for x in out if x["messages"] > 0]


def list_projects():
    data = load_data()
    pins = set(data["pins"])
    titles = data.get("titles") or {}
    by_key = {}

    # Claude projects
    for d in ROOT.iterdir() if ROOT.is_dir() else []:
        if not d.is_dir():
            continue
        files = list(d.glob("*.jsonl"))
        if not files:
            continue
        sums = [claude_summarize(f) for f in files]
        sums = [x for x in sums if x["messages"] > 0] or sums
        cwd = next((x["cwd"] for x in sums if x["cwd"]), None)
        full = project_name(d.name, cwd)
        key = d.name
        entry = by_key.setdefault(key, {
            "key": key, "path": full, "name": Path(full).name or full,
            "sessions": 0, "claude_sessions": 0, "agy_sessions": 0,
            "last": 0.0, "cost": 0.0, "pinned": 0, "exists": Path(full).is_dir(),
        })
        entry["claude_sessions"] += len(sums)
        entry["sessions"] += len(sums)
        entry["last"] = max(entry["last"], max(x["mtime"] for x in sums))
        entry["cost"] += sum(x["cost"] or 0 for x in sums)
        entry["pinned"] += sum(1 for x in sums if _in_set(pins, "claude", key, x["id"]))

    # Antigravity projects
    for r in _agy_db_rows():
        s = agy_summarize(r, titles)
        key = s["key"]
        full = s["cwd"]
        entry = by_key.setdefault(key, {
            "key": key, "path": full, "name": Path(full).name or full,
            "sessions": 0, "claude_sessions": 0, "agy_sessions": 0,
            "last": 0.0, "cost": 0.0, "pinned": 0, "exists": Path(full).is_dir(),
        })
        entry["agy_sessions"] += 1
        entry["sessions"] += 1
        entry["last"] = max(entry["last"], s["mtime"])
        if _in_set(pins, "agy", key, s["id"]):
            entry["pinned"] += 1

    out = list(by_key.values())
    out.sort(key=lambda p: -p["last"])
    return out


def list_sessions(key):
    data = load_data()
    pins = set(data["pins"])
    titles = data.get("titles") or {}

    claude_sums = []
    cwd = None
    try:
        d = claude_safe_dir(key)
        claude_sums = [_decorate(claude_summarize(f), pins, data) for f in d.glob("*.jsonl")]
        claude_sums = [x for x in claude_sums if x["messages"] > 0]
        claude_sums.sort(key=lambda x: -x["mtime"])
        cwd = next((x["cwd"] for x in claude_sums if x["cwd"]), None)
    except FileNotFoundError:
        pass

    agy_sums = []
    for r in _agy_db_rows():
        if r["key"] == key:
            agy_sums.append(_decorate(agy_summarize(r, titles), pins, data))
            cwd = cwd or r["cwd"]
    agy_sums.sort(key=lambda x: -x["mtime"])

    if not claude_sums and not agy_sums:
        raise FileNotFoundError

    combined = sorted(claude_sums + agy_sums, key=lambda x: -x["mtime"])
    return {
        "key": key,
        "path": project_name(key, cwd),
        "sessions": combined,
        "claude_sessions": claude_sums,
        "agy_sessions": agy_sums,
    }


def recent_sessions(limit=80):
    data = load_data()
    pins, arch = set(data["pins"]), set(data["archived"])
    sums = all_summaries(data)
    sums.sort(key=lambda x: -x["mtime"])
    pinned = [_decorate(x, pins, data) for x in sums if _in_set(pins, x["provider"], x["key"], x["id"])]
    recent = [_decorate(x, pins, data) for x in sums if not _in_set(arch, x["provider"], x["key"], x["id"])][:limit]
    arch_count = sum(1 for x in sums if _in_set(arch, x["provider"], x["key"], x["id"]))
    return {"pinned": pinned, "recent": recent, "archived": arch_count}


def archived_sessions():
    data = load_data()
    pins, arch = set(data["pins"]), set(data["archived"])
    sums = [x for x in all_summaries(data) if _in_set(arch, x["provider"], x["key"], x["id"])]
    sums = [_decorate(x, pins, data) for x in sums]
    sums.sort(key=lambda x: -x["mtime"])
    return sums


def load_session(provider, key, sid):
    provider = _norm_provider(provider)
    if provider == "agy":
        return agy_load_session(key, sid)
    return claude_load_session(key, sid)


def stat_session(provider, key, sid):
    provider = _norm_provider(provider)
    if provider == "agy":
        p = _agy_transcript_path(sid)
        if p:
            st = p.stat()
            return {"mtime": st.st_mtime, "size": st.st_size}
        r = _agy_find_row(key, sid)
        return {"mtime": _agy_iso_to_ts(r["last_modified_time"]), "size": 0}
    st = claude_session_path(key, sid).stat()
    return {"mtime": st.st_mtime, "size": st.st_size}


def export_markdown(provider, key, sid):
    d = load_session(provider, key, sid)
    s = d["summary"]
    label = "Antigravity" if provider == "agy" else "Claude"
    out = [f"# {s['title'] or label + ' session'}", "",
           f"- Provider: `{label}`",
           f"- Session: `{s['id']}`", f"- Directory: `{s['cwd']}`", f"- Started: {s['start']}",
           f"- Model: {s['model'] or '?'}"]
    if s.get("cost") is not None:
        out.append(f"- Cost: ${s['cost'] or 0:.2f}")
    out.append("")
    for m in d["messages"]:
        if m["role"] == "tools":
            for t in m["tools"]:
                out.append(f"> 🔧 **{t['name']}** {t['detail']}")
            out.append("")
        elif m["role"] == "note":
            out += [f"*{m['text']}*", ""]
        else:
            out += [f"## {'You' if m['role'] == 'user' else label}", "", m["text"], ""]
    return "\n".join(out)


def search(q, provider_filter="all", limit=60):
    q = q.strip().lower()
    if len(q) < 2:
        return []
    hits = []
    data = load_data()
    titles = data.get("titles") or {}

    if provider_filter in ("all", "claude"):
        files = sorted(claude_session_files(), key=lambda f: -f.stat().st_mtime)
        for f in files:
            found = []
            with f.open(encoding="utf-8", errors="replace") as fh:
                for line in fh:
                    if q not in line.lower():
                        continue
                    try:
                        o = json.loads(line)
                    except Exception:
                        continue
                    if o.get("type") not in ("user", "assistant") or o.get("isSidechain") or o.get("isMeta"):
                        continue
                    txt = _text_of((o.get("message") or {}).get("content"))
                    if not txt or _is_noise(txt):
                        continue
                    i = txt.lower().find(q)
                    if i < 0:
                        continue
                    a = max(0, i - 80)
                    found.append({"role": o["type"], "snippet": ("…" if a else "") + txt[a:i + len(q) + 120]})
                    if len(found) >= 3:
                        break
            if found:
                s = claude_summarize(f)
                hits.append({"provider": "claude", "key": f.parent.name, "id": f.stem,
                             "title": s["title"] or s["first"], "cwd": s["cwd"],
                             "mtime": s["mtime"], "matches": found})

    if provider_filter in ("all", "agy"):
        for r in _agy_db_rows():
            p = _agy_transcript_path(r["id"])
            if not p:
                continue
            found = []
            with p.open(encoding="utf-8", errors="replace") as fh:
                for line in fh:
                    if q not in line.lower():
                        continue
                    try:
                        o = json.loads(line)
                    except Exception:
                        continue
                    t = o.get("type")
                    if t == "USER_INPUT" and o.get("source") == "USER_EXPLICIT":
                        role = "user"
                        txt = _agy_clean_user(o.get("content") or "")
                    elif t == "PLANNER_RESPONSE":
                        role = "assistant"
                        txt = (o.get("content") or "").strip()
                    else:
                        continue
                    if not txt:
                        continue
                    i = txt.lower().find(q)
                    if i < 0:
                        continue
                    a = max(0, i - 80)
                    found.append({"role": role, "snippet": ("…" if a else "") + txt[a:i + len(q) + 120]})
                    if len(found) >= 3:
                        break
            if found:
                s = agy_summarize(r, titles)
                hits.append({"provider": "agy", "key": s["key"], "id": s["id"],
                             "title": s["title"] or s["first"], "cwd": s["cwd"],
                             "mtime": s["mtime"], "matches": found})

    hits.sort(key=lambda h: -h["mtime"])
    return hits[:limit]


def stats():
    sums = all_summaries()
    days, projects, models = {}, {}, {}
    claude_cnt = agy_cnt = 0
    for s in sums:
        if s["provider"] == "agy":
            agy_cnt += 1
        else:
            claude_cnt += 1
        day = (s["start"] or s["end"] or "")[:10]
        if day:
            d = days.setdefault(day, {"day": day, "sessions": 0, "cost": 0.0})
            d["sessions"] += 1
            d["cost"] += s["cost"] or 0
        name = Path(s["cwd"] or s["key"]).name or s["key"]
        p = projects.setdefault(s["key"], {"key": s["key"], "name": name, "cost": 0.0,
                                           "sessions": 0, "claude_sessions": 0, "agy_sessions": 0})
        p["cost"] += s["cost"] or 0
        p["sessions"] += 1
        if s["provider"] == "agy":
            p["agy_sessions"] += 1
        else:
            p["claude_sessions"] += 1
        if s["model"]:
            models[s["model"]] = models.get(s["model"], 0) + 1
    today = time.strftime("%Y-%m-%d", time.gmtime())
    since = lambda n: time.strftime("%Y-%m-%d", time.gmtime(time.time() - n * 86400))
    period = lambda n: sum(d["cost"] for k, d in days.items() if k >= since(n))
    return {
        "cost_today": days.get(today, {}).get("cost", 0.0),
        "cost_week": period(6),
        "cost_month": period(29),
        "sessions": len(sums),
        "claude_sessions": claude_cnt,
        "agy_sessions": agy_cnt,
        "prompts": sum(s["messages"] for s in sums),
        "cost": sum(s["cost"] or 0 for s in sums),
        "tools": sum(s["tools"] for s in sums),
        "tokens_in": sum(s["tokens_in"] for s in sums),
        "tokens_out": sum(s["tokens_out"] for s in sums),
        "days": sorted(days.values(), key=lambda d: d["day"])[-30:],
        "projects": sorted(projects.values(), key=lambda p: (-p["cost"], -p["sessions"])),
        "models": sorted(({"model": k, "sessions": v} for k, v in models.items()), key=lambda m: -m["sessions"]),
    }


# ---------------------------------------------------------------- actions

def _assert_session_exists(provider, key, sid):
    provider = _norm_provider(provider)
    if provider == "agy":
        _agy_find_row(key, sid)
    else:
        claude_session_path(key, sid)


@_locked
def rename_session(provider, key, sid, title):
    provider = _norm_provider(provider)
    title = (title or "").strip()[:200]
    if not title:
        raise ValueError("empty title")
    if provider == "agy":
        _agy_find_row(key, sid)
        d = load_data()
        d["titles"][f"agy/{key}/{sid}"] = title
        save_data(d)
        return {"ok": True}
    p = claude_session_path(key, sid)
    with p.open("a", encoding="utf-8") as f:
        f.write(json.dumps({"type": "custom-title", "customTitle": title, "sessionId": sid}) + "\n")
    return {"ok": True}


@_locked
def delete_session(provider, key, sid):
    provider = _norm_provider(provider)
    if any(j["sid"] == sid and j["provider"] == provider and not j["done"] for j in JOBS.values()):
        raise ValueError("session is running")
    if provider == "agy":
        _agy_find_row(key, sid)
        d = load_data()
        if sid not in d["deleted_agy"]:
            d["deleted_agy"].append(sid)
        canon, _ = _item_keys("agy", key, sid)
        d["pins"] = [x for x in d["pins"] if x != canon]
        save_data(d)
        return {"ok": True}
    p = claude_session_path(key, sid)
    dest = TRASH / key
    dest.mkdir(parents=True, exist_ok=True)
    shutil.move(str(p), str(dest / p.name))
    side = p.with_suffix("")
    if side.is_dir():
        shutil.move(str(side), str(dest / side.name))
    d = load_data()
    canon, legacy = _item_keys("claude", key, sid)
    d["pins"] = [x for x in d["pins"] if x not in (canon, legacy)]
    save_data(d)
    return {"ok": True}


@_locked
def set_note(provider, key, sid, text):
    _assert_session_exists(provider, key, sid)
    d = load_data()
    canon, legacy = _item_keys(provider, key, sid)
    text = str(text or "").strip()[:4000]
    if legacy:
        d["notes"].pop(legacy, None)
    if text:
        d["notes"][canon] = text
    else:
        d["notes"].pop(canon, None)
    save_data(d)
    return {"note": text}


@_locked
def toggle_archive(provider, key, sid):
    _assert_session_exists(provider, key, sid)
    d = load_data()
    on = _toggle_list(d["archived"], provider, key, sid)
    save_data(d)
    return {"archived": on}


@_locked
def toggle_pin(provider, key, sid):
    _assert_session_exists(provider, key, sid)
    d = load_data()
    on = _toggle_list(d["pins"], provider, key, sid)
    save_data(d)
    return {"pinned": on}


@_locked
def save_settings(body):
    d = load_data()
    s = d["settings"]
    if "append" in body:
        s["append"] = str(body.get("append") or "")[:8000]
    if "fallback_model" in body:
        m = str(body.get("fallback_model") or "").strip()
        if m and not MODEL_RE.fullmatch(m):
            raise ValueError("invalid backup model")
        s["fallback_model"] = m
    if "max_budget" in body:
        raw = body.get("max_budget")
        try:
            b = float(raw) if raw not in (None, "") else 0.0
        except (TypeError, ValueError):
            raise ValueError("spend cap must be a number")
        if not 0 <= b <= 10000:
            raise ValueError("spend cap must be between 0 and 10000")
        s["max_budget"] = b
    save_data(d)
    return s


def _frontmatter_desc(path):
    try:
        head = path.read_text(encoding="utf-8", errors="replace")[:3000]
    except Exception:
        return ""
    m = re.search(r"^description:\s*(.+)$", head, re.M)
    if m:
        return m.group(1).strip().strip('"\'')[:160]
    body = re.sub(r"^---.*?---", "", head, flags=re.S).strip()
    return body.splitlines()[0][:160] if body else ""


BUILTIN_CLAUDE_COMMANDS = [
    ("compact", "Summarise the conversation to free up context. Add instructions after it to steer the summary."),
    ("init", "Create or update CLAUDE.md for this project."),
    ("review", "Review the current changes or a pull request."),
    ("security-review", "Security review of the pending changes on this branch."),
    ("context", "Show what is using the context window."),
    ("cost", "Show the cost and usage of this session."),
]

BUILTIN_AGY_COMMANDS = [
    ("plan", "Step-by-step planning before execution."),
    ("compact", "Compact or summarize the conversation to free up context."),
    ("goal", "Run a thorough, long-running task until the goal is fully achieved."),
    ("grill-me", "Interactive interview to align on design decisions."),
    ("boost", "Deep thinking, strategic planning, and rigorous verification."),
    ("learn", "Persist a correction or setup pattern for future tasks."),
    ("teamwork", "Coordinate a team of autonomous agents on a large project."),
    ("browser", "Web browsing or interacting with web applications."),
    ("schedule", "Set a recurring schedule or one-time timer."),
]


def list_commands(key, provider="claude"):
    provider = _norm_provider(provider or "claude")
    cwd = None
    if key:
        try:
            cwd = list_sessions(key)["path"]
        except Exception:
            cwd = None

    if provider == "agy":
        out = [{"name": c, "desc": d, "source": "built-in"} for c, d in BUILTIN_AGY_COMMANDS]
        seen = {c["name"] for c in out}
        skill_roots = [
            (AGY_HOME / "skills", "personal"),
            (HOME / ".agents" / "skills", "personal"),
            (AGY_HOME / "builtin" / "skills", "antigravity"),
        ]
        if cwd and Path(cwd).is_dir():
            skill_roots.insert(0, (Path(cwd) / ".agents" / "skills", "project"))
        for root, src in skill_roots:
            for f in sorted(root.glob("*/SKILL.md")) if root.is_dir() else []:
                name = f.parent.name
                if name not in seen:
                    seen.add(name)
                    out.append({"name": name, "desc": _frontmatter_desc(f), "source": src + " skill"})
        return out

    out = [{"name": c, "desc": d, "source": "built-in"} for c, d in BUILTIN_CLAUDE_COMMANDS]
    roots = [(HOME / ".claude", "personal")]
    if cwd and Path(cwd).is_dir():
        roots.append((Path(cwd) / ".claude", "project"))
    seen = {c["name"] for c in out}
    for root, src in roots:
        for f in sorted((root / "commands").rglob("*.md")) if (root / "commands").is_dir() else []:
            name = ":".join(f.relative_to(root / "commands").with_suffix("").parts)
            if name not in seen:
                seen.add(name)
                out.append({"name": name, "desc": _frontmatter_desc(f), "source": src})
        for f in sorted((root / "skills").glob("*/SKILL.md")) if (root / "skills").is_dir() else []:
            name = f.parent.name
            if name not in seen:
                seen.add(name)
                out.append({"name": name, "desc": _frontmatter_desc(f), "source": src + " skill"})
    return out


def _cmd(*args):
    try:
        r = subprocess.run(list(args), capture_output=True, text=True, timeout=5)
        return r.stdout.strip() if r.returncode == 0 else ""
    except Exception:
        return ""


def _agy_version():
    vf = HOME / ".gemini" / "bin" / "agy.version.json"
    if vf.is_file():
        try:
            v = json.loads(vf.read_text()).get("version")
            if v:
                return f"agy {v}"
        except Exception:
            pass
    return _cmd(AGY, "--version") or ""


def system_info():
    du = shutil.disk_usage(str(HOME))
    mem_total = mem_avail = None
    battery = None
    uptime = None

    if platform.system() == "Darwin":
        # macOS memory
        try:
            mt = _cmd("sysctl", "-n", "hw.memsize")
            if mt:
                mem_total = int(mt)
            vm = _cmd("vm_stat")
            ps_m = re.search(r"page size of (\d+) bytes", vm)
            page_size = int(ps_m.group(1)) if ps_m else 16384
            pages = {}
            for line in vm.splitlines():
                m = re.match(r"(.+?):\s+(\d+)\.", line)
                if m:
                    pages[m.group(1).strip()] = int(m.group(2))
            free_pages = pages.get("Pages free", 0) + pages.get("Pages inactive", 0) + pages.get("Pages speculative", 0)
            if free_pages:
                mem_avail = free_pages * page_size
        except Exception:
            pass
        # macOS battery
        try:
            pm = _cmd("pmset", "-g", "batt")
            m = re.search(r"(\d+)%;\s*([^;]+);", pm)
            if m:
                battery = {"percent": int(m.group(1)), "status": m.group(2).strip()}
        except Exception:
            pass
        # macOS uptime
        try:
            bt = _cmd("sysctl", "-n", "kern.boottime")
            m = re.search(r"sec\s*=\s*(\d+)", bt)
            if m:
                uptime = max(0.0, time.time() - int(m.group(1)))
        except Exception:
            pass
    else:
        # Linux
        mem = {}
        try:
            for line in Path("/proc/meminfo").read_text().splitlines():
                k, v = line.split(":", 1)
                mem[k] = int(v.split()[0]) * 1024
            mem_total = mem.get("MemTotal")
            mem_avail = mem.get("MemAvailable")
        except Exception:
            pass
        for b in sorted(Path("/sys/class/power_supply").glob("BAT*")) if Path("/sys/class/power_supply").is_dir() else []:
            try:
                battery = {"percent": int((b / "capacity").read_text()), "status": (b / "status").read_text().strip()}
                break
            except Exception:
                continue
        try:
            uptime = float(Path("/proc/uptime").read_text().split()[0])
        except Exception:
            pass

    return {
        "host": socket.gethostname(),
        "os": platform.system(),
        "uptime": uptime,
        "load": list(os.getloadavg()),
        "cpus": os.cpu_count(),
        "disk_total": du.total,
        "disk_free": du.free,
        "mem_total": mem_total,
        "mem_available": mem_avail,
        "battery": battery,
        "claude": _cmd(CLAUDE, "--version"),
        "agy": _agy_version(),
        "git": _cmd("git", "--version"),
        "python": sys.version.split()[0],
        "server_started": SERVER_STARTED,
        "running_jobs": sum(1 for j in JOBS.values() if not j["done"]),
    }


def stop_all():
    n = 0
    for j in JOBS.values():
        if not j["done"]:
            _stop_job(j)
            n += 1
    return {"stopped": n}


def _within_home(path):
    p = Path(path).expanduser().resolve()
    if p != HOME and HOME not in p.parents:
        raise ValueError("path must be inside your home folder")
    return p


def list_dirs(path, hidden=False):
    p = _within_home(path or str(HOME))
    if not p.is_dir():
        raise FileNotFoundError
    dirs = []
    try:
        for c in sorted(p.iterdir(), key=lambda x: x.name.lower()):
            if c.is_dir() and (hidden or not c.name.startswith(".")):
                dirs.append({"name": c.name, "path": str(c), "git": (c / ".git").exists()})
    except PermissionError:
        pass
    return {"path": str(p), "parent": str(p.parent) if p != HOME else None, "dirs": dirs,
            "git": (p / ".git").exists(), "key": key_for_cwd(str(p))}


def make_dir(parent, name):
    name = (name or "").strip()
    if not re.fullmatch(r"[A-Za-z0-9._\- ]{1,80}", name) or name in (".", ".."):
        raise ValueError("invalid folder name")
    p = _within_home(parent) / name
    p.mkdir(parents=False, exist_ok=False)
    return {"path": str(p)}


SECRET_RE = re.compile(r"(^|/)(\.env(\..+)?|\.token|\.data\.json|\.netrc|\.npmrc|id_[a-z0-9]+|.*\.(pem|key|p12|pfx|keystore|jks)"
                       r"|.*(credential|secret|service.?account).*)$", re.I)


def _looks_secret(path):
    return bool(SECRET_RE.search(path)) and not path.endswith((".example", ".sample", ".pub"))


def _git_changes(cwd):
    """(repo root, [(status code, [paths])]). A rename or copy lists the new path, then the old one."""
    def run(*args):
        r = subprocess.run(["git", "-C", cwd, *args], capture_output=True, text=True, timeout=20)
        if r.returncode:
            raise ValueError(r.stderr.strip()[-400:] or "git failed")
        return r.stdout
    try:
        top = run("rev-parse", "--show-toplevel").rstrip("\n")
        items = run("status", "--porcelain=v1", "-z", "--untracked-files=all").split("\0")
    except subprocess.TimeoutExpired:
        raise ValueError("git took too long")
    out, i = [], 0
    while i < len(items):
        it = items[i]
        i += 1
        if len(it) < 4:
            continue
        code, paths = it[:2], [it[3:]]
        if ("R" in code or "C" in code) and i < len(items):
            paths.append(items[i])
            i += 1
        out.append((code.strip(), paths))
    return top, out


def git_commit(key, message, files):
    message = str(message or "").strip()
    if not message:
        raise ValueError("write a commit message")
    if not isinstance(files, list) or not files:
        raise ValueError("choose at least one file")
    top, changes = _git_changes(str(_project_dir(key)))
    known = {ps[0]: (code, ps) for code, ps in changes}
    paths = []
    for f in files:
        if f not in known:
            raise ValueError(f"no longer changed: {f}. Refresh and try again")
        code, ps = known[f]
        paths += ps if "R" in code else ps[:1]
    git = ["git", "--literal-pathspecs", "-C", top]
    try:
        # Files already staged as deleted or renamed away are unknown to `git add`, so skip those
        addable = [x for x in paths if os.path.lexists(os.path.join(top, x))
                   or subprocess.run(git + ["ls-files", "--error-unmatch", "--", x],
                                     capture_output=True, timeout=20).returncode == 0]
        if addable:
            r = subprocess.run(git + ["add", "-A", "--"] + addable, capture_output=True, text=True, timeout=60)
            if r.returncode:
                raise ValueError(r.stderr.strip()[-600:] or "git add failed")
        r = subprocess.run(git + ["commit", "-m", message, "--"] + paths, capture_output=True, text=True, timeout=120)
    except subprocess.TimeoutExpired:
        raise ValueError("git took too long")
    if r.returncode:
        raise ValueError((r.stderr.strip() or r.stdout.strip())[-600:] or "git commit failed")
    return {"ok": True, "output": r.stdout.strip()[-600:]}


# ---------------------------------------------------------------- project files

TEXT_LIMIT = 400_000
RAW_TYPES = {".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".gif": "image/gif", ".webp": "image/webp"}


def _project_dir(key):
    p = Path(list_sessions(key)["path"])
    if not p.is_dir():
        raise ValueError("this project's folder no longer exists")
    return p.resolve()


def _project_file(key, rel):
    root = _project_dir(key)
    p = (root / (rel or "")).resolve()
    if p != root and root not in p.parents:
        raise ValueError("path is outside this project")
    if p == TOKEN_FILE.resolve():
        raise ValueError("this file holds the access token and is not shown")
    if not p.exists():
        raise FileNotFoundError
    return root, p


def browse_file(key, rel):
    root, p = _project_file(key, rel)
    base = {"root": str(root), "path": "" if p == root else str(p.relative_to(root))}
    try:
        if p.is_dir():
            entries = []
            for c in p.iterdir():
                if c.name in (".git", ".DS_Store"):
                    continue
                try:
                    st = c.stat()
                    entries.append({"name": c.name, "dir": c.is_dir(), "size": st.st_size, "mtime": st.st_mtime})
                except OSError:
                    continue
            entries.sort(key=lambda e: (not e["dir"], e["name"].lower()))
            return {**base, "type": "dir", "entries": entries[:2000]}
        if not p.is_file():
            raise ValueError("not a regular file")
        st = p.stat()
        base.update(size=st.st_size, mtime=st.st_mtime)
        if p.suffix.lower() in RAW_TYPES:
            return {**base, "type": "image"}
        with p.open("rb") as f:
            data = f.read(TEXT_LIMIT)
    except PermissionError:
        raise ValueError("macOS or file permissions do not allow reading this")
    if b"\0" in data[:8000]:
        return {**base, "type": "binary"}
    return {**base, "type": "text", "text": data.decode("utf-8", "replace"), "truncated": st.st_size > TEXT_LIMIT}


def raw_image(key, rel):
    _, p = _project_file(key, rel)
    ctype = RAW_TYPES.get(p.suffix.lower())
    if not ctype or not p.is_file() or p.stat().st_size > 30 * 1024 * 1024:
        raise ValueError("not a viewable image")
    return p.read_bytes(), ctype


# ---------------------------------------------------------------- tags, bulk actions, trash

@_locked
def set_tags(provider, key, sid, tags):
    _assert_session_exists(provider, key, sid)
    if not isinstance(tags, list):
        raise ValueError("tags must be a list")
    clean = []
    for t in tags:
        t = re.sub(r"\s+", " ", str(t)).strip().lstrip("#")[:30]
        if t and t.lower() not in [x.lower() for x in clean]:
            clean.append(t)
    d = load_data()
    canon, _ = _item_keys(provider, key, sid)
    if clean:
        d["tags"][canon] = clean[:10]
    else:
        d["tags"].pop(canon, None)
    save_data(d)
    return {"tags": clean[:10]}


@_locked
def bulk(action, items):
    if action not in ("archive", "pin", "delete"):
        raise ValueError("unknown action")
    if not isinstance(items, list) or not 0 < len(items) <= 500:
        raise ValueError("select between 1 and 500 sessions")
    done, errors = 0, []
    for it in items:
        try:
            prov, key, sid = _norm_provider(it.get("provider")), str(it.get("key")), str(it.get("id"))
            if action == "delete":
                delete_session(prov, key, sid)
            else:
                _assert_session_exists(prov, key, sid)
                d = load_data()
                lst = d["archived" if action == "archive" else "pins"]
                if not _in_set(lst, prov, key, sid):
                    lst.append(_item_keys(prov, key, sid)[0])
                    save_data(d)
            done += 1
        except FileNotFoundError:
            errors.append("a session was not found")
        except (ValueError, OSError) as e:
            errors.append(str(e))
    return {"done": done, "errors": errors}


def list_trash():
    out = []
    for f in TRASH.glob("*/*.jsonl") if TRASH.is_dir() else []:
        s = dict(claude_summarize(f))
        s["deleted"] = f.stat().st_ctime
        out.append(s)
    data = load_data()
    out += [agy_summarize(r, data["titles"]) for r in _agy_db_rows(only_deleted=True)]
    out.sort(key=lambda s: -(s.get("deleted") or s["mtime"]))
    return out


@_locked
def restore_session(provider, key, sid):
    provider = _norm_provider(provider)
    if not SID_RE.fullmatch(sid or ""):
        raise FileNotFoundError
    if provider == "agy":
        d = load_data()
        if sid not in d["deleted_agy"]:
            raise FileNotFoundError
        d["deleted_agy"].remove(sid)
        save_data(d)
        return {"ok": True}
    src_dir = (TRASH / key).resolve()
    src = src_dir / f"{sid}.jsonl"
    if src_dir.parent != TRASH.resolve() or not src.is_file():
        raise FileNotFoundError
    dest = ROOT / key
    dest.mkdir(parents=True, exist_ok=True)
    if (dest / src.name).exists():
        raise ValueError("a session with this ID already exists")
    side = src.with_suffix("")
    if side.is_dir() and not (dest / sid).exists():
        shutil.move(str(side), str(dest / sid))
    shutil.move(str(src), str(dest / src.name))
    return {"ok": True}


# ---------------------------------------------------------------- prompt history

def _prompts_in(path, provider):
    st = path.stat()
    c = _prompt_cache.get(path)
    if c and c[:2] == (st.st_mtime, st.st_size):
        return c[2]
    out = []
    for o in _iter_jsonl(path):
        if provider == "agy":
            if o.get("type") != "USER_INPUT" or o.get("source") != "USER_EXPLICIT":
                continue
            ts, txt = o.get("created_at"), _agy_clean_user(o.get("content") or "")
        else:
            if o.get("type") != "user" or o.get("isMeta") or o.get("isSidechain"):
                continue
            txt = _text_of((o.get("message") or {}).get("content"))
            if not txt or _is_noise(txt):
                continue
            ts, txt = o.get("timestamp"), _clean_user(txt)
        if txt:
            out.append((str(ts or ""), txt[:4000]))
    _prompt_cache[path] = (st.st_mtime, st.st_size, out)
    return out


def prompt_history(limit=200, sessions=60):
    """Your most recent distinct prompts, from the latest sessions of both agents."""
    sources = [(f, "claude") for f in sorted(claude_session_files(), key=lambda f: -f.stat().st_mtime)[:sessions]]
    sources += [(p, "agy") for p in (_agy_transcript_path(r["id"]) for r in _agy_db_rows()[:sessions]) if p]
    found = [(ts, txt, prov) for path, prov in sources for ts, txt in _prompts_in(path, prov)]
    found.sort(key=lambda x: x[0], reverse=True)
    seen, out = set(), []
    for ts, txt, prov in found:
        if txt not in seen:
            seen.add(txt)
            out.append({"ts": ts, "text": txt, "provider": prov})
            if len(out) >= limit:
                break
    return out


# ---------------------------------------------------------------- scheduled messages

SCHEDULE_GRACE = 2 * 3600  # still send if the computer woke up at most this late


def _is_running(provider, sid):
    return bool(sid) and any(j["sid"] == sid and j["provider"] == provider and not j["done"] for j in list(JOBS.values()))


@_locked
def add_schedule(body):
    provider = _norm_provider(body.get("provider"))
    text = str(body.get("text") or "").strip()
    if not text:
        raise ValueError("empty message")
    now = time.time()
    try:
        at = float(body.get("at"))
    except (TypeError, ValueError):
        raise ValueError("invalid time")
    if not now - 60 <= at <= now + 366 * 86400:
        raise ValueError("choose a time in the future, at most a year away")
    item = {"id": uuid.uuid4().hex, "at": at, "created": now, "status": "pending", "provider": provider,
            "text": text[:50000], "mode": str(body.get("mode") or "auto"),
            "model": str(body.get("model") or ""), "effort": str(body.get("effort") or "")}
    if body.get("sid"):
        key, sid = str(body.get("key")), str(body["sid"])
        _assert_session_exists(provider, key, sid)
        item.update(key=key, sid=sid, title=str(body.get("title") or "")[:200])
    else:
        cwd = _within_home(body.get("cwd") or "")
        if not cwd.is_dir():
            raise ValueError("folder does not exist")
        item.update(cwd=str(cwd), name=str(body.get("name") or "")[:120])
    d = load_data()
    if sum(x["status"] == "pending" for x in d["schedules"]) >= 100:
        raise ValueError("too many scheduled messages")
    d["schedules"].append(item)
    save_data(d)
    return item


def list_schedules():
    return sorted(load_data()["schedules"], key=lambda x: (x["status"] != "pending", x["at"] if x["status"] == "pending" else -x["at"]))


@_locked
def remove_schedule(item_id):
    d = load_data()
    keep = [x for x in d["schedules"] if x["id"] != item_id]
    if len(keep) == len(d["schedules"]):
        raise FileNotFoundError
    d["schedules"] = keep
    save_data(d)
    return {"ok": True}


@_locked
def _claim_due_schedules():
    """Mark due items before starting them, so a crash can never send one twice."""
    d, now, due, changed = load_data(), time.time(), [], False
    for x in d["schedules"]:
        if x["status"] != "pending" or x["at"] > now:
            continue
        if now - x["at"] > SCHEDULE_GRACE:
            x.update(status="missed", error="The computer was asleep, or the session was busy, for over 2 hours.")
        elif _is_running(x["provider"], x.get("sid")):
            continue  # wait for the current reply
        else:
            x["status"] = "sending"
            due.append(dict(x))
        changed = True
    if changed:
        old = sorted((x for x in d["schedules"] if x["status"] not in ("pending", "sending")), key=lambda x: -x["at"])[50:]
        drop = {x["id"] for x in old}
        d["schedules"] = [x for x in d["schedules"] if x["id"] not in drop]
        save_data(d)
    return due


@_locked
def _update_schedule(item_id, **kw):
    d = load_data()
    for x in d["schedules"]:
        if x["id"] == item_id:
            x.update(kw)
    save_data(d)


def run_due_schedules():
    for x in _claim_due_schedules():
        body = {k: x.get(k) for k in ("text", "mode", "model", "effort", "provider", "cwd", "name")}
        try:
            r = start_chat(x["provider"], x["key"], x["sid"], body) if x.get("sid") else start_new(body)
            _update_schedule(x["id"], status="sent", key=r["key"], job=r["job"],
                             **({"sid": r["sid"]} if r.get("sid") else {}))
        except FileNotFoundError:
            _update_schedule(x["id"], status="failed", error="The session or agent CLI was not found.")
        except Exception as e:
            _update_schedule(x["id"], status="failed", error=str(e)[:300])


def scheduler_loop():
    with _data_lock:
        d = load_data()
        stuck = [x for x in d["schedules"] if x["status"] == "sending"]
        for x in stuck:
            x.update(status="failed", error="The server restarted while sending this.")
        if stuck:
            save_data(d)
    while True:
        try:
            run_due_schedules()
        except Exception as e:
            print(f"scheduler: {e}", file=sys.stderr, flush=True)
        time.sleep(10)


def git_info(key):
    d = list_sessions(key)
    cwd = d["path"]
    if not Path(cwd).is_dir():
        return {"cwd": cwd, "repo": False}

    def g(*args, limit=200000):
        try:
            r = subprocess.run(["git", "-C", cwd, *args], capture_output=True, text=True, timeout=15)
            return r.stdout[:limit] if r.returncode == 0 else None
        except Exception:
            return None
    if g("rev-parse", "--is-inside-work-tree") is None:
        return {"cwd": cwd, "repo": False}
    changes = [{"code": c, "path": ps[0], "secret": any(_looks_secret(x) for x in ps)}
               for c, ps in _git_changes(cwd)[1]]
    return {"cwd": cwd, "repo": True, "changes": changes[:500], "branch": (g("branch", "--show-current") or "").strip(),
            "status": g("status", "--short", "--branch") or "", "log": g("log", "--oneline", "-15") or "",
            "stat": g("diff", "HEAD", "--stat") or "", "diff": g("diff", "HEAD") or ""}


# ---------------------------------------------------------------- chat jobs

def _content_from(body):
    content = []
    for img in body.get("images") or []:
        if img.get("media_type") in IMG_TYPES and img.get("data"):
            content.append({"type": "image", "source": {"type": "base64", "media_type": img["media_type"],
                                                         "data": img["data"]}})
    text = (body.get("text") or "").strip()
    for f in body.get("files") or []:
        name = re.sub(r"[^\w.\- ]", "_", str(f.get("name") or "file"))[:100]
        data = str(f.get("text") or "")[:400000]
        text += f"\n\n<attached-file name=\"{name}\">\n{data}\n</attached-file>"
    if text.strip():
        content.append({"type": "text", "text": text.strip()})
    if not content:
        raise ValueError("empty message")
    return content


def _agy_blocks_from(body):
    """Message content as Agent Client Protocol blocks."""
    parts = []
    text = (body.get("text") or "").strip()
    if text:
        parts.append(text)
    for f in body.get("files") or []:
        name = re.sub(r"[^\w.\- ]", "_", str(f.get("name") or "file"))[:100]
        data = str(f.get("text") or "")[:400000]
        parts.append(f"<attached-file name=\"{name}\">\n{data}\n</attached-file>")
    images = [{"type": "image", "mimeType": i["media_type"], "data": i["data"]} for i in body.get("images") or []
              if i.get("media_type") in IMG_TYPES and i.get("data")]
    if not parts and not images:
        raise ValueError("empty message")
    append = (load_data()["settings"].get("append") or "").strip()
    if append and body.get("custom", True) and not text.startswith("/"):
        parts.append(f"<user-instructions>\n{append}\n</user-instructions>")
    return ([{"type": "text", "text": "\n\n".join(parts)}] if parts else []) + images


def _prune_jobs():
    for k in [k for k, j in JOBS.items() if j["done"] and time.time() - j["created"] > 3 * 3600]:
        JOBS.pop(k, None)


def _claude_error(o):
    if o.get("subtype") == "error_max_budget_usd":
        return "Stopped: this message reached the spend cap set under More."
    errs = o.get("errors")
    return o.get("result") or ("; ".join(map(str, errs)) if isinstance(errs, list) else None) or o.get("subtype")


def _run_claude_job(cmd, cwd, content, key, sid, title):
    env = dict(os.environ)
    env["PATH"] = str(Path(CLAUDE).resolve().parent) + os.pathsep + str(Path(CLAUDE).parent) \
        + os.pathsep + env.get("PATH", "")
    proc = subprocess.Popen(cmd, cwd=cwd, env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                            stderr=subprocess.PIPE, text=True, bufsize=1)
    jid = uuid.uuid4().hex
    job = {"events": [], "done": False, "proc": proc, "created": time.time(),
           "provider": "claude", "key": key, "sid": sid,
           "title": title, "stopped": False, "cwd": cwd}
    JOBS[jid] = job
    proc.stdin.write(json.dumps({"type": "user", "message": {"role": "user", "content": content}}) + "\n")
    proc.stdin.close()

    def pump():
        for line in proc.stdout:
            try:
                o = json.loads(line)
            except Exception:
                continue
            t = o.get("type")
            if t == "system" and o.get("subtype") == "init":
                if o.get("session_id"):
                    job["sid"] = o["session_id"]
                job["events"].append({"kind": "init", "session_id": o.get("session_id"), "model": o.get("model")})
            elif t == "assistant":
                for b in (o.get("message") or {}).get("content") or []:
                    if b.get("type") == "text" and b.get("text", "").strip():
                        job["events"].append({"kind": "text", "text": b["text"]})
                    elif b.get("type") == "tool_use":
                        job["events"].append({"kind": "tool", "id": b.get("id"), "name": b.get("name"),
                                              "detail": _tool_summary(b.get("name"), b.get("input")),
                                              "input": _tool_input(b.get("input"))})
            elif t == "user":
                for b in (o.get("message") or {}).get("content") or []:
                    if isinstance(b, dict) and b.get("type") == "tool_result":
                        job["events"].append({"kind": "tool_result", "id": b.get("tool_use_id"),
                                              "result": _result_text(b.get("content"))[:6000],
                                              "error": bool(b.get("is_error"))})
            elif t == "result":
                if o.get("session_id"):
                    job["sid"] = o["session_id"]
                job["events"].append({"kind": "result", "session_id": o.get("session_id"),
                                      "is_error": o.get("is_error"), "cost": o.get("total_cost_usd"),
                                      "duration": o.get("duration_ms"),
                                      "error": _claude_error(o) if o.get("is_error") else None})
        proc.wait()
        err = proc.stderr.read().strip()
        if job["stopped"]:
            job["events"].append({"kind": "error", "text": "Stopped."})
        elif proc.returncode and err:
            job["events"].append({"kind": "error", "text": err[-1500:]})
        job["done"] = True
        job["finished"] = time.time()

    threading.Thread(target=pump, daemon=True).start()
    _prune_jobs()
    return jid


class AcpError(Exception):
    pass


def _acp_text(u):
    """Readable output of a finished ACP tool call."""
    raw = u.get("rawOutput")
    if isinstance(raw, str) and raw:
        return raw
    if isinstance(raw, dict) and raw.get("output"):
        return str(raw["output"])
    out = []
    for c in u.get("content") or []:
        if c.get("type") == "content" and (c.get("content") or {}).get("type") == "text":
            out.append(c["content"].get("text", ""))
        elif c.get("type") == "diff":
            out.append(f"{c.get('path')}\n{c.get('newText') or ''}")
    return "\n".join(out)


def _acp_error_text(e):
    if not isinstance(e, dict):
        return str(e)
    data = e.get("data")
    extra = data if isinstance(data, str) else (data or {}).get("message") or (data or {}).get("details") if isinstance(data, dict) else ""
    msg = str(e.get("message") or "Unknown error")
    return f"{msg}: {extra}" if extra and str(extra) not in msg else msg


class AgyJob:
    """One Antigravity reply, run through `agy acp` (Agent Client Protocol, JSON-RPC on stdio).

    Unlike `agy --print`, which refuses anything that needs approval, this lets the
    web app show permission requests and questions and send the user's answers back.
    """

    def __init__(self, cwd, key, sid, title, body):
        self.cwd, self.body, self.blocks = cwd, body, _agy_blocks_from(body)
        self.mode = body.get("mode") if body.get("mode") in AGY_MODES else "auto"
        store = _agy_store(sid) if sid else AGY_CLI_HOME.name
        # VS Code may have its own sessions open, and two writers could corrupt one, so continue in a copy
        self.fork = bool(sid) and _agy_in_vscode(sid)
        self.sid, self.key, self.title = sid, key, title
        cmd = [AGY, "acp", "--app-data-dir", store]
        if self.mode == "turbo":
            cmd.append("--dangerously-skip-permissions")
        elif self.mode == "sandbox":
            cmd.append("--sandbox")
        env = dict(os.environ)
        env["PATH"] = str(Path(AGY).resolve().parent) + os.pathsep + str(Path(AGY).parent) + os.pathsep + env.get("PATH", "")
        self.proc = subprocess.Popen(cmd, cwd=cwd, env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                     stderr=subprocess.PIPE, text=True, bufsize=1)
        self.lock, self.n, self.replies = threading.Lock(), 0, {}
        self.asks, self.live, self.tools, self.stderr = {}, False, {}, []
        self.allow_edits = False
        self.job = {"events": [], "done": False, "proc": self.proc, "created": time.time(), "provider": "agy",
                    "key": key, "sid": sid or "", "title": title, "stopped": False, "cwd": cwd, "agy": self}
        self.id = uuid.uuid4().hex
        JOBS[self.id] = self.job
        threading.Thread(target=self._read, daemon=True).start()
        threading.Thread(target=self._read_err, daemon=True).start()
        threading.Thread(target=self._run, daemon=True).start()
        _prune_jobs()

    # -- transport
    def _send(self, obj):
        with self.lock:
            try:
                self.proc.stdin.write(json.dumps({"jsonrpc": "2.0", **obj}) + "\n")
                self.proc.stdin.flush()
            except (OSError, ValueError):
                raise AcpError("Antigravity closed the connection")

    def _call(self, method, params, timeout=90):
        q = queue.Queue()
        with self.lock:
            self.n += 1
            i = self.n
            self.replies[i] = q
        self._send({"id": i, "method": method, "params": params})
        if self.replies is None or self.proc.poll() is not None and q.empty():
            q.put(None)
        try:
            r = q.get(timeout=timeout)
        except queue.Empty:
            raise AcpError(f"Antigravity did not respond ({method})")
        if r is None:
            raise AcpError(("".join(self.stderr).strip() or "Antigravity stopped unexpectedly")[-1500:])
        if "error" in r:
            raise AcpError(_acp_error_text(r["error"]))
        return r.get("result") or {}

    def _read_err(self):
        for line in self.proc.stderr:
            self.stderr = self.stderr[-40:] + [line]

    def _read(self):
        for line in self.proc.stdout:
            try:
                o = json.loads(line)
            except Exception:
                continue
            try:
                if "method" not in o:
                    q = self.replies.get(o.get("id"))
                    if q:
                        q.put(o)
                elif "id" in o:
                    self._request(o)
                elif o["method"] == "session/update" and self.live:
                    self._update((o.get("params") or {}).get("update") or {})
            except Exception as e:
                print(f"agy acp: {e!r}", file=sys.stderr, flush=True)
        for q in list(self.replies.values()):
            q.put(None)

    # -- what the agent sends
    def _emit(self, **ev):
        self.job["events"].append(ev)

    def _update(self, u):
        kind = u.get("sessionUpdate")
        if kind == "agent_message_chunk":
            text = (u.get("content") or {}).get("text")
            if text:
                self._emit(kind="delta", step=u.get("messageId"), text=text)
        elif kind in ("tool_call", "tool_call_update"):
            tid = str(u.get("toolCallId") or "")
            if tid not in self.tools:
                self.tools[tid] = "open"
                args = u.get("rawInput") or u.get("args") or {}
                name = u.get("name") or u.get("title") or "tool"
                self._emit(kind="tool", id=tid, name=name, input=_tool_input(args),
                           detail=_tool_summary(name, args) or u.get("title") or "")
            if u.get("status") in ("completed", "failed") and self.tools[tid] == "open":
                self.tools[tid] = "closed"
                self._emit(kind="tool_result", id=tid, result=_acp_text(u)[:6000], error=u["status"] == "failed")

    def _edit_in_project(self, call):
        paths = [x.get("path") for x in call.get("locations") or []]
        root = Path(self.cwd).resolve()
        return call.get("kind") == "edit" and bool(paths) and all(
            p and root in (root / p).resolve().parents for p in paths)

    def _request(self, o):
        method, params, rid = o["method"], o.get("params") or {}, o["id"]
        if method == "session/request_permission":
            call, options = params.get("toolCall") or {}, params.get("options") or []
            safe_edit = self._edit_in_project(call)
            allow = next((x for x in options if x.get("kind") == "allow_once"), None)
            if self.allow_edits and safe_edit and allow:
                return self._send({"id": rid, "result": {"outcome": {"outcome": "selected", "optionId": allow["optionId"]}}})
            args = call.get("rawInput") or {}
            detail = args.get("CommandLine") or "\n".join(x.get("path", "") for x in call.get("locations") or []) \
                or _tool_input(args)
            diffs = [{"path": c.get("path"), "old": (c.get("oldText") or "")[:20000], "new": (c.get("newText") or "")[:20000]}
                     for c in call.get("content") or [] if c.get("type") == "diff"]
            ask = {"type": "permission", "title": call.get("title") or call.get("name") or "Action", "tool": call.get("kind"),
                   "detail": str(detail)[:6000], "diffs": diffs[:20], "allow_edits": bool(safe_edit and allow),
                   "options": [{"id": x.get("optionId"), "name": x.get("name"), "kind": x.get("kind")} for x in options]}
        elif method == "elicitation/create" and params.get("mode", "form") == "form":
            ask = {"type": "question", "title": params.get("message") or "Antigravity has a question",
                   "schema": params.get("requestedSchema") or {}}
        else:
            return self._send({"id": rid, "error": {"code": -32601, "message": "not supported by this client"}})
        aid = uuid.uuid4().hex
        self.asks[aid] = (rid, ask)
        self._emit(kind="ask", id=aid, **{k: v for k, v in ask.items()})

    # -- what the user sends
    def answer(self, aid, body):
        with _data_lock:  # a double tap must not answer twice
            if aid not in self.asks or self.job["done"]:
                raise ValueError("this request was already answered or has ended")
            rid, ask = self.asks[aid]
            if ask["type"] == "permission":
                if body.get("allow_edits") and ask["allow_edits"]:
                    self.allow_edits = True
                    opt = next(x for x in ask["options"] if x["kind"] == "allow_once")
                    label = "Accepted, with all further file edits in this reply"
                else:
                    opt = next((x for x in ask["options"] if x["id"] == body.get("option")), None)
                    if not opt:
                        raise ValueError("unknown option")
                    label = opt["name"]
                result = {"outcome": {"outcome": "selected", "optionId": opt["id"]}}
            elif isinstance(body.get("content"), dict):
                props = ask["schema"].get("properties") or {}
                result = {"action": "accept", "content": {k: v for k, v in body["content"].items() if k in props}}
                label = "Answered"
            else:
                result, label = {"action": "decline"}, "Skipped"
            del self.asks[aid]
        self._send({"id": rid, "result": result})
        self._emit(kind="answered", id=aid, label=label)
        if self.allow_edits:  # also clear edits that were already waiting
            for other, (_, a) in list(self.asks.items()):
                if a.get("allow_edits"):
                    self.answer(other, {"allow_edits": True})
        return {"ok": True}

    def stop(self):
        def work():
            try:
                self._send({"method": "session/cancel", "params": {"sessionId": self.sid}})
                for aid, (rid, ask) in list(self.asks.items()):
                    self._send({"id": rid, "result": {"outcome": {"outcome": "cancelled"}} if ask["type"] == "permission"
                                else {"action": "cancel"}})
            except AcpError:
                pass
            for _ in range(50):
                if self.job["done"]:
                    return
                time.sleep(0.1)
            self.proc.terminate()
        threading.Thread(target=work, daemon=True).start()

    # -- the turn
    def _open(self):
        self._call("initialize", {"protocolVersion": 1, "clientCapabilities": {
            "fs": {"readTextFile": False, "writeTextFile": False}, "terminal": False, "elicitation": {"form": {}}},
            "clientInfo": {"name": "agent-sessions", "version": "1"}})
        where = {"cwd": self.cwd, "mcpServers": []}
        if not self.sid:
            self.sid = self._call("session/new", where)["sessionId"]
        elif self.fork:
            try:
                n = len(agy_load_session(self.key, self.sid)["messages"])
            except Exception:
                n = 0
            new = self._call("session/fork", {"sessionId": self.sid, **where})["sessionId"]
            with _data_lock:
                d = load_data()
                d["agy_web"][new] = {"from": self.sid, "n": n}
                d["titles"][f"agy/{self.key}/{new}"] = f"{(self.title or 'Session')[:180]} (web copy)"
                save_data(d)
            self.sid = new
        else:
            self._call("session/resume", {"sessionId": self.sid, **where})
        self.job["sid"] = self.sid
        self._emit(kind="init", session_id=self.sid, model=self.body.get("model") or None)
        s = {"sessionId": self.sid}
        if self.body.get("model"):
            self._call("session/set_model", {**s, "modelId": str(self.body["model"])})
        if self.body.get("effort") in EFFORTS:
            self._call("session/set_config_option", {**s, "configId": "thought_level",
                                                     "value": "xhigh" if self.body["effort"] == "max" else self.body["effort"]})
        self._call("session/set_mode", {**s, "modeId": "auto" if self.mode in ("turbo", "sandbox") else self.mode})

    def _run(self):
        t0, error = time.time(), None
        try:
            self._open()
            self.live = True
            r = self._call("session/prompt", {"sessionId": self.sid, "prompt": self.blocks}, timeout=None)
            reason = r.get("stopReason")
            if reason in ("max_tokens", "max_turn_requests"):
                error = "The reply was cut off because it reached a length limit."
            elif reason == "refusal":
                error = "Antigravity declined to answer this."
        except Exception as e:
            error = str(e) or repr(e)
        if self.job["stopped"]:
            self._emit(kind="error", text="Stopped.")
        else:
            self._emit(kind="result", session_id=self.sid or None, is_error=bool(error), cost=None, error=error,
                       duration=int((time.time() - t0) * 1000), retry=bool(error),
                       prompt=str(self.body.get("text") or "")[:50000] if error else None,
                       progressed=any(e["kind"] in ("delta", "tool") for e in self.job["events"]))
            self.job["error"] = error
        self.asks.clear()
        self.job["done"], self.job["finished"] = True, time.time()
        try:
            self.proc.stdin.close()
            self.proc.wait(timeout=10)
        except Exception:
            self.proc.terminate()


def _stop_job(j):
    j["stopped"] = True
    if j.get("agy"):
        j["agy"].stop()
    else:
        j["proc"].terminate()


def _claude_flags(body):
    flags = ["--input-format", "stream-json", "--output-format", "stream-json", "--verbose"]
    mode = body.get("mode") if body.get("mode") in CLAUDE_MODES else "auto"
    flags += ["--permission-mode", mode]
    if body.get("model") and MODEL_RE.fullmatch(str(body["model"])):
        flags += ["--model", body["model"]]
    if body.get("effort") in EFFORTS:
        flags += ["--effort", body["effort"]]
    st = load_data()["settings"]
    append = (st.get("append") or "").strip()
    if append and body.get("custom", True):
        flags += ["--append-system-prompt", append]
    if st.get("fallback_model") and st["fallback_model"] != body.get("model"):
        flags += ["--fallback-model", st["fallback_model"]]
    if st.get("max_budget"):
        flags += ["--max-budget-usd", f"{st['max_budget']:g}"]
    return flags


def start_chat(provider, key, sid, body):
    provider = _norm_provider(provider)
    if any(j["sid"] == sid and j["provider"] == provider and not j["done"] for j in JOBS.values()):
        raise ValueError(f"{'Antigravity' if provider == 'agy' else 'Claude'} is already working in this session")
    if provider == "agy":
        row = _agy_find_row(key, sid)
        s = agy_summarize(row)
        cwd = s["cwd"] or str(HOME)
        if not Path(cwd).is_dir():
            cwd = str(HOME)
        return {"job": AgyJob(cwd, key, sid, s["title"] or s["first"], body).id, "key": key, "provider": "agy"}

    p = claude_session_path(key, sid)
    s = claude_summarize(p)
    cwd = s["cwd"] or str(HOME)
    if not Path(cwd).is_dir():
        cwd = str(HOME)
    cmd = [CLAUDE, "-p", "--resume", sid] + _claude_flags(body)
    if body.get("fork"):
        cmd.append("--fork-session")
    return {"job": _run_claude_job(cmd, cwd, _content_from(body), key, sid, s["title"] or s["first"]),
            "key": key, "provider": "claude"}


def start_new(body):
    provider = _norm_provider(body.get("provider") or "claude")
    cwd = _within_home(body.get("cwd") or str(HOME))
    if not cwd.is_dir():
        raise ValueError("folder does not exist")
    key = key_for_cwd(str(cwd))
    name = (body.get("name") or "").strip()
    title = name or (body.get("text") or "New session")[:80]

    if provider == "agy":
        jid = AgyJob(str(cwd), key, "", title, body).id
        # Wait briefly for init event so we can return the real conversation_id if it arrives fast
        deadline = time.time() + 4.0
        while time.time() < deadline and not JOBS[jid]["sid"] and not JOBS[jid]["done"]:
            time.sleep(0.05)
        sid = JOBS[jid]["sid"]
        if sid and name:
            with _data_lock:
                d = load_data()
                d["titles"][f"agy/{key}/{sid}"] = name[:200]
                save_data(d)
        return {"job": jid, "key": key, "sid": sid, "provider": "agy"}

    sid = str(uuid.uuid4())
    content = _content_from(body)
    cmd = [CLAUDE, "-p", "--session-id", sid] + _claude_flags(body)
    if name:
        cmd += ["--name", name[:120]]
    return {"job": _run_claude_job(cmd, str(cwd), content, key, sid, title),
            "key": key, "sid": sid, "provider": "claude"}


def jobs_list():
    out = []
    for jid, j in sorted(JOBS.items(), key=lambda x: -x[1]["created"]):
        out.append({"job": jid, "provider": j["provider"], "key": j["key"], "sid": j["sid"],
                    "title": j["title"], "done": j["done"], "created": j["created"],
                    "finished": j.get("finished"), "cwd": j["cwd"], "events": len(j["events"]),
                    "error": j.get("error"), "waiting": len(j["agy"].asks) if j.get("agy") else 0})
    return out


# ---------------------------------------------------------------- http

MANIFEST = {
    "name": "Agent Sessions", "short_name": "Sessions", "start_url": "/", "display": "standalone",
    "background_color": "#f5f3ee", "theme_color": "#f5f3ee",
    "icons": [{"src": "/icon.svg", "sizes": "any", "type": "image/svg+xml", "purpose": "any maskable"}],
}
ICON = ('<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 512 512"><rect width="512" height="512" rx="112" '
        'fill="#c96442"/><path d="M256 104l30 92 96-6-78 56 32 92-80-56-80 56 32-92-78-56 96 6z" fill="#fff"/>'
        '<rect x="136" y="368" width="240" height="28" rx="14" fill="#fff" opacity=".85"/></svg>')


def _parse_session_route(r):
    """Support both /api/<op>/<provider>/<key>/<sid> and legacy /api/<op>/<key>/<sid>."""
    if len(r) == 4 and r[1] in PROVIDERS:
        return r[1], r[2], r[3]
    if len(r) == 3:
        return "claude", r[1], r[2]
    return None


class H(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *a):
        pass

    def _authed(self, qs):
        if qs.get("t", [None])[0] == TOKEN:
            return "set"
        c = SimpleCookie(self.headers.get("Cookie", ""))
        return "ok" if c.get("cst") and c["cst"].value == TOKEN else None

    def _send(self, code, body, ctype="application/json", cookie=False, extra=None):
        data = body.encode() if isinstance(body, str) else body
        self.send_response(code)
        self.send_header("Content-Type", ctype + "; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        if cookie:
            self.send_header("Set-Cookie", f"cst={TOKEN}; Path=/; Max-Age=31536000; HttpOnly; Secure; SameSite=Strict"
                             if self.headers.get("X-Forwarded-Proto") == "https" or self.headers.get("Tailscale-User-Login")
                             else f"cst={TOKEN}; Path=/; Max-Age=31536000; HttpOnly; SameSite=Strict")
        self.end_headers()
        self.wfile.write(data)

    def _json(self, obj, code=200):
        return self._send(code, json.dumps(obj))

    def do_GET(self):
        u = urlparse(self.path)
        qs = parse_qs(u.query)
        parts = [unquote(x) for x in u.path.strip("/").split("/") if x]
        if parts == ["manifest.json"]:
            return self._send(200, json.dumps(MANIFEST), "application/manifest+json")
        if parts == ["icon.svg"]:
            return self._send(200, ICON, "image/svg+xml")
        auth = self._authed(qs)
        if not auth:
            return self._send(401, "<meta name=viewport content='width=device-width'><h3 style='font-family:sans-serif'>"
                                   "Open the link with ?t=TOKEN printed by the server.</h3>", "text/html")
        q = lambda k, d="": qs.get(k, [d])[0]
        try:
            if not parts or parts[0] != "api":
                return self._send(200, (HERE / "index.html").read_text(), "text/html", cookie=auth == "set")
            r = parts[1:]
            if r == ["projects"]:
                return self._json(list_projects())
            if len(r) == 2 and r[0] == "projects":
                return self._json(list_sessions(r[1]))
            if r == ["recent"]:
                return self._json(recent_sessions())
            if r == ["archived"]:
                return self._json(archived_sessions())
            if r == ["commands"]:
                return self._json(list_commands(q("key"), q("provider", "claude")))
            if r == ["models"]:
                prov = q("provider", "agy")
                return self._json(agy_list_models(q("refresh") == "1") if prov == "agy" else [])
            if r == ["system"]:
                return self._json(system_info())
            if r and r[0] == "session":
                sp = _parse_session_route(r)
                if sp:
                    return self._json(load_session(*sp))
            if r and r[0] == "stat":
                sp = _parse_session_route(r)
                if sp:
                    return self._json(stat_session(*sp))
            if r and r[0] == "export":
                sp = _parse_session_route(r)
                if sp:
                    md = export_markdown(*sp)
                    return self._send(200, md, "text/markdown",
                                      extra={"Content-Disposition": f"attachment; filename=\"session-{sp[2][:8]}.md\""})
            if r == ["search"]:
                return self._json(search(q("q"), q("provider", "all")))
            if r == ["prompts"]:
                return self._json(prompt_history())
            if r == ["trash"]:
                return self._json(list_trash())
            if r == ["schedules"]:
                return self._json(list_schedules())
            if len(r) == 2 and r[0] == "files":
                return self._json(browse_file(r[1], q("path")))
            if len(r) == 2 and r[0] == "raw":
                data, ctype = raw_image(r[1], q("path"))
                return self._send(200, data, ctype)
            if r == ["stats"]:
                return self._json(stats())
            if r == ["dirs"]:
                return self._json(list_dirs(q("path"), q("hidden") == "1"))
            if len(r) == 2 and r[0] == "git":
                return self._json(git_info(r[1]))
            if r == ["data"]:
                return self._json(load_data())
            if r == ["jobs"]:
                return self._json(jobs_list())
            if len(r) == 2 and r[0] == "job" and r[1] in JOBS:
                j = JOBS[r[1]]
                start = int(q("from", "0") or 0)
                return self._json({"events": j["events"][start:], "done": j["done"],
                                   "sid": j["sid"], "key": j["key"], "provider": j["provider"]})
            return self._json({"error": "not found"}, 404)
        except FileNotFoundError:
            return self._json({"error": "not found"}, 404)
        except ValueError as e:
            return self._json({"error": str(e)}, 400)

    def do_POST(self):
        u = urlparse(self.path)
        n = int(self.headers.get("Content-Length") or 0)
        if n > 60 * 1024 * 1024:
            self.close_connection = True
            return self._json({"error": "too large"}, 413)
        raw = self.rfile.read(n) if n else b""
        if self._authed({}) != "ok":
            return self._json({"error": "unauthorized"}, 401)
        parts = [unquote(x) for x in u.path.strip("/").split("/") if x]
        try:
            body = json.loads(raw or b"{}")
            r = parts[1:] if parts and parts[0] == "api" else []
            if r and r[0] == "chat":
                sp = _parse_session_route(r)
                if sp:
                    return self._json(start_chat(sp[0], sp[1], sp[2], body))
            if r == ["new"]:
                return self._json(start_new(body))
            if len(r) == 3 and r[0] == "stop" and r[1] == "job" and r[2] in JOBS:
                j = JOBS[r[2]]
                if not j["done"]:
                    _stop_job(j)
                return self._json({"ok": True})
            if len(r) == 3 and r[0] == "answer" and r[1] in JOBS and JOBS[r[1]].get("agy"):
                return self._json(JOBS[r[1]]["agy"].answer(r[2], body))
            if r and r[0] == "rename":
                sp = _parse_session_route(r)
                if sp:
                    return self._json(rename_session(sp[0], sp[1], sp[2], body.get("title")))
            if r and r[0] == "delete":
                sp = _parse_session_route(r)
                if sp:
                    return self._json(delete_session(sp[0], sp[1], sp[2]))
            if r and r[0] == "pin":
                sp = _parse_session_route(r)
                if sp:
                    return self._json(toggle_pin(sp[0], sp[1], sp[2]))
            if r and r[0] == "archive":
                sp = _parse_session_route(r)
                if sp:
                    return self._json(toggle_archive(sp[0], sp[1], sp[2]))
            if r and r[0] == "note":
                sp = _parse_session_route(r)
                if sp:
                    return self._json(set_note(sp[0], sp[1], sp[2], body.get("text")))
            if r and r[0] in ("tags", "restore"):
                sp = _parse_session_route(r)
                if sp:
                    return self._json(set_tags(*sp, body.get("tags")) if r[0] == "tags" else restore_session(*sp))
            if r == ["bulk"]:
                return self._json(bulk(body.get("action"), body.get("items")))
            if r == ["schedule"]:
                return self._json(add_schedule(body))
            if len(r) == 2 and r[0] == "unschedule":
                return self._json(remove_schedule(r[1]))
            if len(r) == 2 and r[0] == "commit":
                return self._json(git_commit(r[1], body.get("message"), body.get("files")))
            if r == ["settings"]:
                return self._json(save_settings(body))
            if r == ["stopall"]:
                return self._json(stop_all())
            if r == ["mkdir"]:
                return self._json(make_dir(body.get("parent"), body.get("name")))
            if r == ["snippets"]:
                sn = body.get("snippets")
                if not isinstance(sn, list):
                    raise ValueError("snippets must be a list")
                with _data_lock:
                    d = load_data()
                    d["snippets"] = [{"name": str(x.get("name", ""))[:80], "text": str(x.get("text", ""))[:8000]}
                                     for x in sn if isinstance(x, dict)][:100]
                    save_data(d)
                return self._json(d)
            return self._json({"error": "not found"}, 404)
        except FileNotFoundError:
            return self._json({"error": "not found"}, 404)
        except FileExistsError:
            return self._json({"error": "folder already exists"}, 400)
        except (ValueError, AcpError, json.JSONDecodeError) as e:
            return self._json({"error": str(e)}, 400)


def lan_ip():
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("10.255.255.255", 1))
        return s.getsockname()[0]
    except Exception:
        return "127.0.0.1"


if __name__ == "__main__":
    srv = ThreadingHTTPServer((HOST, PORT), H)
    threading.Thread(target=scheduler_loop, daemon=True).start()
    shown = lan_ip() if HOST == "0.0.0.0" else HOST
    print(f"Agent sessions manager running.\nOpen:\n  http://{shown}:{PORT}/?t={TOKEN}", flush=True)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        sys.exit(0)
