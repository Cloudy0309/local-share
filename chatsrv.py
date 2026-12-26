#!/usr/bin/env python3
"""Chat front-end for Basalt (local + LAN sharing).

Serves a single-page chat UI and reverse-proxies the OpenAI/Anthropic
endpoints of the Basalt engine (default 127.0.0.1:8080), so the browser
talks to one origin and no CORS headers are needed.

    python chatsrv.py [--port 8081] [--host 0.0.0.0]
                      [--upstream http://127.0.0.1:8080]
                      [--key ACCESS_CODE | --key-file PATH]

With --host 0.0.0.0 the UI and API are reachable from the LAN.  Give a
--key and every request must carry it: the browser gets it once via
/?key=CODE (stored in a cookie, then the URL is cleaned), API clients use
`Authorization: Bearer CODE`, `x-api-key: CODE` or `?key=CODE`.
"""
from __future__ import annotations

import argparse
import glob
import hashlib
import hmac
import http.server
import json
import math
import os
import re
import shutil
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from collections import Counter
from concurrent.futures import ThreadPoolExecutor

ROOT = os.path.dirname(os.path.abspath(__file__))
UI_FILE = os.path.join(ROOT, "chat-ui", "chat.html")
DEFAULT_KEY_FILE = os.path.join(ROOT, "share.key")
PUBLIC_URL_FILE = os.path.join(ROOT, "public-url.txt")
TUNNEL_LOG_FILE = os.path.join(ROOT, "tunnel-web.log")
TUNNEL_URL_RE = re.compile(r"https://[a-z0-9]+\.app\.lhr\.life")
TUNNEL_ANSI_RE = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")

MIME = {
    ".html": "text/html; charset=utf-8",
    ".js": "text/javascript; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".svg": "image/svg+xml",
    ".png": "image/png",
    ".ico": "image/x-icon",
    ".json": "application/json",
}

CONFIG: dict[str, str] = {"upstream": "http://127.0.0.1:8080", "key": "", "upstream_key": ""}


# ---------------------------------------------------------------------------
# Local knowledge base: indexes the installed Basalt manual (docs/*.md) and
# the local README.  Pure stdlib, built lazily on the first search.
# ---------------------------------------------------------------------------
KB: dict = {"lock": threading.Lock(), "ready": False, "chunks": [], "df": Counter(),
            "avgdl": 1.0, "docs": [], "chars": 0}
KB_STOP = {
    "如何", "怎么", "怎样", "什么", "为何", "为什", "可以", "是否", "这个", "那个",
    "哪个", "哪些", "请问", "一下", "帮我", "请帮", "标注", "出处", "告诉", "我们",
    "你们", "以及", "还是", "或者", "需要", "的话", "中的", "中有", "里有", "关于",
    "有关", "为什么", "能否", "能不", "不能", "请问", "一个", "多少", "哪些", "时候",
}
KB_ASCII_STOP = {
    "the", "and", "for", "with", "that", "this", "from", "what", "how", "why", "are",
    "is", "to", "of", "in", "on", "a", "an", "or", "be", "it", "by", "as", "at",
}


def _kb_docs_root() -> str:
    found = []
    for path in glob.glob(os.path.join(ROOT, "v*", "*", "docs")):
        m = re.search(r"basalt-v(\d+)\.(\d+)\.(\d+)", path)
        if m and os.path.isdir(path):
            found.append((tuple(int(x) for x in m.groups()), path))
    if found:
        return sorted(found, reverse=True)[0][1]
    return os.path.join(ROOT, "docs")


def _kb_tokens(text: str) -> list[str]:
    low = text.lower()
    out = [t for t in re.findall(r"[a-z0-9_][a-z0-9_.\-]*", low) if t not in KB_ASCII_STOP]
    for run in re.findall(r"[\u3400-\u9fff]+", low):
        if len(run) == 1:
            out.append(run)
        else:
            out.extend(run[i:i + 2] for i in range(len(run) - 1))
    return [t for t in out if t not in KB_STOP]


def _kb_sections(text: str):
    """Yield (heading_path, body) sections of one markdown file."""
    heads: list[tuple[int, str]] = []
    body: list[str] = []
    title = ""

    def flush():
        raw = "\n".join(body).strip()
        if raw:
            yield (" › ".join(h for _, h in heads) or "正文", raw)

    in_fence = False
    for line in text.splitlines():
        if line.lstrip().startswith("```"):
            in_fence = not in_fence
        m = None if in_fence else re.match(r"^(#{1,4})\s+(.+?)\s*#*\s*$", line)
        if m:
            yield from flush()
            body = []
            level = len(m.group(1))
            title = m.group(2).strip()
            heads = [(lv, h) for lv, h in heads if lv < level] + [(level, title)]
        else:
            body.append(line)
    yield from flush()


def _kb_split(body: str, limit: int = 1100, overlap: int = 140):
    """Split long sections on paragraph boundaries, with a little overlap."""
    if len(body) <= limit:
        return [body]
    parts, cur = [], ""
    for para in re.split(r"\n\s*\n", body):
        para = para.strip()
        if not para:
            continue
        while len(para) > limit:
            cut = para.rfind("\n", 0, limit)
            if cut < limit // 2:
                cut = limit
            head, para = para[:cut].strip(), para[max(0, cut - overlap):].strip()
            if cur:
                parts.append(cur)
                cur = ""
            if head:
                parts.append(head)
        if not cur:
            cur = para
        elif len(cur) + len(para) + 2 <= limit:
            cur += "\n\n" + para
        else:
            parts.append(cur)
            cur = para
    if cur:
        parts.append(cur)
    return parts or [body]


def _kb_build() -> None:
    with KB["lock"]:
        if KB["ready"]:
            return
        docs_root = _kb_docs_root()
        files: list[str] = []
        if os.path.isdir(docs_root):
            files += sorted(glob.glob(os.path.join(docs_root, "**", "*.md"), recursive=True))
        readme = os.path.join(ROOT, "README-使用说明.md")
        if os.path.isfile(readme):
            files.append(readme)
        chunks, docs, chars = [], [], 0
        for path in files:
            try:
                with open(path, "r", encoding="utf-8", errors="replace") as fh:
                    text = fh.read()
            except OSError:
                continue
            if not text.strip():
                continue
            rel = os.path.relpath(path, ROOT).replace("\\", "/")
            docs.append(rel)
            chars += len(text)
            for heading, body in _kb_sections(text):
                for piece in _kb_split(body):
                    if len(piece.strip()) < 12:
                        continue
                    tf = Counter(_kb_tokens(heading + "\n" + piece))
                    if not tf:
                        continue
                    chunks.append({"source": rel, "title": heading, "text": piece.strip(),
                                   "tf": tf, "len": max(1, sum(tf.values()))})
        df: Counter = Counter()
        for ch in chunks:
            df.update(ch["tf"].keys())
        KB.update({"ready": True, "chunks": chunks, "df": df, "docs": docs,
                   "chars": chars, "avgdl": (sum(c["len"] for c in chunks) / len(chunks)) if chunks else 1.0})


