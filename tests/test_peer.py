"""直送桌面通道：登記檔清理、判斷桌面行程活著、訊息包裝、狀態回報協定、尾讀回覆到什麼時候算做完、管道壞了退回 claude -p。
named pipe 與 Windows 行程查詢全部換成假的；時間相關的常數縮短，整個檔跑完不到一秒。"""
import asyncio
import json
import os
import time

import pytest
from helpers import dump

from claude_chat import peer as PEER
from claude_chat.runs import BY_SESSION, RUNS, Run

SID = "ffffffff-0000-0000-0000-000000000006"
SOCK = r"\\.\pipe\LOCAL\cc-msg-test"
_real_wait_for = asyncio.wait_for   # 有測試會把 asyncio.wait_for 換成縮短版，測試自己等結果要用原版


async def _fast_wait_for(aw, timeout):
    return await _real_wait_for(aw, min(timeout, 0.05))


def test_sweep_removes_only_dead_claude_chat_registrations(tmp_path, monkeypatch):
    monkeypatch.setattr(PEER, "LIVE_DIR", tmp_path)
    monkeypatch.setattr(PEER, "_pid_alive", lambda pid: pid == 1)
    for pid, entry in ((1, "claude-chat"), (2, "claude-chat"), (3, "cli")):
        (tmp_path / f"{pid}.json").write_text(json.dumps({"pid": pid, "entrypoint": entry}), "utf-8")
        (tmp_path / f"{pid}.abc.key").write_text("{}", "utf-8")
    (tmp_path / "bad.json").write_text("not json", "utf-8")
    PEER._sweep_dead_peers()
    # 1 還活著留著；2 死了連 .key 一起清；3 是別人的（就算 pid 死了）不動；壞掉的檔跳過
    assert sorted(p.name for p in tmp_path.iterdir()) == ["1.abc.key", "1.json", "3.abc.key", "3.json", "bad.json"]


# ---------- 觀測 mod 的回報 ----------

def test_observe_tracks_turns_and_resolves_the_oldest_inflight_receipt(monkeypatch):
    monkeypatch.setattr(PEER, "OBS", {})
    monkeypatch.setitem(PEER._peer, "inflight", {})
    monkeypatch.setitem(PEER._peer, "status", {})
    assert PEER.observe(SID, "turn.start", ts=10.0, turn_id="t1") is False
    o = PEER.observed(SID)
    assert o["executing"] is True and o["turn_id"] == "t1" and o["since"] == 10.0 and o["last_kind"] == "turn.start"
    PEER.observe(SID, "turn.complete", ts=12.0, turn_id="t1", reason="answer")
    o = PEER.observed(SID)
    assert o["executing"] is False and o["reason"] == "answer" and o["last"] == 12.0
    # 沒有直送在等回條：抵達回報只記錄，對不到東西
    assert PEER.observe(SID, "receive") is False
    # 兩筆直送在等：一次抵達只把最早那筆標 delivered，第二筆不動；別的對話的回報不影響這間
    loop = asyncio.new_event_loop()
    f1, f2 = loop.create_future(), loop.create_future()
    PEER._peer["status"].update({"m1": f1, "m2": f2})
    PEER._peer["inflight"][SID] = ["m1", "m2"]
    assert PEER.observe("other-sid", "receive") is False and not f1.done()
    assert PEER.observe(SID, "receive") is True
    assert f1.result() == "delivered" and not f2.done()
    assert PEER.observe(SID, "receive") is True and f2.result() == "delivered"
    loop.close()
    assert set(PEER.observed_all()) == {SID, "other-sid"}


# ---------- 桌面行程活著嗎 ----------

@pytest.fixture
def live(tmp_path, monkeypatch):
    """假的 ~/.claude/sessions：寫登記檔用，行程存活與建立時間都可控。"""
    monkeypatch.setattr(PEER, "LIVE_DIR", tmp_path)
    alive = {4242: "111"}   # pid -> procStart
    monkeypatch.setattr(PEER, "_pid_alive", lambda pid: pid in alive)
    monkeypatch.setattr(PEER, "_proc_start_ft", lambda pid: alive.get(pid, "0"))
    monkeypatch.setitem(PEER._peer, "ok", True)

    def reg(pid, sid=SID, sock=SOCK, proc_start="111", key=True, token="tok", name="desk", started=None):
        d = {"pid": pid, "sessionId": sid, "messagingSocketPath": sock, "procStart": proc_start, "name": name, "cwd": "C:\\w"}
        if started is not None:
            d["startedAt"] = started   # 行程啟動時間（毫秒）；舊版 CLI 的登記檔沒有這欄
        (tmp_path / f"{pid}.json").write_text(json.dumps(d), "utf-8")
        for old in tmp_path.glob(f"{pid}.*.key"):
            old.unlink()
        if key:
            (tmp_path / f"{pid}.deadbeef.key").write_text(json.dumps({"peerToken": token}), "utf-8")
    return {"dir": tmp_path, "alive": alive, "reg": reg}


def test_live_peer_for_matches_session_with_living_process_and_key(live):
    live["reg"](4242)
    assert PEER.live_peer_for(SID) == {"pid": 4242, "sock": SOCK, "token": "tok", "name": "desk", "cwd": "C:\\w",
                                       "started": 0}
    assert PEER.live_peer_for("other-sid") is None


def test_live_peer_for_rejects_dead_reused_own_or_keyless_processes(live):
    live["reg"](4242, proc_start="999")   # pid 被回收再用：登記的建立時間跟現在這隻不同
    assert PEER.live_peer_for(SID) is None
    live["reg"](4242, key=False)
    assert PEER.live_peer_for(SID) is None
    live["reg"](5000)   # 行程已死
    assert PEER.live_peer_for(SID) is None
    live["reg"](os.getpid(), proc_start="x")   # 自己不算
    assert PEER.live_peer_for(SID) is None
    live["reg"](4242, token="")
    assert PEER.live_peer_for(SID) is None
    live["reg"](4242)
    assert PEER.live_peer_for(SID)["pid"] == 4242
    PEER._peer["ok"] = False   # 本伺服器自己沒登記成功 → 一律不直送
    assert PEER.live_peer_for(SID) is None


# ---------- 訊息包裝 ----------

def test_peer_frames_wrap_text_with_hint_and_desktop_mode(monkeypatch):
    monkeypatch.setitem(PEER._peer, "sock", SOCK)
    monkeypatch.setattr(PEER, "MODE_FIX", {})
    monkeypatch.setattr(PEER, "desktop_registry", lambda: {SID: {"pm": "plan"}})
    frames = PEER._peer_frames({"token": "tok"}, SID, "推上去", "now", "m1")
    assert frames[0] == {"type": "auth", "token": "tok"}
    f = frames[1]
    assert f["msg_id"] == "m1" and f["priority"] == "now" and f["from"] == "uds:" + SOCK and f["msgV"] == 1
    body = f["message"]["content"]
    assert body.startswith('<cross-session-message from="uds:' + SOCK + '" from-name="phone" from-mode="prompting">\n推上去\n\n')
    assert PEER.PEER_HINT in body and body.endswith("</cross-session-message>")
    # 收件端只認 bypass／prompting 兩種類別：略過權限 → bypass，其餘模式一律 prompting（auto 也是）
    for pm, want in [("bypassPermissions", "bypass"), ("acceptEdits", "prompting"), ("default", "prompting"),
                     ("auto", "prompting"), ("dontAsk", "prompting")]:
        monkeypatch.setattr(PEER, "desktop_registry", lambda pm=pm: {SID: {"pm": pm}})
        assert f'from-mode="{want}"' in PEER._peer_frames({"token": "t"}, SID, "x")[1]["message"]["content"], pm
    # plan 看這個對話在 App 裡選過略過權限沒有（收件端把「從可略過權限進入的 plan」算 bypass）
    monkeypatch.setattr(PEER, "desktop_registry", lambda: {SID: {"pm": "plan", "bypass_ok": True}})
    assert 'from-mode="bypass"' in PEER._peer_frames({"token": "t"}, SID, "x")[1]["message"]["content"]
    for reg in ({SID: {"pm": ""}}, {SID: {}}):   # 有登記但登錄檔沒寫模式 → 猜 bypass
        monkeypatch.setattr(PEER, "desktop_registry", lambda reg=reg: reg)
        assert 'from-mode="bypass"' in PEER._peer_frames({"token": "t"}, SID, "x")[1]["message"]["content"]
    # 桌面沒登記 → 猜 bypass；msg_id 沒給就自己產
    monkeypatch.setattr(PEER, "desktop_registry", lambda: {})
    f2 = PEER._peer_frames({"token": "t"}, SID, "x")[1]
    assert 'from-mode="bypass"' in f2["message"]["content"] and len(f2["msg_id"]) == 36 and f2["priority"] == "next"


# ---------- pipe 上的狀態回報協定 ----------

class _Transport:
    def __init__(self):
        self.closed = False

    def close(self):
        self.closed = True


def test_peer_protocol_requires_auth_then_resolves_status_futures(monkeypatch):
    monkeypatch.setitem(PEER._peer, "token", "secret")
    monkeypatch.setitem(PEER._peer, "verdict", {})
    monkeypatch.setitem(PEER._peer, "sent", {"m1": (SID, (0, ""), "bypass")})
    bad = PEER._PeerProtocol()
    bad.connection_made(_Transport())
    bad.data_received(b'{"type":"auth","token":"wrong"}\n')
    assert bad.transport.closed and not bad.authed

    async def go():
        fut = asyncio.get_event_loop().create_future()
        PEER._peer["status"]["m1"] = fut
        good = PEER._PeerProtocol()
        good.connection_made(_Transport())
        good.data_received(b'{"type":"auth","tok')   # 半行先到
        assert not good.authed
        good.data_received(b'en":"secret"}\n{"type":"control","action":"peer_message_status",'
                           b'"orig_msg_id":"m1","status":"delivered"}\nnot json\n')
        assert good.authed and not good.transport.closed
        return fut.result()
    try:
        assert asyncio.run(go()) == "delivered"
        assert PEER._peer["verdict"] == {"m1": ("delivered", "")}   # 回條有記下；沒帶原因就是空字串
    finally:
        PEER._peer["status"].clear()


# ---------- run_peer：直送＋尾讀 ----------

@pytest.fixture
def peer_env(tmp_path, monkeypatch):
    monkeypatch.setitem(PEER._peer, "sock", SOCK)
    monkeypatch.setitem(PEER._peer, "verdict", {})
    monkeypatch.setitem(PEER._peer, "sent", {})
    monkeypatch.setitem(PEER._peer, "inflight", {})
    monkeypatch.setattr(PEER, "MODE_FIX", {})
    monkeypatch.setattr(PEER, "MODE_SEEN", {})
    monkeypatch.setattr(PEER, "OBS", {})   # 觀測 mod 的「正在跑」會影響收工判斷：每個測試從沒有回報開始
    monkeypatch.setattr(PEER, "desktop_registry", lambda: {})
    # 電腦那個行程活著（假的 pid 4242）：不釘住的話看的是這台機器上剛好有沒有 4242 這個行程。要測「行程不在了」的自己改
    monkeypatch.setattr(PEER, "_pid_alive", lambda pid: True)
    monkeypatch.setattr(PEER, "PEER_FIRST_WAIT", 0.3)
    monkeypatch.setattr(PEER, "PEER_IDLE_GAP", 0.05)
    real_sleep = asyncio.sleep
    monkeypatch.setattr(asyncio, "sleep", lambda s: real_sleep(min(s, 0.02)))   # 尾讀迴圈每秒一圈 → 20ms

    async def _no_gc(run_id, delay=0):
        RUNS.pop(run_id, None)
    monkeypatch.setattr(PEER, "_gc_run", _no_gc)

    sent = []
    box = {"sent": sent, "pipe_error": None, "status": "delivered", "fallback_calls": []}

    def fake_pipe_send(sock, frames):
        if box["pipe_error"]:
            raise box["pipe_error"]
        sent.append((sock, frames))
    monkeypatch.setattr(PEER, "_pipe_send", fake_pipe_send)

    async def fake_run_claude(run, text, mode, extra=()):
        box["fallback_calls"].append((run.id, text, mode, tuple(extra)))
        await PEER._emit(run, {"kind": "done", "ok": True, "sid": run.sid, "error": ""})
    monkeypatch.setattr(PEER, "run_claude", fake_run_claude)

    path = tmp_path / (SID + ".jsonl")
    path.write_bytes(b"")
    box["path"] = path
    box["peer"] = {"pid": 4242, "sock": SOCK, "token": "tok", "name": "desk", "cwd": "C:\\w", "started": STARTED}
    yield box
    PEER._peer["status"].clear()
    BY_SESSION.clear()
    RUNS.clear()


def mk_run(run_id="p1"):
    run = Run(run_id, "C--w", SID, "C:\\w")
    run.peer = True
    RUNS[run_id] = run
    BY_SESSION[SID] = run_id
    return run


