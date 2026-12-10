"""路由層：驗證、授權、檔案開放範圍、前端 JS 組裝。TestClient 不用 with，所以不會觸發 startup（不去登記 peer pipe）。"""
import json
import os

import pytest
from fastapi.testclient import TestClient

from claude_chat import api as A
from claude_chat.config import CONFIG


@pytest.fixture
def client(monkeypatch):
    monkeypatch.setitem(CONFIG, "auth_token", "")
    return TestClient(A.app)


def test_home_endpoint_returns_cards_counts_and_pending_perms(client, monkeypatch):
    fake_rooms = [{"sid": "h1", "slug": "p", "title": "A", "project_name": "P", "last_epoch": 1.0, "preview": "",
                   "running": False, "busy": False}]
    monkeypatch.setattr(A, "scan_rooms", lambda show_all=False: fake_rooms)
    monkeypatch.setattr(A, "pending_cards", lambda sid=None: [
        {"sid": "h1", "tool": "AskUserQuestion", "waiter_gone": False, "questions": [{"question": "Q"}], "created": 1}])
    d = client.get("/api/home").json()
    assert set(d) == {"auth_warning", "cards", "counts", "pending_perms", "synced"}
    assert d["cards"][0]["section"] == "todo" and d["cards"][0]["note"] == "Q"
    assert d["counts"] == {"todo": 1, "running": 0, "done": 0}
    assert d["pending_perms"][0]["sid"] == "h1"


def test_observe_endpoint_records_turns_and_rejects_unknown_kinds(client, monkeypatch):
    from claude_chat import peer as PEER
    monkeypatch.setattr(PEER, "OBS", {})
    assert client.post("/api/observe", json={"sid": "s1", "kind": "bogus"}).status_code == 400
    assert client.post("/api/observe", json={"sid": " ", "kind": "turn.start"}).status_code == 400
    r = client.post("/api/observe", json={"sid": "s1", "kind": "turn.start", "ts": 5.0, "turnId": "t1"})
    assert r.status_code == 200 and r.json() == {"ok": True, "matched": False, "resend": False}
    obs = client.get("/api/status").json()["observed"]
    assert obs["s1"]["executing"] is True and obs["s1"]["turn_id"] == "t1" and obs["s1"]["since"] == 5.0
    client.post("/api/observe", json={"sid": "s1", "kind": "turn.complete", "turnId": "t1", "reason": "answer"})
    assert client.get("/api/status").json()["observed"]["s1"]["executing"] is False


def test_observe_takes_mode_and_mismatch_only_from_the_local_mod(client, monkeypatch):
    """權限模式與「類別對不上」會改變下一句怎麼宣告、會讓 mod 把一句訊息擋下：只收本機 mod 講的。
    手機（TestClient 的來源不算本機）講的一律當沒講；本機講的才記、才回 resend。"""
    import asyncio

    from claude_chat import peer as P
    monkeypatch.setattr(P, "MODE_SEEN", {})
    monkeypatch.setattr(P, "MODE_FIX", {})
    monkeypatch.setattr(P, "live_peer_for", lambda sid: None)
    loop = asyncio.new_event_loop()
    fut = loop.create_future()
    monkeypatch.setitem(P._peer, "status", {"m1": fut})
    monkeypatch.setitem(P._peer, "inflight", {"s1": ["m1"]})
    body = {"sid": "s1", "kind": "receive", "mode": "acceptEdits", "mismatch": True}
    try:
        r = client.post("/api/observe", json=body).json()
        assert r["resend"] is False and r["matched"] is True and fut.result() == "delivered" and P.MODE_SEEN == {}
        fut2 = loop.create_future()
        monkeypatch.setitem(P._peer, "status", {"m2": fut2})
        monkeypatch.setitem(P._peer, "inflight", {"s1": ["m2"]})
        monkeypatch.setattr(A, "LOCAL_CLIENTS", ("testclient",))
        r = client.post("/api/observe", json=body).json()
        assert r == {"ok": True, "matched": True, "resend": True} and fut2.result() == "mismatch"
        assert P.MODE_SEEN["s1"][0] == "acceptEdits"
        # 沒有在等的直送：不叫 mod 擋
        assert client.post("/api/observe", json=body).json()["resend"] is False
        # mismatch 只對「訊息抵達」有意義；模式要像個模式名
        r = client.post("/api/observe", json={"sid": "s1", "kind": "mode", "mode": "plan", "mismatch": True}).json()
        assert r["resend"] is False and P.MODE_SEEN["s1"][0] == "plan"
        client.post("/api/observe", json={"sid": "s1", "kind": "mode", "mode": "x" * 60})
        client.post("/api/observe", json={"sid": "s1", "kind": "mode", "mode": "by pass"})
        assert P.MODE_SEEN["s1"][0] == "plan"
    finally:
        loop.close()


def test_health(client):
    r = client.get("/api/health")
    assert r.status_code == 200 and r.json()["ok"] is True and "perm_ready" in r.json()


