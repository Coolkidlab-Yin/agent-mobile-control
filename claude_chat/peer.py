# -*- coding: utf-8 -*-
"""桌面開著的對話：手機訊息直送進桌面那個 claude 行程（CLI 的 named pipe 訊息通道），回覆靠尾讀 jsonl。"""
import asyncio
import hashlib
import json
import os
import secrets
import sys
import time
import uuid
from pathlib import Path

from .config import BASE, LIVE_DIR, log
from .desktop import desktop_registry
from .jsonl import _ctx_window, _loads, items_from_message
from .procs import _pid_alive, _proc_start_ft
from .runner import run_claude
from .runs import BY_SESSION, _emit, _gc_run

# ---------- 桌面開著的對話：直送進桌面那個行程（peer messaging） ----------
# 同一個對話若桌面 app 正開著（有活著的 claude 行程），再另起 `claude -p --resume` 會變成兩個行程
# 寫同一份 jsonl：桌面畫面不更新、桌面那邊下一句還會用舊的上下文（09-03 實測中招）。
# 解法：CLI 本機 session 之間有 named pipe 訊息通道（SendMessage 工具走的那條），協定實測：
#   連上 ~/.claude/sessions/<pid>.json 的 messagingSocketPath，第一行 {"type":"auth","token":<對方 .key 檔的 peerToken>}
#   第二行 {"msgV":1,"msg_id","type":"user","message":{"role":"user","content":<cross-session-message 包裝>},
#          "priority":"next","from":"uds:<自己的 pipe>"}
# 收件端會核對連線行程 pid = from 位址登記的 pid，而且要有官方包裝（from-mode）才不會被 held 等核准，
# 所以本伺服器自己也登記成一個 peer（名字 phone），由同一個行程發送。回覆則靠尾讀 jsonl 顯示在手機上。
# from-mode 的規則（CLI 的「權限模式對等」，讀程式＋用獨立行程實測）：值只有 bypass／prompting 兩種；
# 跟收件對話當下的類別不同，訊息就被扣住等電腦上核准，沒人核准就過期作廢——手機看起來就是「送出了卻沒出現」。
# 被扣住時收件端會往我們的 pipe 回一張 status=held 的回條（照常收下的不回任何東西）。
# 被扣住的那句沒辦法撤回，而且還活著：收件對話之後換到相符的模式（或有人在電腦上按同意）它會自己補跑，並回
# delivered；沒人理它，預設 5 分鐘後作廢並回 expired。所以被扣住時不能叫人「再送一次」——兩句都會跑。
# 做法：等它的下場。被放行 → 照常播回覆；確定作廢 → 這時才用對的類別自動重送（實測：作廢後換模式不會再補跑）。
PEER_NAME = "phone"
_peer = {"ok": False, "sock": None, "token": None, "json": None, "key": None,
         "status": {},     # msg_id -> asyncio.Future(status str)
         "verdict": {},    # msg_id -> (status, reason)：收件端 CLI 自己回的回條。mod 的「抵達」比閘門早，會先把
                           # future 標成 delivered，所以 held 這類最後結論另外記在這裡
         "sent": {},       # msg_id -> (sid, _mode_key, 宣告的類別)：還在追蹤的直送與插話，回條靠它對回是哪個對話
         "inflight": {}}   # sid -> [msg_id, ...] 正在等回條的直送（觀測 mod 回報「抵達」時靠 sid 對）

# ---------- 觀測 mod 的回報（mods/observer）：桌面對話自己說「我開始跑了／跑完了／手機的訊息到了」 ----------
# 直送回條的真相（2026-10-06 實測）：伺服器 log 全史 123 次直送狀態全是 unknown、接收管道零封包、
# _pipe_send 寫完就關連線不讀回覆——CLI 的回條從來沒到過。改成讓收件端那個對話裡的 mod 在
# session.receive 時 POST /api/observe，這裡把對應的 future 標成 delivered。turn.start/complete 則是
# 「確認執行中」最可靠的來源（比 jsonl mtime 準：壓縮、背景通知也會動檔案）。只在記憶體，重啟歸零。
OBS = {}   # sid -> {"executing": bool, "turn_id", "since", "last", "last_kind", "reason"}
OBS_KINDS = ("turn.start", "turn.complete", "receive", "mode")   # mode＝只回報權限模式（開場、換模式時）


def observe(sid, kind, ts=None, turn_id="", reason="", mode="", mismatch=False):
    """記一筆觀測；kind=receive 時順手把這個對話最早還在等的直送回條標成 delivered。回有沒有對到回條。
    mode：那個對話當下的權限模式（mod 從引擎現讀的，比桌面登錄檔準也比較即時），直送要照它宣告類別。
    mismatch：mod 發現這句宣告的類別跟對話對不上——回條標成 mismatch、回 True 的話 mod 會把那句擋下（不讓它被扣住），
    run_peer 馬上改類別重送。"""
    ts = ts or time.time()
    if mode:
        seen = (mode, (live_peer_for(sid) or {}).get("started") or 0)
        if MODE_SEEN.get(sid) != seen:
            MODE_FIX.pop(sid, None)   # 模式變了或換了行程：靠 held 回條記下的修正不再適用
            if len(MODE_SEEN) > 500:
                MODE_SEEN.clear()
        MODE_SEEN[sid] = seen
    if mismatch:
        MODE_FIX.pop(sid, None)   # mod 親眼看到對不上：以它現讀的模式為準
    if kind == "mode":
        return False
    if len(OBS) > 500:   # 一個對話一筆、只在記憶體；太多就清掉一天沒動靜的
        for k in [k for k, v in OBS.items() if (v["last"] or 0) < ts - 86400]:
            OBS.pop(k, None)
    o = OBS.setdefault(sid, {"executing": False, "turn_id": "", "since": None, "last": None, "last_kind": "", "reason": ""})
    o.update(last=ts, last_kind=kind)
    if kind.startswith("turn."):
        o["turn_at"] = ts   # 報過回合開始／結束的時間：desk_activity 靠它判斷「這個行程的執行中可以聽 mod 的」
    if kind == "turn.start":
        o.update(executing=True, turn_id=turn_id, since=ts, reason="")
    elif kind == "turn.complete":
        o.update(executing=False, turn_id=turn_id, reason=reason)
    matched = False
    if kind == "receive":
        for mid in list(_peer["inflight"].get(sid) or []):
            fut = _peer["status"].get(mid)
            if fut and not fut.done():
                fut.set_result("mismatch" if mismatch else "delivered")
                matched = True
                break
    return matched


def observed(sid):
    return OBS.get(sid)


def _busy(sid, peer):
    """觀測 mod 說那個對話現在有沒有在跑一輪：True／False；它的話不能信就回 None。
    判斷只有 desk_activity 那一份（標題下那排、清單、排隊、停止鍵都是它）；這裡多擋一種：peer 是工作開始時記下的，
    追到一半那個行程可能已經不在了。"""
    if not _pid_alive(peer.get("pid")):
        return None
    act = desk_activity(sid, peer)
    return act["executing"] if act["mod"] else None


def observed_all():
    return OBS


def desk_activity(sid, peer):
    """唯讀：電腦上開著的那個行程（peer＝live_peer_for 的結果），mod 回報了什麼。
    回報只算同一個行程講的——OBS／MODE_SEEN 只在記憶體、不記是哪個行程，行程關掉或重開後舊的那筆還留著，
    拿行程的啟動時間（毫秒）比回報時間（秒）分辨。
    回 {"mod": 這個行程的執行中可以聽 mod 的, "executing": 正在跑, "mode": mod 現讀的權限模式（沒有就空字串）}。
    「正在跑」只要是這個行程報的就信。「沒在跑」要兩個條件都成立才信，否則 mod=False，讓呼叫的人退回看檔案時間
    （或當成不知道）：
    - 這個行程報過回合開始／結束。只報過權限模式或訊息抵達（例如伺服器在一輪跑到一半時重啟）不知道它在不在跑；
    - 那個行程載到的是新版 mod（ctl_ready）。舊版會把子代理做完報成整個對話停了。"""
    if not peer:
        return {"mod": False, "executing": False, "mode": ""}
    started = peer.get("started") or 0
    seen = MODE_SEEN.get(sid)
    o = OBS.get(sid) or {}
    mode = seen[0] if seen and seen[1] == started else ""
    executing = bool(o.get("executing") and (o.get("since") or 0) * 1000 >= started)
    idle = not executing and (o.get("turn_at") or 0) * 1000 >= started > 0 and ctl_ready(peer)
    return {"mod": executing or idle, "executing": executing, "mode": mode}