def append(path, *recs):
    with open(path, "ab") as f:
        for r in recs:
            f.write(dump(r).encode("utf-8"))


def assistant_rec(text, stop_reason="end_turn", tokens=1000):
    return {"type": "assistant", "message": {"role": "assistant", "model": "claude-opus-5", "stop_reason": stop_reason,
                                             "content": [{"type": "text", "text": text}],
                                             "usage": {"input_tokens": tokens}}}


async def drive(box, run, text, after_send=None):
    """啟動 run_peer，等它把訊息送出去，回報狀態，然後交給 after_send 往 jsonl 寫桌面的回覆。"""
    task = asyncio.create_task(PEER.run_peer(run, text, box["peer"], box["path"], fallback=("auto", ["--model", "m"])))
    for _ in range(200):
        if box["sent"] or box["fallback_calls"] or task.done():
            break
        await asyncio.sleep(0.01)
    if box["sent"]:
        msg_id = box["sent"][-1][1][1]["msg_id"]
        fut = PEER._peer["status"].get(msg_id)
        if fut and box["status"] is not None:
            fut.set_result(box["status"])
        if after_send:
            await after_send()
    await _real_wait_for(task, 10)
    return run.events


def test_run_peer_delivers_then_tails_reply_until_end_turn(peer_env):
    run = mk_run()
    box = peer_env

    async def desktop_replies():
        append(box["path"],
               {"type": "user", "message": {"role": "user",
                                            "content": "<cross-session-message>\n幫我看一下\n</cross-session-message>"}},
               {"type": "assistant", "message": {"role": "assistant", "stop_reason": "tool_use",
                                                 "content": [{"type": "tool_use", "name": "Read",
                                                              "input": {"file_path": "a.py"}, "id": "t1"}]}},
               {"type": "user", "message": {"role": "user",
                                            "content": [{"type": "tool_result", "tool_use_id": "t1", "is_error": False}]}},
               assistant_rec("看完了"))
    events = asyncio.run(drive(box, run, "幫我看一下", desktop_replies))
    sock, frames = box["sent"][0]
    assert sock == SOCK and frames[0]["token"] == "tok" and "幫我看一下" in frames[1]["message"]["content"]
    assert frames[1]["priority"] == "next" and run.peer_info == box["peer"]
    ks = [e["kind"] for e in events]
    assert ks == ["init", "note", "tool", "tool_ok", "text", "ctx", "done"]
    assert "桌面 App 開著" in events[1]["text"]
    assert events[2]["tool"] == "Read" and events[3] == {"kind": "tool_ok", "tool_use_id": "t1", "ok": True}
    assert events[4]["text"] == "看完了" and events[5]["tokens"] == 1000
    assert events[6] == {"kind": "done", "ok": True, "sid": SID, "error": ""}
    assert SID not in BY_SESSION and "p1" not in RUNS and not PEER._peer["status"]


def test_run_peer_ignores_old_tail_and_half_written_lines(peer_env):
    """只讀送出之後新增的內容；最後沒換行的半行留到下一圈，不會被當成壞掉的紀錄吞掉。"""
    box = peer_env
    append(box["path"], assistant_rec("這是之前的回覆，不能播"))
    run = mk_run()

    async def desktop_replies():
        with open(box["path"], "ab") as f:
            half = dump(assistant_rec("完整的一句")).encode("utf-8")
            f.write(half[:20])
        await asyncio.sleep(0.05)
        with open(box["path"], "ab") as f:
            f.write(half[20:])
    events = asyncio.run(drive(box, run, "x", desktop_replies))
    texts = [e["text"] for e in events if e["kind"] == "text"]
    assert texts == ["完整的一句"] and events[-1]["ok"] is True


def test_run_peer_falls_back_to_claude_p_when_pipe_is_gone(peer_env):
    box = peer_env
    box["pipe_error"] = OSError("pipe not found")
    run = mk_run()
    events = asyncio.run(drive(box, run, "哈囉"))
    assert box["fallback_calls"] == [("p1", "哈囉", "auto", ("--model", "m"))]
    assert run.peer is False and not box["sent"]
    assert [e["kind"] for e in events] == ["init", "done"] and not PEER._peer["status"]
    assert not PEER._peer["inflight"]   # 回條等待名單也要跟著收掉，不然觀測 mod 的抵達回報會對到已結束的直送


def test_run_peer_without_fallback_reports_pipe_error(peer_env):
    box = peer_env
    box["pipe_error"] = OSError("pipe not found")
    run = mk_run()
    asyncio.run(asyncio.wait_for(PEER.run_peer(run, "x", box["peer"], box["path"]), 5))
    assert run.events[-1]["ok"] is False and "直送桌面失敗：OSError" in run.events[-1]["error"]
    assert SID not in BY_SESSION


def test_run_peer_held_message_times_out_with_explanation(peer_env):
    box = peer_env
    box["status"] = "held"
    run = mk_run()
    events = asyncio.run(drive(box, run, "x"))
    assert "扣住等你核准" in events[2]["text"]
    assert [e["kind"] for e in events].count("note") == 2   # 扣住的說明只講一次
    assert events[-1]["ok"] is True and "還沒開始處理" in events[-1]["error"]


PARITY = ("Your message is held for the recipient user's approval before it reaches their Claude session "
          "(permission-mode parity).")
STARTED = 1_794_000_000_000   # 桌面行程的啟動時間（正式環境 live_peer_for 會帶；MODE_FIX 的鍵要用到）


def receipt(msg_id, status="held", reason=PARITY, detail=None):
    """收件端 CLI 自己送回來的回條（走 pipe）。觀測 mod 的「抵達」比它早到，所以這時 future 多半已經是 delivered。
    真的 CLI（2.1.335）的 held 回條不分原因，reason 一律是 PARITY 這句。"""
    proto = PEER._PeerProtocol()
    proto.authed = True
    rec = {"type": "control", "action": "peer_message_status", "status": status, "orig_msg_id": msg_id}
    if reason is not None:
        rec["reason"] = reason
    if detail:
        rec["status_detail"] = detail
    proto._handle(rec)


def last_sent(box):
    return box["sent"][-1][1][1]


async def until(cond, what="條件"):
    for _ in range(600):
        if cond():
            return
        await asyncio.sleep(0.005)
    raise AssertionError("等不到：" + what)


async def stays_open(run, secs):
    """這段時間內這個工作不能結束（asyncio.sleep 在 peer_env 裡被縮短了，所以用時鐘量）。"""
    t0 = time.time()
    await until(lambda: time.time() - t0 > secs or any(e["kind"] == "done" for e in run.events), "時間到")
    assert not any(e["kind"] == "done" for e in run.events), run.events[-1]


def said(run, word):
    return [e["text"] for e in run.events if e["kind"] == "note" and word in e["text"]]


def landed(msg_id):
    """我們那句真的寫進對方的紀錄檔（實際長相：user 紀錄，origin 帶著 msg_id）。"""
    return {"type": "user", "origin": {"kind": "peer", "msg_id": msg_id},
            "message": {"role": "user", "content": "Another Claude session sent a message: ..."}}


def test_mod_reported_mode_decides_the_class_and_beats_the_registry(peer_env, monkeypatch):
    """觀測 mod 從引擎現讀的權限模式比桌面登錄檔準也即時：有它就照它宣告，手機那句才會像在電腦上打字一樣直接進對話。"""
    box = peer_env
    monkeypatch.setattr(PEER, "live_peer_for", lambda sid: box["peer"])
    monkeypatch.setattr(PEER, "desktop_registry", lambda: {SID: {"pm": "bypassPermissions"}})   # 登錄檔落後

    def cls(peer=None):
        return PEER._from_mode_for(SID, peer or box["peer"])
    assert cls() == "bypass"
    assert PEER.observe(SID, "mode", mode="acceptEdits") is False
    assert cls() == "prompting"
    assert PEER.observed(SID) is None   # 只報模式不算回合，不動「執行中」的觀測
    PEER.observe(SID, "turn.start", mode="bypassPermissions", turn_id="t")   # 每筆回報都帶模式
    assert cls() == "bypass" and PEER.observed(SID)["executing"] is True
    # 換了行程（電腦上重開）：舊行程回報的不算，回到登錄檔
    PEER.observe(SID, "mode", mode="acceptEdits")
    assert cls(dict(box["peer"], started=STARTED + 1)) == "bypass" and cls() == "prompting"
    # plan 算哪一類照登錄檔的線索
    PEER.observe(SID, "mode", mode="plan")
    assert cls() == "prompting"
    # plan 時回條記下的修正說了算；模式沒變就留著、一變就作廢
    PEER.MODE_FIX[SID] = (STARTED, "bypassPermissions", "bypass")
    assert cls() == "bypass"
    PEER.observe(SID, "turn.complete", mode="plan")
    assert SID in PEER.MODE_FIX
    PEER.observe(SID, "mode", mode="default")
    assert SID not in PEER.MODE_FIX and cls() == "prompting"
    # mod 現讀到明確的模式時，以它為準，回條記下的修正蓋不過它（那個修正可能是別的原因的扣住誤記的）
    PEER.MODE_FIX[SID] = (STARTED, "bypassPermissions", "bypass")
    assert cls() == "prompting"
    # mod 親眼看到對不上：修正直接丟掉
    PEER.observe(SID, "receive", mode="default", mismatch=True)
    assert SID not in PEER.MODE_FIX
    # 回報沒帶模式（舊版 mod）不會把已知的模式洗掉
    PEER.observe(SID, "turn.start", turn_id="t2")
    assert cls() == "prompting"


def test_run_peer_class_mismatch_caught_by_the_mod_resends_at_once(peer_env, monkeypatch):
    """mod 發現宣告的類別對不上、當場擋下（不留扣住的副本）並回報模式 → 立刻改類別重送；本人看不到任何「扣住」。"""
    box = peer_env
    box["status"] = None
    monkeypatch.setattr(PEER, "live_peer_for", lambda sid: box["peer"])
    run = mk_run()

    async def flow():
        first = last_sent(box)
        assert 'from-mode="bypass"' in first["message"]["content"]
        assert PEER.observe(SID, "receive", mode="acceptEdits", mismatch=True) is True   # mod 憑這個 True 才擋
        await until(lambda: len(box["sent"]) == 2, "重送")
        second = last_sent(box)
        assert 'from-mode="prompting"' in second["message"]["content"] and second["msg_id"] != first["msg_id"]
        assert second["priority"] == "next" and "x" in second["message"]["content"]
        assert PEER.observe(SID, "receive", mode="acceptEdits") is True
        append(box["path"], landed(second["msg_id"]), assistant_rec("有回"))
    events = asyncio.run(drive(box, run, "x", flow))
    assert events[-1] == {"kind": "done", "ok": True, "sid": SID, "error": ""}
    assert len(box["sent"]) == 2 and not said(run, "扣住") and not said(run, "重送")
    assert PEER._peer["verdict"] == {} and PEER._peer["sent"] == {} and PEER._peer["inflight"] == {}
    assert PEER._peer["status"] == {}


def test_run_peer_class_mismatch_twice_gives_up_instead_of_looping(peer_env, monkeypatch):
    box = peer_env
    box["status"] = None
    monkeypatch.setattr(PEER, "live_peer_for", lambda sid: box["peer"])
    run = mk_run()

    async def flow():
        assert PEER.observe(SID, "receive", mode="acceptEdits", mismatch=True)
        await until(lambda: len(box["sent"]) == 2, "重送")
        assert PEER.observe(SID, "receive", mode="bypassPermissions", mismatch=True)
    events = asyncio.run(drive(box, run, "x", flow))
    assert events[-1]["ok"] is False and "一直在變" in events[-1]["error"] and len(box["sent"]) == 2
    assert events[-1]["unrun"] is True   # 確定沒執行：手機把那句標成「電腦那邊沒有執行」


def test_mismatch_report_with_no_send_waiting_asks_the_mod_for_nothing(peer_env, monkeypatch):
    """沒有還在等回條的直送（例如那句是插話）：回 False，mod 就不擋、照常交給引擎。模式照樣記下。"""
    monkeypatch.setattr(PEER, "live_peer_for", lambda sid: peer_env["peer"])
    assert PEER.observe(SID, "receive", mode="acceptEdits", mismatch=True) is False
    assert PEER._from_mode_for(SID, peer_env["peer"]) == "prompting"