def test_auth_token_guards_non_local_clients(monkeypatch):
    monkeypatch.setitem(CONFIG, "auth_token", "s3cret")
    c = TestClient(A.app)   # client host 是 "testclient"，不算本機
    assert c.get("/api/health").status_code == 401
    assert c.get("/api/health", headers={"x-auth-token": "s3cret"}).status_code == 200
    assert c.get("/api/health?token=s3cret").status_code == 401   # 機密不進網址：查詢參數這條路拿掉了


def test_file_endpoint_enforces_roots_and_downloads_active_content(client, tmp_path, monkeypatch):
    assert client.get("/api/file", params={"path": "relative.txt"}).status_code == 400
    assert client.get("/api/file", params={"path": r"C:\Windows\win.ini"}).status_code == 403
    monkeypatch.setattr(A, "ALLOWED_FILE_ROOTS", (str(tmp_path.resolve()).casefold() + "\\",))
    (tmp_path / "page.html").write_text("<script>alert(1)</script>")
    (tmp_path / "note.txt").write_text("hi")
    r = client.get("/api/file", params={"path": str(tmp_path / "page.html")})
    assert r.status_code == 200 and "attachment" in r.headers["content-disposition"]   # 不讓它以本服務身分執行
    r = client.get("/api/file", params={"path": str(tmp_path / "note.txt")})
    assert r.status_code == 200 and "content-disposition" not in r.headers and r.text == "hi"


def test_bad_room_params_are_rejected(client):
    assert client.get("/api/history/bad slug/x").status_code == 400
    assert client.get("/api/bg/ok/a b").status_code == 400


def test_send_validates_before_spawning(client):
    assert client.post("/api/send", json={"text": "  "}).status_code == 400
    assert client.post("/api/send", json={"text": "hi", "mode": "yolo"}).status_code == 400
    r = client.post("/api/send", json={"text": "hi", "mode": "plan"})
    assert r.status_code == 400 and "專案" in r.json()["detail"]


def test_app_js_is_assembled_in_order_with_etag(client):
    r = client.get("/static/app.js")
    assert r.status_code == 200 and r.headers["content-type"].startswith("application/javascript")
    body = r.text
    marks = ["function esc(", "const MODEL_LIST", "function renderRooms(", "function openRoom(", "function buildAskCard(",
             "async function renderKeys(", "function openFile(", "function renderBg(", "roomsTimer = setInterval("]
    pos = [body.index(m) for m in marks]
    assert pos == sorted(pos), "static/js 的接法順序跑掉了"
    assert body.count('"use strict";') == len(A.JS_PARTS)
    assert client.get("/static/app.js", headers={"if-none-match": r.headers["etag"]}).status_code == 304


def test_status_and_rooms_shapes(client):
    assert set(client.get("/api/status").json()) == {"running", "observed"}
    r = client.get("/api/rooms")
    assert r.status_code == 200 and set(r.json()) == {"rooms", "pending_perms"}


def test_done_run_still_registered_is_not_offered_for_attach(client, tmp_path, monkeypatch):
    """10-29：claude -p 收到 result 後還有背景工作，行程活著、BY_SESSION 還在但 run 已 done。
    status／tail／history 若還說「在跑」，手機會接上→串流立刻結束→從頭重播到 done→再接，畫面每 2.5 秒閃。"""
    from helpers import assistant, write_jsonl

    from claude_chat import rooms as R
    from claude_chat.runs import BY_SESSION, RUNS, Run
    sid = "dddddddd-0000-0000-0000-000000000029"
    monkeypatch.setattr(R, "PROJECTS_DIR", tmp_path)
    write_jsonl(tmp_path / "slug" / (sid + ".jsonl"), [assistant("回完了")])
    run = Run("r29", "slug", sid, str(tmp_path))
    RUNS[run.id], BY_SESSION[sid] = run, run.id
    try:
        assert client.get("/api/status").json()["running"][sid]["run_id"] == "r29"   # 還在跑：照常接
        assert client.get("/api/tail/slug/" + sid).json()["running"] is True
        run.done = True
        assert sid not in client.get("/api/status").json()["running"]
        assert client.get("/api/tail/slug/" + sid).json()["running"] is False
        h = client.get("/api/history/slug/" + sid).json()
        assert h["run"] is None and h["running_run_id"] is None
        r = client.post("/api/send", json={"text": "再一句", "sid": sid, "slug": "slug"})
        assert r.status_code == 409   # 行程還活著：送新訊息照擋，免得兩個行程寫同一份紀錄
    finally:
        RUNS.pop(run.id, None)
        BY_SESSION.pop(sid, None)


