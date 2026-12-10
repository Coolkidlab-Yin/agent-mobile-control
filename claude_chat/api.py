# -*- coding: utf-8 -*-
"""FastAPI 路由層：所有 /api/*、靜態頁、前端 JS 組裝。這裡只做參數檢查與呼叫其他模組，邏輯不放這裡。"""
import asyncio
import hashlib
import json
import re
import secrets
import shutil
import subprocess
import threading
import time
import uuid
from pathlib import Path
from urllib.parse import urlsplit

from fastapi import FastAPI, File, Form, HTTPException, Request, UploadFile
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from . import changes as C
from . import home as H
from . import store
from .bgtasks import list_bg_tasks
from .bridge import PERM_READY
from .config import (
    ACTIVE_CONTENT_EXTS,
    ALLOWED_FILE_ROOTS,
    API_SLUG,
    CLAUDE_ARGV,
    CODEX_EXE,
    CONFIG,
    CONFIG_FILE,
    DOC_EXTS,
    EFFORTS,
    ENGINES,
    HOME,
    IMAGE_MAGIC,
    INLINE_OK_EXTS,
    MAX_CONCURRENT_RUNS,
    MODELS,
    PERMISSION_FLAGS,
    PROJECTS_DIR,
    SLUG_ENGINE,
    STATIC,
    TRASH_DIR,
    UPLOAD_CHUNK,
    UPLOAD_DIR,
    UPLOAD_EXTS,
    UPLOAD_MAX,
    UPLOAD_QUOTA,
    load_keys,
    log,
    save_keys,
    update_config_file,
)
from .desktop import desktop_app_available, desktop_gens, desktop_open, desktop_registry
from .history import _room_busy, api_history, codex_history, desk_meta, load_history, tail_items
from .jsonl import _clean_title, _head_info, _iso_epoch
from .peer import (
    CTL_OLD,
    OBS_KINDS,
    PEER_STOP,
    CtlError,
    _busy,
    _peer,
    _peer_register,
    _peer_touch_loop,
    _peer_unregister,
    _PeerProtocol,
    ctl_claim,
    ctl_ready,
    ctl_result,
    ctl_send,
    desk_activity,
    live_peer_for,
    observe,
    observed,
    observed_all,
    observed_live,
    peer_interrupt,
    run_peer,
    stop_send,
)
from .perm import (
    PERMS,
    WAITER_GONE_S,
    _perm_card,
    _perm_key,
    answered_uses,
    open_perms,
    pending_perms,
    perm_view,
    persist_perm,
    refresh_desktop_answer,
    restore_perms,
    waiter_gone,
)
from .perm import _scrub as perm_scrub
from .rooms import (
    _codex_info,
    _room_cache,
    _safe_name,
    find_room_file,
    live_session_ids,
    load_overlay,
    moved_to,
    save_overlay,
    save_title,
    scan_rooms,
)
from .runner import auth_warning, run_api, run_claude, run_codex
from .runs import BY_SESSION, RUNS, Run, _emit, register, restore_from_store
from .search import search_rooms
from .usage import plan_limits, token_usage

# ---------- API ----------

app = FastAPI(title="claude-chat")
# 手機常繞 Tailscale 中繼（100~500ms RTT），JSON/JS 壓縮後小 3~4 倍，少跑好幾趟
app.add_middleware(GZipMiddleware, minimum_size=1000)


@app.on_event("startup")
async def _peer_startup():
    try:
        if _peer_register():
            loop = asyncio.get_event_loop()
            await loop.start_serving_pipe(_PeerProtocol, _peer["sock"])
            _peer["ok"] = True
            asyncio.get_event_loop().create_task(_peer_touch_loop())
            log.info("peer messaging ready: %s", _peer["sock"])
    except Exception as e:
        _peer_unregister()
        log.warning("peer messaging disabled: %s", e)


@app.on_event("startup")
async def _restore_state():
    """上一次啟動沒收尾的 run 標成「結果不明」載回來，順手清七天前的舊紀錄。"""
    try:
        store.init()
        n = restore_from_store()
        m = restore_perms()
        store.prune()
        if n or m:
            log.info("restored %d run(s) left open by the previous boot as unknown, %d desktop permission card(s)", n, m)
    except Exception as e:
        log.warning("state store unavailable: %s", e)


def _warm_home():
    """背景暖機：先算一次首頁（手機第一次開首頁若剛好在算，排同一把鎖拿這份），再暖封存的房（?all=1 第一次 28 秒）。
    房間清單、成果與變更的快取都在這裡順便暖好。放在 _restore_state 之後：要等授權卡載回來。"""
    try:
        home()
        _home_build(True)
    except Exception as e:
        log.warning("warm home failed: %s", e)


@app.on_event("startup")
async def _warm():
    threading.Thread(target=_warm_home, name="warm-home", daemon=True).start()


@app.on_event("shutdown")
async def _peer_shutdown():
    _peer_unregister()


LOCAL_CLIENTS = ("127.0.0.1", "::1")
AUTH_COOKIE = "cc_auth"
# 沒登入也要拿得到的：登入頁本身、加到主畫面用的圖示與 manifest
LONG_POLL_RE = re.compile(r"/api/(?:perm|ask)/[^/]+")
OPEN_PATHS = {"/login", "/apple-touch-icon.png", "/apple-touch-icon-precomposed.png", "/static/manifest.webmanifest"}


def _token_hash(token):
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def _same(a, b):
    # compare_digest 遇到非 ASCII 的 str 會丟 TypeError，一律轉 bytes 再比
    return secrets.compare_digest(a.encode("utf-8"), b.encode("utf-8"))


def _host_allowed(host, request):
    """Host／Origin 白名單：本機名、伺服器實際收這條連線的位址（Tailscale 晚連上才補開也跟得上）、config 的 extra_hosts。
    擋 DNS rebinding：惡意網域解析到 127.0.0.1 時，Host 會是那個網域名。"""
    if not host:
        return False
    server = request.scope.get("server") or ("",)
    extra = CONFIG["extra_hosts"] if isinstance(CONFIG["extra_hosts"], list) else []
    return host in {"127.0.0.1", "localhost", "::1", str(server[0]).casefold()} | {str(h).casefold() for h in extra}


def _authed(request, token):
    if _same(request.headers.get("x-auth-token", ""), token):
        return True
    return _same(request.cookies.get(AUTH_COOKIE, ""), _token_hash(token))


async def _guard(request: Request):
    """回 None＝放行；否則回要直接送出的拒絕回應。"""
    host = request.headers.get("host", "")
    origin = request.headers.get("origin")
    try:   # 怪 Host／Origin（"[::1"、"http://["）urlsplit 會丟 ValueError：當壞請求，不要 500＋traceback
        host_ok = _host_allowed(urlsplit("//" + host).hostname, request)
        origin_netloc = urlsplit(origin).netloc.casefold() if origin is not None else None
    except ValueError:
        return JSONResponse({"detail": "Host 或 Origin 格式不對"}, status_code=400)
    if not host_ok:
        return JSONResponse({"detail": "Host 不在允許清單"}, status_code=400)
    # 帶 Origin 就要同源（含 port）：只比主機名的話，本機別的 port 的網頁（例如 localhost:5173 的開發伺服器）
    # 能跨 port 送無 body 的 POST（刪房、停止）。Host 上面已過白名單，相等就一定在白名單內；"null" 一律擋
    if origin is not None and origin_netloc != host.casefold():
        return JSONResponse({"detail": "跨站請求不允許"}, status_code=403)
    token = CONFIG["auth_token"]
    client = request.client.host if request.client else ""
    path = request.url.path
    # 本機來源免驗（hooks、mods 都靠這個）
    if not token or client in LOCAL_CLIENTS or path in OPEN_PATHS or re.fullmatch(r"/static/icon-[\w-]+\.png", path):
        return None
    if _authed(request, token):
        return None
    if path == "/" and request.method == "GET":
        return RedirectResponse("/login", status_code=303)
    return JSONResponse({"detail": "沒有權限"}, status_code=401)