def test_run_peer_parity_hold_waits_for_expiry_then_resends_with_the_right_class(peer_env, monkeypatch):
    """實測：收件對話是「接受編輯」、手機宣告 bypass → CLI 把訊息扣住並回 held 回條（mod 的「抵達」先到）。
    被扣住的那句撤不回、之後對方換模式會自己補跑，所以不能叫人重送；要等它作廢（expired）才用對的類別重送一次。"""
    box = peer_env
    monkeypatch.setattr(PEER, "PEER_FIRST_WAIT", 0.2)   # 扣住期間不能被那兩條保底收掉
    run = mk_run()

    async def flow():
        first = last_sent(box)
        assert 'from-mode="bypass"' in first["message"]["content"]
        receipt(first["msg_id"])
        await until(lambda: said(run, "扣住"), "扣住的說明")
        assert PEER.MODE_FIX[SID] == (STARTED, "", "prompting")   # 鍵帶著真的行程啟動時間
        await stays_open(run, 0.5)
        assert len(box["sent"]) == 1, "還沒作廢就重送會跑兩次"
        receipt(first["msg_id"], "expired", "Your held message expired without approval.")
        await until(lambda: len(box["sent"]) == 2, "重送")
        second = last_sent(box)
        assert 'from-mode="prompting"' in second["message"]["content"] and second["msg_id"] != first["msg_id"]
        assert "x" in second["message"]["content"] and second["priority"] == "next"
        append(box["path"], landed(second["msg_id"]), assistant_rec("有回"))
    events = asyncio.run(drive(box, run, "x", flow))
    assert events[-1] == {"kind": "done", "ok": True, "sid": SID, "error": ""}
    assert len(said(run, "不要重送")) == 1 and len(said(run, "重送了")) == 1 and not said(run, "扣住等你核准")
    assert [e["text"] for e in events if e["kind"] == "text"] == ["有回"]
    assert PEER._peer["verdict"] == {} and PEER._peer["sent"] == {} and PEER._peer["inflight"] == {}   # 用完就清
    # 那個對話換了行程（電腦上重開）就不沿用記下的類別
    assert 'from-mode="bypass"' in PEER._peer_frames(dict(box["peer"], started=999), SID, "y")[1]["message"]["content"]


def test_run_peer_parity_hold_learns_the_other_way_too(peer_env, monkeypatch):
    box = peer_env
    monkeypatch.setattr(PEER, "desktop_registry", lambda: {SID: {"pm": "acceptEdits"}})   # 登錄檔落後：其實已是略過權限
    run = mk_run()

    async def flow():
        first = last_sent(box)
        assert 'from-mode="prompting"' in first["message"]["content"]
        receipt(first["msg_id"])
        await until(lambda: said(run, "扣住"), "扣住的說明")
        receipt(first["msg_id"], "expired", "")
        await until(lambda: len(box["sent"]) == 2, "重送")
        assert 'from-mode="bypass"' in last_sent(box)["message"]["content"]
        append(box["path"], landed(last_sent(box)["msg_id"]), assistant_rec("有回"))
    events = asyncio.run(drive(box, run, "x", flow))
    assert events[-1]["ok"] is True
    # 電腦那邊之後又換了模式（登錄檔變了）→ 記下的修正作廢，照登錄檔
    monkeypatch.setattr(PEER, "desktop_registry", lambda: {SID: {"pm": "plan"}})
    assert 'from-mode="prompting"' in PEER._peer_frames(box["peer"], SID, "y")[1]["message"]["content"]


def test_run_peer_parity_hold_released_by_the_desktop_just_plays_the_reply(peer_env, monkeypatch):
    """扣住期間電腦那邊換了模式（或按了同意）→ 那句被放行、回 delivered：照常播回覆，不重送。
    電腦那邊正忙時也一樣：別的回合的輸出與收尾都不算我們這句的。"""
    box = peer_env
    monkeypatch.setattr(PEER, "PEER_FIRST_WAIT", 0.2)
    run = mk_run()

    async def flow():
        mid = last_sent(box)["msg_id"]
        append(box["path"], assistant_rec("別的回合的輸出", stop_reason="tool_use"))
        await until(lambda: any(e["kind"] == "text" for e in run.events), "別的回合的輸出")
        receipt(mid)
        await until(lambda: said(run, "扣住"), "忙碌時也要說被扣住")
        append(box["path"], assistant_rec("別的回合做完"))   # end_turn：不能把我們這個工作收掉
        await stays_open(run, 0.5)
        receipt(mid, "delivered", "")
        append(box["path"], landed(mid), assistant_rec("這句的回覆"))
    events = asyncio.run(drive(box, run, "x", flow))
    assert events[-1] == {"kind": "done", "ok": True, "sid": SID, "error": ""}
    assert len(box["sent"]) == 1 and [e["text"] for e in events if e["kind"] == "text"][-1] == "這句的回覆"
    assert PEER.MODE_FIX[SID][2] == "prompting"   # 類別照樣記下，下一句不會再被扣


def test_run_peer_parity_hold_that_lands_without_a_receipt_is_not_resent(peer_env):
    """放行的回條沒到，但紀錄檔裡出現了帶著我們 msg_id 的紀錄（對方忙碌時是排隊紀錄，不是 user 紀錄）→ 一樣算放行。"""
    box = peer_env
    run = mk_run()

    async def flow():
        mid = last_sent(box)["msg_id"]
        receipt(mid)
        await until(lambda: said(run, "扣住"), "扣住的說明")
        append(box["path"], {"type": "queue-operation", "operation": "enqueue", "origin": {"msg_id": mid}})
        await asyncio.sleep(0.1)
        receipt(mid, "expired", "")   # 就算之後來了一張過期回條也不能重送
        append(box["path"], assistant_rec("有回"))
    events = asyncio.run(drive(box, run, "x", flow))
    assert events[-1]["ok"] is True and len(box["sent"]) == 1


def test_run_peer_parity_hold_is_not_resent_after_the_person_sent_something_else(peer_env):
    """扣住期間本人又從手機送了別的（走插話）→ 那句作廢時不自動重送：晚幾分鐘才冒出一句舊指令比沒送更糟。"""
    box = peer_env
    run = mk_run()

    async def flow():
        mid = last_sent(box)["msg_id"]
        receipt(mid)
        await until(lambda: said(run, "扣住"), "扣住的說明")
        await PEER.peer_interrupt(run, "算了改做別的")
        assert 'from-mode="prompting"' in last_sent(box)["message"]["content"]   # 插話用的是剛記下的類別
        receipt(mid, "expired", "")
        await until(lambda: said(run, "沒有自動重送"), "作廢的說明")
        append(box["path"], assistant_rec("改做別的了"))
    events = asyncio.run(drive(box, run, "x", flow))
    assert len(box["sent"]) == 2 and len(said(run, "沒有自動重送")) == 1
    assert events[-1] == {"kind": "done", "ok": True, "sid": SID, "error": ""}
    assert PEER._peer["verdict"] == {} and PEER._peer["sent"] == {}   # 沒被扣住的插話也要清掉登記


def test_run_peer_parity_hold_released_with_only_a_receipt_counts_as_released(peer_env):
    """放行後只有 delivered 回條、紀錄檔裡認不出我們的 msg_id（格式變了也不能卡住）→ 一樣當放行，照常播回覆收尾。"""
    box = peer_env
    run = mk_run()

    async def flow():
        mid = last_sent(box)["msg_id"]
        receipt(mid)
        await until(lambda: said(run, "扣住"), "扣住的說明")
        receipt(mid, "delivered", "")
        append(box["path"], assistant_rec("這句的回覆"))
    events = asyncio.run(drive(box, run, "x", flow))
    assert events[-1] == {"kind": "done", "ok": True, "sid": SID, "error": ""} and len(box["sent"]) == 1


def test_run_peer_parity_hold_with_no_word_of_its_fate_gives_up_without_resending(peer_env, monkeypatch):
    box = peer_env
    monkeypatch.setattr(PEER, "PEER_HELD_WAIT", 0.3)
    run = mk_run()

    async def flow():
        receipt(last_sent(box)["msg_id"])
    events = asyncio.run(drive(box, run, "x", flow))
    assert events[-1]["ok"] is False and "沒有自動重送" in events[-1]["error"] and len(box["sent"]) == 1
    assert "unrun" not in events[-1]   # 還扣在電腦那邊，之後可能被放行：不算確定沒執行


def test_run_peer_resend_that_is_held_again_stops_there(peer_env):
    box = peer_env
    run = mk_run()

    async def flow():
        receipt(last_sent(box)["msg_id"])
        await until(lambda: said(run, "扣住"), "扣住的說明")
        receipt(last_sent(box)["msg_id"], "expired", "")
        await until(lambda: len(box["sent"]) == 2, "重送")
        receipt(last_sent(box)["msg_id"])
    events = asyncio.run(drive(box, run, "x", flow))
    assert events[-1]["ok"] is False and "又被" in events[-1]["error"] and len(box["sent"]) == 2
    assert "unrun" not in events[-1]


def test_run_peer_resend_fails_cleanly_when_the_desktop_is_gone(peer_env):
    box = peer_env
    run = mk_run()

    async def flow():
        receipt(last_sent(box)["msg_id"])
        await until(lambda: said(run, "扣住"), "扣住的說明")
        box["pipe_error"] = OSError("pipe closed")
        receipt(last_sent(box)["msg_id"], "expired", "")
    events = asyncio.run(drive(box, run, "x", flow))
    assert events[-1]["ok"] is False and "請再送一次" in events[-1]["error"] and not box["fallback_calls"]
    assert events[-1]["unrun"] is True


def test_run_peer_held_receipt_as_the_very_first_status_is_still_a_parity_hold(peer_env, monkeypatch):
    """收件行程沒有觀測 mod（或 mod 的回報比較慢）：第一個狀態就是 CLI 的 held 回條，原因一樣要看得到。"""
    box = peer_env
    box["status"] = None   # drive 不替 mod 報抵達
    monkeypatch.setattr(PEER, "PEER_HELD_WAIT", 0.3)
    run = mk_run()

    async def flow():
        receipt(last_sent(box)["msg_id"])
    events = asyncio.run(drive(box, run, "x", flow))
    assert said(run, "不要重送") and not said(run, "扣住等你核准")
    assert events[-1]["ok"] is False and PEER.MODE_FIX[SID][2] == "prompting"


def test_run_peer_hold_that_is_not_about_class_keeps_waiting_for_approval(peer_env, monkeypatch):
    """宣告的類別跟 mod 現讀的模式一致卻還是被扣住＝那邊的設定要求先核准（CLI 的回條照樣寫 parity）。
    不能翻類別、不能自動重送（重送會被 mod 當成對不上吞掉）；說明一次後繼續等。回條沒帶原因也算這種。"""
    box = peer_env
    monkeypatch.setattr(PEER, "live_peer_for", lambda sid: box["peer"])
    for reason, known in ((PARITY, True), (None, False)):
        box["sent"].clear()
        PEER.MODE_SEEN.clear()
        if known:
            PEER.observe(SID, "mode", mode="bypassPermissions")
        run = mk_run("p-" + str(known))

        async def flow(reason=reason):
            assert 'from-mode="bypass"' in last_sent(peer_env)["message"]["content"]
            receipt(last_sent(peer_env)["msg_id"], reason=reason)
        events = asyncio.run(drive(box, run, "x", flow))
        assert len(said(run, "扣住等你核准")) == 1 and not said(run, "不要重送"), reason
        assert events[-1]["ok"] is True and "還沒開始處理" in events[-1]["error"]
        assert PEER.MODE_FIX == {} and len(box["sent"]) == 1


def test_run_peer_hold_that_is_not_about_class_then_denied_or_expired_says_so(peer_env, monkeypatch):
    box = peer_env
    monkeypatch.setattr(PEER, "PEER_FIRST_WAIT", 60)
    monkeypatch.setattr(PEER, "live_peer_for", lambda sid: box["peer"])
    PEER.observe(SID, "mode", mode="bypassPermissions")
    run = mk_run()

    async def flow():
        mid = last_sent(box)["msg_id"]
        receipt(mid)
        await until(lambda: said(run, "扣住等你核准"), "等核准的說明")
        receipt(mid, "denied", "")
    events = asyncio.run(drive(box, run, "x", flow))
    assert events[-1]["ok"] is False and "拒絕" in events[-1]["error"] and len(box["sent"]) == 1
    assert events[-1]["unrun"] is True


def test_run_peer_refusal_on_the_wire_is_not_mistaken_for_expiry(peer_env):
    """CLI 把「對方不收」寫成 status=expired＋status_detail=refused。只看 status 會當成到期、自動重送。"""
    box = peer_env
    run = mk_run()

    async def flow():
        mid = last_sent(box)["msg_id"]
        receipt(mid)
        await until(lambda: said(run, "扣住"), "扣住的說明")
        receipt(mid, "expired", "", detail="refused")
    events = asyncio.run(drive(box, run, "x", flow))
    assert events[-1]["ok"] is False and "refused" in events[-1]["error"] and events[-1]["unrun"] is True
    assert len(box["sent"]) == 1 and not said(run, "重送了")