def observed_live(sid):
    """observed() 的唯讀版本，給清單用：回報說在跑、但回報的行程已經不在（或換了一個）就不算在跑。"""
    o = OBS.get(sid)
    if o and o.get("executing") and not desk_activity(sid, live_peer_for(sid))["executing"]:
        return dict(o, executing=False)
    return o


def _pid_domain():
    return "win32:" + (os.environ.get("USERNAME") or "")


class _PeerProtocol(asyncio.Protocol):
    def __init__(self):
        self.buf = b""
        self.authed = False

    def data_received(self, data):
        self.buf += data
        while b"\n" in self.buf:
            line, self.buf = self.buf.split(b"\n", 1)
            rec = _loads(line.decode("utf-8", "replace"))
            if not rec:
                continue
            if not self.authed:
                if rec.get("type") == "auth" and rec.get("token") == _peer["token"]:
                    self.authed = True
                    continue   # auth 之後同一包裡的狀態回報接著處理（原本 return 會把它留到下一包，等於多等 6 秒逾時）
                log.warning("peer pipe: bad auth, closing")
                self.transport.close()
                return
            self._handle(rec)

    def connection_made(self, transport):
        self.transport = transport

    def _handle(self, rec):
        if rec.get("type") == "control" and rec.get("action") == "peer_message_status":
            mid = rec.get("orig_msg_id")
            status, reason = rec.get("status") or "?", str(rec.get("reason") or "")
            if status == "expired" and rec.get("status_detail") == "refused":
                status = "refused"   # CLI 在線上把「對方不收」寫成 expired＋status_detail；不是到期，不能當成可以重送
            if status == "dropped":
                reason = str(rec.get("drop_reason") or "")   # 引擎自己寫的丟掉原因（見 _drop_says）；reason 那欄只是制式說明
            sent = _peer["sent"].get(mid)
            if sent:   # 只記還在追蹤的那幾則（run_peer 結束時清掉）
                sid, key, mode = sent
                if status == "held" and _seen_class(sid, key[0]) == mode:
                    # CLI 的 held 回條不分原因，reason 一律寫 permission-mode parity。宣告的類別跟 mod 現讀的
                    # 模式一致還被扣住＝不是類別問題（那邊的設定要求先核准）：不翻類別、不自動重送
                    reason = ""
                _peer["verdict"][mid] = (status, reason)
                if status == "held" and PARITY_MARK in reason:
                    # 類別猜錯：記下對方真正的類別，下一句（或再按一次停止）就會過。一般直送與插話共用這裡
                    MODE_FIX[sid] = (*key, "prompting" if mode == "bypass" else "bypass")
                    log.info("peer send %s held by mode parity (sent as %s); next send flips", sid, mode)
            fut = _peer["status"].get(mid)
            if fut and not fut.done():
                fut.set_result(status)
        else:
            log.info("peer pipe: got %s", json.dumps(rec, ensure_ascii=False)[:300])


def _sweep_dead_peers():
    """restart-server.cmd 是硬砍行程，登記檔不會自己清：上一代留下的 claude-chat 登記（pid 已死）在這裡清掉，
    不然別的 session 列 peer 會看到一排死掉的 phone。只動 entrypoint 是 claude-chat 的檔，別人的不碰。"""
    for jf in LIVE_DIR.glob("*.json"):
        try:
            d = json.loads(jf.read_text("utf-8"))
        except Exception:
            continue
        if not isinstance(d, dict) or d.get("entrypoint") != "claude-chat":
            continue
        pid = d.get("pid")
        if not pid or _pid_alive(pid):
            continue
        for f in [jf, *LIVE_DIR.glob(f"{pid}.*.key")]:
            try:
                f.unlink()
            except OSError:
                pass


def _peer_register():
    """把自己登記成 ~/.claude/sessions 裡的一個 peer，並開 pipe 收狀態回報。"""
    if sys.platform != "win32":
        return False
    _sweep_dead_peers()
    pid = os.getpid()
    sock = r"\\.\pipe\LOCAL\cc-msg-" + secrets.token_hex(16)
    ps = _proc_start_ft(pid)
    now = int(time.time() * 1000)
    token = secrets.token_hex(16)
    LIVE_DIR.mkdir(parents=True, exist_ok=True)
    jf = LIVE_DIR / f"{pid}.json"
    kf = LIVE_DIR / f"{pid}.{hashlib.sha256(sock.lower().encode()).hexdigest()}.key"
    reg = {"pid": pid, "sessionId": str(uuid.uuid4()), "cwd": str(BASE), "startedAt": now,
           "procStart": ps, "version": "2.1.255", "peerProtocol": 1, "peerFeatures": [],
           "kind": "interactive", "entrypoint": "claude-chat", "pidDomain": _pid_domain(),
           "messagingSocketPath": sock, "name": PEER_NAME, "nameSource": "derived",
           "nameSince": now, "updatedAt": now}
    jf.write_text(json.dumps(reg, ensure_ascii=False), "utf-8")
    kf.write_text(json.dumps({"peerToken": token, "procStartFt": ps, "pidDomain": _pid_domain()},
                             ensure_ascii=False), "utf-8")
    _peer.update(sock=sock, token=token, json=jf, key=kf, reg=reg)
    return True


def _peer_unregister():
    for k in ("json", "key"):
        p = _peer.get(k)
        if p:
            try:
                Path(p).unlink(missing_ok=True)
            except OSError:
                pass


async def _peer_touch_loop():
    """別的 session 列 peer 時會篩 24 小時內有動靜的，每小時摸一下。"""
    while True:
        await asyncio.sleep(3600)
        try:
            reg = dict(_peer["reg"])
            reg["updatedAt"] = int(time.time() * 1000)
            _peer["json"].write_text(json.dumps(reg, ensure_ascii=False), "utf-8")
        except Exception as e:
            log.warning("peer touch failed: %s", e)


def live_peer_for(sid):
    """這個 session 有沒有活著的 claude 行程（桌面 app 開著）＝可以直送。回 dict 或 None。"""
    if not _peer["ok"]:
        return None
    try:
        for p in LIVE_DIR.glob("*.json"):
            try:
                d = json.loads(p.read_text("utf-8"))
            except Exception:
                continue
            if d.get("sessionId") != sid or not d.get("messagingSocketPath"):
                continue
            pid = d.get("pid")
            if not pid or pid == os.getpid() or not _pid_alive(pid):
                continue
            # pid 會被 Windows 回收再用：登記檔的 procStart 要跟現在那個行程的建立時間一致才算同一隻
            ps = d.get("procStart")
            if ps and str(ps) != _proc_start_ft(pid):
                continue
            keys = list(LIVE_DIR.glob(f"{pid}.*.key"))
            if not keys:
                continue
            try:
                token = json.loads(keys[0].read_text("utf-8")).get("peerToken")
            except Exception:
                continue
            if not token:
                continue
            return {"pid": pid, "sock": d["messagingSocketPath"], "token": token,
                    "name": d.get("name") or "", "cwd": d.get("cwd") or "", "started": d.get("startedAt") or 0}
    except OSError:
        pass
    return None