@app.middleware("http")
async def _gate(request: Request, call_next):
    """所有請求的單一入口：Host／Origin 檢查 → 認證 → 安全標頭 → 計時。
    合成一層：以前兩層 BaseHTTPMiddleware，客戶端中途斷線會噴 RuntimeError: No response returned。
    計時是手機那頭喊慢時的量尺：非本機來源每個請求都記耗時；本機只記超過 1 秒的。"""
    t0 = time.perf_counter()
    resp = await _guard(request)
    if resp is None:
        try:
            resp = await call_next(request)
        except RuntimeError as e:
            # 只吞「客戶端走了」這一種；其他 RuntimeError 是真的 bug，照常丟出去留 traceback
            if str(e) != "No response returned." or not await request.is_disconnected():
                raise
            resp = Response(status_code=499)   # 客戶端自己走了，沒有人收得到回應，不必留 traceback
    resp.headers.setdefault("X-Content-Type-Options", "nosniff")
    resp.headers.setdefault("X-Frame-Options", "SAMEORIGIN")   # 不用 DENY：看 PDF 是本站 iframe 開 /api/file
    dt = time.perf_counter() - t0
    client = request.client.host if request.client else ""
    # hook 的長輪詢本來就等約 20 秒，超過 1 秒就記會占掉 log 三成；超過 25 秒才算真的慢
    slow = 25.0 if request.method == "GET" and LONG_POLL_RE.fullmatch(request.url.path) else 1.0
    if client not in LOCAL_CLIENTS or dt > slow:
        log.info("req %s %s %s -> %s %.3fs", client, request.method, request.url.path, resp.status_code, dt)
    return resp


_LOGIN_PAGE = """<!doctype html>
<html lang="zh-Hant"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="color-scheme" content="light dark">
<title>登入 claude-chat</title>
<style>
:root { --bg: #f7f2ec; --fg: #1f1b16; --muted: #6b6259; --line: #cfc6bb; --accent: #b4572e; --err: #b3261e; }
@media (prefers-color-scheme: dark) {
  :root { --bg: #16130f; --fg: #f1ebe4; --muted: #a89e93; --line: #4a423a; --accent: #e08a5e; --err: #ff8a80; }
}
* { box-sizing: border-box; }
body { margin: 0; min-height: 100vh; display: flex; align-items: center; justify-content: center;
       background: var(--bg); color: var(--fg); padding: 16px;
       font: 16px/1.5 system-ui, -apple-system, "Noto Sans TC", sans-serif; }
form { width: 100%; max-width: 360px; display: flex; flex-direction: column; gap: 12px; }
h1 { font-size: 20px; margin: 0 0 4px; }
p { margin: 0; color: var(--muted); }
input, button { font-size: 16px; padding: 12px 14px; border-radius: 10px; border: 1px solid var(--line); }
input { background: transparent; color: var(--fg); }
button { background: var(--accent); color: #fff; border-color: var(--accent); font-weight: 600; }
.err { color: var(--err); font-weight: 600; }
</style></head>
<body><form method="post" action="/login">
<h1>claude-chat</h1>
<p>貼上通行碼（config.json 的 auth_token），這支手機會記住一年。</p>
%ERR%
<input type="password" name="token" autocomplete="current-password" aria-label="通行碼" required autofocus>
<button type="submit">登入</button>
</form></body></html>"""


def _login_page(err="", status=200):
    return HTMLResponse(_LOGIN_PAGE.replace("%ERR%", f'<p class="err">{err}</p>' if err else ""), status_code=status,
                        headers={"Cache-Control": "no-store"})


@app.get("/login")
def login_page():
    if not CONFIG["auth_token"]:
        return RedirectResponse("/", status_code=303)   # 沒設通行碼＝不用登入
    return _login_page()


@app.post("/login")
async def login(token: str = Form("")):
    want = CONFIG["auth_token"]
    if not want:
        return RedirectResponse("/", status_code=303)
    if not _same(token, want):
        await asyncio.sleep(1)   # 最便宜的防暴力嘗試
        return _login_page("通行碼不對", 401)
    resp = RedirectResponse("/", status_code=303)
    # lax 不用 strict：從別的 App 點連結進來，strict 不帶 cookie 會被踢去登入頁重打通行碼；防跨站靠 _guard 的同源 Origin 檢查
    resp.set_cookie(AUTH_COOKIE, _token_hash(want), max_age=31536000, path="/", httponly=True, samesite="lax")
    return resp


class SendBody(BaseModel):
    text: str
    slug: str | None = None
    sid: str | None = None
    project: str | None = None
    mode: str = ""          # 空字串 = 用 config.json 的 default_mode
    model: str | None = None
    effort: str | None = None
    engine: str | None = None
    client_msg_id: str = ""   # 手機每次送出前產生；重送沿用同一個 → 伺服器不會跑第二次
    name: str = ""            # 開新對話時的名稱（一鍵交接沿用舊對話的名字）；接著聊既有對話時不用
    interrupt: bool = False   # 電腦那邊正忙時：False＝排在後面（跟在電腦上打字一樣）；True＝打斷它，先處理這句


@app.get("/api/health")
def health():
    return {"ok": True, "claude": CLAUDE_ARGV[0], "projects": PROJECTS_DIR.exists(),
            "desktop_app": desktop_app_available(),
            "desktop_registry": bool(desktop_registry()),
            "desktop_sync": CONFIG["desktop_sync"],
            "perm_ready": PERM_READY}


class SettingsBody(BaseModel):
    desktop_sync: str | None = None


@app.post("/api/settings")
def set_settings(body: SettingsBody):
    """手機上能改的伺服器設定（目前只有桌面同步方式），寫回 config.json。"""
    if body.desktop_sync is not None:
        if body.desktop_sync not in ("auto", "manual", "off"):
            raise HTTPException(400, "desktop_sync 只能是 auto / manual / off")
        try:
            update_config_file(lambda d: d.update(desktop_sync=body.desktop_sync), CONFIG_FILE)
        except Exception as e:
            log.warning("寫回 config.json 失敗，設定沒存：%s", e)
            raise HTTPException(500, "config.json 讀不到或格式壞掉，設定沒存；先修好檔案再試") from e
        CONFIG["desktop_sync"] = body.desktop_sync   # 檔案寫成功才改記憶體，不然重開機會跟畫面對不上
    return {"ok": True, "desktop_sync": CONFIG["desktop_sync"]}


def _upload_dir_size():
    try:
        return sum(f.stat().st_size for f in UPLOAD_DIR.glob("*") if f.is_file())
    except OSError:
        return 0


@app.post("/api/upload")
async def upload(file: UploadFile = File(...)):
    """手機上傳截圖/照片，回傳本機路徑（訊息裡引用，AI 用 Read 看圖）。"""
    ext = Path(file.filename or "").suffix.lower()
    if ext not in UPLOAD_EXTS:
        raise HTTPException(400, "只收圖片（png/jpg/gif/webp）或文件（pdf/txt/md/csv/json）")
    UPLOAD_DIR.mkdir(exist_ok=True)
    if await asyncio.to_thread(_upload_dir_size) >= UPLOAD_QUOTA:   # 逐檔 stat 整個資料夾，不在事件迴圈上做
        raise HTTPException(507, "上傳資料夾已滿，先清一下 uploads/")

    name = time.strftime("%Y%m%d-%H%M%S") + "-" + uuid.uuid4().hex[:12] + ext
    dest = UPLOAD_DIR / name
    total = 0
    head = b""
    try:
        # 邊收邊寫邊算，不要先整包讀進記憶體再檢查大小
        with open(dest, "wb") as out:
            while True:
                chunk = await file.read(UPLOAD_CHUNK)
                if not chunk:
                    break
                if not head:
                    head = chunk[:16]
                total += len(chunk)
                if total > UPLOAD_MAX:
                    raise HTTPException(413, "圖片太大（上限 25MB）")
                out.write(chunk)
        if total == 0:
            raise HTTPException(400, "空檔案")
        if ext == ".pdf":
            if not head.startswith(b"%PDF"):
                raise HTTPException(400, "這個檔案的內容不是 PDF")
        elif ext in DOC_EXTS:
            if b"\x00" in head:
                raise HTTPException(400, "這個檔案不是純文字")
        elif not head.startswith(IMAGE_MAGIC):
            raise HTTPException(400, "這個檔案的內容不是圖片")
    except HTTPException:
        dest.unlink(missing_ok=True)
        raise
    except Exception:
        dest.unlink(missing_ok=True)
        log.exception("upload failed")
        raise HTTPException(500, "存檔失敗") from None
    return {"path": str(dest), "name": name, "size": total}


def _is_drive_path(s):
    """X:\\ 或 X:/ 開頭的本機磁碟路徑；UNC、\\\\?\\、相對路徑一律不是。"""
    return bool(re.match(r"[A-Za-z]:[\\/]", s or ""))


