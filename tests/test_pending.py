"""待答卡落地、等待程式心跳、統一入口 /api/pending、送出去重。"""
import asyncio
import time

import pytest
from fastapi.testclient import TestClient

from claude_chat import api as A
from claude_chat import perm as P
from claude_chat import store as S
from claude_chat.config import CONFIG
from claude_chat.runs import BY_SESSION, RUNS, _emit


@pytest.fixture
def client(monkeypatch, tmp_path):
    monkeypatch.setitem(CONFIG, "auth_token", "")
    monkeypatch.setattr(P, "PROJECTS_DIR", tmp_path)   # 對帳不去翻真的對話紀錄
    P.PERMS.clear()
    A.ASKS.clear()
    RUNS.clear()
    BY_SESSION.clear()
    yield TestClient(A.app)
    P.PERMS.clear()
    A.ASKS.clear()
    RUNS.clear()
    BY_SESSION.clear()


def _open_desktop_perm(client, sid="abcdef01-2222-3333-4444-555555555555", cmd="rm -rf build"):
    r = client.post("/api/perm", json={"session_id": sid, "tool_name": "Bash", "tool_input": {"command": cmd},
                                       "event": "PermissionRequest"})
    assert r.status_code == 200
    return r.json()["perm_id"]


def test_desktop_perm_card_is_persisted_and_restored_after_restart(client):
    pid = _open_desktop_perm(client)
    rows = S.pending_open(P.PERM_TTL)
    assert [x["id"] for x in rows] == [pid] and rows[0]["kind"] == "perm" and rows[0]["run_id"] is None
    assert "checked" not in rows[0]["payload"] and rows[0]["payload"]["tool"] == "Bash"

    P.PERMS.clear()                      # 伺服器重啟：記憶體表空了
    assert P.restore_perms() == 1
    assert P.PERMS[pid]["tool"] == "Bash" and P.PERMS[pid]["answer"] is None
    assert P.restore_perms() == 0        # 第二次不會重複載
    # 載回來的卡在統一入口看得到；手機答了會落地
    assert [c["id"] for c in client.get("/api/pending").json()["items"]] == [pid]
    assert client.post(f"/api/perm/{pid}/answer", json={"decision": "deny"}).json()["ok"] is True
    assert S.pending_open(P.PERM_TTL) == []


def test_phone_run_cards_are_not_restored_but_desktop_ones_are(client):
    S.pending_put("phone-perm", "perm", "run-x", "sid", {"tool": "Bash", "detail": "", "preview": "", "reason": ""})
    S.pending_put("desk-perm", "perm", None, "sid", {"tool": "Bash", "detail": "", "preview": "", "reason": ""})
    S.pending_put("ask-1", "ask", "run-x", "sid", {"questions": []})
    assert P.restore_perms() == 1 and list(P.PERMS) == ["desk-perm"]


def test_pending_endpoint_flags_cards_whose_waiter_stopped_polling(client):
    pid = _open_desktop_perm(client)
    p = P.PERMS[pid]
    p["created"] = time.time() - 100                      # 建立很久、從沒人來問
    d = client.get("/api/pending").json()
    assert d["n_open"] == 0 and d["n_gone"] == 1 and d["items"][0]["waiter_gone"] is True
    assert client.get("/api/rooms").json()["pending_perms"] == []   # 橫幅不列它
    p["last_poll"] = time.time()                          # hook 剛來輪詢過
    d = client.get("/api/pending").json()
    assert d["n_open"] == 1 and d["items"][0]["waiter_gone"] is False
    assert [c["id"] for c in client.get("/api/rooms").json()["pending_perms"]] == [pid]


def test_pending_endpoint_lists_phone_asks_with_their_room(client):
    run = A.Run("run-1", "slug", "sid-phone", "C:/x")
    A.register(run, "claude")
    r = client.post("/api/ask", json={"run_id": "run-1", "tool_input": {"questions": [{"question": "要推嗎"}]}})
    aid = r.json()["ask_id"]
    A.ASKS[aid]["last_poll"] = time.time()
    items = client.get("/api/pending").json()["items"]
    assert [(c["kind"], c["sid"], c["tool"], c["run_id"]) for c in items] == [("ask", "sid-phone", "AskUserQuestion", "run-1")]
    assert [c["id"] for c in client.get("/api/rooms").json()["pending_perms"]] == [aid]
    # run 結束後就不列
    asyncio.run(_emit(run, {"kind": "done", "ok": True}))
    assert client.get("/api/pending").json()["items"] == []