def test_run_peer_resend_after_expiry_swallowed_by_the_mod_is_sent_once_more(peer_env, monkeypatch):
    """作廢後重送的那句又被 mod 擋下（這期間那邊換了模式）：那句已經被吞掉，不能放著說「之後回來就會看到」。
    照 mod 現讀的模式再送最後一次；再對不上才放棄。"""
    box = peer_env
    monkeypatch.setattr(PEER, "live_peer_for", lambda sid: box["peer"])
    run = mk_run()

    async def flow():
        receipt(last_sent(box)["msg_id"])                      # 猜 bypass，被扣住（沒有 mod 回報過）
        await until(lambda: said(run, "扣住"), "扣住的說明")
        receipt(last_sent(box)["msg_id"], "expired", "")
        await until(lambda: len(box["sent"]) == 2, "作廢後重送")
        assert 'from-mode="prompting"' in last_sent(box)["message"]["content"]
        assert PEER.observe(SID, "receive", mode="bypassPermissions", mismatch=True) is True   # 這期間換成略過權限了
        await until(lambda: len(box["sent"]) == 3, "再送一次")
        assert 'from-mode="bypass"' in last_sent(box)["message"]["content"]
        PEER.observe(SID, "receive", mode="bypassPermissions")
        append(box["path"], landed(last_sent(box)["msg_id"]), assistant_rec("有回"))
    events = asyncio.run(drive(box, run, "x", flow))
    assert events[-1] == {"kind": "done", "ok": True, "sid": SID, "error": ""} and len(box["sent"]) == 3
    assert PEER.MODE_FIX == {}


def test_run_peer_parity_hold_denied_on_the_desktop_is_never_resent(peer_env):
    """本人在電腦上對扣住的那句按了拒絕：自動重送等於繞過他的決定（重送會用對的類別、直接執行）。只有到期作廢才重送。"""
    box = peer_env
    errors = {}
    for status in ("denied", "refused", "dropped"):
        box["sent"].clear()
        run = mk_run("d-" + status)

        async def flow(status=status, run=run):
            mid = last_sent(peer_env)["msg_id"]
            receipt(mid)
            await until(lambda: said(run, "扣住"), "扣住的說明")
            receipt(mid, status, "")
        events = asyncio.run(drive(box, run, "x", flow))
        assert events[-1]["ok"] is False and len(box["sent"]) == 1 and not said(run, "重送了"), status
        assert events[-1]["unrun"] is True, status
        errors[status] = events[-1]["error"]
    assert "拒絕" in errors["denied"] and "dropped" in errors["dropped"]


def test_run_peer_released_hold_waits_for_its_own_reply_not_an_older_turns_end(peer_env, monkeypatch):
    """扣住期間別的回合收過尾；放行後這句的回覆隔了一會兒才寫進來 → 不能拿舊的收尾記號當這句做完。
    兩種放行都要守：紀錄檔出現我們的 msg_id、或只有 delivered 回條。"""
    monkeypatch.setattr(PEER, "PEER_IDLE_GAP", 0.05)
    box = peer_env
    for how in ("landed", "receipt"):
        box["sent"].clear()
        run = mk_run("r-" + how)

        async def flow(how=how, run=run):
            mid = last_sent(peer_env)["msg_id"]
            receipt(mid)
            await until(lambda: said(run, "扣住"), "扣住的說明")
            append(peer_env["path"], assistant_rec("別的回合做完"))
            await until(lambda: any(e.get("text") == "別的回合做完" for e in run.events), "別的回合")
            await asyncio.sleep(0.2)   # 比 PEER_IDLE_GAP 久：舊的收尾記號早就「到期」了
            if how == "landed":
                append(peer_env["path"], landed(mid))
            else:
                receipt(mid, "delivered", "")
            await stays_open(run, 0.3)   # 回覆還沒來，不能收工
            append(peer_env["path"], assistant_rec("這句的回覆"))
        events = asyncio.run(drive(box, run, "x", flow))
        assert events[-1] == {"kind": "done", "ok": True, "sid": SID, "error": ""}, how
        assert [e["text"] for e in events if e["kind"] == "text"][-1] == "這句的回覆", how


def test_run_peer_short_message_is_not_released_by_someone_elses_words(peer_env):
    """送「繼續」被扣住；扣住期間電腦上有別的訊息剛好含「繼續」→ 不能當成這句落地（之後的作廢、重送都會被吞掉）。"""
    box = peer_env
    run = mk_run()

    async def flow():
        mid = last_sent(box)["msg_id"]
        receipt(mid)
        await until(lambda: said(run, "扣住"), "扣住的說明")
        append(box["path"], {"type": "user", "message": {"role": "user", "content": "先不要繼續改 A，看一下 B"}},
               assistant_rec("好，看 B"))
        await until(lambda: any(e.get("text") == "好，看 B" for e in run.events), "別的回合")
        receipt(mid, "expired", "")
        await until(lambda: len(box["sent"]) == 2, "作廢後照樣重送")
        append(box["path"], landed(last_sent(box)["msg_id"]), assistant_rec("繼續了"))
    events = asyncio.run(drive(box, run, "繼續", flow))
    assert events[-1]["ok"] is True and len(said(run, "重送了")) == 1


def test_run_peer_interjection_during_a_hold_ends_when_its_own_turn_ends(peer_env, monkeypatch):
    """扣住期間本人又送了別的，那一輪回完就收工（講明舊那句不會重送），不佔著聊天室等 5 分鐘。
    沒有觀測 mod 的對話（第一個狀態就是 held）之後舊那句作廢，也不能再冒出「扣住等你核准」。"""
    box = peer_env
    box["status"] = None
    monkeypatch.setattr(PEER, "PEER_IDLE_GAP", 0.05)
    run = mk_run()

    async def flow():
        mid = last_sent(box)["msg_id"]
        receipt(mid)
        await until(lambda: said(run, "扣住"), "扣住的說明")
        await PEER.peer_interrupt(run, "算了改做別的")
        await until(lambda: not run.ended_at_reset, "迴圈消化掉插話的重設旗標")   # 真實情況回覆至少晚幾秒
        append(box["path"], landed(last_sent(box)["msg_id"]), assistant_rec("改做別的了"))
    events = asyncio.run(drive(box, run, "x", flow))
    assert events[-1]["ok"] is True and "不會自動重送" in events[-1]["error"] and len(box["sent"]) == 2
    assert not said(run, "扣住等你核准")


def test_run_peer_original_expiring_after_an_interjection_leaves_no_stale_hold_notice(peer_env):
    box = peer_env
    box["status"] = None   # 沒有觀測 mod：future 的結果就是 held
    run = mk_run()

    async def flow():
        mid = last_sent(box)["msg_id"]
        receipt(mid)
        await until(lambda: said(run, "扣住"), "扣住的說明")
        await PEER.peer_interrupt(run, "算了改做別的")
        receipt(mid, "expired", "")
        await until(lambda: said(run, "沒有自動重送"), "作廢的說明")
        await asyncio.sleep(0.2)
        append(box["path"], assistant_rec("改做別的了"))
    events = asyncio.run(drive(box, run, "x", flow))
    assert not said(run, "扣住等你核准") and events[-1]["ok"] is True and len(box["sent"]) == 2


def test_run_peer_stop_during_a_hold_just_stops_tracking(peer_env):
    """扣住期間按停止：沒有東西可以打斷，不往桌面塞插話；講明那句沒執行、作廢前別重送。"""
    box = peer_env
    run = mk_run()

    async def flow():
        receipt(last_sent(box)["msg_id"])
        await until(lambda: getattr(run, "peer_parked", False), "扣住狀態")
        run.proc = "stop"   # api 的 stop_run 看到 peer_parked 就只做這件事
    events = asyncio.run(drive(box, run, "x", flow))
    assert events[-1]["ok"] is True and "作廢前先別重送" in events[-1]["error"] and len(box["sent"]) == 1


def test_run_peer_message_dropped_on_arrival_fails_with_the_status(peer_env, monkeypatch):
    box = peer_env
    monkeypatch.setattr(PEER, "PEER_FIRST_WAIT", 60)
    run = mk_run()

    async def flow():
        receipt(last_sent(box)["msg_id"], "dropped", "")
    events = asyncio.run(drive(box, run, "x", flow))
    assert events[-1]["ok"] is False and "dropped" in events[-1]["error"] and not said(run, "扣住")


def test_run_peer_plain_delivered_receipt_is_not_a_hold(peer_env):
    """非 held 的回條不能被當成扣住；沒動靜就照舊走「沒有被執行」保底。"""
    box = peer_env
    run = mk_run()

    async def flow():
        receipt(last_sent(box)["msg_id"], "delivered", "")
    events = asyncio.run(drive(box, run, "x", flow))
    assert not said(run, "扣住") and events[-1]["ok"] is False and "沒有被執行" in events[-1]["error"]
    assert "unrun" not in events[-1]   # 電腦那邊收下了，之後可能才動：不算確定


def test_receipts_for_messages_we_are_not_tracking_are_ignored(peer_env):
    """晚到、重複、不認得的回條不能留在記憶體裡，也不能亂改記下的類別。"""
    box = peer_env
    run = mk_run()

    async def flow():
        append(box["path"], assistant_rec("有回"))
    asyncio.run(drive(box, run, "x", flow))
    receipt(last_sent(box)["msg_id"])   # 這個工作已經結束
    receipt("never-sent")
    assert PEER._peer["verdict"] == {} and PEER.MODE_FIX == {}


def test_run_peer_half_written_line_does_not_stall_the_hold_notice(peer_env, monkeypatch):
    """檔尾停在半行（桌面寫到一半）時，held 判斷與結束條件照樣每圈要跑到；以前這圈整個被跳過。"""
    box = peer_env
    monkeypatch.setattr(PEER, "PEER_HELD_WAIT", 0.3)
    run = mk_run()

    async def flow():
        with open(box["path"], "ab") as f:
            f.write(b'{"type":"assis')
        receipt(last_sent(box)["msg_id"])
    events = asyncio.run(drive(box, run, "x", flow))
    assert said(run, "扣住") and events[-1]["ok"] is False and "沒有自動重送" in events[-1]["error"]


def test_peer_interrupt_that_gets_held_is_reported_and_learned(peer_env, monkeypatch):
    """插話／停止被扣住：以前回條直接丟掉、手機照說「已打斷」。現在要在聊天室說一聲，並記下類別讓再按一次會過。"""
    box = peer_env
    monkeypatch.setattr(PEER, "PEER_FIRST_WAIT", 60)
    monkeypatch.setattr(PEER, "desktop_registry", lambda: {SID: {"pm": "plan"}})   # 猜 prompting，其實算 bypass
    run = mk_run()

    async def flow():
        append(box["path"], assistant_rec("做到一半", stop_reason="tool_use"))
        await PEER.peer_interrupt(run, "停")
        frame = last_sent(box)
        assert frame["priority"] == "now" and 'from-mode="prompting"' in frame["message"]["content"]
        receipt(frame["msg_id"])
        await until(lambda: said(run, "插話"), "插話被扣住的說明")
        assert 'from-mode="bypass"' in PEER._peer_frames(box["peer"], SID, "停")[1]["message"]["content"]
        append(box["path"], assistant_rec("做完"))
    events = asyncio.run(drive(box, run, "x", flow))
    assert len(said(run, "插話")) == 1 and "再按一次" in said(run, "插話")[0]
    assert events[-1]["ok"] is True
    assert PEER._peer["verdict"] == {} and PEER._peer["sent"] == {}   # 用完就清


def test_run_peer_rejected_message_fails_immediately(peer_env):
    box = peer_env
    box["status"] = "rejected"
    run = mk_run()
    events = asyncio.run(drive(box, run, "x"))
    assert events[-1] == {"kind": "done", "ok": False, "sid": SID, "error": "桌面那邊拒收（rejected）", "unrun": True}


def test_run_peer_status_unknown_when_desktop_never_reports(peer_env, monkeypatch):
    """桌面沒回狀態（6 秒逾時）也要繼續尾讀，不能卡死。"""
    box = peer_env
    box["status"] = None
    monkeypatch.setattr(asyncio, "wait_for", _fast_wait_for)
    run = mk_run()

    async def desktop_replies():
        append(box["path"], assistant_rec("有回"))
    events = asyncio.run(drive(box, run, "x", desktop_replies))
    assert [e["kind"] for e in events] == ["init", "note", "text", "ctx", "done"] and events[-1]["ok"] is True


def test_run_peer_stop_from_phone_only_stops_tailing(peer_env):
    box = peer_env
    run = mk_run()

    async def stop_it():
        run.proc = "stop"
    events = asyncio.run(drive(box, run, "x", stop_it))
    assert events[-1]["ok"] is True and "已停止在手機上追蹤" in events[-1]["error"]


def test_peer_interrupt_sends_priority_now_and_resets_turn(peer_env):
    box = peer_env
    run = mk_run()
    run.peer_info = box["peer"]
    asyncio.run(PEER.peer_interrupt(run, "停一下"))
    sock, frames = box["sent"][0]
    assert frames[1]["priority"] == "now" and "停一下" in frames[1]["message"]["content"]
    assert run.interrupted is True and run.ended_at_reset is True
    run2 = mk_run("p2")
    with pytest.raises(RuntimeError):
        asyncio.run(PEER.peer_interrupt(run2, "x"))