@app.get("/api/file")
def serve_file(path: str):
    """把本機檔案端給手機看（影片/圖片預覽用）。開放範圍由 config 決定。"""
    # 先擋再碰檔案系統：UNC（\\host\share）一 resolve 就會對外連 SMB，可能把 NTLM 雜湊送出去
    if not _is_drive_path(path):
        raise HTTPException(400, "要用完整路徑（X:\\ 開頭）")
    p = Path(path)
    try:
        rp = p.resolve(strict=True)
    except OSError:
        raise HTTPException(404, "檔案不存在") from None
    low = str(rp).casefold()
    if not any(low.startswith(root) for root in ALLOWED_FILE_ROOTS):
        raise HTTPException(403, "這個位置不開放")
    if not rp.is_file():
        raise HTTPException(404, "不是檔案")

    ext = rp.suffix.lower()
    if ext in ACTIVE_CONTENT_EXTS or ext not in INLINE_OK_EXTS:
        # filename 一設，Starlette 會加 Content-Disposition: attachment，
        # 瀏覽器就不會把它當同源網頁執行
        resp = FileResponse(str(rp), filename=rp.name, media_type="application/octet-stream")
    else:
        resp = FileResponse(str(rp))
    # FileResponse 要到送出時才開檔；先試開一次，讀不到（被鎖、沒權限）回 403，不要 500＋traceback
    try:
        with open(rp, "rb"):
            pass
    except PermissionError:
        raise HTTPException(403, "這個檔案讀不到（沒有權限或被其他程式鎖住）") from None
    return resp


def pending_cards(sid=None):
    """待回答事項的統一清單：桌面 session 的授權／選擇題卡、手機 run 的授權卡、手機 run 的提問卡。
    每張帶 waiter_gone：等答案的程式兩輪沒來輪詢＝它已經不在（伺服器重啟、hook 逾時、行程被殺），
    這種卡不算「在等你」，但保留在清單裡讓你知道發生過。"""
    now = time.time()
    out = []
    for c in pending_perms(sid):
        p = PERMS.get(c["perm_id"]) or {}
        out.append(dict(c, id=c["perm_id"], run_id=None, waiter_gone=waiter_gone(p, now) if p else True))
    for pid, p in list(PERMS.items()):
        run = RUNS.get(p.get("run_id")) if p.get("run_id") else None
        if not run or run.done or p["answer"] is not None or (sid and p.get("sid") != sid):
            continue
        out.append(dict(_perm_card(pid, p), id=pid, run_id=run.id, waiter_gone=waiter_gone(p, now)))
    for aid, a in list(ASKS.items()):
        run = RUNS.get(a["run_id"])
        if not run or run.done or a["answer"] is not None or (sid and a.get("sid") != sid):
            continue
        out.append({"kind": "ask", "id": aid, "ask_id": aid, "tool": "AskUserQuestion", "questions": a["questions"],
                    "sid": a.get("sid"), "source": "phone", "created": a["created"], "run_id": run.id,
                    "last_poll": a.get("last_poll"), "waiter_gone": waiter_gone(a, now)})
    out.sort(key=lambda c: c["created"])
    return out


@app.get("/api/pending")
def pending(sid: str | None = None):
    cards = pending_cards(sid)
    return {"items": cards, "n_open": sum(1 for c in cards if not c["waiter_gone"]),
            "n_gone": sum(1 for c in cards if c["waiter_gone"]), "waiter_gone_s": WAITER_GONE_S}


_HOME_LOCK = threading.Lock()
_HOME_LAST = {}   # show_all -> (開始算的時間, 結果)


@app.get("/api/home")
def home(all: int = 0):
    """工作台（手機首頁）：每間房一張卡，附分段與徽章；順便帶清單橫幅要的 pending_perms，手機一趟拿完。
    synced 是伺服器時間，手機拿它當「資料時間」，不跟手機時鐘混。
    同時來好幾個只算一份（伺服器一慢，手機輪詢會疊成 6～8 個 /api/home 各算各的，越疊越慢）：一次只一個在算，
    排隊的若發現上一份是「自己到了之後才開始算的」就直接拿——跟自己算一樣新。不用固定幾秒內重用：
    手機按「沒事了」、封存、改名後馬上重抓首頁，固定窗口會把剛改的狀態蓋回舊的。"""
    arrived = time.perf_counter()
    with _HOME_LOCK:
        hit = _HOME_LAST.get(bool(all))
        if hit and hit[0] >= arrived:
            return hit[1]
        started = time.perf_counter()
        out = _home_build(bool(all))
        _HOME_LAST[bool(all)] = (started, out)
    return out


def _home_build(show_all):
    cards = pending_cards()
    out = H.build(scan_rooms(show_all=show_all), cards, store.last_run_for, observed_live,
                  changes_for=_changes_summary, ack_for=store.ack_for)
    out["pending_perms"] = [c for c in cards if c.get("sid") and not c["waiter_gone"]]
    out["synced"] = time.time()
    out["auth_warning"] = auth_warning()
    return out


class AckBody(BaseModel):
    sid: str
    upto: float


@app.post("/api/home/ack")
def home_ack(body: AckBody):
    """工作台「沒事了」：這間房到 upto 為止的動靜已知悉，移到已完成；之後又動過（last_epoch 比 upto 新）會自動再出現。"""
    store.ack_put(body.sid, body.upto)
    return {"ok": True}


@app.get("/api/rooms")
def rooms(all: int = 0):
    # 清單橫幅只列「真的在等你」的：等待程式已經不在的卡不算
    return {"rooms": scan_rooms(show_all=bool(all)),
            "pending_perms": [c for c in pending_cards() if c.get("sid") and not c["waiter_gone"]]}


@app.get("/api/projects")
def projects():
    seen = {}
    for r in scan_rooms():
        p = r.get("project")
        if p and p not in seen and Path(p).is_dir():
            seen[p] = {"path": p, "name": r["project_name"], "slug": r["slug"]}
    return {"projects": list(seen.values())}


@app.get("/api/engines")
def engines():
    keys = load_keys()
    out = []
    for eid, spec in ENGINES.items():
        row = {"id": eid, "label": spec["label"], "kind": spec["kind"],
               "icon": spec["icon"], "note": spec["note"]}
        if spec["kind"] == "api":
            row["has_key"] = bool(keys.get(eid, {}).get("key"))
            row["model"] = keys.get(eid, {}).get("model") or spec["model"]
        else:
            row["ready"] = True if eid == "claude" else Path(CODEX_EXE).exists()
        out.append(row)
    return {"engines": out}


class KeyBody(BaseModel):
    key: str | None = None
    model: str | None = None


@app.post("/api/engines/{eid}/key")
def set_key(eid: str, body: KeyBody):
    if eid not in ENGINES or ENGINES[eid]["kind"] != "api":
        raise HTTPException(400, "沒有這個引擎")
    keys = load_keys()
    cur = dict(keys.get(eid) or {})
    if body.key is not None:
        k = body.key.strip()
        if k:
            cur["key"] = k
        else:
            cur.pop("key", None)
    if body.model is not None:
        m = body.model.strip()
        if m:
            cur["model"] = m
        else:
            cur.pop("model", None)
    keys[eid] = cur
    save_keys(keys)
    return {"ok": True, "has_key": bool(cur.get("key")),
            "model": cur.get("model") or ENGINES[eid]["model"]}


def _desk_state(sid, f):
    """電腦那邊現況（手機房間標題下那排小字、換模型面板亮哪個）：
    模型與思考力度取紀錄檔最後一筆模型回覆；權限模式依序取 mod 現讀的（同一個行程）→ 紀錄檔最近一筆使用者紀錄 →
    桌面登錄檔；live＝電腦上開著；desktop＝這個對話上過電腦（登錄檔或舊段對照表有它，從手機開、沒上過電腦的不顯示
    「電腦上沒開著」）；executing＝那個行程的 mod 說正在跑。_mod 只給伺服器自己判斷執行中用。"""
    peer = live_peer_for(sid)
    act = desk_activity(sid, peer)
    meta = desk_meta(f)
    reg = desktop_registry()
    return {"live": peer is not None, "executing": act["executing"], "started": (peer or {}).get("started") or 0,
            "desktop": peer is not None or sid in reg or sid in desktop_gens(),
            "model": meta.get("model", ""), "model_name": meta.get("model_name", ""), "model_key": meta.get("model_key", ""),
            "effort": meta.get("effort", ""), "at": meta.get("at", 0),
            "mode": act["mode"] or meta.get("mode") or (reg.get(sid) or {}).get("pm") or "",
            "_mod": act["mod"]}


def _desk_busy(desk, f):
    """執行中：那個行程有 mod 就聽 mod 的；沒有 mod 的舊行程、手機自己起的工作才看紀錄檔最近有沒有被寫。"""
    return desk["executing"] if desk.pop("_mod") else _room_busy(f)