def test_send_with_client_msg_id_runs_once_and_rejects_conflicts(client, monkeypatch, tmp_path):
    started = []

    async def fake_run_claude(run, text, mode, extra):
        started.append(text)
        await _emit(run, {"kind": "done", "ok": True, "sid": run.sid})

    monkeypatch.setattr(A, "run_claude", fake_run_claude)
    body = {"text": "推上去", "project": str(tmp_path), "engine": "claude", "client_msg_id": "m-1"}
    r1 = client.post("/api/send", json=body).json()
    r2 = client.post("/api/send", json=body).json()
    assert r2["run_id"] == r1["run_id"] and r2["dedup"] is True
    assert started == ["推上去"] and len(RUNS) == 1
    r3 = client.post("/api/send", json=dict(body, text="不要推"))
    assert r3.status_code == 409
    # 建 run 之前就失敗的送出會放掉編號：改好再送不算衝突
    bad = client.post("/api/send", json={"text": "x", "project": str(tmp_path), "engine": "nope", "client_msg_id": "m-2"})
    assert bad.status_code == 400
    ok = client.post("/api/send", json={"text": "x", "project": str(tmp_path), "engine": "claude", "client_msg_id": "m-2"})
    assert ok.status_code == 200 and len(started) == 2


def test_send_same_id_same_text_new_room_in_another_project_is_not_deduped(client, monkeypatch, tmp_path):
    """新對話還沒有 sid：同一個編號、同一句送到另一個專案，不能被當成重送接到第一個專案那個 run（那邊根本沒跑）。"""
    started = []

    async def fake_run_claude(run, text, mode, extra):
        started.append(run.cwd)
        await _emit(run, {"kind": "done", "ok": True, "sid": run.sid})

    monkeypatch.setattr(A, "run_claude", fake_run_claude)
    pa, pb = tmp_path / "proj-a", tmp_path / "proj-b"
    pa.mkdir()
    pb.mkdir()
    body = {"text": "幫我把貓咪排成一列", "engine": "claude", "client_msg_id": "m-x"}
    r1 = client.post("/api/send", json=dict(body, project=str(pa))).json()
    r2 = client.post("/api/send", json=dict(body, project=str(pb)))
    assert r2.status_code == 409 or r2.json()["run_id"] != r1["run_id"]
    assert client.post("/api/send", json=dict(body, project=str(pa))).json()["run_id"] == r1["run_id"]   # 同專案重送照樣去重
    assert started == [str(pa)]


def test_send_new_room_with_name_passes_it_as_the_session_name(client, monkeypatch, tmp_path):
    """一鍵交接開的新對話沿用舊名字：name 變成 claude 的 --name（寫進紀錄檔的 custom-title），換行收成空白。"""
    got = []

    async def fake_run_claude(run, text, mode, extra):
        got.append(list(extra))
        await _emit(run, {"kind": "done", "ok": True, "sid": run.sid})

    monkeypatch.setattr(A, "run_claude", fake_run_claude)
    client.post("/api/send", json={"text": "接手", "project": str(tmp_path), "engine": "claude", "name": "週報\n草稿"})
    assert got[-1][-2:] == ["--name", "週報 草稿"]
    client.post("/api/send", json={"text": "一般新對話", "project": str(tmp_path), "engine": "claude"})
    assert "--name" not in got[-1]


def test_two_edits_in_one_conversation_get_two_cards(client):
    """Edit 沒有指令字串可對：「同一題接上既有卡」不能把第二個 Edit 接到第一張卡上（按一次等於答兩題）。"""
    sid = "abcdef01-2222-3333-4444-555555555555"
    body = {"session_id": sid, "tool_name": "Edit", "event": "PermissionRequest"}
    edit = {"old_string": "1", "new_string": "2"}
    a = client.post("/api/perm", json=dict(body, tool_input=dict(edit, file_path="C:/a.py"))).json()
    b = client.post("/api/perm", json=dict(body, tool_input=dict(edit, file_path="C:/b.py"))).json()
    assert a["perm_id"] != b["perm_id"]
    card = next(c for c in client.get("/api/pending").json()["items"] if c["id"] == b["perm_id"])
    assert card["label"] == "修改檔案" and card["detail"] == "C:/b.py"
    assert [s["label"] for s in card["sections"]] == ["原本", "改成"]