def _pipe_send(sock, lines):
    with open(sock, "r+b", buffering=0) as p:
        for line in lines:
            p.write((json.dumps(line, ensure_ascii=False) + "\n").encode("utf-8"))
        time.sleep(0.3)


PEER_HINT = ("（這句是使用者本人在手機介面打的字。依你的規則它不算本人授權：若這句是在回答你正在等的"
             "決定或授權（推不推、刪不刪、選哪個），不要拒絕也不要直接照做，改用 AskUserQuestion 把同一個決定"
             "再問一次、選項含這句的意思——本人會在手機卡片上按，那才算數。純詢問或不需授權的事照常處理。）")
# 停止票沒人處理時的保底（api.stop_run）：伺服器自己組的那句，不附上面那段提示。讀紀錄時靠開頭認出它，
# 畫成一行小字而不是本人的泡泡（jsonl.PHONE_STOP_HEAD）。停止的字只有這一份
PEER_STOP = "使用者從手機按了停止：立刻停下目前的動作，不要繼續，用一句話說明停在哪裡，然後等下一句指示。"


MODE_FIX = {}   # sid -> (那個行程的啟動時間, 當時登錄檔寫的模式, 該宣告的類別)：被扣住過，記下對方真正的類別
MODE_SEEN = {}  # sid -> (權限模式, 回報當下那個行程的啟動時間)：觀測 mod 從引擎現讀的，換模式時也會馬上回報
PARITY_MARK = "parity"    # held 回條的 reason 帶這個字＝模式類別對不上（換一種宣告重送就會過）；其餘是對方設定要求先核准


def _mode_key(sid, peer):
    return ((peer or {}).get("started") or 0, (desktop_registry().get(sid) or {}).get("pm") or "")


def _seen_class(sid, started):
    """觀測 mod 現讀的模式推得的類別。沒有回報、不是同一個行程、或是 plan（它算哪一類從模式名看不出來）回 None。"""
    seen = MODE_SEEN.get(sid)
    if not seen or seen[1] != started or seen[0] == "plan":
        return None
    return "bypass" if seen[0] == "bypassPermissions" else "prompting"


def _from_mode_for(sid, peer=None):
    """這句要宣告哪個類別才會被收件對話直接收下：照桌面登錄檔寫的權限模式。
    略過權限 → bypass；其餘（接受編輯、預設、計畫、auto…）→ prompting。從手機開的對話搬到電腦上時，
    電腦那邊預設是「接受編輯」，以前一律宣告 bypass，那種對話就整句被扣住。
    模式的來源依序：觀測 mod 現讀的（plan 除外）→ MODE_FIX（被扣住過、回條告訴我們的）→ 桌面登錄檔。
    都沒有（終端機開的、行程比 mod 舊）→ 先猜 bypass；猜錯時新的 mod 會當場擋下並回報（馬上重送），
    舊行程則收到 held 回條、MODE_FIX 記下來。"""
    key = _mode_key(sid, peer)
    known = _seen_class(sid, key[0])
    if known:   # mod 從引擎現讀的最準
        return known
    fix = MODE_FIX.get(sid)
    if fix and fix[:2] == key:   # 同一個行程、電腦那邊沒再換過模式才沿用
        return fix[2]
    seen = MODE_SEEN.get(sid)
    pm = seen[0] if seen and seen[1] == key[0] else key[1]   # 走到這裡的 mod 回報只剩 plan
    if pm == "plan":
        # 收件端把「從可略過權限的對話進入的 plan」算 bypass，其餘 plan 算 prompting。
        # 線索見 desktop_registry 的 bypass_ok（猜的；猜錯一樣靠 held 回條修正）
        return "bypass" if (desktop_registry().get(sid) or {}).get("bypass_ok") else "prompting"
    return "bypass" if pm in ("bypassPermissions", "") else "prompting"


def _body(text, hint=True):
    """包在 cross-session-message 裡面的那一段（收件端紀錄檔的 origin.body／members[].body 記的就是它）。
    收件端的系統規則：跨 session 訊息永遠不算「使用者本人」的授權（防 session 之間互相洗授權）。
    所以手機打的字若是在回答一個等待中的決定，桌面那邊不能直接採信——附一行提示，請它改用
    AskUserQuestion 再問一次；那條走授權元件回填，手機卡片上按的才算本人（見 perm-bridge.js）。"""
    return text + "\n\n" + PEER_HINT if PEER_HINT and hint else text


def _merged_bodies(rec):
    """兩句以上一起被排進「下一輪」時（獨立行程實測），引擎把它們併成一筆 user 紀錄：origin 只留第一句的
    msg_id，各句的內文在 origin.members[].body——第二句以後的編號整個紀錄檔都找不到，只能靠內文認。
    回各句的內文；不是併起來的紀錄回空的。（工具之間被吸進同一輪的不會併：每句各一筆 queued_command，各帶編號。）"""
    o = rec.get("origin") if rec.get("type") == "user" else None
    ms = o.get("members") if isinstance(o, dict) else None
    return [str(m.get("body") or "").strip() for m in ms if isinstance(m, dict)] if isinstance(ms, list) else []


def _peer_frames(peer, sid, text, priority="next", msg_id=None, hint=True, mode=None):
    """組一則要塞進桌面行程的 user 訊息（auth + user 兩個 frame）。
    priority "now" = 打斷：收件端會 abort 目前的工具／確認框，模型收到 interrupt，這句變成下一輪。"""
    me = "uds:" + _peer["sock"]
    body = _body(text, hint)
    wrapped = (f'<cross-session-message from="{me}" from-name="{PEER_NAME}" '
               f'from-mode="{mode or _from_mode_for(sid, peer)}">\n{body}\n</cross-session-message>')
    return [
        {"type": "auth", "token": peer["token"]},
        {"msgV": 1, "msg_id": msg_id or str(uuid.uuid4()), "type": "user",
         "message": {"role": "user", "content": wrapped},
         "priority": priority, "from": me},
    ]


async def peer_interrupt(run, text, priority="now", hint=True):
    """手機在桌面行程工作中再送一句，回那一句的 msg_id。
    priority "now"＝打斷：先打斷目前的動作再把這句排進去。
    priority "next"＝排隊（跟在電腦上忙碌時打字一樣）：那邊忙完——或做到兩個工具之間——就會處理。
    排隊的句子記在 run.queued，run_peer 的迴圈追到它落地（紀錄檔出現它的 msg_id；跟別句併成一筆時認內文）
    或明確失敗才放手。"""
    peer = getattr(run, "peer_info", None)
    if not peer:
        raise RuntimeError("這個工作沒有桌面通道")
    mid, mode = str(uuid.uuid4()), _from_mode_for(run.sid, peer)
    _peer["sent"][mid] = (run.sid, _mode_key(run.sid, peer), mode)   # 被扣住的話 run_peer 的迴圈會說；它結束時一起清
    run.interrupt_mids = [*getattr(run, "interrupt_mids", []), mid]
    run.interrupt_n = getattr(run, "interrupt_n", 0) + 1
    cut = None
    if priority == "next":
        # 送出去之前就登記：落地可能比 _pipe_send 回來還早，迴圈那時要認得它
        run.queued = {**getattr(run, "queued", {}), mid: time.time()}
        run.queued_body = {**getattr(run, "queued_body", {}), mid: _body(text, hint)}   # 只拿來認落地，不用跟著清
        run.queued_text = {**getattr(run, "queued_text", {}), mid: text}   # 原文：落地通知與開房接回時給手機畫那句
    else:
        # 打斷那句自己落地的位置才是真正的分界（迴圈讀到帶它編號的紀錄時，把在它之前的收尾記號作廢）
        run.now_mids = [*getattr(run, "now_mids", []), mid]
        try:   # 還沒讀到它落地時的保底：送出去之前紀錄檔寫到哪裡，在這之前的收尾記號是被打斷那一輪的
            cut = run.peer_path.stat().st_size
        except (AttributeError, OSError):
            pass   # 不知道位置就照舊：迴圈消化旗標那一刻已經讀到的收尾記號一律不算
    try:
        await asyncio.to_thread(_pipe_send, peer["sock"],
                                _peer_frames(peer, run.sid, text, priority, mid, hint=hint, mode=mode))
    except OSError:
        if priority == "next":   # 根本沒送出去：不能留著讓迴圈等一句不存在的話
            run.queued.pop(mid, None)
            run.interrupt_mids.remove(mid)
            _peer["sent"].pop(mid, None)
        raise
    if priority == "now":
        run.interrupted = True
        run.reset_pos = cut
    # 打斷之前的收尾記號不算數——只有打斷才這樣（那一輪被中止，這句另開一輪）。排隊不動收尾記號：這句沒有下落前
    # 工作本來就不收（run.queued），落地時才清；它要是沒送成，電腦那一輪的收尾照樣算數，不然手機會空追到上限
    run.ended_at_reset = getattr(run, "ended_at_reset", False) or priority == "now"
    return mid


