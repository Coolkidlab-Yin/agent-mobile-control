# -*- coding: utf-8 -*-
"""歷史訊息：Claude / Codex / API 三種紀錄轉成聊天泡泡；尾讀（旁觀桌面正在跑的對話）。"""
import re
import time

from .config import BUSY_WINDOW, MAX_HISTORY_BYTES, MODELS
from .jsonl import (
    _ctx_window,
    _iso_epoch,
    _loads,
    _text_of,
    compact_item,
    items_from_message,
    user_views,
)


def codex_history(path, before=None, limit=120):
    """Codex rollout → 聊天泡泡（走 event_msg 層）。"""
    items = []
    ctx = None
    try:
        lines = path.read_bytes().decode("utf-8", "replace").splitlines()
    except OSError:
        return {"items": [], "oldest": 0, "more": False, "context": None}
    win = 0
    for idx, line in enumerate(lines):
        rec = _loads(line)
        if not rec or rec.get("type") != "event_msg":
            continue
        pl = rec.get("payload") or {}
        pt = pl.get("type")
        ts = rec.get("timestamp")
        if pt == "user_message":
            m = (pl.get("message") or "").strip()
            if m and not m.startswith("<"):
                items.append({"i": idx, "role": "user", "kind": "text", "text": m, "ts": ts})
        elif pt == "agent_message":
            m = (pl.get("message") or "").strip()
            if m:
                items.append({"i": idx, "role": "assistant", "kind": "text", "text": m, "ts": ts})
        elif pt == "agent_reasoning" or pt == "exec_command_begin":
            cmd = pl.get("command") or pl.get("text") or ""
            if pt == "exec_command_begin" and cmd:
                items.append({"i": idx, "role": "assistant", "kind": "tool", "tool": "Shell",
                              "detail": (" ".join(cmd) if isinstance(cmd, list) else str(cmd))[:160],
                              "ok": True, "ts": ts})
        elif pt == "task_started":
            win = pl.get("model_context_window") or win
        elif pt == "token_count":
            info = pl.get("info") or {}
            tot = info.get("total_token_usage") or {}
            tok = (tot.get("input_tokens") or 0) + (tot.get("cached_input_tokens") or 0)
            if tok and win:
                ctx = {"tokens": tok, "window": win, "pct": round(tok * 100 / win)}
    return {**_page(items, before, limit), "context": ctx}


def _page(items, before, limit):
    """往前翻頁：before 是上一頁最舊那筆的行號，只取比它更早的；oldest 給前端下次當 before 用。"""
    if before is not None:
        items = [it for it in items if it["i"] < before]
    page = items[-limit:]
    return {"items": page, "oldest": page[0]["i"] if page else 0, "more": len(items) > limit}


def api_history(path, before=None, limit=200):
    items = []
    try:
        lines = path.read_bytes().decode("utf-8", "replace").splitlines()
    except OSError:
        lines = []
    for idx, line in enumerate(lines):
        r = _loads(line)
        if not r or not (r.get("content") or "").strip():
            continue
        items.append({"i": idx, "role": r.get("role", "assistant"), "kind": "text",
                      "text": r["content"], "ts": r.get("ts")})
    return {**_page(items, before, limit), "context": None}


# ---------- 歷史訊息 ----------

