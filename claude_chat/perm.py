# -*- coding: utf-8 -*-
"""授權卡：先問我模式的逐項授權、桌面 session 的危險指令與選擇題也能在手機按。這裡是卡片的登記表與對帳邏輯；路由在 api。"""
import logging
import time

from . import store
from .config import PROJECTS_DIR
from .jsonl import _loads

log = logging.getLogger("claude-chat")

# ---------- 逐項授權（先問我模式 ＋ 桌面 session 的危險指令也能在手機按） ----------
PERMS = {}  # perm_id -> {"run_id"|None, "sid", "tool", "detail", "preview", "reason", "answer", "created"}
PERM_TTL = 25 * 60 * 60     # 沒人理的授權卡幾秒後不再列出。桌面確認框沒有時限，hook（mods/perm）等 24 小時，這裡要比它長（11-05）
ANSWERED_KEEP_S = 60 * 60   # 答過的卡再留一小時讓手機鎖卡片，之後從記憶體清掉（state.sqlite 裡還在）
WAITER_GONE_S = 40          # 等待程式（hook／MCP）每輪最多 20 秒來問一次；兩輪沒來＝它已經不在了
_RUNTIME_KEYS = ("checked", "scan_from", "scan_stat", "scan_use", "last_poll", "answered_at")   # 只活在記憶體、不落地的欄位


def _perm_card(perm_id, p):
    return {"kind": "perm", "perm_id": perm_id, "tool": p["tool"], "detail": p["detail"],
            "preview": p["preview"], "reason": p["reason"], "sid": p.get("sid"),
            "source": "desktop" if p.get("run_id") is None else "phone", "created": p["created"],
            "answer": p.get("answer"), "by": p.get("by") or "", "questions": p.get("questions"),
            "last_poll": p.get("last_poll"), "waiter_gone": waiter_gone(p)}


def waiter_gone(p, now=None):
    """等答案的那個程式還在不在：看它最後一次來輪詢的時間，沒輪詢過就看建立時間。"""
    now = now or time.time()
    return now - (p.get("last_poll") or p["created"]) > WAITER_GONE_S


def persist_perm(pid, p):
    try:
        store.pending_put(pid, "perm", p.get("run_id"), p.get("sid"),
                          {k: v for k, v in p.items() if k not in _RUNTIME_KEYS})
    except Exception as e:
        log.warning("store.pending_put failed for %s: %s", pid, e)


def restore_perms():
    """重啟後把桌面 session 的授權卡載回來（它們的桌面行程還活著，hook 下一輪來問就接得上）。
    手機 run 的卡不載：那些 run 已經跟舊伺服器一起結束了。回載了幾張。"""
    n = 0
    for row in store.pending_open(PERM_TTL):
        if row["kind"] != "perm" or row["run_id"] or row["id"] in PERMS:
            continue
        p = dict(row["payload"])
        p.update(answer=None, by="", created=row["created"], last_poll=row["last_poll"])
        PERMS[row["id"]] = p
        n += 1
    return n


def _perm_key(inp):
    """拿來對「同一題」的鍵：Bash 用 command；AskUserQuestion 用第一題的問題文字。"""
    if not isinstance(inp, dict):
        return None
    if isinstance(inp.get("command"), str):
        return inp["command"]
    qs = inp.get("questions")
    if isinstance(qs, list) and qs and isinstance(qs[0], dict):
        return qs[0].get("question")
    return None