def _waiting(run, items, recorded=None):
    """直送電腦的工作裡還沒落地的句子 [{mid, text}]：手機開房接回時畫成排隊中（排隊中離開再回來、重新整理也看得到）。
    第一句看事件裡有沒有它的下落（落地，或已經講明不等了：行程不在了、閒下來卻找不到它），排隊的看 run.queued。
    紀錄裡已經有的剔掉（落地通知最多晚一秒才發，這段時間紀錄先寫了）：只比這個工作開始之後的本人文字，一筆只抵一句。
    剔掉的編號收進 recorded：它們的落地通知晚點才到，手機憑編號知道那句已經畫過，不照通知的內文再畫一次。"""
    if not getattr(run, "peer", False):
        return []
    settled = any(e.get("kind") == "queued" and e.get("mid") == "main" for e in run.events)
    want = [] if settled else [("main", getattr(run, "main_text", ""))]
    want += [(m, getattr(run, "queued_text", {}).get(m, "")) for m in list(getattr(run, "queued", {}))]
    seen = [it.get("text") for it in items if it.get("role") == "user" and it.get("kind") == "text"
            and _iso_epoch(it.get("ts")) >= run.started - 1]
    out = []
    for mid, text in want:
        if not text:
            continue
        if text in seen:
            seen.remove(text)
            if recorded is not None:
                recorded.append(mid)
            continue
        out.append({"mid": mid, "text": text})
    return out


@app.get("/api/history/{slug}/{sid}")
def history(slug: str, sid: str, before: int | None = None, limit: int = 120):
    f = find_room_file(slug, sid)
    eng = SLUG_ENGINE.get(slug)
    if eng == "codex":
        out = codex_history(f, before=before, limit=min(limit, 400))
    elif eng:
        out = api_history(f, before=before)
    else:
        out = load_history(f, before=before, limit=min(limit, 400))
    out["file"] = str(f)   # Claude 額度用完改由 Codex 接手時，告訴 Codex 完整紀錄在哪
    run = _attachable_run(sid)
    out["running_run_id"] = run.id if run else None
    out["n_events"] = len(run.events) if run else 0
    desk = None if eng else _desk_state(sid, f)
    out["busy"] = (not eng) and _desk_busy(desk, f)
    out["desk"] = desk
    out["moved_to"] = None if (eng or run) else moved_to(slug, sid)
    recorded = []
    out["run"] = ({"run_id": out["running_run_id"], "n_events": out["n_events"],
                   "peer": bool(getattr(run, "peer", False)),
                   **({"waiting": _waiting(run, out["items"], recorded), "recorded": recorded}
                      if getattr(run, "peer", False) else {})} if run else None)
    # 等著的授權／選擇題卡也一起回：手機開房時若這房有即時連線，只會從 n_events 之後接事件，
    # 早就開著的卡片只住在 PERMS 裡，不補這裡就只看得到轉圈圈的 AskUserQuestion、沒有卡（10-06）
    out["pending"] = open_perms(sid) if not eng else []
    out["answered"] = pending_perms(sid, answered=True) if not eng else []
    # 上一輪若是在伺服器重啟時中斷的，手機開房要說一聲，不然看起來像它自己停了
    try:
        out["last_run"] = store.last_run_for(sid)
    except Exception:
        out["last_run"] = None
    return out


# ---------- 成果與變更（第二階段） ----------

TEST_FRESH_WINDOW = 600   # 測試落地後幾秒內被伺服器看到，才記「當下」的檔案指紋；更晚看到的只能靠修改順序判新鮮度


def _record_tests(sid, path, scan, edited_paths):
    """第一次看到的測試記進 test_runs：夠新的連同本對話改過檔案的內容指紋一起記。回 {tool_use_id: 指紋}。"""
    fps = store.test_fingerprints(sid)
    now = time.time()
    for t in scan["tests"]:
        tid = t.get("tool_use_id")
        if not tid or tid in fps:
            continue
        # 離現在前後 10 分鐘內才算「當下」；太久以前的不記，時鐘不對跑到未來的也不記
        fp = C.file_fingerprint(edited_paths) if abs(now - (t.get("ts") or 0)) <= TEST_FRESH_WINDOW else None
        store.test_seen(tid, sid, t.get("ts"), fp)
        fps[tid] = fp
    return fps


def _cwd_of(path):
    """對話紀錄前幾筆記錄裡的 cwd（Claude 的紀錄每筆都帶；別種引擎的紀錄沒有就回空字串）。"""
    try:
        with open(path, "rb") as fh:
            for i, raw in enumerate(fh):
                if i > 20:
                    break
                try:
                    rec = json.loads(raw)
                except ValueError:
                    continue
                if isinstance(rec, dict) and isinstance(rec.get("cwd"), str) and rec["cwd"]:
                    return rec["cwd"]
    except OSError:
        pass
    return ""


def _changes_summary(slug, sid):
    """工作台卡片上那一行的來源。任何狀況都不能讓整個工作台掛掉：拿不到就不顯示。
    別種引擎（codex／API）的紀錄沒有 Edit/Bash 的 tool_use，掃出來是空的，自然就不顯示。"""
    try:
        f = find_room_file(slug, sid)
        scan = C.scan_cached(f)
        if not scan["edits"] and not scan["tests"]:
            return None
        return C.summary(f, _record_tests(sid, f, scan, scan["edits"].keys()))
    except Exception:
        return None


@app.get("/api/changes/{slug}/{sid}")
def changes_view(slug: str, sid: str):
    """成果與變更（第二階段）：本對話修改紀錄／相關檔案目前差異／其他工作區變更／提交，加測試三欄與新鮮度。"""
    f = find_room_file(slug, sid)
    cwd = _cwd_of(f)
    out = C.changes(f, cwd)
    scan = C.scan_cached(f)
    fps = _record_tests(sid, f, scan, [e["path"] for e in out["edits"]])
    for t in out["tests"]:
        if t["freshness"] == "unverified" and fps.get(t["tool_use_id"]):
            t["freshness"] = C.freshness(t, scan, fps[t["tool_use_id"]])
    return out


@app.get("/api/changes/{slug}/{sid}/patch")
def changes_patch(slug: str, sid: str, src: str = "git", rel: str = "", path: str = "", root: str = ""):
    """第三層：整份差異。src=git 看某個 repo 工作區對 HEAD 的差異（root 不給就用 cwd 的 repo；只准 changes 列出的檔）；
    src=session 看本對話的修改塊。"""
    f = find_room_file(slug, sid)
    cwd = _cwd_of(f)
    if src == "session":
        scan = C.scan_cached(f)
        e = scan["edits"].get(path)
        if not e:
            raise HTTPException(404, "本對話沒有改過這個檔")
        text = C.session_patch(e) or "（這次修改沒有留下差異塊，可能是整檔寫入）"
    else:
        if root and not _is_drive_path(root):
            raise HTTPException(400, "root 要是 X:\\ 開頭的完整路徑")   # _norm 會 resolve，UNC 要在那之前擋
        c, allowed = C.allowed_patch_targets(f, cwd)
        want = root or c["repo"]
        real = allowed.get((C._norm(want), rel)) if want else None
        if not real:
            raise HTTPException(404, "只能看這個對話列出的檔案差異")
        text = C.git_patch(real, rel) or "（跟 HEAD 沒有差異）"
    return Response(content=text, media_type="text/plain; charset=utf-8")


@app.get("/api/tail/{slug}/{sid}")
def tail(slug: str, sid: str, offset: int = 0):
    """手機旁觀桌面正在跑的對話：回 offset 之後的新內容＋它是不是還在忙。"""
    f = find_room_file(slug, sid)
    if SLUG_ENGINE.get(slug):
        return {"items": [], "offset": offset, "busy": False, "live": False, "desk": None, "moved_to": None}
    items, new_off = tail_items(f, max(0, offset))
    desk = _desk_state(sid, f)
    run = _attachable_run(sid)
    # can_stop：旁觀中要不要顯示停止鍵——那個對話在電腦上開著、mod 說正在跑一輪、而且它的 mod 認得停止票
    return {"items": items, "offset": new_off, "busy": _desk_busy(desk, f),
            "live": desk["live"], "running": run is not None, "desk": desk,
            "can_stop": bool(desk["live"] and _busy(sid, peer := live_peer_for(sid)) and ctl_ready(peer)),
            "moved_to": None if run else moved_to(slug, sid),
            "pending": open_perms(sid), "answered": pending_perms(sid, answered=True)}


