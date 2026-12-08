# -*- coding: utf-8 -*-
"""桌面 app 的 session 登錄檔（標題／封存／cwd）與 claude:// 深層連結。"""
import json
import os
import re
import subprocess
import sys
import threading
import time
from pathlib import Path

from .config import BASE, HOME
from .jsonl import _clean_title

# ---------- 桌面 app 的 session 登錄 ----------
# 桌面 app 把每個 session 存成一個 json（Windows 在 %APPDATA%\Claude\claude-code-sessions\<帳號>\<組織>\local_<id>.json），
# 裡面的 cliSessionId 就是 ~/.claude/projects 那個 jsonl 的檔名 —— 兩邊靠這個對齊，不用再猜時間。
# 手機開的對話要進桌面 app：桌面 app 有註冊 claude:// 協定，claude://resume?session=<cli sid> 會把
# 磁碟上的 jsonl 匯進登錄（同一份紀錄，不複製），之後兩邊都寫同一個檔。直接寫登錄 json 桌面 app 不會即時吃到，實測過。
_UUID_RE = re.compile(r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$")
_desktop_reg_cache = {"at": 0.0, "data": {}}
_desktop_reg_files = {}   # 登錄檔路徑 -> (mtime_ns, size, cli sid, entry)
DESKTOP_REG_TTL = 5.0


def _desktop_reg_dirs():
    cands = []
    appdata = os.environ.get("APPDATA")
    if appdata:
        cands.append(Path(appdata) / "Claude" / "claude-code-sessions")
    cands.append(HOME / "Library" / "Application Support" / "Claude" / "claude-code-sessions")
    return [p for p in cands if p.is_dir()]


# 看過的「cli 紀錄檔 → 桌面對話 local_id」對照。桌面對話每次 /clear（交接）都換新紀錄檔，
# 登錄檔只記最新那個；舊的那段靠這份對照才知道是哪個對話的前一段，手機才能併回同一間、沿用同一個名字。
GENS_FILE = BASE / "desktop-gens.json"
_gens = {"data": None}


def desktop_gens():
    if _gens["data"] is None:
        try:
            _gens["data"] = json.loads(GENS_FILE.read_text("utf-8"))
        except (OSError, ValueError):
            _gens["data"] = {}
    return _gens["data"]


_gens_lock = threading.Lock()   # 啟動暖機時好幾條執行緒同時讀登錄：不排隊會搶同一個 .tmp，改名報 WinError 32


def _remember_gens(reg):
    with _gens_lock:
        g = desktop_gens()
        new = {cli: e["local_id"] for cli, e in reg.items() if g.get(cli) != e["local_id"]}
        if not new:
            return
        g.update(new)
        tmp = GENS_FILE.with_suffix(".tmp")
        tmp.write_text(json.dumps(g), "utf-8")
        os.replace(tmp, GENS_FILE)


def _keep_newer(out, cli, entry):
    """同一個對話在兩個帳號資料夾各有一份登錄檔時（換過帳號），留最近有動靜的那份：舊帳號那份是凍結的，
    標題、local id、權限模式都不會再更新。"""
    if cli not in out or entry["last"] >= out[cli]["last"]:
        out[cli] = entry


def desktop_registry():
    """cli session id -> {local_id, title, archived, cwd, last(epoch 秒), parent(父對話 local_id), kind(fork/side/"")}；
    沒有桌面 app 就是空 dict。
    400 多個登錄檔每 5 秒全部重讀要 0.36 秒（手機列清單八成時間都在這）——改成按 (mtime, size) 只重讀有變的檔。"""
    now = time.time()
    if now - _desktop_reg_cache["at"] < DESKTOP_REG_TTL:
        return _desktop_reg_cache["data"]
    out = {}
    seen = set()
    for root in _desktop_reg_dirs():
        for f in root.glob("*/*/local_*.json"):
            try:
                st = f.stat()
            except OSError:
                continue
            key = str(f)
            seen.add(key)
            hit = _desktop_reg_files.get(key)
            if hit and hit[0] == st.st_mtime_ns and hit[1] == st.st_size:
                if hit[2]:
                    _keep_newer(out, hit[2], hit[3])
                continue
            try:
                d = json.loads(f.read_text("utf-8"))
            except Exception:
                d = None
            if not isinstance(d, dict):
                _desktop_reg_files[key] = (st.st_mtime_ns, st.st_size, None, None)
                continue
            local_id = d.get("sessionId") or f.stem
            cli = d.get("cliSessionId") or local_id.replace("local_", "", 1)
            last = d.get("lastActivityAt") or d.get("createdAt") or 0
            # 子對話（2026-10 桌面版起）：手動 fork 記 forkedFromSessionId、旁開的子任務記 spawnedFrom，值是父對話的 local_ id
            spawned = d.get("spawnedFrom") if isinstance(d.get("spawnedFrom"), dict) else {}
            fork = d.get("forkedFromSessionId") or ("" if not spawned.get("userFork") else spawned.get("sessionId"))
            entry = {
                "local_id": local_id,
                "title": _clean_title(d.get("title") or ""),
                "archived": bool(d.get("isArchived")),
                "cwd": d.get("cwd") or "",
                "last": (last / 1000.0) if isinstance(last, (int, float)) else 0,
                "renamed": d.get("titleSource") == "user",   # 使用者在桌面改過名：手機要跟著換
                "parent": fork or spawned.get("sessionId") or "",
                "kind": "fork" if fork else "side" if spawned.get("sessionId") else "",
                "created": (d["createdAt"] / 1000.0) if isinstance(d.get("createdAt"), (int, float)) else 0,
                "pm": d.get("permissionMode") if isinstance(d.get("permissionMode"), str) else "",   # 直送要照它宣告類別
                # plan 算哪一類要看「進 plan 之前是不是略過權限」：App 進 plan 時會記 modeBeforePlan；沒有這欄就拿
                # 「在 App 裡選過略過權限」頂著（兩個都是從 App 的行為推的，猜錯由直送那邊的 held 回條修正）
                "bypass_ok": (d["modeBeforePlan"] == "bypassPermissions") if "modeBeforePlan" in d
                else bool(d.get("bypassChosenInApp")),
            }
            _desktop_reg_files[key] = (st.st_mtime_ns, st.st_size, cli, entry)
            _keep_newer(out, cli, entry)
    for k in [k for k in _desktop_reg_files if k not in seen]:
        del _desktop_reg_files[k]
    _desktop_reg_cache.update(at=now, data=out)
    try:
        _remember_gens(out)
    except OSError as e:   # 對照表寫不進去只影響舊段落歸位，清單照常
        from .config import log
        log.warning("desktop-gens.json 寫不進去：%s", e)
    return out


def desktop_app_available():
    """桌面 app 有沒有裝（看 claude:// 協定有沒有註冊）。"""
    if sys.platform == "win32":
        try:
            import winreg
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, r"Software\Classes\claude\shell\open\command"):
                return True
        except OSError:
            return False
    if sys.platform == "darwin":
        return (Path("/Applications/Claude.app").exists()
                or (HOME / "Applications" / "Claude.app").exists())
    return False