def test_history_returns_pending_and_answered_desktop_cards(client, tmp_path, monkeypatch):
    """10-06：房間有即時連線時手機只從 n_events 之後接事件，早就開著的卡要靠 history 補回來，
    不然只看得到轉圈圈的 AskUserQuestion、沒有卡。"""
    import time as _t

    from helpers import assistant, tool_use, write_jsonl

    from claude_chat import perm as P
    from claude_chat import rooms as R
    sid = "dddddddd-0000-0000-0000-000000000006"
    monkeypatch.setattr(R, "PROJECTS_DIR", tmp_path)
    write_jsonl(tmp_path / "slug" / (sid + ".jsonl"),
                [assistant([tool_use("AskUserQuestion", {"questions": [{"question": "推不推？"}]}, "u1")])])
    P.PERMS.clear()
    P.PERMS["p1"] = {"run_id": None, "sid": sid, "tool": "AskUserQuestion", "detail": "推不推？", "preview": "",
                     "reason": "", "answer": None, "by": "", "created": _t.time(), "command": "推不推？",
                     "questions": [{"question": "推不推？"}]}
    P.PERMS["p2"] = dict(P.PERMS["p1"], answer="allow", by="desktop")
    P.PERMS["p3"] = dict(P.PERMS["p1"], sid="other-session")        # 別的房的卡不混進來
    P.PERMS["p4"] = dict(P.PERMS["p1"], created=_t.time() - 300)   # hook 不在了（5 分鐘沒來輪詢）：房間裡不畫，按了也沒人收
    try:
        d = client.get("/api/history/slug/" + sid).json()
        assert [p["perm_id"] for p in d["pending"]] == ["p1"] and d["pending"][0]["questions"][0]["question"] == "推不推？"
        assert [p["perm_id"] for p in d["answered"]] == ["p2"] and d["answered"][0]["by"] == "desktop"
    finally:
        P.PERMS.clear()


def test_perm_poll_tells_hook_to_quit_once_desktop_answered(client, tmp_path, monkeypatch):
    """10-06：桌面先答了之後 hook 還會輪詢到逾時——hook 來查時也要對 jsonl，答了就回 ask 讓它退出。"""
    import time as _t

    from helpers import assistant, tool_result, tool_use, write_jsonl

    from claude_chat import perm as P
    sid = "eeeeeeee-0000-0000-0000-000000000007"
    monkeypatch.setattr(P, "PROJECTS_DIR", tmp_path)
    write_jsonl(tmp_path / "slug" / (sid + ".jsonl"), [
        assistant([tool_use("AskUserQuestion", {"questions": [{"question": "推不推？"}]}, "u1")]),
        tool_result("u1", "Your questions have been answered: ..."),
    ])
    P.PERMS.clear()
    P.PERMS["p9"] = {"run_id": None, "sid": sid, "tool": "AskUserQuestion", "detail": "推不推？", "preview": "",
                     "reason": "", "answer": None, "by": "", "created": _t.time() - 5, "command": "推不推？",
                     "questions": [{"question": "推不推？"}]}
    try:
        d = client.get("/api/perm/p9").json()
        assert d == {"decision": "ask", "by": "desktop"}
        assert P.PERMS["p9"]["answer"] == "allow" and P.PERMS["p9"]["by"] == "desktop"
        # 手機那邊看到的是「已回答（桌面）」
        assert [p["perm_id"] for p in P.pending_perms(sid, answered=True)] == ["p9"]
    finally:
        P.PERMS.clear()


def test_concurrent_home_requests_share_one_computation_but_never_get_stale_data(monkeypatch):
    """伺服器一慢，手機輪詢疊成 6～8 個 /api/home 各算各的。同時來的要共用；之後來的（例如按了「沒事了」再重抓）要重算。"""
    import threading
    import time as _t
    calls = []
    slow = [True]   # 只有同時來的那一段要算得慢；後面循序來的看的是「有沒有重算」，不用再等

    def slow_build(show_all):
        calls.append(show_all)
        if slow[0]:
            _t.sleep(0.3)
        return {"n": len(calls)}
    monkeypatch.setattr(A, "_HOME_LAST", {})
    monkeypatch.setattr(A, "_home_build", slow_build)
    outs = []
    ths = [threading.Thread(target=lambda: outs.append(A.home())) for _ in range(8)]
    for t in ths:
        t.start()
        _t.sleep(0.01)
    for t in ths:
        t.join()
    assert len(outs) == 8 and len(calls) <= 2   # 第一個在算時排隊的七個，最多再算一份大家共用
    slow[0] = False
    n = len(calls)
    A.home()
    assert len(calls) == n + 1   # 循序來的照樣重算，不拿舊的
    A.home(all=1)
    assert calls[-1] is True     # all=1 跟預設是不同結果，不混用



def test_long_polls_are_not_logged_as_slow_until_25s(client, monkeypatch, caplog):
    """hook 的長輪詢本來就等約 20 秒：本機請求超過 1 秒就記的規則不套在 GET /api/perm/{id}、/api/ask/{id}。"""
    import itertools
    import logging
    caplog.set_level(logging.INFO, logger="claude-chat")
    monkeypatch.setattr(A, "LOCAL_CLIENTS", ("testclient",))
    clock = itertools.count(0, 2.0)   # 每量一次就過 2 秒
    monkeypatch.setattr(A.time, "perf_counter", lambda: next(clock))
    client.get("/api/perm/nope")
    client.get("/api/ask/nope")
    assert not [r for r in caplog.records if r.getMessage().startswith("req ")]
    client.get("/api/health")
    assert [r for r in caplog.records if "/api/health" in r.getMessage()]