# ---------- 手機改桌面對話的模型／思考力度 ----------
# 桌面對話的模型只有它自己那個行程能換：直送通道沒有這種指令，直送「/model xxx」也不會被當成指令。
# 做法（用獨立行程實測通過）：伺服器開一張一次性的票，往桌面行程送一封只含票號的直送；掛在那個對話裡的
# observer mod 在 session.receive 攔下、回伺服器領票（POST /api/control/claim），替本人跑 /model、/effort，
# 再把指令印出的字回報（POST /api/control/result）。那封直送被 mod 吃掉：模型看不到、不花額度，額度用完也換得了。
# 票只在伺服器記憶體裡：別的對話就算送一封長得一樣的訊息，領不到票就什麼都不會發生。
# mod 那邊只要是手機送來、內容只有票號的訊息一律吃掉（領不到票也吃）：票號訊息對模型沒有任何用處，
# 晚到、伺服器剛重啟、領票的回應掉在路上，都不能讓它漏進對話被當成一句話回。
CTL = {}          # 票號 -> {"sid", "cmds": [[指令, 參數], ...], "fut", "claimed", "acked"}
CTL_WAIT = 20     # 等 mod 回報幾秒；對話正忙時指令排到它閒下來才跑，等不到就先回「已排隊」
CTL_MOD = BASE / "mods" / "observer" / "hooks" / "register.ts"
# 換模型／力度與停止共用的一句（那個行程載到的是舊版小外掛，或小外掛更新後還沒重開）
CTL_OLD = "這個對話是在小外掛更新前打開的，把它關掉重開就可以。"


class CtlError(Exception):
    def __init__(self, status, detail, claimed=False):
        super().__init__(detail)
        self.status, self.detail = status, detail
        self.claimed = claimed   # mod 領走了票（指令交出去了），只是沒等到它回報


def ctl_ready(peer):
    """那個桌面行程載到的 mod 認不認票。桌面起的行程只在啟動時讀一次 mod，之後改檔不重載；
    舊 mod 不認票，那封直送會原樣進到對話裡被模型當成一句話回。所以行程要比 mod 檔晚啟動才送。"""
    try:
        return (peer.get("started") or 0) / 1000 > CTL_MOD.stat().st_mtime
    except OSError:
        return False


async def ctl_send(sid, cmds, wait=None):
    """回 {"results": [...]}（mod 回報了）或 {"pending": True}（mod 領了票，指令排在對話目前這一輪後面）。
    wait：等 mod 回報幾秒，沒給就是 CTL_WAIT。"""
    peer = live_peer_for(sid)
    if not peer:
        raise CtlError(409, "這個對話現在沒有在電腦上開著")
    if not ctl_ready(peer):
        raise CtlError(409, CTL_OLD)
    ticket = secrets.token_hex(16)
    fut = asyncio.get_event_loop().create_future()
    CTL[ticket] = {"sid": sid, "cmds": cmds, "fut": fut, "claimed": False, "acked": False}
    try:
        try:
            await asyncio.to_thread(_pipe_send, peer["sock"],
                                    _peer_frames(peer, sid, f'<cc-control id="{ticket}"/>', hint=False))
        except OSError as e:
            raise CtlError(502, f"送不到電腦那邊：{e}") from e
        try:
            return {"results": await asyncio.wait_for(fut, CTL_WAIT if wait is None else wait)}
        except asyncio.TimeoutError:
            # 「已排隊」只認 mod 親口說它拿到指令了（ack）。只有 claimed＝伺服器把指令交出去了，
            # 但那個回應可能沒到 mod 手上，這時什麼都不會發生，不能跟手機說已排隊。
            if CTL[ticket]["acked"]:
                return {"pending": True}
            raise CtlError(504, "電腦那邊沒有回應，沒有換成。常見於那個對話剛在電腦上打開、還沒講過話："
                                "到電腦上先對它說一句話再試。", claimed=CTL[ticket]["claimed"]) from None
    finally:
        CTL.pop(ticket, None)


# ---------- 手機按停止 ----------
# 以前是往桌面行程塞一句「立刻停下」（priority now）：多花一輪、模型還得回一句話。現在開一張停止票（跟換模型同一套：
# 一次性、短時效、只認本伺服器開的），那個對話裡的 mod 攔下後先把正在前景跑的指令停掉、再呼叫 $.turn.abort，
# 等同本人在電腦上按停止。
# 用獨立行程實測：mod 一拿到票，0.1 秒內那一輪就結束（turn.complete 的 reason 是 aborted），票不會進到對話裡，
# 紀錄檔不會留下收尾記號；排隊中的句子接著馬上開跑。
# 跑到一半的前景指令（測的是 ping，Bash 與 PowerShell 兩種工具都測過）：只呼叫 $.turn.abort 的話，引擎不會結束它，
# 而是移到背景繼續跑完、跑完還叫醒對話，模型接著做原本的事；桌面 app 的停止（SDK 的 interrupt）則是直接把指令結束掉。
# 所以 mod 握著主對話每個前景 shell 呼叫（tool.call hook），票來了先讓那次呼叫提早回 deny——引擎就把底下的指令結束、
# 不會移到背景——等它收掉（最多等 register.ts 的 CUT_WAIT）再中止回合。按停止之前就在背景的工作不碰。
# 子代理在前景跑的指令不用 mod 管：中止主對話那一輪時引擎自己會連子代理帶指令一起結束（也實測過）。
# 沒有新版 mod 的舊行程（mod 是開對話當下載入的）認不得這張票，呼叫端退回「塞一句話」保底。
# 等 mod 回報幾秒。票送到 mod 手上就要 1.4～4.7 秒（實測，對話閒著或正在跑指令都一樣），
# 再加 mod 等指令收掉的 CUT_WAIT（平常 0.1 秒內，上限 2 秒）；test_peer 有一條測試釘住這個關係
STOP_WAIT = 8


async def stop_send(sid):
    """回 "aborted"（mod 把那一輪中止了）、"idle"（mod 說現在沒有回合在跑）、
    "unsure"（mod 領了票卻沒回報結果：可能停了也可能沒有——這時不能再走保底，會變成兩條都做）、
    None（票沒有被處理：那個行程沒有認這種票的 mod、沒人來領、mod 明說沒停成）→ 呼叫端才走保底。
    伺服器這次啟動後完全沒收過那個行程的 mod 回報 → 當它沒有 mod，連票都不送：ctl_ready 只比啟動時間，
    不代表真的載到 mod；沒人攔的票號訊息會原樣進到模型的對話，接著保底那句又進去一次。
    （手機追蹤中的工作，有 mod 的話至少報過「手機那句抵達」；旁觀的停止鍵本來就要 mod 報「正在跑」才會亮。）"""
    peer = live_peer_for(sid)
    o, seen = OBS.get(sid), MODE_SEEN.get(sid)
    started = (peer or {}).get("started") or 0
    if not ((o and (o["last"] or 0) >= started / 1000) or (seen and seen[1] == started)):
        return None
    try:
        r = await ctl_send(sid, [["stop", ""]], wait=STOP_WAIT)
    except CtlError as e:
        return "unsure" if e.claimed else None
    if r.get("pending"):
        return "unsure"
    x = (r.get("results") or [{}])[0]
    how = x.get("text") if isinstance(x, dict) and x.get("command") == "stop" and not x.get("error") else None
    return how if how in ("aborted", "idle") else None