def test_stop_fallback_sentence_goes_in_without_the_not_authorised_hint(peer_env):
    """保底的「立刻停下」那句：打斷（priority now），而且不附「這句不算本人授權」那段——停下來不需要授權。"""
    box = peer_env
    run = mk_run()
    run.peer_info = box["peer"]
    asyncio.run(PEER.peer_interrupt(run, PEER.PEER_STOP, hint=False))
    frame = box["sent"][0][1][1]
    assert frame["priority"] == "now" and PEER.PEER_STOP in frame["message"]["content"]
    assert PEER.PEER_HINT not in frame["message"]["content"]
    assert not getattr(run, "queued", None)   # 不是排隊的句子，迴圈不用等它落地


def test_run_peer_interrupt_resets_end_turn_so_new_round_is_awaited(peer_env, monkeypatch):
    """插話之後，已經讀到的 end_turn 不算做完：要等新一輪再 end_turn。
    順序刻意跟真實情況一樣：桌面先 end_turn 並被讀到 → 使用者打斷 → 迴圈消化掉重設旗標 → 新一輪才來。"""
    monkeypatch.setattr(PEER, "PEER_IDLE_GAP", 0.3)   # 讀到 end_turn 之後要有時間插旗子，不然先被判做完
    box = peer_env
    run = mk_run()

    async def wait_until(cond):
        for _ in range(300):
            if cond():
                return
            await asyncio.sleep(0.005)
        raise AssertionError("等不到條件")

    async def flow():
        append(box["path"], assistant_rec("第一輪結束"))
        await wait_until(lambda: any(e.get("text") == "第一輪結束" for e in run.events))
        run.ended_at_reset = True   # 等同 peer_interrupt 做的事
        await wait_until(lambda: run.ended_at_reset is False)   # 迴圈消化了旗標
        await asyncio.sleep(0.4)
        assert not any(e["kind"] == "done" for e in run.events), "打斷後不該用舊的 end_turn 收尾"
        append(box["path"], assistant_rec("第二輪結束"))
    events = asyncio.run(drive(box, run, "x", flow))
    assert [e["text"] for e in events if e["kind"] == "text"] == ["第一輪結束", "第二輪結束"]
    assert events[-1]["ok"] is True


def test_sweep_and_register_roundtrip_unregister(tmp_path, monkeypatch):
    """登記＋取消登記：檔案配對產生、取消後清掉；別人的檔不動。"""
    monkeypatch.setattr(PEER, "LIVE_DIR", tmp_path)
    monkeypatch.setattr(PEER, "_pid_alive", lambda pid: True)
    monkeypatch.setattr(PEER, "_proc_start_ft", lambda pid: "777")
    monkeypatch.setattr(PEER, "sys", type("S", (), {"platform": "win32"}))
    (tmp_path / "9.json").write_text(json.dumps({"pid": 9, "entrypoint": "cli"}), "utf-8")
    saved = dict(PEER._peer)
    try:
        assert PEER._peer_register() is True
        pid = os.getpid()
        reg = json.loads((tmp_path / f"{pid}.json").read_text("utf-8"))
        assert reg["entrypoint"] == "claude-chat" and reg["name"] == "phone" and reg["procStart"] == "777"
        assert reg["messagingSocketPath"] == PEER._peer["sock"]
        keys = list(tmp_path.glob(f"{pid}.*.key"))
        assert len(keys) == 1 and json.loads(keys[0].read_text("utf-8"))["peerToken"] == PEER._peer["token"]
        PEER._peer_unregister()
        assert sorted(p.name for p in tmp_path.iterdir()) == ["9.json"]
    finally:
        PEER._peer.clear()
        PEER._peer.update(saved)


def test_run_peer_delivered_but_desktop_never_writes_anything_reports_not_executed(peer_env):
    """桌面回「已收到」卻完全沒執行、也沒有 held 回條（紀錄檔一個字都沒多）：保底。
    不能說「之後回來就會看到結果」——要明講這句沒被執行、該怎麼辦；原因不明就不亂猜原因。"""
    box = peer_env
    run = mk_run()
    events = asyncio.run(drive(box, run, "x"))
    assert events[-1]["kind"] == "done" and events[-1]["ok"] is False
    assert "沒有被執行" in events[-1]["error"] and "之後回來" not in events[-1]["error"]
    assert "還沒講過話" not in events[-1]["error"]   # 當時猜的原因是錯的（真因是模式對不上被扣住）


def test_run_peer_delivered_while_desktop_is_busy_keeps_the_come_back_later_note(peer_env):
    """桌面正忙（紀錄檔一直在長，只是還沒輪到這句）＝真的晚點會做，照舊說明，不算失敗。"""
    box = peer_env
    run = mk_run()

    async def desktop_keeps_working():
        append(box["path"], {"type": "user", "message": {"role": "user", "content": [
            {"type": "tool_result", "tool_use_id": "t1", "content": "ok"}]}})
    events = asyncio.run(drive(box, run, "x", desktop_keeps_working))
    assert events[-1]["ok"] is True and "還沒開始處理" in events[-1]["error"]


# ---------- 手機改桌面對話的模型／思考力度（控制票） ----------

@pytest.fixture
def ctl_env(live, tmp_path, monkeypatch):
    """桌面行程活著而且比 mod 檔晚啟動；pipe 換成假的，記下送出去的訊框。"""
    mod = tmp_path / "register.ts"
    mod.write_text("x", "utf-8")
    os.utime(mod, (1000, 1000))                 # mod 檔在第 1000 秒改的
    monkeypatch.setattr(PEER, "CTL_MOD", mod)
    monkeypatch.setattr(PEER, "CTL_WAIT", 0.2)
    monkeypatch.setitem(PEER._peer, "sock", SOCK)
    monkeypatch.setattr(PEER, "desktop_registry", lambda: {})
    sent = []
    monkeypatch.setattr(PEER, "_pipe_send", lambda sock, frames: sent.append((sock, frames)))
    live["reg"](4242, started=2_000_000)        # 行程在第 2000 秒啟動（登記檔記毫秒）
    yield {"sent": sent, "live": live}
    PEER.CTL.clear()


async def _ticket_of(sent):
    """等票號那封直送送出去，回票號。"""
    import re
    for _ in range(200):
        if sent:
            break
        await asyncio.sleep(0.005)
    body = sent[-1][1][1]["message"]["content"]
    # 包裝裡整段只有票號標籤（不附給模型看的提示）：mod 就是憑「整段只有這個」認票號訊息的
    m = re.fullmatch(r'<cross-session-message [^>]*from-name="phone"[^>]*>\n<cc-control id="([0-9a-f]{32})"/>\n'
                     r'</cross-session-message>', body)
    return m.group(1)


def test_ctl_send_hands_the_commands_only_to_the_right_session_once_and_returns_the_mods_report(ctl_env):
    cmds = [["model", "claude-opus-5-5"], ["effort", "high"]]

    async def go():
        task = asyncio.create_task(PEER.ctl_send(SID, cmds))
        ticket = await _ticket_of(ctl_env["sent"])
        assert ctl_env["sent"][-1][0] == SOCK
        assert PEER.ctl_result(ticket, SID, [{"x": 1}]) is False          # 還沒領票就回報：不收
        assert PEER.ctl_claim(ticket, "other-sid") is None                # 別的對話拿到票號也領不到
        assert PEER.ctl_claim("0" * 32, SID) is None                      # 亂猜票號
        assert PEER.ctl_claim(ticket, SID) == cmds
        assert PEER.ctl_claim(ticket, SID) is None                        # 一張票只領一次
        assert PEER.ctl_result(ticket, "other-sid", []) is False
        report = [{"command": "model", "text": "Set model to `Opus 5.5` for this session only"}]
        assert PEER.ctl_result(ticket, SID, report) is True
        assert await task == {"results": report}
        assert PEER.ctl_claim(ticket, SID) is None and not PEER.CTL        # 用完就沒了
    asyncio.run(go())


def test_ctl_send_refuses_when_desktop_is_not_open_or_its_mod_predates_the_feature(ctl_env, tmp_path, monkeypatch):
    with pytest.raises(PEER.CtlError) as e:
        asyncio.run(PEER.ctl_send("not-open-sid", [["effort", "low"]]))
    assert e.value.status == 409 and "沒有在電腦上開著" in e.value.detail
    # 行程比 mod 檔早啟動＝載到的是舊 mod：票號那封會原樣進到對話裡被模型當成一句話，所以不能送
    ctl_env["live"]["reg"](4242, started=999_000)
    with pytest.raises(PEER.CtlError) as e:
        asyncio.run(PEER.ctl_send(SID, [["effort", "low"]]))
    assert e.value.status == 409 and e.value.detail == "這個對話是在小外掛更新前打開的，把它關掉重開就可以。"
    ctl_env["live"]["reg"](4242)                 # 登記檔沒有啟動時間：無從判斷，一樣不送
    with pytest.raises(PEER.CtlError):
        asyncio.run(PEER.ctl_send(SID, [["effort", "low"]]))
    ctl_env["live"]["reg"](4242, started=2_000_000)
    monkeypatch.setattr(PEER, "CTL_MOD", tmp_path / "gone.ts")     # mod 檔不見了：不能當成「可以送」
    assert PEER.ctl_ready({"started": 2_000_000}) is False
    with pytest.raises(PEER.CtlError) as e:
        asyncio.run(PEER.ctl_send(SID, [["effort", "low"]]))
    assert e.value.status == 409
    assert ctl_env["sent"] == [] and not PEER.CTL


def test_ctl_send_without_any_answer_fails_and_only_an_acknowledged_ticket_counts_as_queued(ctl_env):
    async def nobody():
        with pytest.raises(PEER.CtlError) as e:
            await PEER.ctl_send(SID, [["effort", "low"]])
        assert e.value.status == 504 and "沒有回應" in e.value.detail and not PEER.CTL
    asyncio.run(nobody())

    async def claimed_then_slow():
        ctl_env["sent"].clear()
        task = asyncio.create_task(PEER.ctl_send(SID, [["effort", "low"]]))
        ticket = await _ticket_of(ctl_env["sent"])
        assert PEER.ctl_claim(ticket, SID)
        assert PEER.ctl_result(ticket, SID, [], ack=True) is True         # mod：指令拿到了，開始跑
        assert await task == {"pending": True}                            # 對話正忙：指令排在這一輪後面
        assert PEER.ctl_result(ticket, SID, []) is False                  # 晚到的回報沒有人等了，不收也不炸
    asyncio.run(claimed_then_slow())

    async def claimed_but_the_mod_never_got_the_commands():
        ctl_env["sent"].clear()
        task = asyncio.create_task(PEER.ctl_send(SID, [["effort", "low"]]))
        ticket = await _ticket_of(ctl_env["sent"])
        assert PEER.ctl_claim(ticket, SID)                                # 伺服器交出去了，但回應沒到 mod 手上
        with pytest.raises(PEER.CtlError) as e:                           # 什麼都不會發生：不能說已排隊
            await task
        assert e.value.status == 504
    asyncio.run(claimed_but_the_mod_never_got_the_commands())

    async def ack_then_result():
        ctl_env["sent"].clear()
        task = asyncio.create_task(PEER.ctl_send(SID, [["effort", "low"]]))
        ticket = await _ticket_of(ctl_env["sent"])
        assert PEER.ctl_claim(ticket, SID)
        assert PEER.ctl_result(ticket, SID, [], ack=True) is True         # ack 不算結果，還要繼續等
        assert not task.done()
        assert PEER.ctl_result(ticket, SID, [{"command": "effort", "text": "Set effort level to low"}]) is True
        assert (await task)["results"][0]["text"] == "Set effort level to low"
    asyncio.run(ack_then_result())


def test_ctl_send_reports_a_dead_pipe(ctl_env, monkeypatch):
    def boom(sock, frames):
        raise OSError("pipe gone")
    monkeypatch.setattr(PEER, "_pipe_send", boom)
    with pytest.raises(PEER.CtlError) as e:
        asyncio.run(PEER.ctl_send(SID, [["effort", "low"]]))
    assert e.value.status == 502 and not PEER.CTL


# ---------- 追蹤中再送一句：排隊（priority next），追到落地或明確失敗 ----------
# 用獨立行程看到的實況（CLI 2.1.335）：對話正忙時送 priority next 的直送，紀錄檔先多一筆
# queue-operation enqueue（不帶 msg_id）；之後兩種下場——工具之間被送進同一輪（attachment queued_command，
# origin 帶 msg_id），或那一輪結束／被中止後開新的一輪（user 紀錄，origin 帶 msg_id）。

@pytest.fixture
def busy_mod(peer_env, monkeypatch):
    """那個對話裡有新版觀測 mod、行程活著：它說的「正在跑／沒在跑」信得過。"""
    monkeypatch.setattr(PEER, "_pid_alive", lambda pid: True)
    monkeypatch.setattr(PEER, "ctl_ready", lambda peer: True)
    monkeypatch.setattr(PEER, "live_peer_for", lambda sid: peer_env["peer"])
    return peer_env