def test_old_finished_asks_and_stale_observations_are_dropped(client, monkeypatch):
    """ASKS（api）與 OBS（peer）只在記憶體、以前永不清。答完或工作結束一小時以上的提問、一天沒動靜的觀測要清掉。"""
    import time as _t

    from claude_chat import peer as PEER
    from claude_chat.runs import Run
    run = Run("r-live", "slug", "s1", "C:/x")
    monkeypatch.setitem(A.RUNS, "r-live", run)
    old = _t.time() - 7200
    monkeypatch.setattr(A, "ASKS", {
        "answered-old": {"run_id": "r-live", "questions": [], "answer": {"skipped": True}, "created": old},
        "run-gone-old": {"run_id": "r-gone", "questions": [], "answer": None, "created": old},
        "open-old": {"run_id": "r-live", "questions": [], "answer": None, "created": old},   # 還在等：留著
        "answered-new": {"run_id": "r-live", "questions": [], "answer": {}, "created": _t.time()},
    })
    r = client.post("/api/ask", json={"run_id": "r-live", "tool_input": {"questions": []}})
    assert r.status_code == 200
    assert set(A.ASKS) == {"open-old", "answered-new", r.json()["ask_id"]}
    now = _t.time()
    monkeypatch.setattr(PEER, "OBS", {"s%d" % i: {"last": now - 2 * 86400} for i in range(501)})
    PEER.OBS["fresh"] = {"executing": True, "last": now - 60}
    PEER.observe("s-new", "turn.start", ts=now)
    assert set(PEER.OBS) == {"fresh", "s-new"}


# ---------- 會動資料的端點（D5）：路徑全指到 tmp，子行程全換假的 ----------

def _no_loop():
    """在事件迴圈的執行緒上叫會回 False：用來確認阻塞呼叫被丟到執行緒去了。"""
    import asyncio
    try:
        asyncio.get_running_loop()
        return False
    except RuntimeError:
        return True


def test_stop_run_kills_the_process_tree_off_the_event_loop_and_waits_for_exit(client, monkeypatch):
    from claude_chat.runs import Run
    calls = []

    class FakeProc:
        pid = 424242

        async def wait(self):
            return 0

    def fake_run(cmd, **kw):   # 絕不能跑真的 taskkill
        calls.append((cmd, _no_loop()))
        return type("R", (), {"returncode": 0, "stderr": b""})()
    monkeypatch.setattr(A.subprocess, "run", fake_run)
    run = Run("r-stop", "slug", "s1", "C:/x")
    run.proc = FakeProc()
    monkeypatch.setitem(A.RUNS, "r-stop", run)
    assert client.post("/api/run/r-stop/stop").json() == {"ok": True}
    assert calls == [(["taskkill", "/F", "/T", "/PID", "424242"], True)]   # True＝不在事件迴圈上（taskkill 最多等 15 秒）
    assert client.post("/api/run/nope/stop").json()["ok"] is False


def test_stop_on_a_desktop_send_that_is_still_held_stops_tracking_without_interjecting(client, monkeypatch):
    """直送桌面的那句還扣在電腦那邊（沒開始做）：按停止不能往桌面塞一句插話，只是不再追蹤。
    已經在做的才是打斷。"""
    calls = []

    async def fake_interrupt(run, text, **kw):
        calls.append(text)
    monkeypatch.setattr(A, "peer_interrupt", fake_interrupt)
    from claude_chat.runs import Run
    run = Run("r-held", "slug", "s1", "C:/x")
    run.peer, run.peer_parked = True, True
    monkeypatch.setitem(A.RUNS, "r-held", run)
    assert client.post("/api/run/r-held/stop").json() == {"ok": True}
    assert run.proc == "stop" and calls == []
    run.peer_parked, run.proc = False, None
    assert client.post("/api/run/r-held/stop").json() == {"ok": True, "interrupted": True}
    assert len(calls) == 1 and run.proc is None


# ---------- 電腦正忙時手機再送一句：預設排隊；打斷要明講。停止＝停止票 ----------

def _tracked_peer_run(monkeypatch, sid="s-q", run_id="r-q"):
    from claude_chat.runs import BY_SESSION, RUNS, Run
    run = Run(run_id, "slug", sid, "C:/x")
    run.peer = True
    monkeypatch.setitem(RUNS, run.id, run)
    monkeypatch.setitem(BY_SESSION, sid, run.id)
    return run