def load_history(path, before=None, limit=120):
    size = path.stat().st_size
    with open(path, "rb") as f:
        if size > MAX_HISTORY_BYTES:
            f.seek(size - MAX_HISTORY_BYTES)
            f.readline()
        pos = f.tell()
        raw = f.read(max(0, size - pos))   # 只讀到量好的大小：之後才寫進來的交給尾讀，不然會出現兩次
    # 最後一行可能還沒寫完：切在最後一個換行，size 跟著停在那行開頭，尾讀從那裡接手才讀得到整行
    nl = raw.rfind(b"\n")
    raw = raw[:nl + 1] if nl >= 0 else b""
    size = pos + nl + 1 if nl >= 0 else pos
    # 每筆紀錄在整份檔案裡的起點（位元組）：前端拿它對「送出當下讀到哪裡」，判斷這筆是不是送出後才寫的，不靠時鐘。
    # 照換行位元組切（不用 splitlines）：JSON 字串裡原樣出現的 U+2028 之類字元，splitlines 會把一筆切成兩半
    lines, offs = [], []
    for ln in raw.split(b"\n"):
        lines.append(ln.decode("utf-8", "replace"))
        offs.append(pos)
        pos += len(ln) + 1

    tool_status = {}
    items = []
    context = None
    reached_start = True
    for idx in range(len(lines) - 1, -1, -1):
        if before is not None and idx >= before:
            continue
        rec = _loads(lines[idx])
        if not rec or rec.get("isSidechain"):
            continue
        rt = rec.get("type")
        ts = rec.get("timestamp")
        if rt == "user":
            msg = rec.get("message") or {}
            content = msg.get("content")
            # 先收集 tool_result 狀態
            if isinstance(content, list):
                for b in content:
                    if isinstance(b, dict) and b.get("type") == "tool_result":
                        tool_status[b.get("tool_use_id")] = not b.get("is_error", False)
            text = _text_of(content)
            if rec.get("isCompactSummary"):
                items.append({"i": idx, "o": offs[idx], "role": "user", "kind": "info",
                              "text": text, "label": "前情摘要", "ts": ts})
                continue
            for v in reversed(user_views(rec, text)):   # items 是倒著收的
                items.append({"i": idx, "o": offs[idx], "role": "user", **v, "ts": ts})
        elif rt == "attachment":   # 排隊的句子在兩個工具之間被吸進同一輪：不是 user 紀錄，但一樣是本人從手機送的
            for v in reversed(user_views(rec, "")):
                items.append({"i": idx, "o": offs[idx], "role": "user", **v, "ts": ts})
        elif rt == "assistant":
            msg = rec.get("message") or {}
            if context is None and isinstance(msg.get("usage"), dict):
                u = msg["usage"]
                tok = ((u.get("input_tokens") or 0) + (u.get("cache_read_input_tokens") or 0)
                       + (u.get("cache_creation_input_tokens") or 0))
                if tok > 0:
                    win = _ctx_window(msg.get("model"), tok)
                    context = {"tokens": tok, "window": win,
                               "pct": round(tok * 100 / win)}
            got = items_from_message("assistant", msg, ts, tool_status)
            for it in reversed(got):
                it["i"], it["o"] = idx, offs[idx]
                items.append(it)
        elif rt == "system":
            it = compact_item(rec, ts)
            if it:
                it["i"], it["o"] = idx, offs[idx]
                items.append(it)
        if len(items) >= limit:
            reached_start = False
            break
    items.reverse()
    return {"items": items, "oldest": (items[0]["i"] if items else 0),
            "more": not reached_start, "context": context, "size": size}


def _room_busy(path):
    try:
        return time.time() - path.stat().st_mtime < BUSY_WINDOW
    except OSError:
        return False


def tail_items(path, offset):
    """從 offset 讀新寫入的紀錄（只吃完整的行），轉成前端可播的 items。回 (items, new_offset)。
    桌面正在跑的 session 也能在手機上即時看進度（工具呼叫、背景工作通知、回覆）。"""
    try:
        size = path.stat().st_size
    except OSError:
        return [], offset
    if size < offset:
        offset = 0          # 檔案被換掉/截短，從頭算
    if size == offset:
        return [], offset
    with open(path, "rb") as f:
        f.seek(offset)
        chunk = f.read(size - offset)
    nl = chunk.rfind(b"\n")
    if nl < 0:
        return [], offset
    items = []
    tool_status = {}
    for line in chunk[:nl].split(b"\n"):   # 照換行位元組切（同 load_history）：splitlines 會把含 U+2028 的那一筆切壞
        rec = _loads(line.decode("utf-8", "replace"))
        if not rec or rec.get("isSidechain"):
            continue
        rt = rec.get("type")
        ts = rec.get("timestamp")
        msg = rec.get("message") or {}
        if rt == "user":
            content = msg.get("content")
            if isinstance(content, list):
                for b in content:
                    if isinstance(b, dict) and b.get("type") == "tool_result":
                        ok = not b.get("is_error", False)
                        tool_status[b.get("tool_use_id")] = ok
                        items.append({"kind": "tool_ok", "tool_use_id": b.get("tool_use_id"), "ok": ok})
            text = _text_of(content)
            if rec.get("isCompactSummary"):
                items.append({"role": "user", "kind": "info", "text": text, "label": "前情摘要", "ts": ts})
            elif text.lstrip().startswith("<task-notification>"):
                items.append({"role": "user", "kind": "info", "text": text, "label": "背景工作回報", "ts": ts})
            else:
                items += [{"role": "user", **v, "ts": ts} for v in user_views(rec, text)]
        elif rt == "attachment":
            items += [{"role": "user", **v, "ts": ts} for v in user_views(rec, "")]
        elif rt == "system":
            it = compact_item(rec, ts)
            if it:
                items.append(it)
        elif rt == "assistant":
            for it in items_from_message("assistant", msg, ts, tool_status):
                items.append(it)
            u = msg.get("usage")
            if isinstance(u, dict):
                tok = ((u.get("input_tokens") or 0) + (u.get("cache_read_input_tokens") or 0)
                       + (u.get("cache_creation_input_tokens") or 0))
                if tok > 0:
                    win = _ctx_window(msg.get("model"), tok)
                    items.append({"kind": "ctx", "tokens": tok, "window": win, "pct": round(tok * 100 / win)})
    return items, offset + nl + 1


