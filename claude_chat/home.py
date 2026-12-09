"""工作台（手機首頁）：每間房一張卡，分進 待處理／執行中／已完成 三段並掛徽章。
分段只用有來源的訊號（docs/mobile-ia-plan-2026-10.md §4）：
  待答卡＝PERMS/ASKS 裡等待程式還活著的；失敗／結果不明＝SQLite runs；
  執行中＝手機 run 活著、觀測 mod 回報 turn.start、或 jsonl 幾秒內有寫入；
  待處理另外收「24 小時內有動過、現在沒在跑」的對話（按「沒事了」提前收掉，之後又動過會再出現）；其餘進已完成。
沒有訊號就不掛徽章，絕不編「進度」。classify()/build() 是純函式，資料來源用參數注入，好測。"""
import re
import time

FAILED_WINDOW = 24 * 3600   # 失敗／結果不明的 run 留在待處理多久（還沒有「已知悉」機制，先用時間窗）
DONE_WINDOW = 48 * 3600     # 多久內正常結束的 run 才掛「已完成」
# 多久內有動過的對話留在待處理。原本靠「最後一句像不像在等你」猜，會漏掉剛跑完的、又留著一週前的
RECENT_WINDOW = 24 * 3600
NOTE_MAX = 140

# 「等你回話」是啟發式，不是觀測到的狀態：只決定卡片上掛哪個徽章、引哪一句，不決定卡片進不進待處理（那看 RECENT_WINDOW）。
# 正在執行、有待答卡的都優先，不會被它蓋掉。
_NEXT_CUES = ("要不要", "要我", "跟我說", "你決定", "要你決定", "等你", "可以嗎", "需要我", "選哪", "確認一下",
              "說開工", "再跟我說", "要推", "要改", "要補")
_SENT_SPLIT = re.compile(r"(?<=[。！？!?\n])")


def next_step(text):
    """最後一句是不是在等你回話：回被判成在等的那一句（最多 NOTE_MAX 字），不是就空字串。只看結尾幾句。"""
    tail = (text or "").strip()[-400:]
    sents = [s.strip() for s in _SENT_SPLIT.split(tail) if s.strip()]
    for s in reversed(sents[-4:]):
        if s.endswith(("？", "?")) or any(c in s for c in _NEXT_CUES):
            return s[:NOTE_MAX]
    return ""


def _questions(card):
    if card.get("questions"):
        return card["questions"]
    for key in ("input", "tool_input"):
        q = (card.get(key) or {}).get("questions") if isinstance(card.get(key), dict) else None
        if q:
            return q
    return []


def first_question(card):
    qs = _questions(card)
    if qs and isinstance(qs[0], dict):
        return (qs[0].get("question") or "")[:NOTE_MAX]
    return ""


def perm_summary(card):
    for key in ("summary", "command", "path", "detail"):
        v = card.get(key)
        if isinstance(v, str) and v.strip():
            return v.strip()[:NOTE_MAX]
    inp = card.get("input") or card.get("tool_input") or {}
    if isinstance(inp, dict):
        for key in ("command", "file_path", "path", "url"):
            v = inp.get(key)
            if isinstance(v, str) and v.strip():
                return v.strip()[:NOTE_MAX]
    return card.get("label") or card.get("tool") or ""


def classify(room, pending, last_run, obs, now=None, acked=None):
    """回 (section, badge, badge_kind, note)。
    順序：等你回答 → 等你授權 → 失敗／結果不明 → 執行中 → 24 小時內動過（可按「沒事了」） → 已完成 → 沒徽章。
    acked：store.ack_for(sid)，這間房「沒事了」按到哪個時間；最後一句比它新才會再出現。"""
    now = now or time.time()
    open_cards = [c for c in pending if not c.get("waiter_gone")]
    asks = [c for c in open_cards if c.get("tool") == "AskUserQuestion"]
    perms = [c for c in open_cards if c.get("tool") != "AskUserQuestion"]
    if asks:
        return "todo", "等你回答", "ask", first_question(asks[0])
    if perms:
        return "todo", "等你授權", "perm", perm_summary(perms[0])
    lr = last_run or {}
    recent = bool(lr) and (lr.get("ended") or lr.get("started") or 0) >= now - FAILED_WINDOW
    if recent and lr.get("ok") == 0:
        return "todo", "出了問題", "failed", (lr.get("error") or "")[:NOTE_MAX]
    if recent and lr.get("status") == "unknown":
        return "todo", "結果不明", "unknown", "伺服器在這一輪進行中重啟，之後沒有紀錄"
    if room.get("running"):
        return "running", "執行中", "running", "手機起的工作進行中"
    if obs and obs.get("executing"):
        return "running", "執行中", "running", "桌面對話正在執行"
    if room.get("busy"):
        return "running", "執行中", "running", "桌面剛剛還在寫入紀錄"
    last_at = room.get("last_epoch") or 0
    if last_at >= now - RECENT_WINDOW and not (acked is not None and acked >= last_at):
        q = next_step(room.get("last_tail")) if room.get("last_role") == "ai" else ""
        if q:
            return "todo", "等你回話", "next", q
        return "todo", "24 小時內", "recent", ""
    if bool(lr) and lr.get("ok") == 1 and (lr.get("ended") or 0) >= now - DONE_WINDOW:
        return "done", "已完成", "done", ""
    return "done", "", "none", ""


def build(rooms, pending, last_run_for, observed, now=None, changes_for=None, ack_for=None):
    """rooms：scan_rooms() 的列；pending：pending_cards()；last_run_for(sid, within)、observed(sid) 注入。
    changes_for(slug, sid) 可選：回 changes.summary()（改了幾個檔、最後一次測試），沒有就 None。
    ack_for(sid) 可選：store.ack_for，「沒事了」按到哪個時間；合併世代的房各代都查。
    回 {"cards": [room 欄位 + section/badge/badge_kind/note/last_run/executing/n_pending/changes], "counts": {...}}。"""
    now = now or time.time()
    by_sid = {}
    for c in pending:
        if c.get("sid"):
            by_sid.setdefault(c["sid"], []).append(c)
    cards = []
    counts = {"todo": 0, "running": 0, "done": 0}
    for r in rooms:
        sids = r.get("gen_sids") or [r["sid"]]
        pend = [c for s in sids for c in by_sid.get(s, [])]
        runs = [x for x in (last_run_for(s, DONE_WINDOW) for s in sids) if x]
        lr = max(runs, key=lambda x: x.get("started") or 0) if runs else None
        obs = next((o for o in (observed(s) for s in sids) if o), None)
        # 「沒事了」記在按的當下代表這間房的那一代；代表會換（桌面開著的那代／最新那代），所以各代都查、取最新的
        acks = [a for a in (ack_for(s) for s in sids) if a is not None] if ack_for else []
        acked = max(acks) if acks else None
        section, badge, kind, note = classify(r, pend, lr, obs, now, acked)
        ch = None
        if changes_for:
            try:
                ch = changes_for(r["slug"], r["sid"])
            except Exception:   # 成果摘要是附加資訊，掃壞一間不能讓整個首頁失敗
                ch = None
        card = dict(r, section=section, badge=badge, badge_kind=kind, note=note,
                    last_run=({k: lr.get(k) for k in ("status", "ok", "ended", "error")} if lr else None),
                    executing=bool(obs and obs.get("executing")),
                    n_pending=sum(1 for c in pend if not c.get("waiter_gone")),
                    changes=ch)
        counts[section] += 1
        cards.append(card)
    return {"cards": cards, "counts": counts}