def test_send_while_a_desktop_run_is_tracked_queues_by_default_and_interrupts_only_when_asked(client, monkeypatch):
    run = _tracked_peer_run(monkeypatch)
    calls = []

    async def fake_interrupt(run, text, priority="now", hint=True):
        calls.append((text, priority, hint))
        return "mid-%d" % len(calls)
    monkeypatch.setattr(A, "peer_interrupt", fake_interrupt)
    r = client.post("/api/send", json={"text": "第二句", "sid": "s-q", "slug": "slug"}).json()
    assert r == {"run_id": "r-q", "peer": True, "queued": "mid-1"}
    assert calls == [("第二句", "next", True)]
    assert not [e for e in run.events if e["kind"] == "note"]       # 排隊不是打斷，不能說「已打斷」
    r = client.post("/api/send", json={"text": "先做這個", "sid": "s-q", "slug": "slug", "interrupt": True}).json()
    assert r == {"run_id": "r-q", "peer": True, "interrupted": True}
    assert calls[-1] == ("先做這個", "now", True)
    assert "打斷" in [e for e in run.events if e["kind"] == "note"][-1]["text"]

    async def boom(run, text, priority="now", hint=True):
        raise OSError("pipe closed")
    monkeypatch.setattr(A, "peer_interrupt", boom)
    r = client.post("/api/send", json={"text": "第三句", "sid": "s-q", "slug": "slug"})
    assert r.status_code == 500 and "排隊" in r.json()["detail"]   # 送不進去要明講，不能當成已排隊
    r = client.post("/api/send", json={"text": "第三句", "sid": "s-q", "slug": "slug", "interrupt": True})
    assert r.status_code == 500 and "打斷" in r.json()["detail"]


def test_first_send_to_a_desktop_that_is_busy_is_marked_queued_and_interrupt_is_passed_through(client, tmp_path, monkeypatch):
    """手機沒有在追的對話（旁觀中），電腦那邊正在跑一輪：送出＝排在後面，手機要知道這句是排隊中；明講打斷才打斷。"""
    from helpers import assistant, write_jsonl

    from claude_chat import rooms as R
    from claude_chat.runs import BY_SESSION
    sid = "dddddddd-0000-0000-0000-000000000031"
    monkeypatch.setattr(R, "PROJECTS_DIR", tmp_path)
    write_jsonl(tmp_path / "slug" / (sid + ".jsonl"), [assistant("之前的")])
    peer = {"pid": 1, "sock": "x", "token": "t", "name": "d", "cwd": str(tmp_path), "started": 5}
    monkeypatch.setattr(A, "live_peer_for", lambda s: peer)
    busy, started = {"v": True}, []
    monkeypatch.setattr(A, "_busy", lambda s, p: busy["v"])

    async def fake_run_peer(run, text, peer, path, fallback=None, priority="next"):
        started.append((text, priority))
    monkeypatch.setattr(A, "run_peer", fake_run_peer)

    def send(**kw):
        BY_SESSION.pop(sid, None)   # 假的 run_peer 不會自己收工
        return client.post("/api/send", json=dict({"sid": sid, "slug": "slug"}, **kw)).json()
    try:
        r = send(text="排我")
        assert r["peer"] is True and r["queued"] == "main"
        for v in (False, None):      # mod 說沒在跑／沒有 mod 可問：就是一般的送出
            busy["v"] = v
            assert "queued" not in send(text="直接做")
        busy["v"] = True
        r = send(text="先做這個", interrupt=True)
        assert r["peer"] is True and "queued" not in r
        assert started == [("排我", "next"), ("直接做", "next"), ("直接做", "next"), ("先做這個", "now")]
    finally:
        BY_SESSION.pop(sid, None)
        for rid in [k for k, v in A.RUNS.items() if v.sid == sid]:
            A.RUNS.pop(rid, None)


def _stop_fakes(monkeypatch, how):
    box, said, tickets = {"how": how}, [], []

    async def fake_stop_send(sid):
        tickets.append(sid)
        return box["how"]

    async def fake_interrupt(run, text, priority="now", hint=True):
        said.append((text, priority, hint))
    monkeypatch.setattr(A, "stop_send", fake_stop_send)
    monkeypatch.setattr(A, "peer_interrupt", fake_interrupt)
    return box, said, tickets


def test_stop_on_a_tracked_desktop_run_uses_the_stop_ticket_and_falls_back_only_when_no_mod_handled_it(client, monkeypatch):
    run = _tracked_peer_run(monkeypatch)
    box, said, tickets = _stop_fakes(monkeypatch, "aborted")
    monkeypatch.setattr(A, "observed", lambda sid: {"turn_id": "t9", "executing": True})
    # mod 中止了那一輪（等同按 Esc）：不再塞一句話；迴圈憑 stop_aborted（被中止那一輪的 id）收工
    assert client.post("/api/run/r-q/stop").json() == {"ok": True, "stopped": True}
    assert said == [] and run.stop_aborted == "t9" and tickets == ["s-q"] and run.proc is None
    # mod 領了票卻沒回報：不知道停了沒。不能再塞一句話（兩條都做），也不能假裝停了
    run.stop_aborted, box["how"] = None, "unsure"
    r = client.post("/api/run/r-q/stop").json()
    assert r["ok"] is False and "不確定" in r["error"] and said == [] and not run.stop_aborted and run.proc is None
    # mod 說現在沒有回合在跑：沒有東西可停，只是不再追蹤
    box["how"] = "idle"
    assert client.post("/api/run/r-q/stop").json() == {"ok": True}
    assert run.proc == "stop" and said == []
    # 票沒有被處理（舊行程沒有新版 mod）：保底塞一句話，而且不附「不算本人授權」那段提示（停下來不需要授權）
    run.proc, box["how"] = None, None
    assert client.post("/api/run/r-q/stop").json() == {"ok": True, "interrupted": True}
    assert said == [(A.PEER_STOP, "now", False)] and not run.stop_aborted and len(tickets) == 4