def test_attended_flag_is_kept_restored_and_set_when_the_hook_joins_a_notify_card(client):
    """「桌面也跳了同一個框」只在 mod 說有人操作時屬實：旗標要跟著卡片走（含重啟載回、接上危險指令 hook 先開的卡）。"""
    sid = "abcdef01-2222-3333-4444-555555555555"
    base = {"session_id": sid, "tool_name": "Bash", "tool_input": {"command": "git push"}}
    note = client.post("/api/perm", json=dict(base, notify_only=True, reason="危險")).json()["perm_id"]
    assert P._perm_card(note, P.PERMS[note])["attended"] is False     # 危險指令 hook 不知道 → 不宣稱
    joined = client.post("/api/perm", json=dict(base, event="PermissionRequest", attended=True)).json()["perm_id"]
    assert joined == note and P._perm_card(note, P.PERMS[note])["attended"] is True
    cron = client.post("/api/perm", json=dict(base, tool_input={"command": "ls"}, event="PermissionRequest",
                                              attended=False)).json()["perm_id"]
    P.PERMS.clear()
    P.restore_perms()
    cards = {c["perm_id"]: c["attended"] for c in P.pending_perms(sid)}
    assert cards == {note: True, cron: False}


def _row(pid):
    import json
    r = S._q("SELECT payload, answer, by FROM pending WHERE id=?", (pid,)).fetchone()
    return json.loads(r[0]), (json.loads(r[1]) if r[1] else None), r[2]


SECRET = "API_KEY=sk-test-" + "z" * 3000


def test_answered_card_drops_tool_input_from_state_db_but_keeps_the_summary(client):
    """卡片答完：state.sqlite 那份把工具輸入（寫檔全文、指令…）清掉，只留標題、工具名、重點那行、答案；
    手機那一小時內看的是記憶體那份，照樣完整。沒答的卡不清：重啟後要照樣看得到全文。"""
    sid = "abcdef01-2222-3333-4444-555555555555"
    w = client.post("/api/perm", json={"session_id": sid, "tool_name": "Write", "event": "PermissionRequest",
                                       "tool_input": {"file_path": "C:/p/.env", "content": SECRET}}).json()["perm_id"]
    b = _open_desktop_perm(client, cmd="echo " + SECRET)
    payload, _, _ = _row(w)
    assert payload["sections"][0]["text"] == SECRET          # 沒答：全文落地，重啟載得回來
    P.PERMS.clear()
    assert P.restore_perms() == 2 and P.PERMS[w]["sections"][0]["text"] == SECRET
    assert client.post(f"/api/perm/{w}/answer", json={"decision": "allow"}).json()["ok"] is True
    assert client.post(f"/api/perm/{b}/answer", json={"decision": "ask", "by": "timeout"}).json()["ok"] is True
    for pid in (w, b):
        payload, answer, _ = _row(pid)
        assert SECRET not in str(payload), pid     # 重點那一行（指令開頭 160 字以內）照留
        assert payload["tool"] in ("Write", "Bash") and payload["label"] and answer["decision"] in ("allow", "ask")
    assert _row(w)[0]["detail"] == "C:/p/.env"
    # 記憶體那份（手機鎖卡片、一小時內回看用）不動
    assert P.PERMS[w]["sections"][0]["text"] == SECRET
    assert [c["sections"][0]["text"] for c in P.pending_perms(sid, answered=True) if c["perm_id"] == w] == [SECRET]


