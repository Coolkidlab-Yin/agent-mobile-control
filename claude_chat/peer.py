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


def observed_all():
    return OBS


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


def _peer_frames(peer, sid, text, priority="next", msg_id=None, hint=True, mode=None):
    """組一則要塞進桌面行程的 user 訊息（auth + user 兩個 frame）。
    priority "now" = 打斷：收件端會 abort 目前的工具／確認框，模型收到 interrupt，這句變成下一輪。"""
    me = "uds:" + _peer["sock"]
    # 收件端的系統規則：跨 session 訊息永遠不算「使用者本人」的授權（防 session 之間互相洗授權）。
    # 所以手機打的字若是在回答一個等待中的決定，桌面那邊不能直接採信——附一行提示，請它改用
    # AskUserQuestion 再問一次；那條走授權元件回填，手機卡片上按的才算本人（見 perm-bridge.js）。
    body = text + "\n\n" + PEER_HINT if PEER_HINT and hint else text
    wrapped = (f'<cross-session-message from="{me}" from-name="{PEER_NAME}" '
               f'from-mode="{mode or _from_mode_for(sid, peer)}">\n{body}\n</cross-session-message>')
    return [
        {"type": "auth", "token": peer["token"]},
        {"msgV": 1, "msg_id": msg_id or str(uuid.uuid4()), "type": "user",
         "message": {"role": "user", "content": wrapped},
         "priority": priority, "from": me},
    ]


async def peer_interrupt(run, text):
    """手機在桌面行程工作中插話：priority now = 先打斷再把這句排進去。"""
    peer = getattr(run, "peer_info", None)
    if not peer:
        raise RuntimeError("這個工作沒有桌面通道")
    mid, mode = str(uuid.uuid4()), _from_mode_for(run.sid, peer)
    _peer["sent"][mid] = (run.sid, _mode_key(run.sid, peer), mode)   # 被扣住的話 run_peer 的迴圈會說；它結束時一起清
    run.interrupt_mids = [*getattr(run, "interrupt_mids", []), mid]
    run.interrupt_n = getattr(run, "interrupt_n", 0) + 1
    await asyncio.to_thread(_pipe_send, peer["sock"], _peer_frames(peer, run.sid, text, "now", mid, mode=mode))
    run.interrupted = True
    run.ended_at_reset = True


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


class CtlError(Exception):
    def __init__(self, status, detail):
        super().__init__(detail)
        self.status, self.detail = status, detail


def ctl_ready(peer):
    """那個桌面行程載到的 mod 認不認票。桌面起的行程只在啟動時讀一次 mod，之後改檔不重載；
    舊 mod 不認票，那封直送會原樣進到對話裡被模型當成一句話回。所以行程要比 mod 檔晚啟動才送。"""
    try:
        return (peer.get("started") or 0) / 1000 > CTL_MOD.stat().st_mtime
    except OSError:
        return False


async def ctl_send(sid, cmds):
    """回 {"results": [...]}（mod 回報了）或 {"pending": True}（mod 領了票，指令排在對話目前這一輪後面）。"""
    peer = live_peer_for(sid)
    if not peer:
        raise CtlError(409, "這個對話現在沒有在電腦上開著")
    if not ctl_ready(peer):
        raise CtlError(409, "這個對話是在這個功能上線前打開的，還不會接這種指令。到電腦上把它關掉重開（或開新對話）就可以。")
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
            return {"results": await asyncio.wait_for(fut, CTL_WAIT)}
        except asyncio.TimeoutError:
            # 「已排隊」只認 mod 親口說它拿到指令了（ack）。只有 claimed＝伺服器把指令交出去了，
            # 但那個回應可能沒到 mod 手上，這時什麼都不會發生，不能跟手機說已排隊。
            if CTL[ticket]["acked"]:
                return {"pending": True}
            raise CtlError(504, "電腦那邊沒有回應，沒有換成。常見於那個對話剛在電腦上打開、還沒講過話："
                                "到電腦上先對它說一句話再試。") from None
    finally:
        CTL.pop(ticket, None)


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