def test_stop_while_the_send_is_still_held_never_opens_a_stop_ticket(client, monkeypatch):
    run = _tracked_peer_run(monkeypatch)
    run.peer_parked = True
    box, said, tickets = _stop_fakes(monkeypatch, "aborted")
    assert client.post("/api/run/r-q/stop").json() == {"ok": True}
    assert run.proc == "stop" and tickets == [] and said == []


def test_peer_stop_for_a_watched_conversation_uses_the_same_ticket_and_never_types_into_it(client, monkeypatch):
    """旁觀模式（手機沒有在追自己送的句子）按停止：同一張停止票。沒有可用的 mod 就明講，不往別人的回合裡塞話。"""
    box, said, tickets = _stop_fakes(monkeypatch, "aborted")
    assert client.post("/api/peer-stop", json={"sid": "s-w"}).json() == {"ok": True, "stopped": True}
    assert tickets == ["s-w"]
    for how, word in (("idle", "沒有在跑"), ("unsure", "不確定"), (None, "Esc")):
        box["how"] = how
        r = client.post("/api/peer-stop", json={"sid": "s-w"}).json()
        assert r["ok"] is False and word in r["error"], how
    assert said == []
    assert client.post("/api/peer-stop", json={"sid": " "}).status_code == 400
    # 手機其實有在追這個對話的工作：走那個工作的停止，它才會跟著收工
    run = _tracked_peer_run(monkeypatch, "s-w", "r-w")
    box["how"] = "aborted"
    assert client.post("/api/peer-stop", json={"sid": "s-w"}).json() == {"ok": True, "stopped": True}
    assert run.stop_aborted


def test_tail_says_when_the_watched_desktop_turn_can_be_stopped_from_the_phone(client, tmp_path, monkeypatch):
    from helpers import assistant, write_jsonl

    from claude_chat import rooms as R
    sid = "dddddddd-0000-0000-0000-000000000032"
    monkeypatch.setattr(R, "PROJECTS_DIR", tmp_path)
    write_jsonl(tmp_path / "slug" / (sid + ".jsonl"), [assistant("做事中")])
    tail = lambda: client.get("/api/tail/slug/" + sid).json()["can_stop"]   # noqa: E731
    monkeypatch.setattr(A, "live_peer_for", lambda s: None)
    assert tail() is False                                    # 沒有在電腦上開著
    monkeypatch.setattr(A, "live_peer_for", lambda s: {"pid": 1, "started": 5})
    busy, ready = {"v": True}, {"v": True}
    monkeypatch.setattr(A, "_busy", lambda s, p: busy["v"])
    monkeypatch.setattr(A, "ctl_ready", lambda p: ready["v"])
    assert tail() is True                                     # 開著、mod 說正在跑、認得停止票
    ready["v"] = False
    assert tail() is False                                    # 舊行程的 mod 不認停止票：不顯示一顆按了沒用的鍵
    ready["v"] = True
    for v in (False, None):
        busy["v"] = v
        assert tail() is False


def test_perm_poll_reconciles_off_the_event_loop(client, monkeypatch):
    from claude_chat import perm as P
    seen = []

    def fake_refresh(p, now=None, pid=None):
        seen.append(_no_loop())
        p["answer"], p["by"] = "allow", "phone"
    monkeypatch.setattr(A, "refresh_desktop_answer", fake_refresh)
    monkeypatch.setitem(P.PERMS, "pp1", {"run_id": None, "sid": "s1", "tool": "Bash", "answer": None, "created": 0})
    assert client.get("/api/perm/pp1").json()["decision"] == "allow"
    assert seen == [True]


def test_upload_writes_only_into_the_upload_dir_and_cleans_up_rejects(client, monkeypatch, tmp_path):
    up = tmp_path / "uploads"
    monkeypatch.setattr(A, "UPLOAD_DIR", up)
    png = b"\x89PNG\r\n\x1a\n" + b"\0" * 64
    d = client.post("/api/upload", files={"file": ("shot.png", png, "image/png")}).json()
    saved = up / d["name"]
    assert d["path"] == str(saved) and saved.read_bytes() == png and d["size"] == len(png)
    r = client.post("/api/upload", files={"file": ("fake.png", b"not a png at all", "image/png")})
    assert r.status_code == 400 and list(up.iterdir()) == [saved]   # 內容不是圖：寫到一半的檔要刪掉
    assert client.post("/api/upload", files={"file": ("x.exe", png, "application/octet-stream")}).status_code == 400
    assert list(up.iterdir()) == [saved]