@app.get("/api/bg/{slug}/{sid}")
def bg_tasks(slug: str, sid: str):
    f = find_room_file(slug, sid)
    if SLUG_ENGINE.get(slug) or not f.exists():
        return {"tasks": []}
    return list_bg_tasks(f, sid)


@app.get("/api/limits")
def limits():
    return plan_limits()


@app.get("/api/usage")
def usage(days: int = 7):
    return token_usage(days)


# ---------- AskUserQuestion 橋接 ----------
# claude -p 沒有介面可以回答 AskUserQuestion，工具呼叫會直接失敗。
# 橋接法：PreToolUse hook 攔下它 → POST 到這裡 → SSE 推給手機出選項卡 →
# 使用者點選 → hook 長輪詢拿到答案 → 以 deny+reason 把選擇還給模型。

ASKS = {}  # ask_id -> {"run_id", "questions", "answer", "created"}


class AskBody(BaseModel):
    run_id: str
    tool_input: dict


class AskAnswerBody(BaseModel):
    answers: dict = {}
    free_text: str = ""
    skipped: bool = False


@app.post("/api/ask")
async def ask_open(body: AskBody):
    run = RUNS.get(body.run_id)
    if not run or run.done:
        raise HTTPException(404, "這個工作已經結束")
    # 順手清舊的：開了一小時以上、而且答過或那個工作已經結束（state.sqlite 裡還在）
    for k in [k for k, a in ASKS.items() if time.time() - a["created"] > 3600
              and (a["answer"] is not None or getattr(RUNS.get(a["run_id"]), "done", True))]:
        ASKS.pop(k, None)
    ask_id = uuid.uuid4().hex[:12]
    questions = body.tool_input.get("questions") or []
    ASKS[ask_id] = {"run_id": body.run_id, "questions": questions,
                    "answer": None, "created": time.time(), "sid": run.sid}
    store.pending_put(ask_id, "ask", body.run_id, run.sid, {"questions": questions})
    await _emit(run, {"kind": "ask", "ask_id": ask_id, "questions": questions})
    return {"ask_id": ask_id}


@app.get("/api/ask/{ask_id}")
async def ask_poll(ask_id: str):
    """hook 的長輪詢端點：最多等 20 秒，拿到答案或先回 pending。每次來問＝心跳。"""
    a = ASKS.get(ask_id)
    if not a:
        raise HTTPException(404, "沒有這筆提問")
    a["last_poll"] = time.time()
    store.pending_touch(ask_id)
    for _ in range(40):
        if a["answer"] is not None:
            return {"answer": a["answer"]}
        run = RUNS.get(a["run_id"])
        if not run or run.done:
            return {"answer": {"skipped": True, "reason": "run_ended"}}
        await asyncio.sleep(0.5)
    return {"pending": True}


@app.post("/api/ask/{ask_id}/answer")
async def ask_answer(ask_id: str, body: AskAnswerBody):
    a = ASKS.get(ask_id)
    if not a:
        raise HTTPException(404, "沒有這筆提問")
    if a["answer"] is not None:
        return {"ok": True, "already": True}
    a["answer"] = {"answers": body.answers, "free_text": body.free_text,
                   "skipped": body.skipped}
    store.pending_answer(ask_id, a["answer"], "phone")
    run = RUNS.get(a["run_id"])
    if run:
        await _emit(run, {"kind": "ask_done", "ask_id": ask_id})
    return {"ok": True}


class ArchiveBody(BaseModel):
    on: bool = True


@app.post("/api/room/{slug}/{sid}/archive")
def room_archive(slug: str, sid: str, body: ArchiveBody):
    find_room_file(slug, sid)
    d = dict(load_overlay())
    d[sid] = "archived" if body.on else "active"
    save_overlay(d)
    return {"ok": True, "archived": body.on}


@app.post("/api/room/{slug}/{sid}/delete")
def room_delete(slug: str, sid: str):
    """刪除＝移到 trash/ 資料夾（可手動救回），不直接銷毀。"""
    if sid in BY_SESSION:
        raise HTTPException(409, "這個聊天室還在忙，先停掉再刪")
    if sid in live_session_ids():   # 桌機開著的不在 BY_SESSION：搬走了桌機照寫，紀錄會裂成兩份
        raise HTTPException(409, "桌機還開著這個對話，先在電腦關掉再刪")
    f = find_room_file(slug, sid)
    TRASH_DIR.mkdir(exist_ok=True)
    dest = TRASH_DIR / (slug + "__" + f.name)
    if dest.exists():
        dest = TRASH_DIR / (slug + "__" + uuid.uuid4().hex[:6] + "-" + f.name)
    shutil.move(str(f), str(dest))
    _room_cache.pop(str(f), None)
    d = dict(load_overlay())
    d.pop(sid, None)
    save_overlay(d)
    return {"ok": True, "trash": str(dest)}


@app.post("/api/room/{slug}/{sid}/desktop")
def room_desktop(slug: str, sid: str):
    """把這個聊天室登錄進桌面 app 並切過去（只有 Claude 對話才有 jsonl 可以匯）。"""
    if SLUG_ENGINE.get(slug):
        raise HTTPException(400, "只有 Claude Code 的對話能同步到桌面 app")
    find_room_file(slug, sid)
    try:
        res = desktop_open(sid)
    except ValueError as e:
        raise HTTPException(400, str(e)) from e
    except Exception as e:
        log.exception("desktop_open failed")
        raise HTTPException(500, f"開不起來：{e}") from e
    if res == "unavailable":
        raise HTTPException(400, "這台電腦沒有裝 Claude 桌面 app")
    return {"ok": True, "result": res}


class TitleBody(BaseModel):
    title: str = ""


@app.post("/api/room/{slug}/{sid}/title")
def room_title(slug: str, sid: str, body: TitleBody):
    """改聊天室名字（存在 web-titles.json，空字串 = 還原）。寫不回桌面 app；之後桌面再改名就換回桌面的名字。"""
    find_room_file(slug, sid)
    t = _clean_title(body.title)
    save_title(sid, t, (desktop_registry().get(sid) or {}).get("title", ""))
    return {"ok": True, "title": t}


@app.get("/api/search")
def search(q: str = "", all: int = 0):
    q = (q or "").strip()
    if len(q) < 2:
        raise HTTPException(400, "至少兩個字")
    return search_rooms(q, show_all=bool(all))


class PermBody(BaseModel):
    run_id: str = ""
    session_id: str = ""   # 桌面／CLI 的 run 帶這個（hook stdin 的 session_id），run_id 留空
    cwd: str = ""
    tool_name: str = ""
    tool_input: dict = {}
    reason: str = ""   # 例如危險指令攔截 hook 給的說明，卡片上會用警示樣式顯示
    notify_only: bool = False   # 桌面 session 的 PreToolUse 危險指令 hook：只登記卡片（它自己回 ask 讓桌面 app 跳框）
    event: str = ""             # "PermissionRequest" = 與桌面確認框並行的 hook，會等手機答案；同一題會接上既有卡片
    attended: bool | None = None   # 授權卡 mod 判斷有人操作（桌面 App／互動式終端機）＝電腦上真的也跳了框；沒帶＝不知道


class PermAnswerBody(BaseModel):
    decision: str = "deny"   # allow / deny / allow_all / ask（hook 逾時，改回桌面 app 自己問）
    by: str = ""             # phone（預設）/ desktop（桌面原生確認框先按了）/ timeout
    answers: dict = {}       # AskUserQuestion：問題文字 -> 選的答案（桌面版是靠確認框回填 answers 的，手機也走同一條）
    free_text: str = ""      # AskUserQuestion：打字作答