def _win_registered_exe():
    """claude:// 登錄的那支 exe 路徑；讀不到回 None。"""
    import winreg
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, r"Software\Classes\claude\shell\open\command") as k:
            cmd = winreg.QueryValue(k, None)
    except OSError:
        return None
    m = re.match(r'\s*"([^"]+)"', cmd) or re.match(r"\s*(\S+)", cmd)
    exe = Path(m.group(1)) if m else None
    # 解析不出「一支絕對路徑的 .exe」就當讀不到（沒加引號又含空白會被切成 C:\Program、空引號會變相對路徑）：
    # 照舊交給系統處理，不拿猜錯的路徑去判斷「舊版被刪了」
    return exe if exe and exe.is_absolute() and exe.suffix.lower() == ".exe" else None


def _win_open_url(url):
    # 桌面 app（Squirrel 安裝）自動更新後會刪掉舊的 app-<版本> 資料夾，但 claude:// 登錄有時還指著舊版，
    # startfile 就報「找不到應用程式」。登錄的 exe 不在時，改走安裝根目錄那支不跟版本走的
    # 啟動器 claude.exe，它會把參數轉給目前的版本。
    exe = _win_registered_exe()
    if exe is None or exe.exists():
        os.startfile(url)  # noqa: S606 - 交給系統的協定處理器（桌面 app）
        return
    stub = exe.parent.parent / "claude.exe"
    if not stub.exists():
        raise FileNotFoundError(f"桌面 app 的 claude:// 登錄指向不存在的 {exe}，也找不到啟動器 {stub}")
    # url 一律以 claude:// 開頭，可變的部分只有驗過格式的 sid 或桌面登錄檔的 local_id；list 形式、不經 shell
    subprocess.Popen([str(stub), url])  # noqa: S603


def desktop_open(sid):
    """把一個 CLI session 匯進桌面 app 並切過去；已經在登錄裡的就只是切過去。
    回 'imported' / 'opened' / 'unavailable'。"""
    if not sid or not _UUID_RE.match(sid):
        raise ValueError("session id 格式不對")
    if not desktop_app_available():
        return "unavailable"
    reg = desktop_registry().get(sid)
    if reg:
        url = f"claude://code/continue?session={reg['local_id']}"
    else:
        url = f"claude://resume?session={sid}"
    if sys.platform == "win32":
        _win_open_url(url)
    else:
        subprocess.Popen(["open", url])
    _desktop_reg_cache["at"] = 0.0
    return "opened" if reg else "imported"
