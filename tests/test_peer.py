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
    monkeypatch.setattr(PEER, "desktop_registry", lambda: {})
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
    assert events[-1]["ok"] is False and "refused" in events[-1]["error"]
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
    assert events[-1] == {"kind": "done", "ok": False, "sid": SID, "error": "桌面那邊拒收（rejected）"}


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
    assert e.value.status == 409 and "上線前" in e.value.detail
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