def queued_cmd(msg_id):
    return {"type": "attachment", "attachment": {"type": "queued_command", "commandMode": "prompt",
                                                 "prompt": "<cross-session-message ...>",
                                                 "origin": {"kind": "peer", "msg_id": msg_id}}}


def queued_events(run, main=False):
    return [(e["mid"], e["state"]) for e in run.events if e["kind"] == "queued" and (main or e["mid"] != "main")]


def test_queued_send_is_priority_next_and_the_run_follows_it_until_it_lands_and_is_answered(peer_env, monkeypatch):
    box = peer_env
    monkeypatch.setattr(PEER, "PEER_FIRST_WAIT", 60)
    for how in ("next-turn", "mid-turn"):
        box["sent"].clear()
        run = mk_run("q-" + how)

        async def flow(how=how, run=run):
            first = last_sent(peer_env)["msg_id"]
            append(peer_env["path"], landed(first), assistant_rec("做第一句", stop_reason="tool_use"))
            await until(lambda: any(e.get("text") == "做第一句" for e in run.events), "第一句的輸出")
            mid = await PEER.peer_interrupt(run, "第二句", "next")
            frame = last_sent(peer_env)
            assert frame["msg_id"] == mid and frame["priority"] == "next"
            assert "第二句" in frame["message"]["content"] and PEER.PEER_HINT in frame["message"]["content"]
            assert getattr(run, "interrupted", False) is False   # 排隊不是打斷
            if how == "next-turn":
                append(peer_env["path"], assistant_rec("第一句做完"))   # end_turn：第二句還沒輪到，不能收工
                await stays_open(run, 0.4)
                assert queued_events(run) == []
                append(peer_env["path"], landed(mid))
            else:
                append(peer_env["path"], queued_cmd(mid))              # 工具之間被送進同一輪
            await until(lambda: queued_events(run) == [(mid, "landed")], "第二句落地")
            await stays_open(run, 0.3)                                  # 落地了但還沒回完
            append(peer_env["path"], assistant_rec("兩句都做完"))
        events = asyncio.run(drive(box, run, "第一句", flow))
        assert events[-1] == {"kind": "done", "ok": True, "sid": SID, "error": ""}, how
        assert [s for _, s in queued_events(run)] == ["landed"], how
        assert PEER._peer["verdict"] == {} and PEER._peer["sent"] == {}, how


def test_run_peer_says_when_its_own_sentence_lands(peer_env):
    """第一句自己也報落地（mid 固定叫 main）：電腦那邊正忙時送的第一句，手機同樣先顯示成排隊中。"""
    box = peer_env
    run = mk_run()

    async def flow():
        append(box["path"], assistant_rec("別的回合的輸出", stop_reason="tool_use"))
        await until(lambda: any(e["kind"] == "text" for e in run.events), "別的回合的輸出")
        assert queued_events(run, main=True) == []
        append(box["path"], queued_cmd(last_sent(box)["msg_id"]), assistant_rec("輪到了"))
    events = asyncio.run(drive(box, run, "x", flow))
    assert queued_events(run, main=True) == [("main", "landed")] and events[-1]["ok"] is True


def test_queued_send_that_gets_held_is_said_out_loud_learned_and_not_waited_for(peer_env, monkeypatch):
    """排隊的那句被扣住：沿用插話那套（記下對的類別、講明白），而且不佔著這個工作等它。"""
    box = peer_env
    monkeypatch.setattr(PEER, "PEER_FIRST_WAIT", 60)
    monkeypatch.setattr(PEER, "desktop_registry", lambda: {SID: {"pm": "plan"}})   # 猜 prompting，其實算 bypass
    run = mk_run()

    async def flow():
        append(box["path"], assistant_rec("做到一半", stop_reason="tool_use"))
        mid = await PEER.peer_interrupt(run, "第二句", "next")
        assert 'from-mode="prompting"' in last_sent(box)["message"]["content"]
        receipt(mid)
        await until(lambda: queued_events(run) == [(mid, "held")], "排隊那句被扣住")
        assert 'from-mode="bypass"' in PEER._peer_frames(box["peer"], SID, "x")[1]["message"]["content"]
        append(box["path"], assistant_rec("做完"))
    events = asyncio.run(drive(box, run, "x", flow))
    assert events[-1] == {"kind": "done", "ok": True, "sid": SID, "error": ""}
    held = [e for e in events if e["kind"] == "queued"]
    assert len(held) == 1 and "扣住" in held[0]["text"] and "再送一次" in held[0]["text"]
    assert "unrun" not in held[0]   # 扣住的之後可能被放行：不算確定沒執行
    assert not said(run, "插話")   # 不是插話，不能用插話那句話講
    assert PEER._peer["verdict"] == {} and PEER._peer["sent"] == {}


def test_queued_send_the_desktop_would_not_take_fails_explicitly(peer_env, monkeypatch):
    box = peer_env
    monkeypatch.setattr(PEER, "PEER_FIRST_WAIT", 60)
    run = mk_run()

    async def flow():
        append(box["path"], assistant_rec("做到一半", stop_reason="tool_use"))
        mid = await PEER.peer_interrupt(run, "第二句", "next")
        receipt(mid, "dropped", "")
        await until(lambda: queued_events(run) == [(mid, "failed")], "排隊那句明確失敗")
        append(box["path"], assistant_rec("做完"))
    events = asyncio.run(drive(box, run, "x", flow))
    failed = [e for e in events if e["kind"] == "queued"][0]
    assert "dropped" in failed["text"] and "沒有執行" in failed["text"]
    assert failed["unrun"] is True   # 電腦那邊明說不收：確定沒執行，手機那句不再等紀錄認領
    assert events[-1] == {"kind": "done", "ok": True, "sid": SID, "error": ""}


def test_queued_send_waits_while_the_mod_says_busy_and_fails_once_the_desktop_went_idle_without_taking_it(busy_mod, monkeypatch):
    """電腦那邊確認正在跑一輪 → 排隊是正常的，等多久都不算失敗。那一輪結束了卻一直沒輪到這句 → 明確失敗，不能無聲消失。"""
    box = busy_mod
    run = mk_run()

    async def flow():
        PEER.observe(SID, "turn.start", turn_id="t1")
        append(box["path"], assistant_rec("做到一半", stop_reason="tool_use"))
        mid = await PEER.peer_interrupt(run, "第二句", "next")
        await stays_open(run, 1.0)                      # PEER_FIRST_WAIT（0.3）的好幾倍
        assert queued_events(run) == []
        PEER.observe(SID, "turn.complete", turn_id="t1", reason="answer")
        append(box["path"], assistant_rec("做完"))
        await until(lambda: queued_events(run) == [(mid, "failed")], "明確失敗")
    events = asyncio.run(drive(box, run, "x", flow))
    failed = [e for e in events if e["kind"] == "queued"][0]
    assert "沒有被處理" in failed["text"] and "再送一次" in failed["text"]
    assert "unrun" not in failed   # 只是紀錄裡找不到：不確定，之後出現了手機照樣認領
    assert events[-1] == {"kind": "done", "ok": True, "sid": SID, "error": ""}


def test_queued_send_with_no_word_from_a_mod_gets_a_neutral_come_back_later(peer_env):
    """那個對話沒有（新版）觀測 mod：分不出「正忙」還是「沒收到」，不亂說失敗（重送可能跑兩次），講明之後回來看。"""
    box = peer_env
    run = mk_run()

    async def flow():
        append(box["path"], assistant_rec("做到一半", stop_reason="tool_use"))
        mid = await PEER.peer_interrupt(run, "第二句", "next")
        await until(lambda: queued_events(run) == [(mid, "unknown")], "中性的說明")
        append(box["path"], assistant_rec("做完"))
    events = asyncio.run(drive(box, run, "x", flow))
    note = [e for e in events if e["kind"] == "queued"][0]
    assert "之後回來" in note["text"] and "先別重送" in note["text"]
    assert events[-1] == {"kind": "done", "ok": True, "sid": SID, "error": ""}


def test_mod_word_is_only_trusted_from_the_same_living_process_running_the_new_mod(busy_mod, monkeypatch):
    peer = busy_mod["peer"]
    assert PEER._busy(SID, peer) is None                       # 沒回報過
    PEER.observe(SID, "receive")
    assert PEER._busy(SID, peer) is None                       # 只報過「手機那句抵達」（伺服器在一輪中途重啟）：不知道在不在跑
    PEER.observe(SID, "turn.start", turn_id="t1")
    assert PEER._busy(SID, peer) is True
    PEER.observe(SID, "turn.complete", turn_id="t1")
    assert PEER._busy(SID, peer) is False
    monkeypatch.setattr(PEER, "ctl_ready", lambda peer: False)  # 舊版 mod 會把子代理做完報成整個對話停了
    assert PEER._busy(SID, peer) is None
    PEER.observe(SID, "turn.start", turn_id="t2")
    assert PEER._busy(SID, peer) is True                        # 它說「正在跑」還是可信
    assert PEER._busy(SID, dict(peer, started=(time.time() + 60) * 1000)) is None   # 那是上一個行程報的
    monkeypatch.setattr(PEER, "_pid_alive", lambda pid: False)
    assert PEER._busy(SID, peer) is None                        # 行程已經不在


def test_queued_send_that_cannot_reach_the_pipe_raises_and_is_not_waited_for(peer_env):
    box = peer_env
    run = mk_run()
    run.peer_info = box["peer"]
    box["pipe_error"] = OSError("pipe closed")
    with pytest.raises(OSError):
        asyncio.run(PEER.peer_interrupt(run, "第二句", "next"))
    assert not getattr(run, "queued", None) and PEER._peer["sent"] == {} and run.interrupt_mids == []


# ---------- 收下後沒動靜：電腦那邊確認正忙就不是出問題 ----------

def test_run_peer_silence_after_delivery_is_not_a_failure_while_the_mod_says_the_desktop_is_busy(busy_mod):
    """電腦那邊正在跑一個很久的指令（紀錄檔 90 秒沒長）：這句只是排在後面。中性地說一次、繼續追到它落地。"""
    box = busy_mod
    run = mk_run()

    async def flow():
        PEER.observe(SID, "turn.start", turn_id="t1")
        await until(lambda: said(run, "正在忙"), "中性提示")
        await stays_open(run, 1.0)
        assert len(said(run, "正在忙")) == 1
        append(box["path"], landed(last_sent(box)["msg_id"]), assistant_rec("輪到了"))
    events = asyncio.run(drive(box, run, "x", flow))
    assert events[-1] == {"kind": "done", "ok": True, "sid": SID, "error": ""}


def test_run_peer_silence_after_the_busy_turn_ended_still_fails_as_before(busy_mod):
    box = busy_mod
    run = mk_run()

    async def flow():
        PEER.observe(SID, "turn.start", turn_id="t1")
        await until(lambda: said(run, "正在忙"), "中性提示")
        PEER.observe(SID, "turn.complete", turn_id="t1", reason="answer")
    events = asyncio.run(drive(box, run, "x", flow))
    assert events[-1]["ok"] is False and "沒有被執行" in events[-1]["error"]


def test_run_peer_silence_with_a_stale_busy_report_still_fails_as_before(busy_mod, monkeypatch):
    """「正在跑」是上一個行程報的（電腦上重開過）或那個行程已經不在：不能信，照舊當成沒被執行。"""
    box = busy_mod
    monkeypatch.setattr(PEER, "_pid_alive", lambda pid: False)
    run = mk_run()

    async def flow():
        PEER.observe(SID, "turn.start", turn_id="t1")
    events = asyncio.run(drive(box, run, "x", flow))
    assert events[-1]["ok"] is False and "沒有被執行" in events[-1]["error"] and not said(run, "正在忙")


def test_run_peer_held_for_approval_is_not_kept_open_by_a_busy_desktop(busy_mod):
    """被扣住等核准的那套不變：電腦那邊正忙也一樣說明一次、時間到照舊收工。"""
    box = busy_mod
    PEER.observe(SID, "mode", mode="bypassPermissions")
    run = mk_run()

    async def flow():
        PEER.observe(SID, "turn.start", turn_id="t1")
        receipt(last_sent(box)["msg_id"])
    events = asyncio.run(drive(box, run, "x", flow))
    assert len(said(run, "扣住等你核准")) == 1 and not said(run, "正在忙")
    assert events[-1]["ok"] is True and "還沒開始處理" in events[-1]["error"]


# ---------- 停止＝停止票（mod 中止那一輪，等同本人按 Esc） ----------