@app.post("/api/perm")
async def perm_open(body: PermBody):
    run = RUNS.get(body.run_id) if body.run_id else None
    if body.run_id:
        if not run or run.done:
            raise HTTPException(404, "這個工作已經結束")
        if run.allow_all:
            return {"perm_id": None, "decision": "allow"}
        old_uses = []
    else:
        if not _safe_name(body.session_id, r"[A-Za-z0-9-]+"):
            raise HTTPException(400, "缺 session_id")
        # 同一對話先前跑過一模一樣的指令：開卡當下已經有結果的那幾次記下來，對帳時不認（perm._desktop_answered）。
        # 要在「找同一題的卡」之前讀完：從找到登記新卡之間不能有等待，不然同時送來的兩次會各開一張
        old_uses = await asyncio.to_thread(answered_uses, body.session_id, _perm_key(body.tool_input))
        if body.event == "PermissionRequest":
            # 危險指令 hook 可能已經替同一題開了卡（帶 reason）→ 接上它，不要開第二張。
            # 對不出「同一題」（Edit、WebFetch… 沒有指令字串）就一律開新卡：以前會接到同對話同工具的任一張開著的卡，
            # 兩個 Edit 共用一張，手機按一次等於答兩題
            cmd = _perm_key(body.tool_input)
            for pid, p in PERMS.items():
                if (cmd and p.get("sid") == body.session_id and p["answer"] is None and p.get("run_id") is None
                        and p["tool"] == body.tool_name and p.get("command") == cmd):
                    p["notify_only"] = False
                    if body.attended is not None:
                        p["attended"] = body.attended
                    # 舊卡可能是上一次同指令的通知卡（那次沒被接上、已經跑完）：照現在的紀錄重算哪些呼叫是舊的
                    p["old_uses"] = old_uses
                    persist_perm(pid, p)   # 重啟載回時旗標要對
                    return {"perm_id": pid}
    perm_id = uuid.uuid4().hex[:12]
    view = perm_view(body.tool_name, body.tool_input)   # preview 留空：舊卡（重啟前落地的）才有，前端兩種都會畫
    PERMS[perm_id] = {"run_id": body.run_id or None, "sid": body.session_id or (run.sid if run else None),
                      "tool": body.tool_name, "detail": view["detail"], "label": view["label"],
                      "sections": view["sections"], "preview": "",
                      "reason": (body.reason or "")[:800], "answer": None, "by": "", "created": time.time(),
                      "notify_only": bool(body.notify_only), "cwd": body.cwd or "", "attended": body.attended,
                      "command": _perm_key(body.tool_input),
                      "old_uses": old_uses,
                      "questions": (body.tool_input.get("questions") if body.tool_name == "AskUserQuestion"
                                    and isinstance(body.tool_input, dict) else None)}
    persist_perm(perm_id, PERMS[perm_id])
    card = _perm_card(perm_id, PERMS[perm_id])
    if run:
        await _emit(run, card)
    else:
        # 桌面 session：這個房若剛好有手機端的工作在跑（直送模式），也塞進它的事件流
        rid = BY_SESSION.get(body.session_id)
        if rid and rid in RUNS and not RUNS[rid].done:
            # 記下塞進哪個工作：答完清落地內容時照它找（手機開的新對話，資料庫裡那個工作的 sid 是空的，用 sid 找不到）
            PERMS[perm_id]["shown_in"] = rid
            persist_perm(perm_id, PERMS[perm_id])
            await _emit(RUNS[rid], card)
    return {"perm_id": perm_id}


@app.get("/api/perm/{perm_id}")
async def perm_poll(perm_id: str):
    p = PERMS.get(perm_id)
    if not p:
        raise HTTPException(404, "沒有這筆授權")
    p["last_poll"] = time.time()
    store.pending_touch(perm_id)
    for _ in range(40):
        # 對帳要 glob＋讀 jsonl，丟執行緒做，不在事件迴圈上（事件迴圈被佔住時 /api/perm 等過 171 秒）
        await asyncio.to_thread(refresh_desktop_answer, p, pid=perm_id)
        if p["answer"] is not None:
            if p.get("by") == "desktop":
                # 桌面已經自己答了：叫 hook 安靜退出（不留意見），別拿對帳出來的 allow/deny 當答案送回去
                return {"decision": "ask", "by": "desktop"}
            return {"decision": p["answer"], "answers": p.get("answers") or {}, "free_text": p.get("free_text") or ""}
        if p.get("run_id"):
            run = RUNS.get(p["run_id"])
            # 這兩種收場卡片不會有自己的答案（pending_answer 清不到）：告訴等的那邊結果的同時，把落地的全文清掉，
            # 不然要等滿 PERM_TTL 才清
            if not run or run.done:
                perm_scrub(perm_id)
                return {"decision": "deny", "reason": "run_ended"}
            if run.allow_all:
                perm_scrub(perm_id)
                return {"decision": "allow"}
        await asyncio.sleep(0.5)
    return {"pending": True}


@app.post("/api/perm/{perm_id}/answer")
async def perm_answer(perm_id: str, body: PermAnswerBody):
    p = PERMS.get(perm_id)
    if not p:
        raise HTTPException(404, "沒有這筆授權")
    if body.decision not in ("allow", "deny", "allow_all", "ask"):
        raise HTTPException(400, "decision 只能是 allow / deny / allow_all / ask")
    if p["answer"] is not None:
        return {"ok": True, "already": True}
    run = RUNS.get(p["run_id"]) if p.get("run_id") else None
    if body.decision == "allow_all" and run:
        run.allow_all = True
    p["answer"] = "allow" if body.decision == "allow_all" else body.decision
    p["by"] = body.by if body.by in ("desktop", "timeout") else "phone"
    if p["by"] == "timeout" and body.decision == "ask" and p.get("attended") is False:
        # 沒人看著的 claude -p 沒有桌面的框可以「改由桌面處理」：等滿 24 小時就是這題放掉了，卡片照實寫（cards.js permNote）
        p["by"] = "expired"
    p["answered_at"] = time.time()
    p["answers"] = {str(k)[:500]: str(v)[:500] for k, v in (body.answers or {}).items()}
    p["free_text"] = (body.free_text or "")[:2000]
    store.pending_answer(perm_id, {"decision": p["answer"], "answers": p["answers"], "free_text": p["free_text"]}, p["by"])
    if run:
        await _emit(run, {"kind": "perm_done", "perm_id": perm_id, "decision": p["answer"], "by": p["by"], "tool": p["tool"]})
    return {"ok": True}


class ObserveBody(BaseModel):
    sid: str
    kind: str
    ts: float | None = None
    turnId: str = ""
    reason: str = ""
    mode: str = ""           # 那個對話當下的權限模式（mod 從引擎現讀）
    mismatch: bool = False   # kind=receive：這句宣告的類別跟對話對不上


@app.post("/api/observe")
async def observe_event(body: ObserveBody, request: Request):
    """觀測 mod（mods/observer）的回報：回合開始/結束、手機直送的訊息抵達、那個對話的權限模式。
    只動記憶體，重啟歸零；async 是為了讓 observe() 在事件迴圈上標 future（不是執行緒安全的）。
    手機自己也打得到這個端點，但它最多只能把自己送的訊息標成已送達，沒有權限可拿。"""
    if body.kind not in OBS_KINDS:
        raise HTTPException(400, f"kind 只能是 {', '.join(OBS_KINDS)}")
    if not body.sid.strip():
        raise HTTPException(400, "缺 sid")
    # 模式與「對不上」只收本機 mod 講的：它們會改變下一句怎麼宣告、會讓 mod 把一句訊息擋下
    local = (request.client.host if request.client else "") in LOCAL_CLIENTS
    mode = body.mode[:40] if local and re.fullmatch(r"[A-Za-z]{1,40}", body.mode or "") else ""
    mismatch = bool(local and body.mismatch and body.kind == "receive")
    matched = observe(body.sid, body.kind, ts=body.ts, turn_id=body.turnId, reason=body.reason,
                      mode=mode, mismatch=mismatch)
    # resend=True＝有一則還在等回條的直送會由伺服器改類別重送，mod 才可以把手上這句擋下
    return {"ok": True, "matched": matched, "resend": matched and mismatch}


class PeerSetBody(BaseModel):
    sid: str
    model: str = ""
    effort: str = ""


class CtlBody(BaseModel):
    id: str
    sid: str
    results: list[dict] = []
    ack: bool = False


@app.get("/api/peer-settings/{sid}")
def peer_settings(sid: str):
    """房間面板用：這個對話現在能不能從手機換電腦那邊的模型／思考力度。"""
    peer = live_peer_for(sid)
    # started＝那個桌面行程的啟動時間：手機用它分辨「這個行程上換過的」與「上一個行程的舊紀錄」
    return {"live": peer is not None, "ready": bool(peer and ctl_ready(peer)), "started": (peer or {}).get("started") or 0}