def test_room_delete_moves_only_that_transcript_to_trash(client, monkeypatch, tmp_path):
    from claude_chat import rooms as R
    proj, trash = tmp_path / "projects", tmp_path / "trash"
    monkeypatch.setattr(R, "PROJECTS_DIR", proj)
    monkeypatch.setattr(A, "TRASH_DIR", trash)
    overlay = {"s-del": "archived", "s-keep": "archived"}
    saved = []
    monkeypatch.setattr(A, "load_overlay", lambda: overlay)
    monkeypatch.setattr(A, "save_overlay", lambda d: saved.append(dict(d)))   # 不寫正式的 web-archive.json
    victim = proj / "slug" / "s-del.jsonl"
    keep = proj / "slug" / "s-keep.jsonl"
    other = proj / "other" / "s-del.jsonl"   # 別的專案同名的檔不能被搬
    for f in (victim, keep, other):
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text('{"type":"user"}\n', "utf-8")
    d = client.post("/api/room/slug/s-del/delete").json()
    assert d["ok"] is True and d["trash"] == str(trash / "slug__s-del.jsonl")
    assert not victim.exists() and keep.exists() and other.exists()
    assert (trash / "slug__s-del.jsonl").read_text("utf-8") == '{"type":"user"}\n'
    assert saved == [{"s-keep": "archived"}]
    monkeypatch.setitem(A.BY_SESSION, "s-keep", "r1")
    assert client.post("/api/room/slug/s-keep/delete").status_code == 409 and keep.exists()   # 還在跑的不准刪


def test_room_delete_refuses_while_open_on_desktop(client, monkeypatch, tmp_path):
    """桌機還開著的對話（不在 BY_SESSION，只有 live 標記）：搬走的話桌機照寫，紀錄會裂成兩份，要擋。"""
    from claude_chat import rooms as R
    proj, trash, live = tmp_path / "projects", tmp_path / "trash", tmp_path / "live"
    monkeypatch.setattr(R, "PROJECTS_DIR", proj)
    monkeypatch.setattr(R, "LIVE_DIR", live)
    monkeypatch.setattr(A, "TRASH_DIR", trash)
    monkeypatch.setattr(A, "save_overlay", lambda d: None)   # 不寫正式的 web-archive.json
    f = proj / "slug" / "s-live.jsonl"
    f.parent.mkdir(parents=True)
    f.write_text('{"type":"user"}\n', "utf-8")
    live.mkdir()
    (live / "1.json").write_text(json.dumps({"sessionId": "s-live", "pid": os.getpid()}), "utf-8")   # 自己的 pid：一定活著
    r = client.post("/api/room/slug/s-live/delete")
    assert r.status_code == 409 and r.json()["detail"] == "桌機還開著這個對話，先在電腦關掉再刪"
    assert f.exists() and not trash.exists()


# ---------- 手機改桌面對話的模型／思考力度 ----------

def test_peer_set_validates_and_maps_phone_keys_to_cli_arguments(client, monkeypatch):
    calls = []

    async def fake_send(sid, cmds):
        calls.append((sid, cmds))
        return {"results": [{"command": c, "args": a, "text": "Set %s to X" % c} for c, a in cmds]}
    monkeypatch.setattr(A, "ctl_send", fake_send)
    assert client.post("/api/peer-set", json={"sid": "s1", "model": "no-such"}).status_code == 400
    assert client.post("/api/peer-set", json={"sid": "s1", "effort": "bogus; rm"}).status_code == 400
    assert client.post("/api/peer-set", json={"sid": "s1"}).status_code == 400
    assert calls == []                                    # 沒過驗證的不會送到電腦那邊
    d = client.post("/api/peer-set", json={"sid": "s1", "model": "opus55", "effort": "high"}).json()
    assert calls == [("s1", [["model", "claude-opus-5-5"], ["effort", "high"]])]
    assert d["ok"] is True and d["pending"] is False and [x["what"] for x in d["results"]] == ["model", "effort"]


def test_peer_set_reports_failure_text_queued_and_refusals(client, monkeypatch):
    from claude_chat.peer import CtlError
    box = {"ret": None, "raise": None}

    async def fake_send(sid, cmds):
        if box["raise"]:
            raise box["raise"]
        return box["ret"]
    monkeypatch.setattr(A, "ctl_send", fake_send)
    post = lambda: client.post("/api/peer-set", json={"sid": "s1", "model": "opus55"})   # noqa: E731
    box["ret"] = {"results": [{"command": "model", "text": "Model 'x' not found"}]}      # 指令跑了但沒換成
    d = post().json()
    assert d["ok"] is False and d["results"][0]["text"] == "Model 'x' not found"
    box["ret"] = {"results": [{"command": "model", "error": "Error: the session was stopped"}]}
    d = post().json()
    assert d["ok"] is False and "stopped" in d["results"][0]["text"]
    box["ret"] = {"results": []}                                                         # mod 少回一筆：不能算成功
    assert post().json()["ok"] is False
    box["ret"] = {"results": [{"command": "model", "text": "Set model to X"}, {"command": "zzz", "text": "nope"}]}
    d = post().json()                                                                    # 多回的不看
    assert d["ok"] is True and len(d["results"]) == 1
    box["ret"] = {"results": [{"command": "model", "text": 123}]}                        # 回報是不可信輸入：怪型別不炸
    r = post()
    assert r.status_code == 200 and r.json()["ok"] is False and r.json()["results"][0]["text"] == "123"
    box["ret"] = {"pending": True}
    assert post().json() == {"ok": True, "pending": True, "results": []}
    box["raise"] = CtlError(409, "這個對話現在沒有在電腦上開著")
    r = post()
    assert r.status_code == 409 and r.json()["detail"] == "這個對話現在沒有在電腦上開著"


