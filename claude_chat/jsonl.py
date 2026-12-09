# -*- coding: utf-8 -*-
"""對話紀錄（~/.claude/projects/*/*.jsonl）與 stream-json 事件的解析、正規化成前端可播的 items。純函式。"""
import json
import re

from .config import HEAD_BYTES, TAIL_BYTES

# ---------- jsonl 解析 ----------

META_PREFIXES = (
    "<local-command", "<command-name", "Caveat:", "<system-reminder",
    "<task-notification", "[Request interrupted",
)


def _loads(line):
    try:
        return json.loads(line)
    except Exception:
        return None


def _text_of(content):
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = []
        for b in content:
            if isinstance(b, dict) and b.get("type") == "text":
                parts.append(b.get("text", ""))
        return "\n".join(parts)
    return ""


def _is_meta_user(rec, text):
    if rec.get("isMeta") or rec.get("isCompactSummary"):
        return True
    t = text.lstrip()
    if not t:
        return True
    return t.startswith(META_PREFIXES) or t.startswith("This session is being continued")


# 手機直送進桌面對話的那句，CLI 記成 isMeta 的紀錄、origin={kind:peer, name:phone, …}。
# 不認得它，回合一結束、畫面重載，本人從手機打的話就消失了。下面兩段字樣要跟 peer.py 送出去的一致（測試會對）。
# 紀錄有三種長相（獨立行程的真紀錄）：
#   1. user 紀錄，origin.body＝那一句：直送、或排隊的句子等那一輪結束後另開一輪；
#   2. user 紀錄，origin.members[].body＝好幾句：兩句以上一起被排進下一輪，引擎併成一筆（origin 沒有 body）；
#   3. attachment 紀錄，attachment.type=queued_command、origin 在 attachment 底下：排隊的句子在兩個工具之間被吸進同一輪。
PHONE_HINT_HEAD = "（這句是使用者本人在手機介面打的字"   # peer.PEER_HINT 的開頭：後半段改過幾次，開頭沒變
PHONE_STOP_HEAD = "使用者從手機按了停止"                 # peer.PEER_STOP 的開頭：停止票沒人處理時保底塞的那句（不附提示）
_TICKET_ONLY = re.compile(r'\s*<cc-control id="[0-9a-f]{32}"/>\s*')   # 票號（換模型／力度、停止），對本人沒意義


def _phone_bodies(rec):
    """本人從手機送的正文（去掉伺服器附加的提示尾巴），一筆紀錄可能有好幾句；不是手機送的回 None。"""
    if rec.get("type") == "attachment":
        att = rec.get("attachment")
        o = att.get("origin") if isinstance(att, dict) and att.get("type") == "queued_command" else None
    else:
        o = rec.get("origin")
    if not isinstance(o, dict) or o.get("kind") != "peer" or o.get("name") != "phone":
        return None
    # shortcut: 只照名字認。本伺服器的 pipe 位址每次啟動都隨機，舊紀錄沒辦法對回是不是本伺服器送的；
    # verifiedLocal 是新版 CLI 才寫的欄位（舊紀錄沒有），只擋它明說 False 的。上限：別的本機對話自己取名 phone，
    # 它送的話會畫成本人的泡泡（只影響顯示，不影響授權）。要升級就把每次啟動的 pipe 位址存起來，比對 origin.from。
    if o.get("verifiedLocal") is False:
        return None
    ms = o.get("members")
    bodies = [m.get("body") for m in ms if isinstance(m, dict)] if isinstance(ms, list) else [o.get("body")]
    bodies = [b for b in bodies if isinstance(b, str)]
    if not bodies:
        return None
    return [b[:i] if (i := b.rfind("\n\n" + PHONE_HINT_HEAD)) >= 0 else b for b in bodies]


# 桌面 App 會在本人的話前面塞系統提示區塊（連動對話的狀態、分支說明…，一段或好幾段）：只切開頭連續的那幾段
_LEAD_REMINDERS = re.compile(r"(?:\s*<system-reminder>.*?</system-reminder>)+\s*", re.S)


def _cut_lead_reminders(text):
    m = _LEAD_REMINDERS.match(text)
    return text[m.end():] if m else text


def _desk_queued_text(rec):
    """本人在電腦上、對話正忙時自己打的話：在兩個工具之間被吸進同一輪，CLI 不寫 user 紀錄，而是一筆 queued_command 附件
    （origin 只有 kind=human、commandMode=prompt；真紀錄裡之後不會再寫一筆 user 紀錄）。
    prompt 是字串或內容區塊：貼上的圖片照一般使用者紀錄的慣例不顯示。回本人打的字；不是這種紀錄回空字串——
    指令型（commandMode 不是 prompt）與系統塞的通知（origin 不是 human，例如 task-notification）都不是本人說的話。"""
    att = rec.get("attachment") if rec.get("type") == "attachment" else None
    if not isinstance(att, dict) or att.get("type") != "queued_command" or att.get("commandMode") != "prompt":
        return ""
    o = att.get("origin")
    if not isinstance(o, dict) or o.get("kind") != "human":
        return ""
    return _cut_lead_reminders(_text_of(att.get("prompt"))).strip()