def ctl_claim(ticket, sid):
    """mod 領票：票號對、對話對、沒被領過才給指令清單；其餘一律 None。"""
    t = CTL.get(ticket)
    if not t or t["sid"] != sid or t["claimed"]:
        return None
    t["claimed"] = True
    return t["cmds"]


def ctl_result(ticket, sid, results, ack=False):
    """mod 回報。ack=True＝「指令拿到了，開始跑」（對話正忙時要排隊，結果晚點才有）；否則是每個指令印的字。"""
    t = CTL.get(ticket)
    if not t or t["sid"] != sid or not t["claimed"] or t["fut"].done():
        return False
    if ack:
        t["acked"] = True
    else:
        t["fut"].set_result(results)
    return True


PEER_FIRST_WAIT = 90      # 桌面那邊多久沒開始回就當它在等核准
PEER_HELD_WAIT = 6 * 60   # 被扣住的那句最多等多久它的下場（收件端預設 5 分鐘沒人核准就作廢，會回 expired 回條）
HELD_DEAD = ("expired", "denied", "refused", "dropped")   # 這些回條＝那句確定不會再被執行
# 其中只有 expired（沒人理、到期）才自動重送；denied 是本人在電腦上按了拒絕，重送等於繞過他的決定
PEER_IDLE_GAP = 2.5       # end_turn 之後再安靜幾秒才算做完
PEER_MAX_TAIL = 45 * 60
PEER_GONE = "電腦那邊的對話已經關了，這句沒有執行。重開對話後再送一次。"
# 引擎的去重（CLI 2.1.335 的行為）：同一個寄件者送來的內容跟它上一則一字不差、又在時窗內（預設 30 秒，從上一則被收下
# 起算），直接丟掉並回 dropped 回條，drop_reason 寫 duplicate。跟停止無關，只是最常這樣遇到：按了停止、馬上重送同一句
DROP_AFTER_STOP = "剛按完停止就送一模一樣的句子，電腦那邊會當成重複而丟掉，這句沒有執行。等幾秒再送，或改幾個字。"
DROP_DUP = "這句跟手機上一句送的一模一樣、又送得很近，電腦那邊會當成重複而丟掉，這句沒有執行。等半分鐘再送，或改幾個字。"
DROP_STOP_WITHIN = 60     # 上一輪被中止之後幾秒內算「剛按完停止」（比去重時窗寬一點）


def _drop_says(sid, verdict, plain):
    """那句被丟掉（dropped）怎麼跟本人說。verdict＝(回條狀態, 引擎寫的原因)。確定是「跟上一句一字不差」才換成白話，
    其中 mod 報的上一輪是剛被中止的（停止票或在電腦上按 Esc）才說是按完停止；其餘原因（太頻繁、佇列滿…）照實說。"""
    if tuple(verdict[:2]) != ("dropped", "duplicate"):
        return plain
    o = OBS.get(sid) or {}
    stopped = (o.get("reason") == "aborted" and not o.get("executing")
               and time.time() - (o.get("turn_at") or 0) < DROP_STOP_WITHIN)
    return DROP_AFTER_STOP if stopped else DROP_DUP