def _kb_search(query: str, top_k: int = 4) -> list[dict]:
    _kb_build()
    q_tokens = _kb_tokens(query)
    if not q_tokens:
        return []
    counts = Counter(q_tokens)
    chunks = KB["chunks"]
    n = len(chunks)
    if not n:
        return []
    k1, b, avgdl = 1.4, 0.72, KB["avgdl"] or 1.0
    df = KB["df"]
    scored = []
    for ch in chunks:
        tf_map = ch["tf"]
        score = 0.0
        for tok, qtf in counts.items():
            tf = tf_map.get(tok, 0)
            if not tf:
                continue
            idf = math.log(1.0 + (n - df.get(tok, 0) + 0.5) / (df.get(tok, 0) + 0.5))
            score += qtf * idf * (tf * (k1 + 1.0)) / (tf + k1 * (1.0 - b + b * ch["len"] / avgdl))
        if score > 0:
            scored.append((score, ch))
    scored.sort(key=lambda pair: pair[0], reverse=True)
    hits = []
    seen = set()
    for score, ch in scored:
        key = (ch["source"], ch["title"], ch["text"][:80])
        if key in seen:
            continue
        seen.add(key)
        hits.append({"source": ch["source"], "title": ch["title"], "text": ch["text"],
                     "score": round(score, 3)})
        if len(hits) >= top_k:
            break
    return hits

GATE_PAGE = """<!doctype html>
<meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>访问码</title>
<style>
 body{margin:0;height:100vh;display:flex;align-items:center;justify-content:center;
      background:#12151b;color:#e6e9ef;font:15px/1.6 system-ui,"Microsoft YaHei",sans-serif}
 form{background:#1a1f27;padding:32px 36px;border-radius:14px;border:1px solid #2a3140;min-width:280px}
 h1{font-size:17px;margin:0 0 6px}p{color:#8b95a5;font-size:13px;margin:0 0 18px}
 input{width:100%;box-sizing:border-box;padding:10px 12px;border-radius:8px;border:1px solid #39424f;
       background:#0f1319;color:#e6e9ef;font-size:14px}
 button{margin-top:12px;width:100%;padding:10px;border:0;border-radius:8px;background:#3b82f6;
        color:#fff;font-size:14px;cursor:pointer}
</style>
<form method="get" action="/">
  <h1>需要访问码</h1>
  <p>这台机器上的模型只对持有访问码的人开放</p>
  <input name="key" autofocus placeholder="访问码" autocomplete="off">
  <button type="submit">进入</button>
</form>
"""


def _key_ok(supplied: str) -> bool:
    want = CONFIG["key"]
    if not want:
        return True
    if not supplied:
        return False
    return hmac.compare_digest(supplied, want)


# ---------------------------------------------------------------------------
# External sharing: a managed localhost.run SSH reverse tunnel to this 8081
# server.  The web UI drives it through authenticated /tunnel/* endpoints.
# ---------------------------------------------------------------------------
TUNNEL: dict = {
    "lock": threading.RLock(),
    "op": threading.Lock(),
    "proc": None,
    "state": "stopped",          # stopped | starting | online | stopping | error
    "url": "",                   # public base URL, no access key
    "error": "",
    "started_at": None,
    "updated_at": time.time(),
    "last_output": "",
}


def _tunnel_remove_url(expected: str | None = None) -> None:
    try:
        if expected:
            with open(PUBLIC_URL_FILE, "r", encoding="ascii", errors="ignore") as fh:
                current = fh.read().strip()
            if current != expected:
                return
        if os.path.exists(PUBLIC_URL_FILE):
            os.remove(PUBLIC_URL_FILE)
    except OSError:
        pass


def _tunnel_write_url(url: str) -> None:
    try:
        tmp = PUBLIC_URL_FILE + ".tmp"
        with open(tmp, "w", encoding="ascii", newline="") as fh:
            fh.write(url)
        os.replace(tmp, PUBLIC_URL_FILE)
    except OSError:
        pass


def _tunnel_log(line: str) -> None:
    try:
        if os.path.exists(TUNNEL_LOG_FILE) and os.path.getsize(TUNNEL_LOG_FILE) > 512 * 1024:
            try:
                os.replace(TUNNEL_LOG_FILE, TUNNEL_LOG_FILE + ".1")
            except OSError:
                pass
        with open(TUNNEL_LOG_FILE, "a", encoding="utf-8") as fh:
            fh.write(time.strftime("%Y-%m-%d %H:%M:%S ") + line + "\n")
    except OSError:
        pass