def test_stop_send_opens_a_stop_ticket_and_reports_what_the_mod_did(ctl_env, monkeypatch):
    monkeypatch.setattr(PEER, "STOP_WAIT", 0.2)
    monkeypatch.setattr(PEER, "MODE_SEEN", {})
    PEER.observe(SID, "mode", mode="default")   # 這個行程的 mod 回報過：伺服器才敢對它開票

    async def go(answer, ack=True):
        ctl_env["sent"].clear()
        task = asyncio.create_task(PEER.stop_send(SID))
        ticket = await _ticket_of(ctl_env["sent"])
        assert PEER.ctl_claim(ticket, SID) == [["stop", ""]]
        assert PEER.ctl_claim(ticket, SID) is None            # 一張票只領一次
        if ack:
            PEER.ctl_result(ticket, SID, [], ack=True)
        if answer is not None:
            PEER.ctl_result(ticket, SID, answer)
        return await task
    assert asyncio.run(go([{"command": "stop", "args": "", "text": "aborted"}])) == "aborted"
    assert asyncio.run(go([{"command": "stop", "args": "", "text": "idle"}])) == "idle"
    # mod 明說沒停成（引擎不肯、它不認 stop）或回報看不懂：都不算停了，交給保底
    assert asyncio.run(go([{"command": "stop", "args": "", "error": "mod 不代跑這個指令"}])) is None
    assert asyncio.run(go([{"command": "stop", "args": "", "text": "aborted", "error": "x"}])) is None
    assert asyncio.run(go([{"command": "model", "text": "Set model to x"}])) is None
    assert asyncio.run(go([])) is None
    # 領了票卻沒回報結果：可能停了也可能沒有。不能再走保底（會變成兩條都做）
    assert asyncio.run(go(None)) == "unsure"
    assert asyncio.run(go(None, ack=False)) == "unsure"
    assert not PEER.CTL


def test_stop_wait_covers_ticket_delivery_plus_the_mods_wait_for_the_running_command():
    """等停止票回報的秒數要蓋得住兩段：票送到 mod 手上（獨立行程實測 1.4～4.7 秒），加上 mod 先把正在跑的
    指令停掉、最多等它收掉的時間（register.ts 的 CUT_WAIT）。等得比這短，指令難停時 mod 明明會停成，
    手機卻先看到「不確定停了沒」。"""
    import re
    cut_wait = int(re.search(r"const CUT_WAIT = (\d+)", PEER.CTL_MOD.read_text("utf-8")).group(1))
    assert PEER.STOP_WAIT * 1000 >= 5000 + cut_wait + 500


def test_stop_send_with_no_mod_to_take_the_ticket_returns_none_so_the_caller_falls_back(ctl_env, monkeypatch):
    monkeypatch.setattr(PEER, "STOP_WAIT", 0.2)
    assert asyncio.run(PEER.stop_send("not-open-sid")) is None
    ctl_env["live"]["reg"](4242, started=999_000)    # 行程比 mod 檔舊：票會原樣漏進對話，所以不送
    assert asyncio.run(PEER.stop_send(SID)) is None
    assert ctl_env["sent"] == []
    ctl_env["live"]["reg"](4242, started=2_000_000)
    monkeypatch.setattr(PEER, "MODE_SEEN", {})
    PEER.observe(SID, "mode", mode="default")         # mod 回報過，這次卻沒來領（例如領票的請求逾時）
    assert asyncio.run(PEER.stop_send(SID)) is None   # 票送了，但沒有 mod 來領
    assert len(ctl_env["sent"]) == 1 and not PEER.CTL

    def boom(sock, frames):
        raise OSError("pipe gone")
    monkeypatch.setattr(PEER, "_pipe_send", boom)
    assert asyncio.run(PEER.stop_send(SID)) is None


def test_run_peer_ends_once_a_stop_ticket_aborted_the_turn(peer_env, monkeypatch):
    """停止票中止那一輪不會在紀錄檔留下收尾記號（實測）：靠 stop_aborted 收工，不然會一路追到 45 分鐘上限。"""
    box = peer_env
    monkeypatch.setattr(PEER, "PEER_FIRST_WAIT", 60)
    run = mk_run()

    async def flow():
        append(box["path"], landed(last_sent(box)["msg_id"]), assistant_rec("做到一半", stop_reason="tool_use"))
        await until(lambda: any(e.get("text") == "做到一半" for e in run.events), "輸出")
        await stays_open(run, 0.3)
        run.stop_aborted = True   # api 的 stop_run 在 mod 回報 aborted 之後做的事
    events = asyncio.run(drive(box, run, "x", flow))
    assert events[-1] == {"kind": "done", "ok": True, "sid": SID, "error": ""}


def test_run_peer_ends_after_a_stop_even_if_the_mods_turn_end_report_is_still_on_its_way(busy_mod, monkeypatch):
    """停止票的結果先到、那一輪的結束回報晚一步：伺服器還以為被中止的那一輪在跑。不能因此當成「排隊的句子接著開跑了」而一直等。"""
    box = busy_mod
    monkeypatch.setattr(PEER, "PEER_FIRST_WAIT", 60)
    run = mk_run()

    async def flow():
        PEER.observe(SID, "turn.start", turn_id="t1")
        append(box["path"], landed(last_sent(box)["msg_id"]), assistant_rec("做到一半", stop_reason="tool_use"))
        await until(lambda: any(e.get("text") == "做到一半" for e in run.events), "輸出")
        run.stop_aborted = "t1"   # 被中止的就是 mod 報過的那一輪
    events = asyncio.run(drive(box, run, "x", flow))
    assert events[-1] == {"kind": "done", "ok": True, "sid": SID, "error": ""}


def test_run_peer_after_a_stop_keeps_following_the_queued_sentence_that_runs_next(busy_mod, monkeypatch):
    """實測：那一輪被中止後，排隊的句子馬上接著開跑。停止不能把還沒回完的排隊句一起收掉。
    兩種先後都要守：旗標先到、那句後落地；那句先落地開跑（mod 已報新的一輪）、旗標才到。"""
    box = busy_mod
    monkeypatch.setattr(PEER, "PEER_FIRST_WAIT", 60)
    for order in ("flag-first", "landing-first"):
        box["sent"].clear()
        run = mk_run("s-" + order)

        async def flow(order=order, run=run):
            PEER.observe(SID, "turn.start", turn_id="t1")
            append(busy_mod["path"], assistant_rec("做到一半", stop_reason="tool_use"))
            mid = await PEER.peer_interrupt(run, "第二句", "next")
            await until(lambda: not run.ended_at_reset, "迴圈消化掉排隊的重設旗標")
            PEER.observe(SID, "turn.complete", turn_id="t1", reason="aborted")
            if order == "flag-first":
                run.stop_aborted = True
                await stays_open(run, 0.3)
                PEER.observe(SID, "turn.start", turn_id="t2")
                append(busy_mod["path"], landed(mid))
            else:
                PEER.observe(SID, "turn.start", turn_id="t2")
                append(busy_mod["path"], landed(mid))
                await until(lambda: queued_events(run) == [(mid, "landed")], "第二句落地")
                run.stop_aborted = True
            await stays_open(run, 0.3)
            append(busy_mod["path"], assistant_rec("第二句做完"))
        events = asyncio.run(drive(box, run, "x", flow))
        assert events[-1] == {"kind": "done", "ok": True, "sid": SID, "error": ""}, order
        assert [e["text"] for e in events if e["kind"] == "text"][-1] == "第二句做完", order


# ---------- 停止後的殘筆、併成一筆的排隊句、沒有 mod 就不開票 ----------

DONE_OK = {"kind": "done", "ok": True, "sid": SID, "error": ""}


def texts(run):
    return [e["text"] for e in run.events if e["kind"] == "text"]


def test_run_peer_ends_after_a_stop_even_when_leftover_records_arrive_with_or_after_the_flag(busy_mod, monkeypatch):
    """獨立行程實測（模型正在輸出文字時按停止）：引擎在中止當下補寫兩筆沒有 stop_reason 的 assistant 紀錄
    （空的 thinking＋已經輸出的半段文字）。這些殘筆跟停止旗標同一圈被讀到、或晚一圈才落檔，都不能把收尾記號洗掉——
    不然畫面寫著「已停止」，手機卻一路追到 45 分鐘上限。"""
    box = busy_mod
    monkeypatch.setattr(PEER, "PEER_FIRST_WAIT", 60)
    monkeypatch.setattr(PEER, "PEER_MAX_TAIL", 3)
    for order in ("same-pass", "later-pass"):
        box["sent"].clear()
        run, t = mk_run("a-" + order), {}

        async def flow(order=order, run=run, t=t):
            PEER.observe(SID, "turn.start", turn_id="t1")
            append(box["path"], landed(last_sent(box)["msg_id"]), assistant_rec("做到一半", stop_reason="tool_use"))
            await until(lambda: "做到一半" in texts(run), "輸出")
            leftover = [assistant_rec("", stop_reason=None), assistant_rec("講到一半的", stop_reason=None)]
            t["stop"] = time.time()
            if order == "same-pass":
                append(box["path"], *leftover)   # 中間沒有 await：迴圈下一圈同時看到旗標與這兩筆還沒讀的紀錄
                run.stop_aborted = "t1"
            else:
                run.stop_aborted = "t1"
                await until(lambda: run.stop_aborted is None, "迴圈消化掉停止旗標")
                append(box["path"], *leftover)
            PEER.observe(SID, "turn.complete", turn_id="t1", reason="aborted")
        events = asyncio.run(drive(box, run, "x", flow))
        assert events[-1] == DONE_OK, order
        assert time.time() - t["stop"] < 1.5, order + "：停止後拖到追蹤上限才收工"
        assert texts(run)[-1] == "講到一半的", order   # 殘筆照樣播到手機：那是它停下來之前講的話


def test_run_peer_after_a_stop_still_follows_a_new_turn_the_mod_reports(busy_mod, monkeypatch):
    """殘筆的保護只到 mod 回報另一輪開跑為止。實測：按停止之前就在背景的工作跑完會叫醒對話——
    那一輪的輸出不是殘筆，手機還在追的話要照常追到它收尾。"""
    box = busy_mod
    monkeypatch.setattr(PEER, "PEER_FIRST_WAIT", 60)
    monkeypatch.setattr(PEER, "PEER_IDLE_GAP", 0.6)   # 留一點時間，讓新的一輪趕在收工前開跑
    run = mk_run()

    async def flow():
        PEER.observe(SID, "turn.start", turn_id="t1")
        append(box["path"], landed(last_sent(box)["msg_id"]), assistant_rec("做到一半", stop_reason="tool_use"))
        await until(lambda: "做到一半" in texts(run), "輸出")
        run.stop_aborted = "t1"
        PEER.observe(SID, "turn.complete", turn_id="t1", reason="aborted")
        await until(lambda: run.stop_aborted is None, "迴圈消化掉停止旗標")
        PEER.observe(SID, "turn.start", turn_id="t2")
        append(box["path"], assistant_rec("被叫醒，接著做", stop_reason="tool_use"))
        await stays_open(run, 1.2)
        append(box["path"], assistant_rec("做完"))
    events = asyncio.run(drive(box, run, "x", flow))
    assert events[-1] == DONE_OK and texts(run)[-1] == "做完"


NL = chr(10)


def sent_body(frame):
    """收件端記下的內文（origin.body／members[].body）＝包裝標籤裡面那一段。"""
    return NL.join(frame["message"]["content"].splitlines()[1:-1])


def merged(first_mid, *bodies):
    """獨立行程實測：兩句以上一起被排進「下一輪」時，引擎把它們併成一筆 user 紀錄——
    origin 只留第一句的 msg_id，各句的內文放在 origin.members[].body；其餘各句的編號整個紀錄檔都找不到。"""
    return {"type": "user", "isMeta": True, "message": {"role": "user", "content": "Another Claude session sent a message: ..."},
            "origin": {"kind": "peer", "msg_id": first_mid, "members": [{"body": b} for b in bodies]}}


def test_queued_sentences_merged_into_one_turn_all_count_as_landed(busy_mod):
    """併成一筆時第二句以後沒有編號可認：靠內文認。不然電腦明明已經處理了，手機過 90 秒卻說「當作沒送成，再送一次」，
    照做就跑兩次。"""
    box = busy_mod
    run = mk_run()
    seen = {}

    async def flow():
        PEER.observe(SID, "turn.start", turn_id="t1")
        append(box["path"], landed(last_sent(box)["msg_id"]), assistant_rec("做第一句", stop_reason="tool_use"))
        a = await PEER.peer_interrupt(run, "繼續", "next")
        body_a = sent_body(last_sent(box))
        b = await PEER.peer_interrupt(run, "第三句", "next")
        body_b = sent_body(last_sent(box))
        c = await PEER.peer_interrupt(run, "繼續", "next")       # 跟第二句一字不差：各認各的，不能一份內文認兩句
        append(box["path"], assistant_rec("第一句做完"))
        PEER.observe(SID, "turn.complete", turn_id="t1", reason="answer")
        PEER.observe(SID, "turn.start", turn_id="t2")
        append(box["path"], merged(a, body_a, body_b))
        await until(lambda: len(queued_events(run)) == 2, "併成一筆的兩句都落地")
        seen.update(a=a, b=b, c=c)
        await stays_open(run, 0.8)                                # 第四句還在排；也已經超過「沒動靜」的時限好幾倍
        assert queued_events(run) == [(a, "landed"), (b, "landed")]
        append(box["path"], assistant_rec("二三句做完"))
        PEER.observe(SID, "turn.complete", turn_id="t2", reason="answer")
        PEER.observe(SID, "turn.start", turn_id="t3")
        append(box["path"], landed(c), assistant_rec("都做完"))
    events = asyncio.run(drive(box, run, "第一句", flow))
    assert queued_events(run) == [(seen["a"], "landed"), (seen["b"], "landed"), (seen["c"], "landed")]
    assert events[-1] == DONE_OK and PEER._peer["sent"] == {}