@app.post("/api/peer-set")
async def peer_set(body: PeerSetBody):
    """換掉桌面開著的對話的模型／思考力度（由那個對話裡的 mod 代本人跑 /model、/effort）。權限模式刻意不做。"""
    cmds = []
    if body.model:
        if body.model not in MODELS:
            raise HTTPException(400, "沒有這個模型")
        cmds.append(["model", MODELS[body.model]])
    if body.effort:
        if body.effort not in EFFORTS:
            raise HTTPException(400, "沒有這個思考力度")
        cmds.append(["effort", body.effort])
    if not cmds:
        raise HTTPException(400, "沒有要換的東西")
    try:
        r = await ctl_send(body.sid, cmds)
    except CtlError as e:
        raise HTTPException(e.status, e.detail) from e
    if r.get("pending"):
        return {"ok": True, "pending": True, "results": []}
    # 指令成功時印的是「Set model to …」「Set effort level to …」；其餘（Model 'x' not found、Unknown option…）都算沒換成
    out = []
    for x in r["results"][:len(cmds)]:
        err = str(x.get("error") or "")[:300]
        text = str(x.get("text") or "")[:300]
        out.append({"what": str(x.get("command") or "")[:20], "ok": not err and text.startswith("Set "), "text": err or text})
    return {"ok": len(out) == len(cmds) and all(x["ok"] for x in out), "pending": False, "results": out}


def _local_only(request):
    if (request.client.host if request.client else "") not in LOCAL_CLIENTS:
        raise HTTPException(403, "只有本機的 mod 能呼叫")


@app.post("/api/control/claim")
async def control_claim(body: CtlBody, request: Request):
    """mod 收到帶票號的直送後來領票：票對、對話對、沒領過才回要跑的指令。"""
    _local_only(request)
    cmds = ctl_claim(body.id, body.sid)
    if cmds is None:
        raise HTTPException(404, "沒有這張票")
    return {"cmds": cmds}


@app.post("/api/control/result")
async def control_result(body: CtlBody, request: Request):
    _local_only(request)
    return {"ok": ctl_result(body.id, body.sid, body.results, body.ack)}


def _attachable_run(sid):
    """手機該接上事件流的 run：登記著而且還沒 done。
    claude -p 收到 result 後若還有背景工作，行程會活著、等通知再自己跑一輪（10-29 實測）；那段時間 BY_SESSION
    還在（送訊息照擋，免得兩個行程寫同一份紀錄），但 run 已 done，事件流一接就結束。讓手機去接會變成
    接上→串流結束→從 0 重播到 done→收尾→旁觀又看到 running→再接，畫面每 2.5 秒閃一次。後續那輪交給旁觀模式看檔案。"""
    run = RUNS.get(BY_SESSION.get(sid) or "")
    return run if run and not run.done else None


@app.get("/api/status")
async def status():   # 只讀記憶體：不排 threadpool 名額，名額被吃光時照樣拿得到
    running = {}
    for sid in list(BY_SESSION):
        run = _attachable_run(sid)
        if run:
            running[sid] = {"run_id": run.id, "n_events": len(run.events),
                            "peer": bool(getattr(run, "peer", False))}
    # observed：mod 回報的「確認執行中」（桌面對話也有，不限手機起的 run）
    return {"running": running, "observed": observed_all()}


@app.post("/api/send")
async def send(body: SendBody):
    text = (body.text or "").strip()
    if not text:
        raise HTTPException(400, "沒有內容")
    # 未知的權限模式一律拒絕，不能靜靜退回成「讓 AI 免詢問執行」
    mode = body.mode or CONFIG["default_mode"]
    if mode not in PERMISSION_FLAGS:
        raise HTTPException(400, "不認得這個權限模式")
    engine = body.engine or SLUG_ENGINE.get(body.slug or "") or "claude"
    if engine not in ENGINES:
        raise HTTPException(400, "沒有這個 AI")
    # 送出去重：同一個 client_msg_id 同一句＝重送（網路斷了手機再按一次），回原本那個 run，不跑第二次；
    # 同一個編號不同內容＝衝突；建 run 之前就失敗的（4xx）把編號放掉，改過再送不算衝突
    cmid = (body.client_msg_id or "")[:64]
    if cmid:
        # 新對話沒有 sid：拿專案資料夾補位，不然兩個專案的新對話同編號同一句會被當成重送、接到別人的 run
        # （sid 是 uuid、專案是磁碟路徑，不會撞；有 sid 的雜湊跟以前一樣，舊的編號照樣認得）
        digest = hashlib.sha256(f"{body.sid or body.project or ''}|{engine}|{text}".encode("utf-8")).hexdigest()
        state, prev = store.message_claim(cmid, body.sid, digest)
        if state == "conflict":
            raise HTTPException(409, "這個送出編號已經用在不同的內容上")
        if state == "same":
            if prev:
                return {"run_id": prev, "dedup": True, "peer": bool(getattr(RUNS.get(prev), "peer", False))}
            raise HTTPException(409, "同一句正在送出中")
    try:
        r = await _dispatch(body, text, mode, engine)
    except HTTPException:
        if cmid:
            store.message_release(cmid)
        raise
    if cmid and r.get("run_id"):
        store.message_bind(cmid, r["run_id"])
    return r


async def _dispatch(body, text, mode, engine):
    # 算真正還在跑的 run，不要算 BY_SESSION —— 新聊天室在拿到 session id 之前
    # 不在那張表裡，用它當上限等於沒有上限
    if sum(1 for r in RUNS.values() if not r.done) >= MAX_CONCURRENT_RUNS:
        raise HTTPException(429, "同時進行的工作太多，等一件做完再送")

    if body.sid:
        if body.sid in BY_SESSION:
            busy = RUNS.get(BY_SESSION[body.sid])
            if busy and not busy.done and getattr(busy, "peer", False):
                # 桌面行程工作中手機再送一句，手機繼續追同一條事件流。預設＝排隊（跟在電腦上忙碌時打字一樣，
                # 它忙完接著處理）；明講打斷才打斷目前動作、把這句排到最前面
                try:
                    mid = await peer_interrupt(busy, text, "now" if body.interrupt else "next")
                except Exception as e:
                    raise HTTPException(500, f"{'打斷' if body.interrupt else '排隊'}失敗，這句沒有送進去：{e}") from e
                if not body.interrupt:
                    return {"run_id": busy.id, "peer": True, "queued": mid}   # mid：手機憑它認這句後來的下落
                await _emit(busy, {"kind": "note", "text": "已打斷桌面目前的動作並插話，等它回應…"})
                return {"run_id": busy.id, "peer": True, "interrupted": True}
            raise HTTPException(409, "這個聊天室還在忙，等它回完")
        f = find_room_file(body.slug, body.sid)
        if engine == "codex":
            cwd = _codex_info(f)["cwd"] or str(HOME)
        elif ENGINES[engine]["kind"] == "api":
            cwd = str(HOME)
        else:
            cwd = _head_info(f)["cwd"]
            # 桌面對話清過、新的一段正開在電腦上：不另起行程接舊段（兩邊會各講各的），請手機先跟到新的一段再送。
            # 手機停在舊段時旁觀會自己跟過去，這裡只擋那幾秒的空檔
            mv = moved_to(body.slug, body.sid) if engine == "claude" else None
            if mv and live_peer_for(mv["sid"]):
                raise HTTPException(409, "電腦那邊清過對話，這句沒有送出（會送到舊的那一段）。"
                                         "畫面會自動接到新的一段，接好後再送一次。")
        if not cwd or not Path(cwd).is_dir():
            cwd = str(HOME)
    else:
        if ENGINES[engine]["kind"] == "api":
            cwd = str(HOME)
        elif not _is_drive_path(body.project) or not Path(body.project).is_dir():   # UNC 不給 is_dir 碰（會對外連 SMB）
            raise HTTPException(400, "要先選一個專案資料夾")
        else:
            cwd = body.project

    if ENGINES[engine]["kind"] == "api":
        run = Run(uuid.uuid4().hex[:12], API_SLUG[engine], body.sid, cwd)
        register(run, "api")
        asyncio.get_event_loop().create_task(run_api(run, text, engine, body.model))
        return {"run_id": run.id}

    if engine == "codex":
        if not Path(CODEX_EXE).exists():
            raise HTTPException(400, "這台電腦沒有安裝 Codex")
        run = Run(uuid.uuid4().hex[:12], "codex", body.sid, cwd)
        register(run, "codex")
        asyncio.get_event_loop().create_task(run_codex(run, text, mode))
        return {"run_id": run.id}

    extra = []
    if body.model in MODELS:
        extra += ["--model", MODELS[body.model]]
    if body.effort in EFFORTS:
        extra += ["--effort", body.effort]
    name = " ".join(body.name.split())[:80]
    if name and not body.sid:
        extra += ["--name", name]   # 寫進紀錄檔的 custom-title，手機與桌面都顯示這個名字

    # 桌面 app 正開著這個對話 → 直送進那個行程，不另起第二個行程搶同一份紀錄
    peer = live_peer_for(body.sid) if body.sid else None
    if peer:
        run = Run(uuid.uuid4().hex[:12], body.slug, body.sid, cwd)
        run.peer = True
        register(run, "peer")
        # 電腦那邊正在跑一輪（mod 說的）：這句會排在後面，讓手機先把它顯示成排隊中（落地時 run_peer 會報 mid=main）
        queued = {"queued": "main"} if not body.interrupt and _busy(body.sid, peer) else {}
        run.behind = bool(queued)   # run_peer：這句排在電腦那一輪後面，那一輪的收尾不是它的收尾
        asyncio.get_event_loop().create_task(run_peer(run, text, peer, f, fallback=(mode, extra),
                                                      priority="now" if body.interrupt else "next"))
        return {"run_id": run.id, "peer": True, **queued}

    run = Run(uuid.uuid4().hex[:12], body.slug, body.sid, cwd)
    register(run, "claude")
    asyncio.get_event_loop().create_task(run_claude(run, text, mode, extra))
    return {"run_id": run.id}