def test_desktop_answered_and_expired_cards_are_scrubbed_too(client, tmp_path):
    from helpers import assistant, tool_result, tool_use, write_jsonl
    sid = "abcdef01-2222-3333-4444-555555555555"
    pid = _open_desktop_perm(client, cmd="echo " + SECRET)
    write_jsonl(tmp_path / "slug" / (sid + ".jsonl"), [assistant([tool_use("Bash", {"command": "echo " + SECRET}, "u1")]),
                                                      tool_result("u1", "ok")])
    P.PERMS[pid]["created"] = time.time() - 10
    P.pending_perms(sid)                                       # 對帳發現桌面已按
    assert P.PERMS[pid]["by"] == "desktop" and SECRET not in str(_row(pid)[0])
    old = _open_desktop_perm(client, cmd="cat " + SECRET)
    P.PERMS[old]["created"] = time.time() - P.PERM_TTL - 1    # 沒人理、過期作廢
    P.pending_perms()
    assert old not in P.PERMS and SECRET not in str(_row(old)[0]) and _row(old)[0]["tool"] == "Bash"


def test_phone_run_card_content_is_scrubbed_from_db_events_after_answer_and_on_restart(client):
    run = A.Run("run-sec", "slug", "sid-sec", "C:/x")
    A.register(run, "claude")
    pid = client.post("/api/perm", json={"run_id": "run-sec", "tool_name": "Write",
                                         "tool_input": {"file_path": "C:/a", "content": SECRET}}).json()["perm_id"]
    left = client.post("/api/perm", json={"run_id": "run-sec", "tool_name": "Write",
                                          "tool_input": {"file_path": "C:/b", "content": SECRET}}).json()["perm_id"]
    assert client.post(f"/api/perm/{pid}/answer", json={"decision": "deny"}).json()["ok"] is True
    ev = [e for e in S.events_for("run-sec") if e.get("perm_id") == pid and e["kind"] == "perm"]
    assert len(ev) == 1 and SECRET not in str(ev[0]) and ev[0]["detail"] == "C:/a"
    assert any(SECRET in str(e) for e in run.events if e.get("perm_id") == pid)   # 記憶體裡的事件流照樣完整
    # 手機 run 的卡重啟後不載回（run 已經跟著舊伺服器結束）：那份全文也一起清掉，不留七天
    P.PERMS.clear()
    P.restore_perms()
    assert SECRET not in str(_row(left)[0])
    assert all(SECRET not in str(e) for e in S.events_for("run-sec") if e.get("perm_id") == left)


def test_unattended_timeout_is_recorded_as_dropped_not_handed_to_a_desktop_dialog(client):
    """沒人看著的 claude -p 沒有桌面的框：等滿 24 小時的卡要記成「放掉了」，不能說改由桌面處理。"""
    sid = "abcdef01-2222-3333-4444-555555555555"
    base = {"session_id": sid, "tool_name": "Bash", "event": "PermissionRequest"}
    cron = client.post("/api/perm", json=dict(base, tool_input={"command": "a"}, attended=False)).json()["perm_id"]
    desk = client.post("/api/perm", json=dict(base, tool_input={"command": "b"}, attended=True)).json()["perm_id"]
    old = client.post("/api/perm", json=dict(base, tool_input={"command": "c"})).json()["perm_id"]   # 不知道（perm-bridge.js）
    for pid in (cron, desk, old):
        client.post(f"/api/perm/{pid}/answer", json={"decision": "ask", "by": "timeout"})
    assert [P.PERMS[p]["by"] for p in (cron, desk, old)] == ["expired", "timeout", "timeout"]
    assert _row(cron)[2] == "expired"


def test_new_card_does_not_take_an_old_identical_commands_result_as_the_desktop_answer(client, tmp_path):
    """開卡時紀錄裡只有上一次一模一樣指令的「呼叫＋結果」（這次的還沒寫進去）：卡片不能被鎖成已在桌面按了。"""
    from helpers import assistant, tool_result, tool_use, write_jsonl
    sid = "abcdef01-2222-3333-4444-555555555555"
    write_jsonl(tmp_path / "slug" / (sid + ".jsonl"), [assistant([tool_use("Bash", {"command": "git push"}, "old")]),
                                                      tool_result("old", "pushed")])
    pid = _open_desktop_perm(client, cmd="git push")
    P.PERMS[pid]["created"] = time.time() - 10
    assert [c["perm_id"] for c in P.pending_perms(sid)] == [pid] and P.PERMS[pid]["answer"] is None
    P.PERMS.clear()
    P.restore_perms()                                           # 重啟載回後也記得哪些是舊的
    P.PERMS[pid]["created"] = time.time() - 10
    assert [c["perm_id"] for c in P.pending_perms(sid)] == [pid]