def test_control_ticket_endpoints_are_for_local_mods_only(client, monkeypatch):
    body = {"id": "a" * 32, "sid": "s1"}
    # TestClient 的來源是 "testclient"，不算本機：手機（就算登入了）也不能替 mod 領票或回報
    assert client.post("/api/control/claim", json=body).status_code == 403
    assert client.post("/api/control/result", json={**body, "results": []}).status_code == 403
    monkeypatch.setattr(A, "LOCAL_CLIENTS", ("testclient",))
    assert client.post("/api/control/claim", json=body).status_code == 404              # 沒有這張票
    assert client.post("/api/control/result", json={**body, "results": []}).json() == {"ok": False}
    monkeypatch.setattr(A, "ctl_claim", lambda ticket, sid: [["effort", "low"]] if (ticket, sid) == ("a" * 32, "s1") else None)
    assert client.post("/api/control/claim", json=body).json() == {"cmds": [["effort", "low"]]}
    got = []
    monkeypatch.setattr(A, "ctl_result", lambda *a: got.append(a) or True)
    client.post("/api/control/result", json={**body, "ack": True})
    client.post("/api/control/result", json={**body, "results": [{"command": "effort", "text": "x"}]})
    assert got == [("a" * 32, "s1", [], True), ("a" * 32, "s1", [{"command": "effort", "text": "x"}], False)]


def test_peer_settings_says_whether_the_room_can_be_switched_from_the_phone(client, monkeypatch):
    monkeypatch.setattr(A, "live_peer_for", lambda sid: None)
    assert client.get("/api/peer-settings/s1").json() == {"live": False, "ready": False, "started": 0}
    monkeypatch.setattr(A, "live_peer_for", lambda sid: {"pid": 1, "started": 5})
    monkeypatch.setattr(A, "ctl_ready", lambda peer: False)
    assert client.get("/api/peer-settings/s1").json() == {"live": True, "ready": False, "started": 5}
    monkeypatch.setattr(A, "ctl_ready", lambda peer: True)
    assert client.get("/api/peer-settings/s1").json() == {"live": True, "ready": True, "started": 5}


# ---------- /api/settings 寫回 config.json：讀不懂就不寫，不能把通行碼等其他設定洗掉 ----------

def test_settings_refuses_to_overwrite_a_config_file_it_cannot_parse(client, monkeypatch, tmp_path):
    f = tmp_path / "config.json"
    broken = '{"auth_token": "test-passcode-not-real", "bind_tailscale": true,'   # 寫到一半的壞檔
    f.write_text(broken, "utf-8")
    monkeypatch.setattr(A, "CONFIG_FILE", f)
    monkeypatch.setitem(CONFIG, "desktop_sync", "manual")
    r = client.post("/api/settings", json={"desktop_sync": "off"})
    assert r.status_code == 500
    assert f.read_text("utf-8") == broken            # 檔案原封不動
    assert CONFIG["desktop_sync"] == "manual"        # 沒寫成功，記憶體裡也不能先改


def test_settings_keeps_other_fields_of_a_bom_prefixed_config(client, monkeypatch, tmp_path):
    import json
    f = tmp_path / "config.json"
    f.write_text(json.dumps({"auth_token": "test-passcode-not-real", "bind_tailscale": True}), "utf-8-sig")
    monkeypatch.setattr(A, "CONFIG_FILE", f)
    monkeypatch.setitem(CONFIG, "desktop_sync", "manual")
    assert client.post("/api/settings", json={"desktop_sync": "auto"}).json() == {"ok": True, "desktop_sync": "auto"}
    assert json.loads(f.read_text("utf-8-sig")) == {"auth_token": "test-passcode-not-real", "bind_tailscale": True,
                                                    "desktop_sync": "auto"}


def test_load_config_tolerates_a_bom(monkeypatch, tmp_path):
    import json

    from claude_chat import config as CFGMOD
    f = tmp_path / "config.json"
    f.write_text(json.dumps({"desktop_sync": "off", "extra_hosts": ["example.test"]}), "utf-8-sig")   # 記事本存檔會帶 BOM
    monkeypatch.setattr(CFGMOD, "CONFIG_FILE", f)
    monkeypatch.delenv("CLAUDE_CHAT_TOKEN", raising=False)
    cfg = CFGMOD.load_config()
    assert cfg["desktop_sync"] == "off" and cfg["extra_hosts"] == ["example.test"]