def _desktop_answered(p):
    """桌面那邊先按了（確認框關掉、指令跑了或被拒）→ 從 jsonl 找到這個 tool_use 有沒有 tool_result。"""
    sid, cmd = p.get("sid"), p.get("command")
    if not sid or not cmd:
        return None
    g = list(PROJECTS_DIR.glob(f"*/{sid}.jsonl"))
    if not g:
        return None
    try:
        st = g[0].stat()
        size = st.st_size
        # 檔案沒動過就不用再翻：卡片可以開一整天，每 2 秒重讀 1MB 會白耗 CPU（11-05）
        if p.get("scan_stat") == (size, st.st_mtime_ns):
            return None
        # 固定只翻檔尾 256KB 在忙碌的對話會漏：10-01 一個 7.9MB 的 session，卡片建立後又長了 1MB，
        # 桌面早答過的 tool_result 落在窗口外，卡片就掛滿一小時、手機跳「好幾步前」的題。
        # 改成第一次對帳時從當時檔尾往前 1MB 讀起，之後只讀新寫進來的完整行（scan_from 跟著往前推，
        # 讀到的 tool_use id 記在 scan_use），檔案再長都涵蓋得到，也不會卡片開越久每次讀越多。
        start = p.get("scan_from")
        if start is None:
            start = max(0, size - 1024 * 1024)
        with open(g[0], "rb") as f:
            f.seek(start)
            data = f.read()
        end = data.rfind(b"\n") + 1   # 寫到一半的最後一行留到下次
        p["scan_from"] = start + end
        lines = data[:end].decode("utf-8", "replace").splitlines()
        p["scan_stat"] = (size, st.st_mtime_ns)
    except OSError:
        return None
    use_id = p.get("scan_use")
    for line in lines:
        rec = _loads(line)
        if not rec:
            continue
        content = (rec.get("message") or {}).get("content")
        if not isinstance(content, list):
            continue
        for b in content:
            if not isinstance(b, dict):
                continue
            if rec.get("type") == "assistant" and b.get("type") == "tool_use" and _perm_key(b.get("input")) == cmd:
                use_id = p["scan_use"] = b.get("id")
            elif use_id and rec.get("type") == "user" and b.get("type") == "tool_result" and b.get("tool_use_id") == use_id:
                txt = str(b.get("content"))[:200].lower()
                return "deny" if ("denied" in txt or "拒絕" in txt or b.get("is_error")) else "allow"
    return None


def refresh_desktop_answer(p, now=None, pid=None):
    """桌面 session 的卡：每 2 秒最多對一次 jsonl，看桌面是不是已經答了；答了就記成 desktop（給 pid 就順便落地）。
    手機來列卡時叫，hook 自己來輪詢時也要叫——不然桌面先答之後 hook 會一直輪詢到 9.5 分鐘逾時（10-06）。"""
    now = now or time.time()
    # 危險指令 hook 開的 notify_only 卡沒人輪詢，等待程式一過 WAITER_GONE_S 就算不在：不再列進「在等你」，
    # 也就不必每次 home/tail 都去翻 jsonl（常常一整天沒人答，留 25 小時）。PermissionRequest 接上後 notify_only 會變 False
    if p.get("notify_only") and waiter_gone(p, now):
        return
    if p["answer"] is None and p.get("run_id") is None and now - p["created"] > 3 and now - p.get("checked", 0) > 2:
        p["checked"] = now
        d = _desktop_answered(p)
        if d:
            p["answer"], p["by"], p["answered_at"] = d, "desktop", now
            if pid:
                try:
                    store.pending_answer(pid, {"decision": d}, "desktop")
                except Exception as e:
                    log.warning("store.pending_answer failed for %s: %s", pid, e)


def pending_perms(sid=None, answered=False):
    """桌面 session 的授權卡：預設列還沒回答的（清單標記＋旁觀模式）；answered=True 列最近已回答的（讓手機把卡鎖起來）。"""
    now = time.time()
    out = []
    for pid, p in list(PERMS.items()):
        done_for = now - p.get("answered_at", p["created"]) if p["answer"] is not None else 0
        if now - p["created"] > PERM_TTL or done_for > ANSWERED_KEEP_S:
            PERMS.pop(pid, None)
            continue
        refresh_desktop_answer(p, now, pid=pid)
        if p.get("run_id") or (p["answer"] is not None) != answered:
            continue
        if sid and p.get("sid") != sid:
            continue
        out.append(_perm_card(pid, p))
    return out


def open_perms(sid=None):
    """還在等人按、等待程式也還活著的卡：房間裡要畫的、清單上「等你授權／等你回答」看的就是這些。
    等待程式已死的卡（伺服器重啟、桌面對話關了、hook 放棄）只留給 /api/pending 標 waiter_gone——按了也沒人收。"""
    return [c for c in pending_perms(sid) if not c["waiter_gone"]]