# ---------- 電腦那邊現況（模型／思考力度／權限模式，從紀錄檔讀） ----------
DESK_SCAN_BYTES = 2 * 1024 * 1024   # 只往回看最後這麼多：最近一筆回覆／使用者紀錄幾乎都在檔尾
_desk_cache = {}   # str(path) -> (size, meta)：旁觀每 2.5 秒問一次，檔案沒長就不重讀
_MODEL_KEY = {v: k for k, v in MODELS.items()}


def model_name(mid):
    """claude-opus-5-5 → Opus 5.5；claude-haiku-4-5-20251001 → Haiku 4.5。認不得的原樣回。"""
    m = re.fullmatch(r"claude-([a-z]+)-(\d+)(?:-(\d{1,2}))?(?:-\d{8})?", mid or "")
    if not m:
        return mid or ""
    return m[1].capitalize() + " " + m[2] + ("." + m[3] if m[3] else "")


def desk_meta(path):
    """紀錄檔最後一筆真的模型回覆的 message.model 與 effort、最近一筆使用者紀錄的 permissionMode。
    紀錄檔沒有的欄位就是空字串（不猜）。回 {model, model_name, model_key, effort, at, mode}。"""
    try:
        size = path.stat().st_size
    except OSError:
        return {}
    hit = _desk_cache.get(str(path))
    if hit and hit[0] == size:
        return hit[1]
    start = max(0, size - DESK_SCAN_BYTES)
    try:
        with open(path, "rb") as f:
            f.seek(start)
            lines = f.read(size - start).split(b"\n")
    except OSError:
        return {}
    if start:
        lines = lines[1:]   # 第一行多半被切在半中間
    model = effort = mode = ""
    at = 0.0
    for raw in reversed(lines):
        if model and mode:
            break
        if not model and b'"assistant"' in raw:
            rec = _loads(raw.decode("utf-8", "replace"))
            if rec and rec.get("type") == "assistant" and not rec.get("isSidechain"):
                mid = (rec.get("message") or {}).get("model")
                if isinstance(mid, str) and mid and not mid.startswith("<"):   # <synthetic> 是系統插的，不是模型回的
                    model = mid
                    effort = rec["effort"] if isinstance(rec.get("effort"), str) else ""
                    at = _iso_epoch(rec.get("timestamp")) or 0.0
        if not mode and b'"permissionMode"' in raw:
            rec = _loads(raw.decode("utf-8", "replace"))
            if rec and rec.get("type") == "user" and not rec.get("isSidechain") and isinstance(rec.get("permissionMode"), str):
                mode = rec["permissionMode"]
    base = re.sub(r"-\d{8}$", "", model)   # 帶日期的完整 id（claude-haiku-4-5-20251001）對回手機選單的短名
    meta = {"model": model, "model_name": model_name(model), "model_key": _MODEL_KEY.get(model) or _MODEL_KEY.get(base, ""),
            "effort": effort, "at": at, "mode": mode}
    if len(_desk_cache) > 200:
        _desk_cache.clear()
    _desk_cache[str(path)] = (size, meta)
    return meta
