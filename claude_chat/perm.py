# -*- coding: utf-8 -*-
"""授權卡：先問我模式的逐項授權、桌面 session 的危險指令與選擇題也能在手機按。這裡是卡片的登記表與對帳邏輯；路由在 api。"""
import json
import logging
import time

from . import store
from .config import PROJECTS_DIR
from .jsonl import _loads, _tool_detail

log = logging.getLogger("claude-chat")

# ---------- 逐項授權（先問我模式 ＋ 桌面 session 的危險指令也能在手機按） ----------
PERMS = {}  # perm_id -> {"run_id"|None, "sid", "tool", "detail", "preview", "reason", "answer", "created"}
PERM_TTL = 25 * 60 * 60     # 沒人理的授權卡幾秒後不再列出。桌面確認框沒有時限，hook（mods/perm）等 24 小時，這裡要比它長（11-05）
ANSWERED_KEEP_S = 60 * 60   # 答過的卡再留一小時讓手機鎖卡片，之後從記憶體清掉（state.sqlite 裡還在）
WAITER_GONE_S = 40          # 等待程式（hook／MCP）每輪最多 20 秒來問一次；兩輪沒來＝它已經不在了
_RUNTIME_KEYS = ("checked", "scan_from", "scan_stat", "scan_use", "last_poll", "answered_at")   # 只活在記憶體、不落地的欄位


# ---------- 卡片內容：手機上要看得懂這個確認框在問什麼 ----------
# 一段內容的上限：比這長的多半是整份檔案，手機上也看不完；截了會寫明省略幾字（卡片會落地，不能無上限）。
# 截的時候頭尾都留：只留開頭的話，兩萬字填充就能把真正要做的事（最後一行 curl … | sh）擠出卡片
SECTION_MAX = 20000
CUT_HEAD, CUT_TAIL = 15000, 5000
TOOL_LABELS = {"Bash": "執行指令", "Edit": "修改檔案", "Write": "寫入檔案",
               "NotebookEdit": "修改筆記本", "Read": "讀取檔案", "Glob": "找檔案", "Grep": "搜尋檔案內容",
               "WebFetch": "讀取網頁", "WebSearch": "上網搜尋", "ExitPlanMode": "核准計畫",
               "PowerShell": "執行指令（PowerShell）", "Agent": "派小幫手", "Skill": "使用技能",
               "EnterPlanMode": "進入計畫模式"}


def _section(label, text):
    """一段長內容。超過 SECTION_MAX 就留頭留尾，並帶 omitted（中間沒顯示的字數）：卡片憑它在最上面提醒，
    不然「省略了」那句埋在第一萬五千字的地方，本人不捲到那裡不會知道少看了東西（刻意只提醒，照樣能按）。"""
    s = str(text)
    if len(s) <= SECTION_MAX:
        return {"label": label, "text": s}
    n = len(s) - CUT_HEAD - CUT_TAIL
    return {"label": label, "omitted": n,
            "text": s[:CUT_HEAD] + f"\n…（中間省略了 {n} 字，完整內容到電腦上看）…\n" + s[-CUT_TAIL:]}


def _readable(inp):
    """不認得的工具：每個欄位一行「名稱：內容」，字串照原樣（換行保留），其他的排成縮排格式。"""
    lines = []
    for k, v in inp.items():
        lines.append(f"{k}：{v}" if isinstance(v, str) else f"{k}：{json.dumps(v, ensure_ascii=False, indent=2)}")
    return "\n".join(lines)


def perm_view(tool, inp):
    """確認框 → 卡片上要畫的：label（白話工具名）、detail（一行重點：完整路徑／網址／查詢字）、
    sections（[{label, text}]，長內容；前端一律當純文字畫）。內容全來自模型的工具輸入，這裡只整理不信任。"""
    inp = inp if isinstance(inp, dict) else {}
    tool = str(tool or "")
    s = lambda k: inp.get(k) if isinstance(inp.get(k), str) else ""   # noqa: E731
    label, detail, sections = TOOL_LABELS.get(tool, tool), "", []
    if tool in ("Bash", "PowerShell"):
        detail = _tool_detail(tool, inp)
        if s("command") and s("command").strip() != detail:
            sections = [("完整指令", s("command"))]
    elif tool in ("Edit", "Write", "NotebookEdit", "Read"):
        detail = s("file_path") or s("notebook_path")
        every = "（檔案裡每一處都換）" if inp.get("replace_all") else ""
        if tool == "Edit" and not s("new_string"):
            sections = [("要刪掉的這段（改成空白）" + every, s("old_string"))]   # 只寫「原本」看不出是刪除
        elif tool == "Edit":
            sections = [("原本", s("old_string")), ("改成" + every, s("new_string"))]
        elif tool == "Write":
            sections = [("要寫進去的內容", s("content"))]
        elif tool == "NotebookEdit" and inp.get("edit_mode") == "delete":
            sections = [("刪掉這一格", "格子編號：" + (s("cell_id") or "（沒寫是哪一格）"))]
        elif tool == "NotebookEdit" and inp.get("edit_mode") != "insert" and not s("new_source"):
            sections = [("把這一格清空", "格子編號：" + (s("cell_id") or "（沒寫是哪一格）"))]
        elif tool == "NotebookEdit":
            sections = [("新增一格" if inp.get("edit_mode") == "insert" else "改成", s("new_source"))]
    elif tool == "WebFetch":
        detail, sections = s("url"), [("要它在網頁裡找什麼", s("prompt"))]
    elif tool == "WebSearch":
        detail = s("query")
    elif tool == "ExitPlanMode":
        sections = [("計畫內容", s("plan"))]
    elif tool == "EnterPlanMode":
        detail = "先切到計畫模式：只看不改，擬好計畫再拿來問你，核准前不會動手改檔"
    else:
        # 不認得的工具也給一行重點（指令、路徑、說明、網址…），首頁摘要也靠它；都沒有就取第一個有字的欄位
        detail = _tool_detail(tool, inp) or next(
            (" ".join(v.split()) for v in inp.values() if isinstance(v, str) and v.strip()), "")
        if tool.startswith("mcp__"):
            parts = tool.split("__")
            label = "外掛工具 " + (parts[1] if len(parts) > 2 else "") + "：" + parts[-1]
        if inp:
            sections = [("它要送出的內容", _readable(inp))]
    return {"label": label, "detail": detail[:SECTION_MAX],
            "sections": [_section(k, v) for k, v in sections if v]}