def user_views(rec, text):
    """一筆紀錄（user，或排隊句被吸進同一輪時的 attachment）在手機上怎麼顯示：[{"kind": "text"|"note", "text"}, …]，
    不顯示就是空的。歷史、尾讀、清單預覽與標題、搜尋都走這裡，判斷只有一份。"""
    bodies = _phone_bodies(rec)
    if bodies is None:
        if rec.get("type") == "attachment":
            text = _desk_queued_text(rec)   # 附件沒有 message：本人在電腦上打的排隊句才有字，其餘是空的（不顯示）
        elif isinstance(rec.get("origin"), dict) and rec["origin"].get("kind") == "human":
            # 引擎標明是本人打的：App 塞在前面的系統提示區塊切掉再判斷，不然整句被當成系統雜訊藏起來。沒標是誰送的照舊
            text = _cut_lead_reminders(text)
        return [] if _is_meta_user(rec, text) else [{"kind": "text", "text": text}]
    out = []
    for body in bodies:
        if not body.strip() or _TICKET_ONLY.fullmatch(body):
            continue
        if body.lstrip().startswith(PHONE_STOP_HEAD):
            out.append({"kind": "note", "text": "手機按了停止"})   # 不是本人打的字，畫成一行小字
        else:
            out.append({"kind": "text", "text": body.strip()})
    return out


def user_view(rec, text):
    """只要一句的地方（清單預覽與標題）：取第一句。"""
    return next(iter(user_views(rec, text)), None)


def _fmt_tokens(n):
    try:
        n = int(n)
    except (TypeError, ValueError):
        return "?"
    return f"{n / 1000:.0f}k" if n >= 1000 else str(n)


def compact_item(rec, ts=None):
    """Claude Code 2.1.283 起 /compact 只在紀錄裡留一筆 system/compact_boundary（不再寫
    isCompactSummary 的 user 條目），手機要靠它才知道對話被壓縮過。認不得就回 None。"""
    if rec.get("type") != "system" or rec.get("subtype") != "compact_boundary":
        return None
    meta = rec.get("compactMetadata") or {}
    how = "手動" if meta.get("trigger") == "manual" else "自動"
    text = f"{how}壓縮：前文 {_fmt_tokens(meta.get('preTokens'))} tokens 收成 {_fmt_tokens(meta.get('postTokens'))} tokens"
    return {"role": "user", "kind": "info", "text": text, "label": "對話已壓縮", "ts": ts}


def _tool_detail(name, inp):
    if not isinstance(inp, dict):
        return ""
    for k in ("command", "file_path", "pattern", "description", "prompt",
              "url", "query", "skill", "title"):
        v = inp.get(k)
        if isinstance(v, str) and v.strip():
            return v.strip().replace("\n", " ")[:160]
    return ""


def _clean_title(t):
    t = re.sub(r"\s+", " ", t or "").strip()
    return t[:64] if t else ""


def items_from_message(role, message, ts=None, tool_status=None):
    """jsonl 記錄與 stream-json 事件共用的正規化。"""
    items = []
    content = (message or {}).get("content")
    if isinstance(content, str):
        if content.strip():
            items.append({"role": role, "kind": "text", "text": content, "ts": ts})
        return items
    if not isinstance(content, list):
        return items
    for b in content:
        if not isinstance(b, dict):
            continue
        bt = b.get("type")
        if bt == "text":
            if (b.get("text") or "").strip():
                items.append({"role": role, "kind": "text", "text": b["text"], "ts": ts})
        elif bt == "tool_use":
            name = b.get("name", "?")
            if name.startswith("mcp__"):
                name = name.split("__")[-1]
            item = {"role": "assistant", "kind": "tool", "tool": name,
                    "detail": _tool_detail(b.get("name"), b.get("input")),
                    "tool_use_id": b.get("id"), "ok": None, "ts": ts}
            if tool_status is not None and b.get("id") in tool_status:
                item["ok"] = tool_status[b.get("id")]
            items.append(item)
            # 桌面 app 的「傳檔案給使用者」卡片手機看不到（工具輸入是 files 陣列，
            # 內文又常只寫檔名），把路徑補成一則文字讓前端變成內嵌播放器/圖片
            if name == "SendUserFile" and isinstance(b.get("input"), dict):
                files = [f for f in (b["input"].get("files") or []) if isinstance(f, str)]
                if files:
                    cap = b["input"].get("caption")
                    lines = ([cap.strip()] if isinstance(cap, str) and cap.strip() else []) + files
                    items.append({"role": "assistant", "kind": "text", "text": "\n".join(lines), "ts": ts})
    return items