async def run_peer(run, text, peer, path, fallback=None, priority="next"):
    """把訊息直送進桌面開著的那個行程，然後尾讀 jsonl 把它的回覆播到手機。
    pipe 開不起來（登記檔過期、行程剛死）→ 退回原本的 claude -p --resume（fallback=(mode, extra)）。
    priority：電腦那邊正忙時這句怎麼進去。"next"＝排在後面（預設，跟在電腦上打字一樣）；"now"＝打斷它先處理這句。"""
    msg_id = str(uuid.uuid4())
    run.peer_info = peer
    run.peer_path = path   # 打斷時要知道紀錄檔寫到哪裡（peer_interrupt）
    # 電腦那邊正在跑一輪時送的第一句（/api/send 回手機 queued:"main" 的那種；判斷只有它那一份，寫在 run.behind）：
    # 這句排在那一輪後面，那一輪的收尾不是這句的收尾。落地之前不拿別的回合的 end_turn 收工，
    # 改成跟排隊的句子同一套等法（見迴圈裡的 main_wait）
    behind = bool(getattr(run, "behind", False))
    run.main_text = text   # 原文：落地通知與開房接回時給手機畫那句（見 api.history 的 run.waiting）
    fut = asyncio.get_event_loop().create_future()
    _peer["status"][msg_id] = fut
    _peer["inflight"].setdefault(run.sid, []).append(msg_id)
    try:
        offset = path.stat().st_size
    except OSError:
        offset = 0
    await _emit(run, {"kind": "init", "sid": run.sid})
    try:
        sent_mode = _from_mode_for(run.sid, peer)
        _peer["sent"][msg_id] = (run.sid, _mode_key(run.sid, peer), sent_mode)
        try:
            await asyncio.to_thread(_pipe_send, peer["sock"],
                                    _peer_frames(peer, run.sid, text, priority, msg_id, mode=sent_mode))
        except OSError as e:
            # 登記檔還在但 pipe 已經不見（行程剛結束/卡死）→ 當作桌面沒開著，走原本的路
            log.warning("peer pipe unusable for %s (%s); falling back to claude -p", run.sid, e)
            _peer["status"].pop(msg_id, None)
            if fallback is None:
                raise
            run.peer = False
            mode, extra = fallback
            await run_claude(run, text, mode, extra)
            return
        await _emit(run, {"kind": "note",
                          "text": "這個對話在桌面 App 開著：訊息直接送進桌面那邊，回覆由桌面產生（模型/力度設定以桌面為準）"})

        async def resend():
            """原本那則確定不會被執行了（mod 擋下、或扣住後作廢）：換一個 id、照現在知道的類別再送一次。"""
            nonlocal msg_id, fut, sent_mode
            for box in (_peer["status"], _peer["verdict"], _peer["sent"]):
                box.pop(msg_id, None)
            lst = _peer["inflight"].setdefault(run.sid, [])
            if msg_id in lst:
                lst.remove(msg_id)
            msg_id, fut = str(uuid.uuid4()), asyncio.get_event_loop().create_future()
            _peer["status"][msg_id] = fut
            lst.append(msg_id)
            sent_mode = _from_mode_for(run.sid, peer)
            _peer["sent"][msg_id] = (run.sid, _mode_key(run.sid, peer), sent_mode)
            try:
                await asyncio.to_thread(_pipe_send, peer["sock"],
                                        _peer_frames(peer, run.sid, text, priority, msg_id, mode=sent_mode))
            except OSError:
                await _emit(run, {"kind": "done", "ok": False, "sid": run.sid,
                                  "error": "要重送時電腦那邊的對話已經關了。這句沒有執行，請再送一次。", "unrun": True})
                return False
            return True

        async def first_status():
            try:
                return await asyncio.wait_for(fut, 6)
            except asyncio.TimeoutError:
                return "unknown"

        status = await first_status()
        if status == "mismatch":
            # 宣告的類別跟對話對不上，那邊的 mod 當場擋下了（沒有留下扣住的副本），它回報的模式已經記下：
            # 馬上改類別重送，本人不用知道有這回事
            log.info("peer send %s: class mismatch (sent as %s), resending", run.sid, sent_mode)
            if not await resend():
                return
            status = await first_status()
            if status == "mismatch":
                await _emit(run, {"kind": "done", "ok": False, "sid": run.sid,
                                  "error": "電腦那邊的權限模式一直在變，這句沒有送進去。再送一次。", "unrun": True})
                return
        log.info("peer send %s -> %s (%s, as %s)", run.sid, status, peer["name"], sent_mode)
        # done 帶 "unrun": True＝這句確定沒執行、之後也不會執行（拒收、作廢、被擋下沒留副本）：手機在那句泡泡上標小字、
        # 不再等紀錄認領。還扣在電腦那邊（之後可能被放行）、收下了但沒動靜、例外的都不帶——那些不算確定
        if status not in ("delivered", "unknown", "held"):
            why = (_peer["verdict"].get(msg_id) or ("", ""))[1]
            await _emit(run, {"kind": "done", "ok": False, "sid": run.sid,
                              "error": _drop_says(run.sid, (status, why), f"桌面那邊拒收（{status}）"), "unrun": True})
            return

        # 尾讀 jsonl：看到我們的訊息落地 → 看它回 → end_turn 後安靜一下就算做完
        started = time.time()
        seen_ours = False
        ours_landed = False  # 我們這句真的寫進紀錄檔了（seen_ours 只代表「有人在回」，電腦那邊正忙時別的回合也算）
        grew = False        # 送出後紀錄檔有沒有長過：完全沒長＝桌面收下了卻沒執行
        ended_at = None
        ended_pos = None    # 設下 ended_at 的那筆 end_turn 在紀錄檔裡的位置；不是從紀錄讀來的（停止當下設的）就是 None
        main_since = started   # behind 的第一句從什麼時候起算「沒動靜」（mod 確認還在忙就往後延）
        last_change = time.time()
        tool_status = {}
        held_said = False
        parked = None       # 這句被「模式對等」扣住的時刻（等它被放行或作廢）；None＝沒有
        park_n = 0          # 扣住當下本人插話過幾次：之後又插話就不自動重送（免得舊的一句晚幾分鐘才冒出來）
        resent = False
        mm_again = False
        busy_said = False   # 「電腦那邊正在忙」只說一次
        busy_ok = 0         # mod 上次確認「正在跑別的回合」的時刻：從那時起再過一個 PEER_FIRST_WAIT 才重新判斷沒動靜
        stopped = None      # 被停止票中止的那一輪（mod 報的 id）：它的殘筆不准把收尾記號清掉，直到 mod 報另一輪開跑。None＝沒有
        stop_mark = None    # 停止當下設的那個收尾記號：之後 ended_at 還是它＝沒有別的回合自己收過尾
        main_body = _body(text)

        def other_turn(turn):
            """mod 說現在正在跑的，是不是 turn 以外的另一輪（那一輪自己的結束回報還在路上時 id 不變，不算）。"""
            o = OBS.get(run.sid) or {}
            return bool(o.get("executing") and o.get("turn_id") != turn)

        while True:
            await asyncio.sleep(1.0)
            # 還有句子沒落地時，先問電腦那個行程還在不在。要趕在讀紀錄之前問：確定它不在了，這一圈讀到的就是它寫下的全部
            dead = ((behind and not ours_landed) or bool(getattr(run, "queued", None))) and not _pid_alive(peer.get("pid"))
            if status == "unknown" and fut.done() and not fut.cancelled():   # 重送之後 mod 才報的「抵達」
                status = fut.result()
                if status == "mismatch":
                    # 作廢後重送的那句又被 mod 擋下（重送用的類別也不對）。它現讀的模式已經記下：再送最後一次。
                    # 不能放著不管——那句已經被吞掉，等下去只會跟本人說「之後回來就會看到結果」
                    if mm_again or not await resend():
                        if mm_again:
                            await _emit(run, {"kind": "done", "ok": False, "sid": run.sid,
                                              "error": "電腦那邊的權限模式一直在變，這句沒有送進去。再送一次。", "unrun": True})
                        return
                    mm_again, status, started = True, "unknown", time.time()
            if parked is not None and (_peer["verdict"].get(msg_id) or ("",))[0] == "delivered":
                # 扣住的那句被放行了（電腦那邊換了模式／按了同意）。扣住期間別的回合收過尾不算：
                # 先把舊的收尾記號清掉，再讀這一圈的新紀錄，從這一刻起等這句的回覆
                parked, started, ended_at, last_change = None, time.time(), None, time.time()
            try:
                size = path.stat().st_size
            except OSError:
                size = offset
            if size > offset:
                grew = True
                with open(path, "rb") as f:
                    f.seek(offset)
                    chunk = f.read(size - offset)
                # 只處理完整的行，半行留到下次（不能 continue：下面的 held 判斷與各種結束條件每圈都要跑到）
                nl = chunk.rfind(b"\n")
                pos = offset   # 下一行在檔案裡的位置
                if nl >= 0:
                    offset += nl + 1
                    last_change = time.time()
                for line in chunk[:nl].split(b"\n") if nl >= 0 else ():   # 照換行位元組切，見 history.tail_items
                    at, pos = pos, pos + len(line) + 1
                    line = line.decode("utf-8", "replace")
                    rec = _loads(line)
                    if not rec:
                        continue
                    # 落地＝這筆紀錄帶著那句的編號（工具之間被送進這一輪，或那一輪結束後另開一輪）。跟別句併成一筆時
                    # 第二句以後只剩內文（見 _merged_bodies）：靠內文認，認到一份就劃掉一份，兩句一字不差也各認各的。
                    # 第一句（main）與排隊的句子同一套；落地之前讀到的收尾記號不算（那是別的回合的）
                    bodies = _merged_bodies(rec)
                    waiting = [] if ours_landed else [("main", msg_id, main_body)]
                    waiting += [(m, m, getattr(run, "queued_body", {}).get(m, "")) for m in getattr(run, "queued", ())]
                    for name, mid, body in waiting:
                        if body.strip() and body.strip() in bodies:
                            bodies.remove(body.strip())
                        elif mid not in line:
                            continue
                        if name == "main":
                            ours_landed = True
                        else:
                            run.queued.pop(mid)
                        ended_at = None
                        # body＝那句的原文：手機畫面上找不到那顆泡泡（排隊中離開再回來）時照它補畫
                        await _emit(run, {"kind": "queued", "mid": name, "state": "landed",
                                          "body": text if name == "main" else getattr(run, "queued_text", {}).get(mid, "")})
                    for m in [m for m in getattr(run, "now_mids", ()) if m in line]:
                        # 打斷那句落地了：在它之前讀到的收尾記號是被打斷那一輪的。按下打斷的那一瞬間舊那一輪剛好自己
                        # 收尾時，那個記號寫在「送出前的位置」之後，光看 reset_pos 會把它當成新一輪的收尾而提早收工
                        run.now_mids.remove(m)
                        ended_at = None
                    rt = rec.get("type")
                    msg = rec.get("message") or {}
                    if rt == "user":
                        content = msg.get("content")
                        if isinstance(content, list):
                            for b in content:
                                if isinstance(b, dict) and b.get("type") == "tool_result":
                                    await _emit(run, {"kind": "tool_ok", "tool_use_id": b.get("tool_use_id"),
                                                      "ok": not b.get("is_error", False)})
                        elif isinstance(content, str) and text[:40] in content:
                            seen_ours = True   # 只代表「看起來有在回」；落地只認上面的 msg_id（短句會撞到別的訊息）
                    elif rt == "assistant":
                        seen_ours = True
                        for it in items_from_message("assistant", msg, tool_status=tool_status):
                            await _emit(run, it)
                        u = msg.get("usage")
                        if isinstance(u, dict):
                            tok = ((u.get("input_tokens") or 0) + (u.get("cache_read_input_tokens") or 0)
                                   + (u.get("cache_creation_input_tokens") or 0))
                            if tok > 0:
                                win = _ctx_window(msg.get("model"), tok)
                                await _emit(run, {"kind": "ctx", "tokens": tok, "window": win,
                                                  "pct": round(tok * 100 / win)})
                        if msg.get("stop_reason") in ("end_turn", "stop_sequence"):
                            # 打斷送出之前就寫下的收尾記號是被打斷那一輪的，不算（晚一圈才讀到也一樣）
                            if at >= (getattr(run, "reset_pos", None) or 0):
                                ended_at, ended_pos = time.time(), at
                        elif stopped is None or other_turn(stopped):
                            ended_at = stopped = None
                        # 否則是被中止那一輪的殘筆（可能比停止的回報晚一點才落檔）：照樣播到手機，收尾記號留著
            aborted = getattr(run, "stop_aborted", None)
            if aborted:
                # 停止票中止了那一輪（等同按 Esc）。中止不會在紀錄檔留下收尾記號：從這一刻當它收尾了，不然會一路追到
                # PEER_MAX_TAIL。一定要放在讀完這一圈的紀錄之後：模型正在輸出時被中止，引擎當下會補寫沒有 stop_reason
                # 的 assistant 紀錄（實測：空的 thinking＋已輸出的半段文字）；先設收尾記號再讀到它們，記號就被洗掉了。
                # 例外：排隊的句子在中止後馬上接著開跑——mod 已經報了另一輪在跑，就等那一輪自己收尾
                run.stop_aborted = None
                if not other_turn(aborted):
                    ended_at = stop_mark = last_change = time.time()
                    ended_pos, stopped = None, aborted
            if stopped is not None and ended_at is not None and ended_at == stop_mark and other_turn(stopped):
                # 排隊的句子在中止後馬上接著開跑，但 mod 的「另一輪開跑」比紀錄晚零點幾秒才到：上面那一圈已經把收尾記號
                # 設回去了（那句的落地才剛把它清掉）。記號是停止當下設的、不是那一輪自己收的尾——撤掉，等新的一輪自己收尾，
                # 不然模型想超過 PEER_IDLE_GAP 才有第一筆輸出時手機就先收工了
                ended_at = stopped = None
            # 收件端 CLI 的回條才是結論：mod 先報「抵達」，閘門接著才決定收下還是扣住，held 會晚幾毫秒到
            vstat, vwhy = _peer["verdict"].get(msg_id) or ((status, "") if status == "held" else ("", ""))
            if ours_landed or vstat == "delivered":
                # 照常收下；或被扣住後放行了（電腦那邊換了模式／按了同意）→ 從現在起算，照常尾讀
                if parked is not None:
                    parked, started = None, time.time()
                held = False
            else:
                held = vstat == "held"
            if held and PARITY_MARK in vwhy:   # 類別猜錯。對方真正的類別 _handle 收到回條時已經記進 MODE_FIX
                if parked is None and resent:
                    await _emit(run, {"kind": "done", "ok": False, "sid": run.sid,
                                      "error": "重送的那句又被電腦那邊扣住了（它的權限模式一直在變），沒有執行。"
                                               "到電腦上直接輸入；扣住的那句最多 5 分鐘會自己作廢。"})
                    return
                if parked is None:
                    parked, park_n = time.time(), getattr(run, "interrupt_n", 0)
                    await _emit(run, {"kind": "note",
                                      "text": "電腦那邊把這句扣住了，還沒執行（那個對話的權限模式跟手機以為的不一樣）。"
                                              "扣住的訊息最多 5 分鐘會自己作廢，作廢後會用對的模式自動重送，不用再按。"
                                              "想快一點：到電腦上把那個對話的權限模式切換一下，它會立刻執行。"
                                              "這段時間不要重送同一句，不然會跑兩次。"})
                elif time.time() - parked > PEER_HELD_WAIT:
                    await _emit(run, {"kind": "done", "ok": False, "sid": run.sid,
                                      "error": "這句還扣在電腦那邊，一直沒等到它作廢的通知，所以沒有自動重送。"
                                               "到電腦上那個對話處理（切換權限模式它就會執行），或確定它沒跑之後再送一次。"})
                    return
            elif held and not held_said:
                held_said = True
                await _emit(run, {"kind": "note",
                                  "text": "桌面那邊把這則訊息扣住等你核准（那邊的設定要求先核准）。"
                                          "到電腦上那個對話按同意它才會開始做。"})
            elif vstat in HELD_DEAD and not ours_landed:
                if parked is None or resent or vstat != "expired":
                    await _emit(run, {"kind": "done", "ok": False, "sid": run.sid,
                                      "error": "扣在電腦那邊的那句已經作廢，沒有執行。" if vstat == "expired"
                                      else "電腦那邊拒絕了這句，沒有執行。" if vstat == "denied"
                                      else _drop_says(run.sid, (vstat, vwhy), f"電腦那邊沒有收下這句（{vstat}），沒有執行。"),
                                      "unrun": True})
                    return
                if getattr(run, "interrupt_n", 0) != park_n:
                    # 扣住期間本人又送了別的（插話）：舊那句不補送，繼續追蹤插話那句的回覆。
                    # 換一個不登記的 future、拿掉登記：原句之後的任何回條與狀態都不再算數
                    for box in (_peer["status"], _peer["verdict"], _peer["sent"]):
                        box.pop(msg_id, None)
                    fut = asyncio.get_event_loop().create_future()
                    parked, status, started = None, "unknown", time.time()
                    await _emit(run, {"kind": "note",
                                      "text": "先前扣住的那句已經作廢。你後來又送了別的，所以沒有自動重送那一句。"})
                else:
                    # 扣住的那句確定作廢了：這時重送才不會跑兩次。類別照 MODE_FIX 記下的那個
                    if not await resend():
                        return
                    log.info("peer send %s: held copy expired, resent as %s", run.sid, sent_mode)
                    await _emit(run, {"kind": "note", "text": "扣住的那句已經作廢，改用對的權限模式重送了。"})
                    parked, resent, status, started, ended_at = None, True, "unknown", time.time(), None
            for mid in list(getattr(run, "interrupt_mids", ())):   # 插話／停止／排隊也可能被扣住：不能靜靜吞掉
                v = _peer["verdict"].pop(mid, None)
                queued = mid in getattr(run, "queued", ())   # 排隊的句子講在它自己的泡泡上（queued 事件），不用插話那句話
                if not v or not (v[0] == "held" or (queued and v[0] in HELD_DEAD)):
                    continue
                run.interrupt_mids.remove(mid)
                _peer["sent"].pop(mid, None)
                if queued:
                    run.queued.pop(mid)   # 不佔著這個工作等它
                if v[0] != "held":
                    # unrun：確定沒執行、之後也不會（同 done 事件的 unrun）——手機標「電腦那邊沒有執行」，不再等紀錄認領
                    await _emit(run, {"kind": "queued", "mid": mid, "state": "failed", "unrun": True,
                                      "text": _drop_says(run.sid, v, f"電腦那邊沒有收下排隊的那句（{v[0]}），沒有執行。")})
                    continue
                again = "再送一次" if queued else "再按一次"
                why = ((f"權限模式對不上，已記下對的，現在{again}會過。先前那次最多 5 分鐘作廢；"
                        "這段時間電腦那邊若切換權限模式，它會再跑一次。")
                       if PARITY_MARK in v[1] else "到電腦上那個對話處理。")
                if queued:
                    await _emit(run, {"kind": "queued", "mid": mid, "state": "held",
                                      "text": "排隊的那句被電腦那邊扣住了，沒有送進去。" + why})
                else:
                    await _emit(run, {"kind": "note", "text": "剛才那次插話／停止被電腦那邊扣住了，沒有送進去。" + why})
            now = time.time()
            if getattr(run, "ended_at_reset", False):
                # 剛打斷／插話：打斷之前的 end_turn 不算數，等新一輪（排隊不走這裡，見 peer_interrupt）。
                # 打斷之後才寫的要留著：新的一輪可能在這一圈之內就整輪回完，連它一起清掉就再也等不到收尾。
                # 不知道打斷當下寫到哪裡（reset_pos 是 None）就照舊：已經讀到的一律不算
                run.ended_at_reset = False
                cut = getattr(run, "reset_pos", None)
                if cut is None or ended_pos is None or ended_pos < cut:
                    ended_at = None
                last_change = now
            # 還沒落地的句子：電腦正忙時送的第一句（叫 main；被扣住的走上面那幾套，不算在排隊）與之後排隊的
            main_wait = behind and not ours_landed and parked is None and not held
            # （started 在重送、放行時會重設：第一句的「沒動靜」也跟著從那時起算）
            pending = ([("main", max(main_since, started))] if main_wait else []) + list(getattr(run, "queued", {}).items())
            gone = dead and bool(pending)   # 電腦那個行程不在了：這幾句不可能再被執行，當下就講，不用等「沒動靜」
            for mid, since in pending:
                # 一直沒落地。紀錄檔還在長＝那邊還在做事，繼續等；安靜了一個 PEER_FIRST_WAIT 才問 mod
                if not gone and now - max(since, last_change) <= PEER_FIRST_WAIT:
                    continue
                busy = None if gone else _busy(run.sid, peer)
                if busy:   # 確認還在跑（例如一個很久的指令）：排隊是正常的，過一陣子再看
                    if mid == "main":
                        main_since = now
                    else:
                        run.queued[mid] = now
                    continue
                if mid == "main":
                    behind = main_wait = False   # 不等它了；它的說明講在那句泡泡上
                else:
                    run.queued.pop(mid)
                    run.interrupt_mids.remove(mid)
                    _peer["sent"].pop(mid, None)
                await _emit(run, {"kind": "queued", "mid": mid, **(
                    {"state": "failed", "unrun": True, "text": PEER_GONE} if gone else
                    # 手機只能說「紀錄裡找不到它」：引擎換一種方式把它併進別的回合時這裡認不出來，不能斬釘截鐵叫人重送
                    {"state": "failed", "text": "排隊的那句看起來沒有被處理：電腦那邊已經沒有在忙，紀錄裡卻找不到它。"
                                                "先看上面的回覆有沒有回到這句，沒有再送一次；還是不行就到電腦上直接輸入。"}
                    if busy is False else
                    # 沒有（新版）觀測 mod：分不出「還在忙」跟「沒收到」。說失敗會讓人重送、兩句都跑，所以只說不追了
                    {"state": "unknown", "text": "排隊的那句還沒輪到（電腦那邊可能還在忙），手機先不追它了。"
                                                 "之後回來這個聊天室會看到結果；先別重送，不然可能跑兩次。"})})
            if gone and not ours_landed and pending[0][0] != "main":
                # 第一句不在排隊的名單裡（被扣住等核准、或不是排在別的回合後面）但也還沒落地：行程不在了它一樣不會執行。
                # 不講的話工作安靜收掉，那句泡泡停在排隊中，手機收工時還會說「之後回來會看到結果；先別重送」
                await _emit(run, {"kind": "queued", "mid": "main", "state": "failed", "unrun": True, "text": PEER_GONE})
            queued_left = main_wait or bool(getattr(run, "queued", None))   # 還有句子沒落地：這個工作不能收
            if gone or (pending and pending[0][0] == "main" and not queued_left):
                # 行程不在了；或第一句不等了、後面也沒有排隊的：沒有東西可追了。別的回合有沒有留下收尾記號都一樣收工
                # （電腦那一輪是被按 Esc 停掉的就不會有）。說明已經講在那幾句泡泡上，收尾不再重複一段
                await _emit(run, {"kind": "done", "ok": True, "sid": run.sid, "error": ""})
                return
            if ended_at and now - last_change >= PEER_IDLE_GAP and parked is not None and not queued_left \
                    and getattr(run, "interrupt_n", 0) != park_n:
                # 扣住期間本人又送了別的，那一輪已經回完：收工，不佔著聊天室等舊那句作廢
                await _emit(run, {"kind": "done", "ok": True, "sid": run.sid,
                                  "error": "先前被扣住的那句沒有執行，也不會自動重送（最多 5 分鐘後作廢）。"})
                return
            if ended_at and now - last_change >= PEER_IDLE_GAP and parked is None and not queued_left:
                # （扣住期間別的回合收尾不算我們的）
                await _emit(run, {"kind": "done", "ok": True, "sid": run.sid, "error": ""})
                return
            waited = now - max(started, busy_ok)
            if not seen_ours and parked is None and not held and waited > PEER_FIRST_WAIT and _busy(run.sid, peer):
                # 沒動靜，但 mod 確認電腦那邊正在跑別的回合（例如一個很久的指令）：這句只是排在後面，不是出問題。
                # 中性地說一次，繼續追到它落地；那一輪結束後還是沒動靜，才輪到下面兩條
                busy_ok = now
                if not busy_said:
                    busy_said = True
                    await _emit(run, {"kind": "note", "text": "電腦那邊正在忙，這句排在後面，它忙完就會處理。"
                                                              "可以先離開，之後回來這個聊天室會看到結果。"})
            elif main_wait:
                pass   # 排在別的回合後面的第一句：上面那套在管（別的回合有沒有輸出過都一樣），不走下面兩條「沒動靜」
            elif not seen_ours and not grew and not held and status == "delivered" and waited > PEER_FIRST_WAIT:
                # 保底：桌面回「已收到」但整段時間紀錄檔一個字都沒多，也沒有 held 回條。不能回「之後回來就會看到結果」。
                # （先前連送五句石沉大海那次，真因是模式類別對不上被扣住，現在走上面 held 那條；這裡留給原因不明的。）
                await _emit(run, {"kind": "done", "ok": False, "sid": run.sid,
                                  "error": "電腦那邊收下了這句，但完全沒有動靜，這句沒有被執行。"
                                           "再送一次；還是不行就到電腦上直接輸入。"})
                return
            elif not seen_ours and parked is None and waited > PEER_FIRST_WAIT:
                await _emit(run, {"kind": "done", "ok": True, "sid": run.sid,
                                  "error": "桌面那邊還沒開始處理（可能在等你核准，或它正忙）。之後回來這個聊天室就會看到結果。"})
                return
            if now - started > PEER_MAX_TAIL:
                await _emit(run, {"kind": "done", "ok": True, "sid": run.sid, "error": ""})
                return
            run.peer_parked = parked is not None   # 給「停止」看：扣住期間按停止＝不再追蹤，不往桌面塞插話
            if run.proc == "stop":
                await _emit(run, {"kind": "done", "ok": True, "sid": run.sid,
                                  "error": "已停止追蹤。被扣住的那句沒有執行，也不會自動重送；它最多 5 分鐘後作廢，"
                                           "作廢前先別重送同一句。" if parked is not None
                                  else "已停止在手機上追蹤（桌面那邊照常繼續）"})
                return
    except Exception as e:
        log.exception("run_peer failed")
        await _emit(run, {"kind": "done", "ok": False, "sid": run.sid,
                          "error": f"直送桌面失敗：{type(e).__name__}: {e}"})
    finally:
        _peer["status"].pop(msg_id, None)
        for mid in (msg_id, *getattr(run, "interrupt_mids", ())):
            _peer["verdict"].pop(mid, None)
            _peer["sent"].pop(mid, None)
        lst = _peer["inflight"].get(run.sid) or []
        if msg_id in lst:
            lst.remove(msg_id)
        if not lst:
            _peer["inflight"].pop(run.sid, None)
        if run.sid and BY_SESSION.get(run.sid) == run.id:
            BY_SESSION.pop(run.sid, None)
        asyncio.get_event_loop().create_task(_gc_run(run.id))