def _perm_card(perm_id, p):
    return {"kind": "perm", "perm_id": perm_id, "tool": p["tool"], "detail": p["detail"],
            "label": p.get("label") or p["tool"], "sections": p.get("sections") or [],
            "preview": p.get("preview") or "", "reason": p["reason"], "sid": p.get("sid"),
            "source": "desktop" if p.get("run_id") is None else "phone", "created": p["created"],
            "answer": p.get("answer"), "by": p.get("by") or "", "questions": p.get("questions"),
            "last_poll": p.get("last_poll"), "waiter_gone": waiter_gone(p), "attended": p.get("attended") is True}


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
        if row["kind"] == "perm" and row["run_id"]:
            _scrub(row["id"])   # 手機 run 的卡作廢了：落地的全文一起清掉，不留七天
        if row["kind"] != "perm" or row["run_id"] or row["id"] in PERMS:
            continue
        p = dict(row["payload"])
        p.update(answer=None, by="", created=row["created"], last_poll=row["last_poll"])
        PERMS[row["id"]] = p
        n += 1
    return n


def _scrub(pid):
    try:
        store.pending_scrub(pid)
    except Exception as e:
        log.warning("store.pending_scrub failed for %s: %s", pid, e)


def _content(rec):
    """一行紀錄的 message.content（清單才回，其餘回 None）。形狀不對的行（不是物件、message 是字串）當成沒有：
    開卡與對帳都在請求路上讀紀錄檔，一行怪資料不能讓卡片開不出來。"""
    msg = rec.get("message") if isinstance(rec, dict) else None
    content = msg.get("content") if isinstance(msg, dict) else None
    return content if isinstance(content, list) else None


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
    use_id, found, old = p.get("scan_use"), None, p.get("old_uses") or ()
    if use_id in old:
        use_id = None   # 接上舊卡時重算過 old_uses：先前掃到的那次呼叫現在算舊的，它的結果不是這次的答案
    # 確認框的事件沒有 tool_use 編號，只能用指令字串對。開卡當下已經有結果的同指令呼叫記在 old_uses（answered_uses），
    # 一律不認：這次的呼叫還沒寫進紀錄時，舊那次的結果才不會被當成這次在桌面按了
    for line in lines:
        rec = _loads(line)
        content = _content(rec)
        if content is None:
            continue
        for b in content:
            if not isinstance(b, dict):
                continue
            if (rec.get("type") == "assistant" and b.get("type") == "tool_use" and _perm_key(b.get("input")) == cmd
                    and b.get("id") not in old):
                # 同一對話可能先前就跑過一模一樣的指令：只認最後一個符合的呼叫，舊那次的結果不算這次的答案
                use_id = p["scan_use"] = b.get("id")
                found = None
            elif use_id and rec.get("type") == "user" and b.get("type") == "tool_result" and b.get("tool_use_id") == use_id:
                txt = str(b.get("content"))[:200].lower()
                found = "deny" if ("denied" in txt or "拒絕" in txt or b.get("is_error")) else "allow"
    return found


def answered_uses(sid, cmd):
    """開卡當下，紀錄檔尾 1MB（對帳第一次也從這裡讀起）裡同一指令、已經有結果的呼叫編號：那些都是舊的，不是這張卡在問的。
    還沒結果的不算舊：這次的呼叫可能已經先寫進去了。"""
    if not sid or not cmd:
        return []
    g = list(PROJECTS_DIR.glob(f"*/{sid}.jsonl"))
    if not g:
        return []
    try:
        with open(g[0], "rb") as f:
            f.seek(max(0, g[0].stat().st_size - 1024 * 1024))
            lines = f.read().decode("utf-8", "replace").splitlines()
    except OSError:
        return []
    uses, done = [], set()
    for line in lines:
        rec = _loads(line)
        for b in _content(rec) or ():
            if not isinstance(b, dict):
                continue
            if rec.get("type") == "assistant" and b.get("type") == "tool_use" and _perm_key(b.get("input")) == cmd:
                uses.append(b.get("id"))
            elif rec.get("type") == "user" and b.get("type") == "tool_result":
                done.add(b.get("tool_use_id"))
    return [u for u in uses if u in done]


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
            if p["answer"] is None:
                _scrub(pid)   # 沒人理、過期作廢（答過的在 pending_answer 就清了）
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