def _iter_tail_lines(path, max_bytes):
    size = path.stat().st_size
    with open(path, "rb") as f:
        if size > max_bytes:
            f.seek(size - max_bytes)
            f.readline()  # 丟掉可能被切半的行
        data = f.read()
    return data.decode("utf-8", "replace").splitlines()


def _head_info(path):
    """讀檔頭：cwd、entrypoint、標題、是否為 compact 後的世代。

    標題優先用 `custom-title`（就是桌面 app 顯示的那個名字，寫在檔案第一行）。
    退回「第一句提問」只在沒有 custom-title 時 —— 對 compact 後產生的檔，
    第一句提問是使用者當下講的那句話，拿來當標題會變成滿滿的自言自語。
    """
    info = {"cwd": None, "title": "", "entry": None,
            "custom_title": "", "compacted": False, "first_ts": None}
    try:
        with open(path, "rb") as f:
            data = f.read(HEAD_BYTES)
        lines = data.decode("utf-8", "replace").splitlines()
    except OSError:
        return info
    first_q = first_user = ""
    for line in lines:
        rec = _loads(line)
        if not rec:
            continue
        if info["first_ts"] is None and isinstance(rec.get("timestamp"), str):
            info["first_ts"] = rec["timestamp"]   # 開始時間：手機分辨同名對話用
        if info["cwd"] is None and isinstance(rec.get("cwd"), str):
            info["cwd"] = rec["cwd"]
        if info["entry"] is None and isinstance(rec.get("entrypoint"), str):
            info["entry"] = rec["entrypoint"]
        if not info["custom_title"] and rec.get("type") == "custom-title":
            ct = rec.get("customTitle")
            if isinstance(ct, str) and ct.strip():
                info["custom_title"] = _clean_title(ct)
        if not info["compacted"] and rec.get("compactMetadata"):
            info["compacted"] = True
        if not first_q and rec.get("type") == "queue-operation":
            c = rec.get("content")
            if isinstance(c, str) and c.strip():
                first_q = _clean_title(c)
        if not first_user and rec.get("type") == "user":
            v = user_view(rec, _text_of((rec.get("message") or {}).get("content")))
            if v and v["kind"] == "text":
                first_user = _clean_title(v["text"])
        if info["cwd"] and info["entry"] and info["custom_title"] and info["compacted"] and info["first_ts"]:
            break
    info["title"] = info["custom_title"] or first_q or first_user
    return info


def _tail_info(path):
    """讀檔尾：最後訊息預覽、最後時間；role/tail 是最後一句誰說的和它的原文結尾（工作台「等你回話」用）。"""
    info = {"preview": "", "ts": None, "role": "", "tail": ""}
    try:
        lines = _iter_tail_lines(path, TAIL_BYTES)
    except OSError:
        return info
    for line in reversed(lines):
        rec = _loads(line)
        if not rec:
            continue
        if info["ts"] is None and isinstance(rec.get("timestamp"), str):
            info["ts"] = rec["timestamp"]
        if rec.get("isSidechain"):
            continue
        rt = rec.get("type")
        if rt == "assistant":
            t = _text_of((rec.get("message") or {}).get("content"))
            if t.strip():
                info["preview"] = _clean_title(t)
                info["role"] = "ai"
                info["tail"] = t.strip()[-400:]
                break
        elif rt in ("user", "attachment"):   # attachment：忙碌時送的句子被吸進同一輪（手機排隊的、本人在電腦上打的）
            v = user_view(rec, _text_of((rec.get("message") or {}).get("content")))
            if v and v["kind"] == "text":
                info["preview"] = "你：" + _clean_title(v["text"])
                info["role"] = "user"
                break
    return info


def _iso_epoch(iso):
    if not iso:
        return 0.0
    try:
        from datetime import datetime
        return datetime.fromisoformat(iso.replace("Z", "+00:00")).timestamp()
    except Exception:
        return 0.0


def _norm_cwd(p):
    return (p or "").replace("/", "\\").rstrip("\\").casefold()


def _slug_encode(p):
    return re.sub(r"[^A-Za-z0-9]", "-", p or "")


def _project_name(cwd, slug):
    """worktree 顯示上層專案名；沒 cwd 時退回 slug 尾段。"""
    if not cwd:
        return slug.split("-")[-1] if slug else "?"
    parts = cwd.rstrip("\\/").replace("/", "\\").split("\\")
    if ".claude" in parts:
        i = parts.index(".claude")
        if 0 < i and i + 1 < len(parts) and parts[i + 1] == "worktrees":
            return parts[i - 1]
    return parts[-1]


def _ctx_window(model, tokens):
    """上下文視窗估算：Fable 走 1M，其他 200k；超過 190k 一律視為 1M。"""
    if "fable" in (model or "").lower() or tokens > 190_000:
        return 1_000_000
    return 200_000