async def run_peer(run, text, peer, path, fallback=None):
    """把訊息直送進桌面開著的那個行程，然後尾讀 jsonl 把它的回覆播到手機。
    pipe 開不起來（登記檔過期、行程剛死）→ 退回原本的 claude -p --resume（fallback=(mode, extra)）。"""
    msg_id = str(uuid.uuid4())
    run.peer_info = peer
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
                                    _peer_frames(peer, run.sid, text, "next", msg_id, mode=sent_mode))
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
                                        _peer_frames(peer, run.sid, text, "next", msg_id, mode=sent_mode))
            except OSError:
                await _emit(run, {"kind": "done", "ok": False, "sid": run.sid,
                                  "error": "要重送時電腦那邊的對話已經關了。這句沒有執行，請再送一次。"})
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
                                  "error": "電腦那邊的權限模式一直在變，這句沒有送進去。再送一次。"})
                return
        log.info("peer send %s -> %s (%s, as %s)", run.sid, status, peer["name"], sent_mode)
        if status not in ("delivered", "unknown", "held"):
            await _emit(run, {"kind": "done", "ok": False, "sid": run.sid,
                              "error": f"桌面那邊拒收（{status}）"})
            return

        # 尾讀 jsonl：看到我們的訊息落地 → 看它回 → end_turn 後安靜一下就算做完
        started = time.time()
        seen_ours = False
        ours_landed = False  # 我們這句真的寫進紀錄檔了（seen_ours 只代表「有人在回」，電腦那邊正忙時別的回合也算）
        grew = False        # 送出後紀錄檔有沒有長過：完全沒長＝桌面收下了卻沒執行
        ended_at = None
        last_change = time.time()
        tool_status = {}
        held_said = False
        parked = None       # 這句被「模式對等」扣住的時刻（等它被放行或作廢）；None＝沒有
        park_n = 0          # 扣住當下本人插話過幾次：之後又插話就不自動重送（免得舊的一句晚幾分鐘才冒出來）
        resent = False
        mm_again = False
        while True:
            await asyncio.sleep(1.0)
            if status == "unknown" and fut.done() and not fut.cancelled():   # 重送之後 mod 才報的「抵達」
                status = fut.result()
                if status == "mismatch":
                    # 作廢後重送的那句又被 mod 擋下（重送用的類別也不對）。它現讀的模式已經記下：再送最後一次。
                    # 不能放著不管——那句已經被吞掉，等下去只會跟本人說「之後回來就會看到結果」
                    if mm_again or not await resend():
                        if mm_again:
                            await _emit(run, {"kind": "done", "ok": False, "sid": run.sid,
                                              "error": "電腦那邊的權限模式一直在變，這句沒有送進去。再送一次。"})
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
                if nl >= 0:
                    offset += nl + 1
                    last_change = time.time()
                for line in chunk[:nl].decode("utf-8", "replace").splitlines() if nl >= 0 else ():
                    rec = _loads(line)
                    if not rec:
                        continue
                    if msg_id in line and not ours_landed:
                        ours_landed, ended_at = True, None   # 這句落地了：在它之前收尾的回合不算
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
                            ended_at = time.time()
                        else:
                            ended_at = None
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
                                      else f"電腦那邊沒有收下這句（{vstat}），沒有執行。"})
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
            for mid in list(getattr(run, "interrupt_mids", ())):   # 插話／停止也可能被扣住：不能靜靜吞掉
                v = _peer["verdict"].pop(mid, None)
                if v and v[0] == "held":
                    run.interrupt_mids.remove(mid)
                    _peer["sent"].pop(mid, None)
                    await _emit(run, {"kind": "note",
                                      "text": "剛才那次插話／停止被電腦那邊扣住了，沒有送進去。"
                                              + ("權限模式對不上，已記下對的，現在再按一次會過。先前那次最多 5 分鐘作廢；"
                                                 "這段時間電腦那邊若切換權限模式，它會再跑一次。"
                                                 if PARITY_MARK in v[1] else "到電腦上那個對話處理。")})
            now = time.time()
            if getattr(run, "ended_at_reset", False):
                # 剛打斷／插話：舊的 end_turn 不算數，等新一輪
                run.ended_at_reset = False
                ended_at = None
                last_change = now
            if ended_at and now - last_change >= PEER_IDLE_GAP and parked is not None \
                    and getattr(run, "interrupt_n", 0) != park_n:
                # 扣住期間本人又送了別的，那一輪已經回完：收工，不佔著聊天室等舊那句作廢
                await _emit(run, {"kind": "done", "ok": True, "sid": run.sid,
                                  "error": "先前被扣住的那句沒有執行，也不會自動重送（最多 5 分鐘後作廢）。"})
                return
            if ended_at and now - last_change >= PEER_IDLE_GAP and parked is None:   # 扣住期間別的回合收尾不算我們的
                await _emit(run, {"kind": "done", "ok": True, "sid": run.sid, "error": ""})
                return
            if not seen_ours and not grew and not held and status == "delivered" and now - started > PEER_FIRST_WAIT:
                # 保底：桌面回「已收到」但整段時間紀錄檔一個字都沒多，也沒有 held 回條。不能回「之後回來就會看到結果」。
                # （先前連送五句石沉大海那次，真因是模式類別對不上被扣住，現在走上面 held 那條；這裡留給原因不明的。）
                await _emit(run, {"kind": "done", "ok": False, "sid": run.sid,
                                  "error": "電腦那邊收下了這句，但完全沒有動靜，這句沒有被執行。"
                                           "再送一次；還是不行就到電腦上直接輸入。"})
                return
            if not seen_ours and parked is None and now - started > PEER_FIRST_WAIT:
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