def _tunnel_kill_old() -> None:
    """Stop leftover localhost.run ssh.exe processes (old console / orphan)."""
    if os.name != "nt":
        return
    script = (
        "$ErrorActionPreference='SilentlyContinue'; "
        "Get-CimInstance Win32_Process -Filter \"Name='ssh.exe'\" | "
        "Where-Object { $_.CommandLine -like '*localhost.run*' } | "
        "ForEach-Object { Stop-Process -Id $_.ProcessId -Force }"
    )
    try:
        subprocess.run(
            ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", script],
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            timeout=15, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except Exception:
        pass


def _tunnel_terminate(proc) -> None:
    if proc is None:
        return
    if proc.poll() is None:
        if os.name == "nt":
            try:
                subprocess.run(
                    ["taskkill", "/PID", str(proc.pid), "/T", "/F"],
                    stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                    timeout=10, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                )
            except Exception:
                pass
        if proc.poll() is None:
            try:
                proc.kill()
            except Exception:
                pass
    try:
        proc.wait(timeout=5)
    except Exception:
        pass


def _tunnel_status() -> dict:
    with TUNNEL["lock"]:
        state = TUNNEL["state"]
        base = TUNNEL["url"] if state == "online" else ""
        key = CONFIG.get("key") or ""
        full = ""
        if base:
            full = base + ("/?key=" + urllib.parse.quote(key, safe="") if key else "/")
        return {
            "ok": True,
            "state": state,
            "online": state == "online" and bool(base),
            "url": full,
            "base_url": base,
            "error": TUNNEL["error"] or "",
            "started_at": TUNNEL["started_at"],
            "updated_at": TUNNEL["updated_at"],
            "auth": bool(key),
        }


def _tunnel_reader(proc) -> None:
    try:
        for raw in proc.stdout:
            clean = TUNNEL_ANSI_RE.sub("", raw).replace("\r", " ").strip()
            if not clean:
                continue
            _tunnel_log(clean)
            with TUNNEL["lock"]:
                TUNNEL["last_output"] = (TUNNEL["last_output"] + "\n" + clean)[-1600:]
                if TUNNEL["proc"] is proc and TUNNEL["state"] == "starting" and not TUNNEL["url"]:
                    m = TUNNEL_URL_RE.search(clean)
                    if m:
                        url = m.group(0)
                        TUNNEL["url"] = url
                        TUNNEL["state"] = "online"
                        TUNNEL["started_at"] = time.time()
                        TUNNEL["updated_at"] = TUNNEL["started_at"]
                        TUNNEL["error"] = ""
                        _tunnel_write_url(url)
    except Exception as exc:
        _tunnel_log(f"tunnel reader error: {exc}")
    finally:
        try:
            rc = proc.wait(timeout=3)
        except Exception:
            rc = None
        old_url = ""
        with TUNNEL["lock"]:
            if TUNNEL["proc"] is not proc:
                return
            old_url = TUNNEL["url"]
            prev = TUNNEL["state"]
            TUNNEL["proc"] = None
            TUNNEL["url"] = ""
            TUNNEL["updated_at"] = time.time()
            if prev in ("stopping", "stopped"):
                TUNNEL["state"] = "stopped"
                TUNNEL["error"] = ""
            elif prev == "online":
                TUNNEL["state"] = "stopped"
                TUNNEL["error"] = "外网隧道已断开，可重新开启"
            elif prev == "starting":
                lines = [x.strip() for x in TUNNEL["last_output"].splitlines() if x.strip()]
                hint = lines[-1][:240] if lines else ""
                TUNNEL["state"] = "error"
                TUNNEL["error"] = ("外网隧道连接失败（退出码 %s）" % rc) + (("：" + hint) if hint else "")
        if old_url:
            _tunnel_remove_url(old_url)


def _tunnel_set_error(message: str) -> None:
    with TUNNEL["lock"]:
        TUNNEL["state"] = "error"
        TUNNEL["error"] = message
        TUNNEL["url"] = ""
        TUNNEL["updated_at"] = time.time()


def _tunnel_start() -> dict:
    if not TUNNEL["op"].acquire(blocking=False):
        return _tunnel_status()
    try:
        with TUNNEL["lock"]:
            current = TUNNEL["proc"]
            if current is not None and current.poll() is None and TUNNEL["state"] in ("starting", "online"):
                return _tunnel_status()
            old_url = TUNNEL["url"]
        if current is not None:
            _tunnel_terminate(current)
            with TUNNEL["lock"]:
                if TUNNEL["proc"] is current:
                    TUNNEL["proc"] = None
        _tunnel_remove_url(old_url or None)
        _tunnel_remove_url()

        ssh = (shutil.which("ssh.exe") or shutil.which("ssh")
               or (r"C:\Windows\System32\OpenSSH\ssh.exe"
                   if os.path.exists(r"C:\Windows\System32\OpenSSH\ssh.exe") else ""))
        if not ssh:
            _tunnel_set_error("未找到 ssh.exe（Windows 可选功能 OpenSSH 客户端）")
            return _tunnel_status()

        with TUNNEL["lock"]:
            TUNNEL.update(proc=None, state="starting", url="", error="",
                          started_at=time.time(), updated_at=time.time(), last_output="")
        _tunnel_log("=== start external share ===")
        _tunnel_kill_old()
        time.sleep(0.35)

        args = [
            ssh, "-T",
            "-o", "StrictHostKeyChecking=no",
            "-o", "UserKnownHostsFile=NUL",
            "-o", "ServerAliveInterval=30",
            "-o", "ServerAliveCountMax=3",
            "-o", "ExitOnForwardFailure=yes",
            "-o", "ConnectTimeout=15",
            "-R", "80:127.0.0.1:8081",
            "nokey@localhost.run",
        ]
        try:
            proc = subprocess.Popen(
                args, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                text=True, encoding="utf-8", errors="replace", bufsize=1, cwd=ROOT,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
        except Exception as exc:
            _tunnel_set_error(f"外网隧道启动失败：{exc}")
            return _tunnel_status()

        with TUNNEL["lock"]:
            TUNNEL["proc"] = proc
        threading.Thread(target=_tunnel_reader, args=(proc,), daemon=True, name="basalt-tunnel").start()

        deadline = time.time() + 35
        while time.time() < deadline:
            with TUNNEL["lock"]:
                state = TUNNEL["state"]
            if state in ("online", "error", "stopped"):
                return _tunnel_status()
            time.sleep(0.15)

        with TUNNEL["lock"]:
            if TUNNEL["proc"] is proc and TUNNEL["state"] == "starting":
                TUNNEL["state"] = "error"
                TUNNEL["error"] = "连接 localhost.run 超时（35 秒），请重试"
                TUNNEL["updated_at"] = time.time()
        _tunnel_terminate(proc)
        with TUNNEL["lock"]:
            if TUNNEL["proc"] is proc:
                TUNNEL["proc"] = None
                TUNNEL["url"] = ""
                if TUNNEL["state"] != "error":
                    TUNNEL["state"] = "error"
                    TUNNEL["error"] = "连接 localhost.run 超时（35 秒），请重试"
                TUNNEL["updated_at"] = time.time()
        _tunnel_remove_url()
        return _tunnel_status()
    except Exception as exc:
        _tunnel_set_error(f"外网隧道启动异常：{exc}")
        return _tunnel_status()
    finally:
        TUNNEL["op"].release()


def _tunnel_stop() -> dict:
    if not TUNNEL["op"].acquire(timeout=8):
        return _tunnel_status()
    try:
        with TUNNEL["lock"]:
            proc = TUNNEL["proc"]
            if proc is not None:
                TUNNEL["state"] = "stopping"
                TUNNEL["updated_at"] = time.time()
            else:
                TUNNEL["state"] = "stopped"
                TUNNEL["error"] = ""
                TUNNEL["url"] = ""
                TUNNEL["updated_at"] = time.time()
        if proc is not None:
            _tunnel_terminate(proc)
            with TUNNEL["lock"]:
                if TUNNEL["proc"] is proc:
                    TUNNEL["proc"] = None
                if TUNNEL["state"] in ("stopping", "starting", "online", "error"):
                    TUNNEL["state"] = "stopped"
                TUNNEL["url"] = ""
                TUNNEL["error"] = ""
                TUNNEL["updated_at"] = time.time()
        _tunnel_remove_url()
        _tunnel_log("=== stopped external share ===")
        return _tunnel_status()
    finally:
        TUNNEL["op"].release()


def _tunnel_cleanup_on_boot() -> None:
    """A new chatsrv process starts with sharing off; drop stale state/tunnels."""
    _tunnel_remove_url()
    _tunnel_kill_old()


def _cookie_key(handler) -> str:
    raw = handler.headers.get("Cookie") or ""
    for part in raw.split(";"):
        name, _, value = part.strip().partition("=")
        if name == "basalt_key":
            return urllib.parse.unquote(value)
    return ""


# ---------------------------------------------------------------------------
# Local model discovery
# ---------------------------------------------------------------------------
# 8081 is a gateway in front of whatever server listens on --upstream.  It
# probes the common local-server APIs (OpenAI /v1/models, Basalt /props and
# /health, LM Studio /api/v0/models, Ollama /api/tags and /api/ps) and turns
# them into one small, stable description consumed by the chat UI.  Results
# are cached briefly; the browser polls /api/model-info and automatically
# follows the model that is currently loaded upstream.
# ---------------------------------------------------------------------------
DISCOVERY: dict = {
    "cache_lock": threading.Lock(),
    "probe_lock": threading.Lock(),
    "data": None,
    "at": 0.0,
    "ttl": 2.0,
    "show_cache": {},
}


def _upstream_base(value: str) -> str:
    value = (value or "http://127.0.0.1:8080").strip().rstrip("/")
    if value.endswith("/v1"):
        value = value[:-3].rstrip("/")
    return value


def _positive_int(value) -> int:
    if isinstance(value, bool):
        return 0
    try:
        n = int(float(value))
    except (TypeError, ValueError, OverflowError):
        return 0
    return n if n > 0 else 0


def _first_int(*values) -> int:
    for value in values:
        n = _positive_int(value)
        if n:
            return n
    return 0


def _probe_json(path: str, timeout: float = 1.5, method: str = "GET", payload=None) -> dict:
    """Small bounded JSON probe of the upstream; never raises."""
    url = CONFIG["upstream"] + path
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    headers = {"Accept": "application/json", "User-Agent": "local-model-chat/1.0"}
    if data is not None:
        headers["Content-Type"] = "application/json"
    upstream_key = CONFIG.get("upstream_key") or ""
    if upstream_key:
        headers["Authorization"] = "Bearer " + upstream_key
        headers["x-api-key"] = upstream_key
    result = {"ok": False, "status": 0, "json": None, "text": "", "error": ""}
    try:
        req = urllib.request.Request(url, data=data, headers=headers, method=method)
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read(2 * 1024 * 1024)
            result["ok"] = True
            result["status"] = int(getattr(resp, "status", 200) or 200)
            result["text"] = raw[:2048].decode("utf-8", "replace")
            try:
                result["json"] = json.loads(raw.decode("utf-8", "replace"))
            except Exception:
                result["json"] = None
    except urllib.error.HTTPError as exc:
        result["status"] = int(exc.code)
        result["error"] = f"HTTP {exc.code}"
        try:
            exc.read(65536)
        except Exception:
            pass
    except Exception as exc:
        result["error"] = str(exc)
    return result


def _reasoning_from(raw: dict) -> tuple[list, str]:
    efforts = []
    default = ""
    value = raw.get("reasoning") if isinstance(raw, dict) else None
    if isinstance(value, dict):
        raw_efforts = value.get("supported_efforts") or value.get("efforts") or []
        if isinstance(raw_efforts, list):
            for item in raw_efforts:
                if isinstance(item, str) and item.strip():
                    efforts.append(item.strip())
        d = value.get("default_effort") or value.get("default")
        if isinstance(d, str):
            default = d.strip()
    elif isinstance(value, list):
        efforts = [str(x).strip() for x in value if isinstance(x, str) and x.strip()]
    return efforts, default


def _discover_models() -> dict:
    # Probe in parallel so an unreachable/slow endpoint cannot hold up the UI.
    probe_paths = (
        ("health", "/health"),
        ("models", "/v1/models"),
        ("props", "/props"),
        ("lm", "/api/v0/models"),
        ("tags", "/api/tags"),
        ("ps", "/api/ps"),
        ("oval", "/api/version"),
        ("version", "/version"),
    )
    probes: dict = {}
    with ThreadPoolExecutor(max_workers=8) as pool:
        futures = {name: pool.submit(_probe_json, path, 1.5) for name, path in probe_paths}
        for name, future in futures.items():
            try:
                probes[name] = future.result()
            except Exception as exc:
                probes[name] = {"ok": False, "status": 0, "json": None, "text": "", "error": str(exc)}

    models_order: list[str] = []
    index: dict[str, dict] = {}

    def ensure(mid) -> dict | None:
        mid = str(mid or "").strip()
        if not mid:
            return None
        m = index.get(mid)
        if m is None:
            m = {
                "id": mid,
                "context_length": 0,
                "vision": None,
                "video": None,
                "reasoning": {"supported_efforts": [], "default_effort": None},
                "loaded": False,
                "state": "",
                "notes": [],
                "owned_by": "",
            }
            index[mid] = m
            models_order.append(mid)
        return m

    def add_notes(m: dict, values) -> None:
        for value in values:
            if isinstance(value, str):
                value = value.strip()
                if value and value not in m["notes"]:
                    m["notes"].append(value)

    # 1) OpenAI-compatible /v1/models (Basalt, vLLM, llama.cpp, LM Studio ...)
    models_json = probes["models"].get("json")
    raw_models = []
    if isinstance(models_json, list):
        raw_models = models_json
    elif isinstance(models_json, dict):
        for key in ("data", "models"):
            if isinstance(models_json.get(key), list):
                raw_models = models_json[key]
                break
    for raw in raw_models:
        if isinstance(raw, str):
            raw = {"id": raw}
        if not isinstance(raw, dict):
            continue
        mtype = str(raw.get("type") or raw.get("model_type") or "").lower()
        if mtype in ("embedding", "embeddings"):
            continue
        raw_arch = raw.get("architecture") if isinstance(raw.get("architecture"), dict) else {}
        out_modalities = raw_arch.get("output_modalities")
        if isinstance(out_modalities, list) and out_modalities:
            low_out = [str(x).lower() for x in out_modalities]
            if not any(x in ("text", "chat", "completion") for x in low_out):
                # Strata lists its image-generation models in /v1/models too.
                # They are not chat models, so keep them out of the picker.
                continue
        mid = raw.get("id") or raw.get("model") or raw.get("name") or raw.get("model_name")
        m = ensure(mid)
        if not m:
            continue
        m["owned_by"] = str(raw.get("owned_by") or m["owned_by"] or "")
        meta = raw.get("meta") if isinstance(raw.get("meta"), dict) else {}
        m["context_length"] = _first_int(
            raw.get("context_length"), raw.get("max_context_length"), raw.get("max_model_len"),
            raw.get("context_window"), raw.get("max_context_tokens"), meta.get("n_ctx"),
            meta.get("n_ctx_train"), meta.get("context_length"), m["context_length"],
        )
        arch = raw_arch
        modalities = arch.get("input_modalities")
        if isinstance(modalities, list):
            low = [str(x).lower() for x in modalities]
            m["vision"] = ("image" in low) or ("vision" in low) or ("images" in low)
            m["video"] = "video" in low
        modal = raw.get("modalities") if isinstance(raw.get("modalities"), dict) else {}
        if isinstance(modal.get("vision"), bool):
            m["vision"] = modal["vision"]
        if isinstance(modal.get("video"), bool):
            m["video"] = modal["video"]
        caps = raw.get("capabilities")
        if isinstance(caps, list):
            low_caps = [str(x).lower() for x in caps]
            if "vision" in low_caps or "image" in low_caps:
                m["vision"] = True
            if "video" in low_caps:
                m["video"] = True
        efforts, default = _reasoning_from(raw)
        if efforts:
            m["reasoning"]["supported_efforts"] = efforts
        if default:
            m["reasoning"]["default_effort"] = default
        basalt = raw.get("basalt") if isinstance(raw.get("basalt"), dict) else {}
        kv = basalt.get("kv")
        if isinstance(kv, str) and kv.strip():
            add_notes(m, [kv.strip().upper() + " KV"])
        status = raw.get("status")
        state_value = status.get("value") if isinstance(status, dict) else status
        if isinstance(state_value, str):
            state_low = state_value.lower()
            if state_low in ("loaded", "ready", "running"):
                m["loaded"] = True
                m["state"] = "loaded"
            elif state_low in ("loading", "starting"):
                m["state"] = "loading"
            elif state_low in ("unloaded", "idle"):
                m["state"] = "unloaded"
        if raw.get("loaded") is True:
            m["loaded"] = True
            m["state"] = "loaded"

    # 2) LM Studio native model list (richer state/context/vision fields)
    lm_list = []
    if probes["lm"].get("ok") and isinstance(probes["lm"].get("json"), dict):
        candidate = probes["lm"]["json"].get("data")
        if isinstance(candidate, list):
            lm_list = candidate
    lm_detected = False
    for raw in lm_list:
        if not isinstance(raw, dict):
            continue
        if raw.get("publisher") is not None or raw.get("quantization") or raw.get("compatibility_type"):
            lm_detected = True
        ltype = str(raw.get("type") or "").lower()
        if ltype in ("embeddings", "embedding"):
            continue
        m = ensure(raw.get("id") or raw.get("model"))
        if not m:
            continue
        runtime_ctx = _positive_int(raw.get("loaded_context_length"))
        ctx = runtime_ctx or _positive_int(raw.get("max_context_length")) or _positive_int(raw.get("context_length"))
        if ctx:
            m["context_length"] = ctx
        if ltype == "vlm":
            m["vision"] = True
        elif ltype in ("llm", "text") and m["vision"] is None:
            m["vision"] = False
        if ltype in ("llm", "vlm"):
            lm_detected = True
        state = str(raw.get("state") or "").lower()
        if state == "loaded":
            m["loaded"] = True
            m["state"] = "loaded"
        elif state and not m["loaded"] and not m["state"]:
            m["state"] = state
        add_notes(m, [raw.get("publisher"), raw.get("arch"), raw.get("quantization")])

    # 3) Ollama: /api/tags lists installed models, /api/ps lists loaded ones.
    tags_list = []
    tags_json = probes["tags"].get("json")
    if probes["tags"].get("ok") and isinstance(tags_json, dict) and isinstance(tags_json.get("models"), list):
        tags_list = tags_json["models"]
        for raw in tags_list:
            if not isinstance(raw, dict):
                continue
            m = ensure(raw.get("name") or raw.get("model"))
            if not m:
                continue
            details = raw.get("details") if isinstance(raw.get("details"), dict) else {}
            add_notes(m, [details.get("parameter_size"), details.get("quantization_level"), details.get("family")])
            caps = raw.get("capabilities")
            if isinstance(caps, list):
                low = [str(x).lower() for x in caps]
                if "vision" in low:
                    m["vision"] = True
                if "thinking" in low:
                    m["thinking"] = True

    ps_list = []
    ps_json = probes["ps"].get("json")
    if probes["ps"].get("ok") and isinstance(ps_json, dict) and isinstance(ps_json.get("models"), list):
        ps_list = ps_json["models"]
        for raw in ps_list:
            if not isinstance(raw, dict):
                continue
            m = ensure(raw.get("name") or raw.get("model"))
            if not m:
                continue
            m["loaded"] = True
            m["state"] = "loaded"
            ctx = _positive_int(raw.get("context_length"))
            if ctx:
                m["context_length"] = ctx

    props_json = probes["props"].get("json")
    props_json = props_json if isinstance(props_json, dict) else {}
    health_json = probes["health"].get("json")
    health_json = health_json if isinstance(health_json, dict) else {}
    oval_json = probes["oval"].get("json")
    oval_json = oval_json if isinstance(oval_json, dict) else {}
    version_text = (probes["version"].get("text") or "").strip()
    version_json = probes["version"].get("json")

    owners_low = [str(m.get("owned_by") or "").lower() for m in index.values()]
    build_info = str(props_json.get("build_info") or "")
    basalt_obj = props_json.get("basalt") if isinstance(props_json.get("basalt"), dict) else {}
    is_basalt = (
        any("basalt" in owner for owner in owners_low)
        or bool(basalt_obj)
        or "basalt" in build_info.lower()
        or "basalt" in str(health_json.get("service") or "").lower()
    )
    is_strata = (
        any("strata" in owner for owner in owners_low)
        or "strata" in build_info.lower()
        or "strata" in str(health_json.get("service") or "").lower()
    )

    # Find the loaded/active model.  Alias and model_path hints are most
    # reliable for Basalt; loaded flags cover LM Studio/Ollama; single-model
    # servers need no hint at all.
    hints: list[str] = []
    for value in (props_json.get("model_alias"), health_json.get("model")):
        if isinstance(value, str) and value.strip():
            hints.append(value.strip())
    model_path = props_json.get("model_path")
    if isinstance(model_path, str) and model_path.strip():
        base = os.path.basename(model_path.strip())
        hints.append(base)
        hints.append(os.path.splitext(base)[0])
        if "/" in model_path:
            hints.append(model_path.strip().split("/")[-1])
    active = None
    for hint in hints:
        if hint in index:
            active = index[hint]
            break
        low = hint.lower()
        for mid in models_order:
            if mid.lower() == low:
                active = index[mid]
                break
        if active:
            break
    if active is None:
        for mid in models_order:
            if index[mid]["loaded"]:
                active = index[mid]
                break
    if active is None and models_order:
        active = index[models_order[0]]

    # Ollama /api/show adds capabilities and the trained context length for
    # every installed model, so the model picker has metadata before a manual
    # switch (and inactive models are not left with an unknown context).
    if (tags_list or ps_list) and models_order:
        now = time.time()
        for mid in models_order:
            m = index[mid]
            cache_key = (CONFIG["upstream"], mid)
            show_json = None
            with DISCOVERY["cache_lock"]:
                cached = DISCOVERY["show_cache"].get(cache_key)
                if cached and cached[0] > now:
                    show_json = cached[1]
            if show_json is None:
                show_res = _probe_json("/api/show", 1.5, "POST", {"model": mid})
                show_json = show_res.get("json") if isinstance(show_res.get("json"), dict) else {}
                with DISCOVERY["cache_lock"]:
                    DISCOVERY["show_cache"][cache_key] = (now + 600, show_json)
            if not isinstance(show_json, dict) or not show_json:
                continue
            caps = show_json.get("capabilities")
            if isinstance(caps, list):
                low_caps = [str(x).lower() for x in caps]
                if "vision" in low_caps:
                    m["vision"] = True
                elif m["vision"] is None:
                    m["vision"] = False
                if "thinking" in low_caps:
                    m["thinking"] = True
            model_info = show_json.get("model_info")
            if isinstance(model_info, dict) and m["context_length"] <= 0:
                for key, value in model_info.items():
                    if key.endswith(".context_length") or key == "context_length":
                        ctx = _positive_int(value)
                        if ctx:
                            m["context_length"] = ctx
                            break

    # Runtime overrides for the active model (actual served context, vision).
    if active is not None:
        defaults = props_json.get("default_generation_settings")
        if isinstance(defaults, dict):
            ctx = _positive_int(defaults.get("n_ctx"))
            if ctx:
                active["context_length"] = ctx
        modal = props_json.get("modalities")
        if isinstance(modal, dict):
            if isinstance(modal.get("vision"), bool):
                active["vision"] = modal["vision"]
            if isinstance(modal.get("video"), bool):
                active["video"] = modal["video"]
        if isinstance(health_json.get("images"), bool) and active["vision"] is None:
            active["vision"] = health_json["images"]
        if isinstance(health_json.get("model"), str) and not active["owned_by"]:
            active["owned_by"] = ("basalt" if is_basalt else
                                  ("strata" if is_strata else active["owned_by"]))

    # Engine identification is best-effort and only changes the human label.
    engine = {"name": "OpenAI 兼容", "version": "", "build": "", "capabilities": {}}
    if is_strata:
        engine["name"] = "Strata"
        version = ""
        match = re.search(r"strata\s+v?([0-9][0-9A-Za-z._-]*)", build_info, re.I)
        if match:
            version = match.group(1)
        if not version:
            for value in (props_json.get("version"), health_json.get("version")):
                if isinstance(value, str) and value.strip():
                    version = value.strip().lstrip("vV")
                    break
        engine["version"] = version
        engine["build"] = build_info or (("Strata " + version).strip())
    elif is_basalt:
        engine["name"] = "Basalt"
        version = str(basalt_obj.get("version") or "").strip()
        if not version:
            match = re.search(r"basalt\s+v?([0-9][0-9A-Za-z._-]*)", build_info, re.I)
            if match:
                version = match.group(1)
        engine["version"] = version
        engine["build"] = build_info or (("basalt " + version) if version else "Basalt")
        raw_caps = basalt_obj.get("capabilities")
        if isinstance(raw_caps, list):
            for cap in raw_caps:
                if isinstance(cap, str) and cap:
                    engine["capabilities"][cap] = True
    elif (tags_list or ps_list or any("ollama" in owner for owner in owners_low)) and (probes["tags"].get("ok") or probes["ps"].get("ok") or probes["oval"].get("ok")):
        engine["name"] = "Ollama"
        version = str(oval_json.get("version") or "").strip()
        engine["version"] = version
        engine["build"] = ("Ollama " + version).strip()
    elif lm_detected or any("lmstudio" in owner or "lm-studio" in owner for owner in owners_low):
        engine["name"] = "LM Studio"
        version = str(lm_json_version(probes["lm"].get("json")) or "").strip()
        engine["version"] = version
        engine["build"] = ("LM Studio " + version).strip()
    elif isinstance(props_json.get("default_generation_settings"), dict):
        engine["name"] = "llama.cpp"
        version = str(props_json.get("version") or "").strip()
        engine["version"] = version
        engine["build"] = build_info or (("llama.cpp " + version).strip())
    elif any("vllm" in owner for owner in owners_low):
        engine["name"] = "vLLM"
        version = version_text if isinstance(version_text, str) else ""
        if not version and isinstance(version_json, dict):
            version = str(version_json.get("version") or "")
        engine["version"] = version.strip()
        engine["build"] = ("vLLM " + engine["version"]).strip()
    elif isinstance(version_json, dict) and isinstance(version_json.get("version"), str):
        engine["version"] = version_json["version"].strip()
        engine["build"] = engine["name"] + (" " + engine["version"] if engine["version"] else "")

    # Status: distinguish an unreachable server, auth failure, loading state,
    # and a reachable server that simply has no models.
    http_statuses = [int(probes[k].get("status") or 0) for k in ("models", "props", "health")]
    reachable = any(bool(probes[k].get("ok")) for k in probes) or any(code in (400, 401, 403) for code in http_statuses)
    # Strata can unload its engine while idle and reload it on demand. In that
    # state /health reports loaded=false even though the server is usable and
    # already lists the configured models. Only treat it as loading while no
    # models have been published yet.
    strata_idle_unloaded = bool(
        is_strata and props_json.get("models_autoload") is True
        and models_order and active is not None
    )
    loading_flag = bool(
        isinstance(probes["health"].get("json"), dict)
        and (health_json.get("loading") is True
             or (health_json.get("loaded") is False and not strata_idle_unloaded))
    )
    status = "ready"
    error = ""
    if not models_order:
        if not reachable:
            status, error = "offline", "上游服务未连接"
        elif (probes["models"].get("status") in (401, 403)) or (probes["props"].get("status") in (401, 403) and not probes["tags"].get("ok")):
            status, error = "auth_required", "上游需要 API Key（用 --upstream-key 配置）"
        elif loading_flag:
            status, error = "loading", "模型正在加载中…"
        else:
            status, error = "no_models", "上游服务已连接，但没有发现可用的对话模型"
    elif loading_flag:
        status, error = "loading", "模型正在加载中…"

    ready = status == "ready"
    active_id = active["id"] if active is not None else ""
    caps = engine["capabilities"]
    caps["auto_max_tokens"] = bool(is_basalt or is_strata)
    caps["stream_usage"] = bool(is_basalt or is_strata)
    caps["reasoning_efforts"] = bool(active is not None and active["reasoning"]["supported_efforts"])
    caps["vision"] = bool(active is not None and active["vision"] is True)
    caps["video"] = bool(active is not None and active["video"] is True)
    caps["answer_now"] = bool(ready and is_basalt and caps.get("answer_now") is True)

    public_models = []
    for mid in models_order:
        m = index[mid]
        public_models.append({
            "id": m["id"],
            "context_length": m["context_length"],
            "vision": m["vision"],
            "video": m["video"],
            "thinking": bool(m.get("thinking")),
            "reasoning": m["reasoning"],
            "loaded": m["loaded"],
            "state": m["state"],
            "notes": m["notes"],
            "owned_by": m["owned_by"],
        })
    return {
        "ok": ready,
        "status": status,
        "error": error,
        "generated_at": time.time(),
        "upstream": CONFIG["upstream"],
        "engine": engine,
        "active_model": active_id,
        "models": public_models,
        "capabilities": caps,
    }


def lm_json_version(payload) -> str:
    if isinstance(payload, dict):
        for key in ("version", "server_version"):
            if isinstance(payload.get(key), str):
                return payload[key]
    return ""


def _model_info(force: bool = False) -> dict:
    now = time.time()
    if not force:
        with DISCOVERY["cache_lock"]:
            cached = DISCOVERY.get("data")
            if cached is not None and now - float(DISCOVERY.get("at") or 0) < float(DISCOVERY.get("ttl") or 2.0):
                return cached
    with DISCOVERY["probe_lock"]:
        # Another request may have refreshed while this one waited.
        with DISCOVERY["cache_lock"]:
            cached = DISCOVERY.get("data")
            if not force and cached is not None and time.time() - float(DISCOVERY.get("at") or 0) < float(DISCOVERY.get("ttl") or 2.0):
                return cached
        try:
            data = _discover_models()
        except Exception as exc:  # discovery must never break the UI
            data = {
                "ok": False, "status": "offline", "error": f"模型识别失败：{exc}",
                "generated_at": time.time(), "upstream": CONFIG["upstream"],
                "engine": {"name": "OpenAI 兼容", "version": "", "build": "", "capabilities": {}},
                "active_model": "", "models": [],
                "capabilities": {"auto_max_tokens": False, "stream_usage": False,
                                 "answer_now": False, "reasoning_efforts": False,
                                 "vision": False, "video": False},
            }
        with DISCOVERY["cache_lock"]:
            DISCOVERY["data"] = data
            DISCOVERY["at"] = time.time()
        return data


class Handler(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "BasaltChat/1.1"

    def log_message(self, fmt, *args):  # keep the console quiet
        pass

    # ---------- helpers ----------
    def _send_json(self, code: int, obj) -> None:
        data = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _send_bytes(self, code: int, data: bytes, ctype: str, extra=None) -> None:
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        for name, value in (extra or {}).items():
            self.send_header(name, value)
        self.end_headers()
        self.wfile.write(data)

    def _send_file(self, path: str) -> None:
        try:
            with open(path, "rb") as fh:
                data = fh.read()
        except OSError:
            self._send_json(404, {"error": "not found"})
            return
        ext = os.path.splitext(path)[1].lower()
        self._send_bytes(200, data, MIME.get(ext, "application/octet-stream"))

    def _chunk(self, data: bytes) -> None:
        self.wfile.write(b"%x\r\n" % len(data) + data + b"\r\n")
        self.wfile.flush()

    def _request_key(self, query: dict) -> str:
        supplied = _cookie_key(self)
        if supplied:
            return supplied
        supplied = (query.get("key") or [""])[0]
        if supplied:
            return supplied
        auth = self.headers.get("Authorization") or ""
        if auth.lower().startswith("bearer "):
            return auth[7:].strip()
        return self.headers.get("x-api-key") or ""

    def _proxy(self, method: str) -> None:
        length = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(length) if length else None

        req = urllib.request.Request(CONFIG["upstream"] + self.path, data=body, method=method)
        # Client credentials belong to this gateway (8081), never forward them
        # to the upstream model server.  An upstream key, when configured, is
        # attached separately below.
        for header in ("Content-Type", "Accept",
                       "anthropic-version", "anthropic-beta"):
            value = self.headers.get(header)
            if value:
                req.add_header(header, value)
        upstream_key = CONFIG.get("upstream_key") or ""
        if upstream_key:
            req.add_header("Authorization", "Bearer " + upstream_key)
            req.add_header("x-api-key", upstream_key)

        try:
            upstream = urllib.request.urlopen(req, timeout=3600)
        except urllib.error.HTTPError as exc:
            detail = exc.read()
            ctype = exc.headers.get("Content-Type", "application/json")
            self._send_bytes(exc.code, detail, ctype)
            return
        except Exception as exc:  # upstream down, timeout, ...
            self._send_json(502, {"error": {"message": f"upstream: {exc}"}})
            return

        ctype = upstream.headers.get("Content-Type", "application/json")
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Cache-Control", "no-cache, no-transform")
        self.send_header("X-Accel-Buffering", "no")
        # the UI needs the request id to stop a running reply's thinking
        req_id = upstream.headers.get("X-Request-Id")
        if req_id:
            self.send_header("X-Request-Id", req_id)
        self.send_header("Transfer-Encoding", "chunked")
        self.end_headers()

        read1 = getattr(upstream, "read1", None) or upstream.read
        try:
            while True:
                chunk = read1(2048)
                if not chunk:
                    break
                self._chunk(chunk)
        except (BrokenPipeError, ConnectionResetError, OSError):
            pass
        finally:
            try:
                upstream.close()
            except Exception:
                pass
        try:
            self.wfile.write(b"0\r\n\r\n")
            self.wfile.flush()
        except OSError:
            pass

    # ---------- routes ----------
    def do_GET(self) -> None:
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path
        query = urllib.parse.parse_qs(parsed.query)

        if path == "/health":
            self._send_json(200, {"ok": True, "upstream": CONFIG["upstream"],
                                  "auth": bool(CONFIG["key"])})
            return

        if path == "/tunnel/status":
            if not _key_ok(self._request_key(query)):
                self._send_json(401, {"error": {"message": "invalid or missing access key",
                                                "type": "authentication_error"}})
                return
            self._send_json(200, _tunnel_status())
            return

        if path in ("/kb/status", "/kb/search"):
            if not _key_ok(self._request_key(query)):
                self._send_json(401, {"error": {"message": "invalid or missing access key",
                                                "type": "authentication_error"}})
                return
            try:
                if path == "/kb/status":
                    _kb_build()
                    self._send_json(200, {"ok": True, "docs": len(KB["docs"]), "chunks": len(KB["chunks"]),
                                          "chars": KB["chars"], "root": _kb_docs_root()})
                else:
                    q = (query.get("q") or query.get("query") or [""])[0].strip()
                    try:
                        top_k = max(1, min(8, int((query.get("k") or ["4"])[0])))
                    except ValueError:
                        top_k = 4
                    hits = _kb_search(q, top_k)
                    self._send_json(200, {"query": q, "hits": hits, "docs": len(KB["docs"]),
                                          "chunks": len(KB["chunks"])})
            except Exception as exc:  # index problems should not take the proxy down
                self._send_json(500, {"error": {"message": f"knowledge base: {exc}"}})
            return

        if path == "/api/model-info":
            if not _key_ok(self._request_key(query)):
                self._send_json(401, {"error": {"message": "invalid or missing access key",
                                                "type": "authentication_error"}})
                return
            force = (query.get("refresh") or [""])[0].lower() in ("1", "true", "yes")
            self._send_json(200, _model_info(force=force))
            return

        if path in ("/", "/index.html", "/chat"):
            supplied = (query.get("key") or [""])[0] or _cookie_key(self)
            if not _key_ok(supplied):
                self._send_bytes(401, GATE_PAGE.encode("utf-8"), "text/html; charset=utf-8")
                return
            extra = {}
            if query.get("key"):
                # remember it, then drop it from the address bar
                extra["Set-Cookie"] = ("basalt_key=%s; Path=/; Max-Age=31536000; "
                                       "SameSite=Lax" % urllib.parse.quote(supplied))
                extra["Location"] = "/"
                self._send_bytes(302, b"", "text/plain", extra)
                return
            self._send_file(UI_FILE)
            return

        if path in ("/props", "/v1/props"):
            if not _key_ok(self._request_key(query)):
                self._send_json(401, {"error": {"message": "invalid or missing access key",
                                                "type": "authentication_error"}})
                return
            self._proxy("GET")
            return

        if path.startswith("/v1/"):
            if not _key_ok(self._request_key(query)):
                self._send_json(401, {"error": {"message": "invalid or missing access key",
                                                "type": "authentication_error"}})
                return
            self._proxy("GET")
            return

        self._send_json(404, {"error": "not found"})

    def do_POST(self) -> None:
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path
        query = urllib.parse.parse_qs(parsed.query)
        if path in ("/tunnel/start", "/tunnel/stop"):
            if not _key_ok(self._request_key(query)):
                self._send_json(401, {"error": {"message": "invalid or missing access key",
                                                "type": "authentication_error"}})
                return
            try:
                length = int(self.headers.get("Content-Length") or 0)
                if length > 0:
                    self.rfile.read(min(length, 65536))
            except (ValueError, OSError):
                pass
            try:
                result = _tunnel_start() if path == "/tunnel/start" else _tunnel_stop()
                self._send_json(200, result)
            except Exception as exc:
                _tunnel_log(f"tunnel request failed: {exc}")
                self._send_json(500, {"ok": False, "error": f"外网分享操作失败：{exc}"})
            return
        if path.startswith("/v1/"):
            if not _key_ok(self._request_key(query)):
                self._send_json(401, {"error": {"message": "invalid or missing access key",
                                                "type": "authentication_error"}})
                return
            self._proxy("POST")
            return
        self._send_json(404, {"error": "not found"})

    def do_OPTIONS(self) -> None:
        self.send_response(204)
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Headers", "*")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.send_header("Content-Length", "0")
        self.end_headers()


class Server(http.server.ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=8081)
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--upstream", default="http://127.0.0.1:8080")
    ap.add_argument("--upstream-key", default="")
    ap.add_argument("--key", default="")
    ap.add_argument("--key-file", default="")
    args = ap.parse_args()

    CONFIG["upstream"] = _upstream_base(args.upstream)
    CONFIG["upstream_key"] = (
        args.upstream_key
        or os.environ.get("CHAT_UPSTREAM_KEY", "")
        or os.environ.get("BASALT_UPSTREAM_KEY", "")
    )

    key = args.key or os.environ.get("BASALT_KEY", "")
    key_file = args.key_file or (DEFAULT_KEY_FILE if os.path.exists(DEFAULT_KEY_FILE) else "")
    if not key and key_file and os.path.exists(key_file):
        with open(key_file, "r", encoding="utf-8") as fh:
            key = fh.read().strip()
    CONFIG["key"] = key

    if not os.path.exists(UI_FILE):
        print(f"missing UI file: {UI_FILE}", file=sys.stderr)
        return 1

    try:
        _tunnel_cleanup_on_boot()
    except Exception as exc:
        print(f"tunnel cleanup: {exc}", file=sys.stderr, flush=True)

    httpd = Server((args.host, args.port), Handler)
    shown = "0.0.0.0" if args.host in ("0.0.0.0", "") else args.host
    print(f"chat ui on http://{shown}:{args.port}/  ->  {CONFIG['upstream']}  "
          f"auth={'on' if key else 'off'}", flush=True)
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        try:
            _tunnel_stop()
        except Exception:
            pass
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