@app.get("/api/run/{run_id}/events")
async def run_events(run_id: str, request: Request, start: int = 0):
    run = RUNS.get(run_id)
    if not run:
        raise HTTPException(404, "這個工作已經結束或不存在")

    async def gen():
        i = max(0, start)
        while True:
            if await request.is_disconnected():
                return
            while i < len(run.events):
                ev = run.events[i]
                yield f"id: {i}\ndata: {json.dumps(ev, ensure_ascii=False)}\n\n"
                i += 1
                if ev.get("kind") == "done":
                    return
            if run.done:
                return
            try:
                async with run.cond:
                    await asyncio.wait_for(run.cond.wait(), timeout=15)
            except asyncio.TimeoutError:
                yield ": ping\n\n"

    return StreamingResponse(gen(), media_type="text/event-stream",
                             headers={"Cache-Control": "no-cache",
                                      "X-Accel-Buffering": "no"})


@app.post("/api/run/{run_id}/stop")
async def stop_run(run_id: str):
    run = RUNS.get(run_id)
    if not run or run.done:
        return {"ok": False, "error": "這個工作已經結束了"}
    if getattr(run, "peer", False) and getattr(run, "peer_parked", False):
        # 這句還扣在電腦那邊、根本沒開始做：沒有東西可以打斷，停止＝不再追蹤（不往桌面塞一句插話）
        run.proc = "stop"
        return {"ok": True}
    if getattr(run, "peer", False):
        # 直送桌面的工作：停止＝停止票，那個對話裡的 mod 中止正在跑的那一輪（等同本人在電腦上按 Esc）
        turn = (observed(run.sid) or {}).get("turn_id") or "?"   # 票送出前 mod 報的那一輪：被中止的就是它
        how = await stop_send(run.sid)
        if how == "aborted":
            run.stop_aborted = turn   # 中止不會在紀錄檔留下收尾記號，run_peer 憑這個收工
            return {"ok": True, "stopped": True}
        if how == "unsure":
            return {"ok": False, "error": STOP_UNSURE}
        if how == "idle":
            run.proc = "stop"   # 電腦那邊沒有回合在跑：沒有東西可停，只是不再追蹤
            return {"ok": True}
        # 票沒有被處理（那個行程是 mod 更新前開的，或沒有 mod）：保底，塞一句話叫它停。
        # 不附「這句不算本人授權」那段提示：停下來不需要授權
        try:
            await peer_interrupt(run, PEER_STOP, hint=False)
        except Exception as e:
            log.warning("peer interrupt failed: %s", e)
            run.proc = "stop"
            return {"ok": False, "error": f"打斷失敗，改為不再追蹤：{e}"}
        await _emit(run, {"kind": "note", "text": "已打斷桌面正在做的動作，等它收尾…"})
        return {"ok": True, "interrupted": True}
    if not run.proc:
        # API 引擎跑在 executor 裡，沒有可以殺的子行程
        return {"ok": False, "error": "這種對話停不下來，等它回完"}
    try:
        # 丟執行緒：taskkill 最多等 15 秒，在事件迴圈上跑整台都跟著凍住
        r = await asyncio.to_thread(subprocess.run, ["taskkill", "/F", "/T", "/PID", str(run.proc.pid)],
                                    capture_output=True, timeout=15,
                                    creationflags=subprocess.CREATE_NO_WINDOW)
        if r.returncode != 0:
            msg = (r.stderr or b"").decode("utf-8", "replace").strip()[:200]
            log.warning("taskkill rc=%s: %s", r.returncode, msg)
    except Exception as e:
        log.warning("taskkill failed: %s", e)
        return {"ok": False, "error": "停不掉，請看伺服器 log"}
    # 確認行程真的結束了才回報成功，不要按了停止卻還在背景跑
    try:
        await asyncio.wait_for(run.proc.wait(), timeout=10)
    except asyncio.TimeoutError:
        log.warning("run %s: 行程沒有在 10 秒內結束", run_id)
        return {"ok": False, "error": "停止指令送出了，但行程還沒結束"}
    except Exception:
        pass
    return {"ok": True}


STOP_UNSURE = "電腦那邊收到了停止的要求，但沒有回報結果，不確定停了沒。看一下畫面，還在跑就再按一次。"


class PeerStopBody(BaseModel):
    sid: str


@app.post("/api/peer-stop")
async def peer_stop(body: PeerStopBody):
    """旁觀中按停止：手機沒有在追自己送的句子，只是看著電腦上那一輪。走同一張停止票。
    沒有認得票的 mod 就明講停不了——不退回「塞一句話」：沒有人在追那句話的下落，被扣住也不會有人知道。"""
    if not body.sid.strip():
        raise HTTPException(400, "缺 sid")
    run = _attachable_run(body.sid)
    if run and getattr(run, "peer", False):
        return await stop_run(run.id)   # 手機其實有在追這個對話的工作：走它的停止，它才會跟著收工
    how = await stop_send(body.sid)
    if how == "aborted":
        return {"ok": True, "stopped": True}
    return {"ok": False, "error": STOP_UNSURE if how == "unsure"
            else "電腦那邊現在沒有在跑的回合，沒有東西可以停。" if how == "idle"
            # 票沒被處理的原因不只一種（沒人來領、mod 明說沒停成…）：不把「更新前打開的」講成唯一的原因
            else "手機停不了這個對話。常見的原因：" + CTL_OLD + "也可能是它現在沒有在電腦上開著。要馬上停，到電腦上按 Esc。"}


# ---------- 前端 JS 組裝 ----------
# 前端程式拆在 static/js/ 底下幾個檔（見 JS_PARTS 的順序，等同以前 app.js 由上到下的段落）。
# 瀏覽器仍然只抓一支 /static/app.js：手機常在慢連線上，拆檔不能變成多跑八趟。
# 這條路由要在 StaticFiles 掛上去之前宣告才會先命中。
JS_PARTS = ["util", "state", "rooms", "home", "chat", "cards", "sheets", "viewer", "bg", "main"]
_js_cache = {"key": None, "body": b"", "etag": ""}


@app.get("/static/app.js")
def app_js(request: Request):
    files = [STATIC / "js" / (p + ".js") for p in JS_PARTS]
    key = tuple((f.stat().st_mtime_ns, f.stat().st_size) for f in files)
    if key != _js_cache["key"]:
        # 用 ; 接：前一檔若忘了分號、下一檔又以 ( 開頭，直接相接會被當成函式呼叫
        body = "\n;\n".join(f.read_text("utf-8") for f in files).encode("utf-8")
        _js_cache.update(key=key, body=body, etag='"' + hashlib.sha1(body).hexdigest()[:16] + '"')
    headers = {"ETag": _js_cache["etag"], "Cache-Control": "no-cache"}
    if request.headers.get("if-none-match") == _js_cache["etag"]:
        return Response(status_code=304, headers=headers)
    return Response(_js_cache["body"], media_type="application/javascript; charset=utf-8", headers=headers)


# ---------- 靜態頁 ----------

app.mount("/static", StaticFiles(directory=str(STATIC)), name="static")


@app.get("/")
def index():
    # no-cache：沒有它瀏覽器會憑 Last-Modified 自己估一段時間直接用舊首頁，
    # 舊首頁指著舊的 style.css?v= → 新樣式要等快取過期才生效
    return FileResponse(STATIC / "index.html", headers={"Cache-Control": "no-cache"})


@app.get("/apple-touch-icon.png")
@app.get("/apple-touch-icon-precomposed.png")
def touch_icon():
    return FileResponse(STATIC / "icon-180.png")