def test_first_sentence_merged_behind_an_earlier_one_counts_as_landed_too(peer_env):
    """手機的第一句排在另一句後面一起進下一輪（例如上一個工作沒追完的排隊句還在電腦那邊排著）：
    併成的那筆帶的是別句的編號，第一句一樣靠內文認，手機上那顆泡泡才不會一直停在「排隊中」。"""
    box = peer_env
    run = mk_run()

    async def flow():
        append(box["path"], merged("someone-elses-msg-id", "別的句子", sent_body(last_sent(box))), assistant_rec("輪到了"))
    events = asyncio.run(drive(box, run, "x", flow))
    assert queued_events(run, main=True) == [("main", "landed")] and events[-1] == DONE_OK


def test_queued_sentence_never_seen_after_the_desktop_went_idle_says_to_look_before_resending(busy_mod):
    """電腦閒下來了、紀錄檔裡卻找不到排隊的那句：手機看不到它被處理，但不能斬釘截鐵叫人重送——先看上面的回覆。"""
    box = busy_mod
    run = mk_run()

    async def flow():
        PEER.observe(SID, "turn.start", turn_id="t1")
        append(box["path"], assistant_rec("做到一半", stop_reason="tool_use"))
        mid = await PEER.peer_interrupt(run, "第二句", "next")
        PEER.observe(SID, "turn.complete", turn_id="t1", reason="answer")
        append(box["path"], assistant_rec("做完"))
        await until(lambda: queued_events(run) == [(mid, "failed")], "明確失敗")
    events = asyncio.run(drive(box, run, "x", flow))
    failed = [e for e in events if e["kind"] == "queued"][0]["text"]
    assert "先看上面的回覆" in failed and "沒有再送一次" in failed and "當作沒送成" not in failed


def test_held_first_sentence_does_not_end_the_run_while_a_queued_one_is_still_waiting(busy_mod, monkeypatch):
    """第一句被扣住期間本人又排了一句，電腦自己的回合剛好收尾：排隊的那句還沒有下落，這個工作不能收。"""
    box = busy_mod
    monkeypatch.setattr(PEER, "PEER_FIRST_WAIT", 60)
    monkeypatch.setattr(PEER, "desktop_registry", lambda: {SID: {"pm": "plan"}})   # 猜 prompting，其實算 bypass
    run = mk_run()
    seen = {}

    async def flow():
        PEER.observe(SID, "turn.start", turn_id="t1")
        receipt(last_sent(box)["msg_id"])
        await until(lambda: said(run, "扣住"), "第一句被扣住的說明")
        seen["mid"] = mid = await PEER.peer_interrupt(run, "第二句", "next")   # 類別已經記下對的，這句進得去
        append(box["path"], assistant_rec("電腦自己那一輪做完"))
        await stays_open(run, 0.5)
        PEER.observe(SID, "turn.complete", turn_id="t1", reason="answer")
        PEER.observe(SID, "turn.start", turn_id="t2")
        append(box["path"], landed(mid), assistant_rec("第二句做完"))
    events = asyncio.run(drive(box, run, "x", flow))
    assert queued_events(run) == [(seen["mid"], "landed")] and texts(run)[-1] == "第二句做完"
    assert events[-1]["ok"] is True and "先前被扣住的那句沒有執行" in events[-1]["error"]


def test_run_peer_gives_the_sentence_a_fresh_grace_period_once_the_busy_turn_ends(busy_mod, monkeypatch):
    """「電腦那邊正在忙」之後那一輪結束：排在後面的這句要到這時才輪得到，「沒動靜」得從 mod 最後一次確認在忙起算，
    再等滿一個時限。不能一忙完就當場判成沒被執行。"""
    box = busy_mod
    monkeypatch.setattr(PEER, "PEER_FIRST_WAIT", 1.0)
    run = mk_run()

    async def flow():
        PEER.observe(SID, "turn.start", turn_id="t1")
        await until(lambda: said(run, "正在忙"), "中性提示")     # 從送出起算已經超過時限；mod 剛確認過還在忙
        PEER.observe(SID, "turn.complete", turn_id="t1", reason="answer")
        await stays_open(run, 0.4)                    # 忙完之後還在寬限期內（從剛才那次確認起算一個時限）
        append(box["path"], landed(last_sent(box)["msg_id"]), assistant_rec("輪到了"))
    events = asyncio.run(drive(box, run, "x", flow))
    assert events[-1] == DONE_OK and texts(run) == ["輪到了"]


def test_stop_send_opens_no_ticket_for_a_process_that_never_reported_through_the_mod(ctl_env, monkeypatch):
    """行程比 mod 檔晚啟動不代表它真的載到 mod。伺服器這次啟動後完全沒收過那個行程的回報＝當它沒有 mod：
    不送票（沒人攔的票號訊息會原樣進到模型的對話），回 None 讓呼叫端直接走保底那句。"""
    monkeypatch.setattr(PEER, "STOP_WAIT", 0.2)
    monkeypatch.setattr(PEER, "OBS", {})
    monkeypatch.setattr(PEER, "MODE_SEEN", {})
    assert asyncio.run(PEER.stop_send(SID)) is None and ctl_env["sent"] == []
    PEER.observe(SID, "turn.start", ts=1500, turn_id="old")       # 上一個行程報的（比這個行程的啟動時間早）
    monkeypatch.setitem(PEER.MODE_SEEN, SID, ("default", 1_500_000))   # 權限模式也是上一個行程報的
    assert asyncio.run(PEER.stop_send(SID)) is None and ctl_env["sent"] == []
    for report in (lambda: PEER.observe(SID, "mode", mode="default"), lambda: PEER.observe(SID, "receive")):
        monkeypatch.setattr(PEER, "OBS", {})
        monkeypatch.setattr(PEER, "MODE_SEEN", {})
        ctl_env["sent"].clear()
        report()                                                   # 這個行程的 mod 報過任何一種：照常開票
        assert asyncio.run(PEER.stop_send(SID)) is None and len(ctl_env["sent"]) == 1


def test_queued_sentence_that_fails_does_not_wipe_the_end_of_the_turn_it_was_queued_behind(peer_env, monkeypatch):
    """排隊不是打斷：電腦那一輪的收尾記號照樣算數。排隊的那句沒送成（被拒收、被扣住），而那一輪剛好在同一圈收尾——
    以前收尾記號會被「還有一句要等」洗掉，之後再也沒有紀錄可讀，手機空追到 45 分鐘上限。"""
    box = peer_env
    monkeypatch.setattr(PEER, "PEER_FIRST_WAIT", 60)
    monkeypatch.setattr(PEER, "PEER_MAX_TAIL", 3)
    run, t = mk_run(), {}

    async def flow():
        append(box["path"], assistant_rec("做到一半", stop_reason="tool_use"))
        await until(lambda: "做到一半" in texts(run), "輸出")
        mid = await PEER.peer_interrupt(run, "第二句", "next")
        append(box["path"], assistant_rec("做完"))   # 中間沒有 await：迴圈下一圈才一起看到排隊與這筆收尾
        receipt(mid, "dropped", "")
        t["end"] = time.time()
    events = asyncio.run(drive(box, run, "x", flow))
    assert events[-1] == DONE_OK and queued_events(run)[0][1] == "failed"
    assert time.time() - t["end"] < 1.5, "排隊句沒送成之後拖到追蹤上限才收工"


# ---------- 其他 ----------

def test_run_peer_resend_after_expiry_swallowed_twice_gives_up_and_says_it_did_not_run(peer_env, monkeypatch):
    """作廢後重送的那句被 mod 擋下、再送最後一次又被擋：放棄，而且是「確定沒執行」（帶 unrun）。"""
    box = peer_env
    monkeypatch.setattr(PEER, "live_peer_for", lambda sid: box["peer"])
    run = mk_run()

    async def flow():
        receipt(last_sent(box)["msg_id"])
        await until(lambda: said(run, "扣住"), "扣住的說明")
        receipt(last_sent(box)["msg_id"], "expired", "")
        await until(lambda: len(box["sent"]) == 2, "作廢後重送")
        assert PEER.observe(SID, "receive", mode="bypassPermissions", mismatch=True) is True
        await until(lambda: len(box["sent"]) == 3, "再送一次")
        assert PEER.observe(SID, "receive", mode="acceptEdits", mismatch=True) is True
    events = asyncio.run(drive(box, run, "x", flow))
    assert events[-1]["ok"] is False and "一直在變" in events[-1]["error"] and events[-1]["unrun"] is True
    assert len(box["sent"]) == 3


def test_run_peer_stop_with_a_queued_sentence_does_not_end_before_that_sentence_is_answered(busy_mod, monkeypatch):
    """排了一句、接著按停止：那一輪被中止，排隊的句子馬上開新的一輪。那句的紀錄與停止旗標在同一圈被讀到，
    mod 的「另一輪開跑」晚一圈才到（每次大約有零點幾秒的空檔），而模型想了比 PEER_IDLE_GAP 久才有第一筆輸出：
    手機不能在這段時間先收工。"""
    box = busy_mod
    monkeypatch.setattr(PEER, "PEER_FIRST_WAIT", 60)
    monkeypatch.setattr(PEER, "PEER_IDLE_GAP", 0.2)
    run = mk_run()

    async def flow():
        PEER.observe(SID, "turn.start", turn_id="t1")
        append(box["path"], landed(last_sent(box)["msg_id"]), assistant_rec("講到一半", stop_reason=None))
        await until(lambda: "講到一半" in texts(run), "輸出")
        b = await PEER.peer_interrupt(run, "排隊那句", "next")
        PEER.observe(SID, "turn.complete", turn_id="t1", reason="aborted")
        append(box["path"], landed(b))
        run.stop_aborted = "t1"
        await until(lambda: run.stop_aborted is None, "迴圈消化掉停止旗標")
        PEER.observe(SID, "turn.start", turn_id="t2")   # 晚一圈才到
        await stays_open(run, 0.8)
        append(box["path"], assistant_rec("排隊那句做完"))
    events = asyncio.run(drive(box, run, "x", flow))
    assert events[-1] == DONE_OK and texts(run)[-1] == "排隊那句做完"


def test_run_peer_plays_a_reply_that_contains_a_line_separator(peer_env, monkeypatch):
    """回覆的 JSON 字串裡原樣有 U+2028：追蹤時照 splitlines 切會把這一筆切成兩半——回覆播不出來，
    收尾記號也跟著不見、手機一直轉到「沒動靜」才收。"""
    box = peer_env
    monkeypatch.setattr(PEER, "live_peer_for", lambda sid: box["peer"])
    monkeypatch.setattr(PEER, "PEER_FIRST_WAIT", 60)
    run = mk_run()

    async def flow():
        append(box["path"], landed(last_sent(box)["msg_id"]), assistant_rec("第一行" + chr(0x2028) + "第二行"))
    events = asyncio.run(asyncio.wait_for(drive(box, run, "x", flow), 20))
    assert events[-1] == DONE_OK and texts(run) == ["第一行" + chr(0x2028) + "第二行"]


def test_landed_events_carry_the_original_text_for_the_phone(peer_env, monkeypatch):
    """落地通知帶那句的原文（body，不含伺服器附加的提示）：手機排隊中離開再回來、畫面上沒有那顆泡泡時照它補畫。
    開房接回時的清單（api._waiting）也讀同一份原文。"""
    box = peer_env
    monkeypatch.setattr(PEER, "PEER_FIRST_WAIT", 60)
    run = mk_run()
    seen = {}

    async def flow():
        append(box["path"], landed(last_sent(box)["msg_id"]), assistant_rec("做第一句", stop_reason="tool_use"))
        mid = await PEER.peer_interrupt(run, "第二句", "next")
        seen["mid"] = mid
        assert run.main_text == "第一句" and run.queued_text == {mid: "第二句"}
        append(box["path"], queued_cmd(mid))
        await until(lambda: len(queued_events(run)) == 1, "第二句落地")
        append(box["path"], assistant_rec("兩句都做完"))
    asyncio.run(drive(box, run, "第一句", flow))
    bodies = [(e["mid"], e.get("body")) for e in run.events if e["kind"] == "queued"]
    assert bodies == [("main", "第一句"), (seen["mid"], "第二句")]
