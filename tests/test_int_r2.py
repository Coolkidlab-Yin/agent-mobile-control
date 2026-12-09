"""伺服器端的幾個小問題：授權卡答完清得乾不乾淨、同一題同時送來兩次、接上舊卡時的對帳、
形狀不對的紀錄行、逾時的說法、開房接回時「還沒落地的句子」清單。"""
import asyncio
import json
import time

import httpx
import pytest
from fastapi.testclient import TestClient
from helpers import assistant, tool_result, tool_use, write_jsonl

from claude_chat import api as A
from claude_chat import perm as P
from claude_chat import store as S
from claude_chat.config import CONFIG
from claude_chat.runs import BY_SESSION, RUNS

SID = "abcdef01-2222-3333-4444-555555555555"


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


def _row(pid):
    return json.loads(S._q("SELECT payload FROM pending WHERE id=?", (pid,)).fetchone()[0])


def _open(client, tool, inp, **kw):
    r = client.post("/api/perm", json=dict({"session_id": SID, "tool_name": tool, "event": "PermissionRequest",
                                            "tool_input": inp}, **kw))
    assert r.status_code == 200, r.text
    return r.json()["perm_id"]


# ---------- 答完清內容 ----------

@pytest.mark.parametrize("tool,inp", [
    ("mcp__x__send", {"body": "TOKEN-" + "Z9" * 1500}),
    ("WebFetch", {"url": "https://e.test/?k=TOKEN-" + "Z9" * 1500, "prompt": "p"}),
    ("WebSearch", {"query": "TOKEN-" + "Z9" * 1500}),
])
def test_answered_card_keeps_only_a_short_summary_line_for_tools_whose_summary_is_the_whole_input(client, tool, inp):
    """外掛工具、讀網頁、上網搜尋的「重點那一行」就是整段輸入或整條網址：答完只留開頭 160 字，不是整段留七天。"""
    pid = _open(client, tool, inp)
    assert len(_row(pid)["detail"]) > 3000                      # 還沒答：卡片要完整內容
    client.post(f"/api/perm/{pid}/answer", json={"decision": "deny"})
    row = _row(pid)
    assert len(row["detail"]) == S.DETAIL_KEEP and "Z9" * 200 not in json.dumps(row, ensure_ascii=False)
    assert row["tool"] == tool and row["label"]


def test_answered_card_content_is_gone_from_the_database_files_not_just_from_the_table(client):
    """清掉的全文不能還躺在 state.sqlite 或它的 WAL 檔的原始位元組裡（檔案被備份或拿走時照樣讀得到）。"""
    secret = "API_KEY=sk-probe-" + "Q7" * 1600
    pid = _open(client, "Write", {"file_path": "C:/p/.env", "content": secret})
    needle = secret[:60].encode()
    assert any(needle in open(str(S.DB_PATH) + sfx, "rb").read() for sfx in ("", "-wal"))   # 答之前確實寫進檔案了
    assert client.post(f"/api/perm/{pid}/answer", json={"decision": "allow"}).json()["ok"]
    for sfx in ("", "-wal"):
        try:
            raw = open(str(S.DB_PATH) + sfx, "rb").read()
        except OSError:
            raw = b""
        assert needle not in raw, "答完之後全文還在 state.sqlite%s 裡" % sfx


def test_scrubbed_card_that_gets_loaded_back_after_a_restart_does_not_break_the_lists(client):
    """清過內容的列正常不會被載回；萬一載回（卡片被接上時資料庫的建立時間被更新、記憶體那份先過期），
    首頁與待答清單不能整個報錯。"""
    pid = client.post("/api/perm", json={"session_id": SID, "tool_name": "Bash", "tool_input": {"command": "rm -rf y"},
                                         "notify_only": True, "reason": "危險"}).json()["perm_id"]
    S.pending_scrub(pid)
    row = _row(pid)
    assert row["sections"] == [] and row["preview"] == "" and row["command"] is None
    P.PERMS.clear()
    assert P.restore_perms() == 1
    assert [c["perm_id"] for c in P.pending_perms()] == [pid]
    assert client.get("/api/pending").status_code == 200 and client.get("/api/home").status_code == 200


def test_desktop_card_shown_in_a_phone_run_whose_stored_sid_differs_is_scrubbed_there_too(client):
    """桌面的卡塞進同房正在跑的手機工作：手機開的新對話，資料庫裡那個工作的 sid 是空的（或舊的），
    答完照卡片上記的工作編號找，那份事件也要清。"""
    secret = "ENVSECRET-" + "K3" * 1500
    run = A.Run("run-other", "slug", "other-sid-0000", "C:/x")
    A.register(run, "claude")
    BY_SESSION[SID] = "run-other"
    pid = _open(client, "Write", {"file_path": "C:/p/.env", "content": secret})
    evs = [e for e in S.events_for("run-other") if e.get("perm_id") == pid]
    assert len(evs) == 1 and secret in json.dumps(evs[0], ensure_ascii=False)
    client.post(f"/api/perm/{pid}/answer", json={"decision": "allow"})
    evs = [e for e in S.events_for("run-other") if e.get("perm_id") == pid]
    assert len(evs) == 1 and secret not in json.dumps(evs[0], ensure_ascii=False)


# ---------- 開卡 ----------

def test_the_same_question_sent_twice_at_the_same_moment_opens_one_card(client, tmp_path):
    """同一對話同一瞬間對同一個指令送兩次：第二次要接上第一張，不是開第二張（手機要按兩次）。"""
    recs = []
    for i in range(300):   # 紀錄檔要有點內容，開卡時讀它才真的會讓出執行權
        recs += [assistant([tool_use("Bash", {"command": "echo %d " % i + "x" * 300}, "u%d" % i)]),
                 tool_result("u%d" % i, "ok")]
    write_jsonl(tmp_path / "slug" / (SID + ".jsonl"), recs)
    body = {"session_id": SID, "tool_name": "Bash", "event": "PermissionRequest",
            "tool_input": {"command": "git push origin main"}}

    async def go():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=A.app), base_url="http://127.0.0.1") as c:
            rs = await asyncio.gather(c.post("/api/perm", json=body), c.post("/api/perm", json=body))
            return [r.json()["perm_id"] for r in rs]
    for _ in range(5):
        P.PERMS.clear()
        assert len(set(asyncio.run(go()))) == 1


def test_old_notice_card_joined_by_a_later_identical_command_does_not_take_the_earlier_result(client, tmp_path):
    """危險指令的通知卡當時沒被接上，那次呼叫在桌面按了、跑完了。之後同一個指令再來一次、接上這張舊卡：
    紀錄裡只有上一次的呼叫與結果，不能被當成這次已經在桌面按了。"""
    f = tmp_path / "slug" / (SID + ".jsonl")
    write_jsonl(f, [assistant("hi")])
    cmd = {"command": "rm -rf x"}
    n = client.post("/api/perm", json={"session_id": SID, "tool_name": "Bash", "tool_input": cmd,
                                       "notify_only": True, "reason": "危險"}).json()["perm_id"]
    write_jsonl(f, [assistant([tool_use("Bash", cmd, "first")]), tool_result("first", "done")])
    assert _open(client, "Bash", cmd, attended=True) == n and P.PERMS[n]["old_uses"] == ["first"]
    P.PERMS[n]["created"] = time.time() - 60
    P.pending_perms(SID)
    assert P.PERMS[n]["answer"] is None
    # 這次的呼叫與結果寫進來：才算桌面按了
    write_jsonl(f, [assistant([tool_use("Bash", cmd, "first")]), tool_result("first", "done"),
                    assistant([tool_use("Bash", cmd, "second")]), tool_result("second", "done")])
    P.PERMS[n]["checked"] = 0
    P.pending_perms(SID)
    assert (P.PERMS[n]["answer"], P.PERMS[n]["by"]) == ("allow", "desktop")


@pytest.mark.parametrize("line", ["[1,2,3]", "42", '{"type":"system","message":"hello"}',
                                  '{"type":"user","message":{"content":["x"]}}'])
def test_odd_lines_in_the_transcript_do_not_stop_a_card_from_opening_or_reconciling(client, tmp_path, line):
    f = tmp_path / "slug" / (SID + ".jsonl")
    f.parent.mkdir(parents=True, exist_ok=True)
    f.write_text(line + "\n", "utf-8")
    pid = _open(client, "Bash", {"command": "ls"})
    P.PERMS[pid]["created"] = time.time() - 60
    assert [c["perm_id"] for c in P.pending_perms(SID)] == [pid]


def test_timeout_that_carries_a_real_decision_is_not_written_up_as_dropped(client):
    """沒人看著的卡只有「逾時、沒人答」（decision=ask）才寫成放掉了；帶著允許／拒絕的不能說成沒人按。"""
    pid = _open(client, "Bash", {"command": "ls"}, attended=False)
    client.post(f"/api/perm/{pid}/answer", json={"decision": "allow", "by": "timeout"})
    assert (P.PERMS[pid]["answer"], P.PERMS[pid]["by"]) == ("allow", "timeout")
    pid = _open(client, "Bash", {"command": "ls -la"}, attended=False)
    client.post(f"/api/perm/{pid}/answer", json={"decision": "ask", "by": "timeout"})
    assert (P.PERMS[pid]["answer"], P.PERMS[pid]["by"]) == ("ask", "expired")


# ---------- 開房接回：還沒落地的句子 ----------

def test_waiting_list_drops_a_first_sentence_that_was_already_told_it_will_not_run_and_names_those_in_the_record():
    """第一句已經有下落（不等了、行程不在了）就不再列成排隊中；紀錄裡已經有的句子，編號另外交給手機（recorded），
    晚到的落地通知才不會照內文再畫一顆。"""
    run = A.Run("fakeW1", "slug", SID, "C:\\x")
    run.peer, run.started = True, time.time() - 10
    run.main_text = "第一句"
    run.queued, run.queued_text = {"m1": time.time(), "m2": time.time()}, {"m1": "甲", "m2": "第一行\n第二行"}
    now = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    items = [{"role": "user", "kind": "text", "text": "甲", "ts": now},
             {"role": "user", "kind": "text", "text": "第一行\n第二行", "ts": now}]
    rec = []
    assert A._waiting(run, items, rec) == [{"mid": "main", "text": "第一句"}] and rec == ["m1", "m2"]
    run.events.append({"kind": "queued", "mid": "main", "state": "failed", "unrun": True, "text": "電腦那邊的對話已經關了"})
    assert A._waiting(run, []) == [{"mid": "m1", "text": "甲"}, {"mid": "m2", "text": "第一行\n第二行"}]


# ---------- 整理資料庫失敗不能讓答卡變成「沒送到」；從來沒被答的卡也要清 ----------

def _break_checkpoint(monkeypatch):
    """答完後把 WAL 併回主檔的那一步，撞到同一條連線上讀到一半的查詢時 SQLite 會丟這個錯。"""
    import sqlite3
    real = S._q

    def q(sql, args=()):
        if sql.startswith("PRAGMA wal_checkpoint"):
            raise sqlite3.OperationalError("database table is locked")
        return real(sql, args)
    monkeypatch.setattr(S, "_q", q)


def _phone_run(rid):
    run = A.Run(rid, "slug", "sid-" + rid, "C:/x")
    A.register(run, "claude")
    return run


def test_answering_a_permission_card_succeeds_and_tells_the_phone_even_if_the_database_tidy_up_fails(client, monkeypatch):
    """整理失敗只是全文晚一點才從檔案裡消失；答案已經生效，手機不能看到「沒送到」而改按另一個。"""
    run = _phone_run("run-ck")
    secret = "KEEP-OUT-" + "K3" * 800
    pid = client.post("/api/perm", json={"run_id": "run-ck", "tool_name": "Write",
                                         "tool_input": {"file_path": "C:/a", "content": secret}}).json()["perm_id"]
    _break_checkpoint(monkeypatch)
    r = client.post(f"/api/perm/{pid}/answer", json={"decision": "allow"})
    assert r.status_code == 200 and r.json() == {"ok": True}
    assert any(e["kind"] == "perm_done" and e["perm_id"] == pid and e["decision"] == "allow" for e in run.events)
    assert secret not in json.dumps(_row(pid), ensure_ascii=False)   # 表裡的全文照樣清了


def test_answering_a_question_card_succeeds_even_if_the_database_tidy_up_fails(client, monkeypatch):
    run = _phone_run("run-ck2")
    aid = client.post("/api/ask", json={"run_id": "run-ck2",
                                        "tool_input": {"questions": [{"question": "要推嗎"}]}}).json()["ask_id"]
    _break_checkpoint(monkeypatch)
    r = client.post(f"/api/ask/{aid}/answer", json={"answers": {"要推嗎": "推"}})
    assert r.status_code == 200 and r.json() == {"ok": True}
    assert any(e["kind"] == "ask_done" and e["ask_id"] == aid for e in run.events)


def test_card_left_unanswered_when_its_phone_run_ends_is_scrubbed_as_soon_as_the_waiter_is_told(client):
    """手機工作在卡片還開著時結束：等答案的那邊拿到「工作結束了」的同時，落地的全文就清掉，不等 25 小時。"""
    run = _phone_run("run-end")
    secret = "ENV-SECRET-" + "E5" * 800
    pid = client.post("/api/perm", json={"run_id": "run-end", "tool_name": "Write",
                                         "tool_input": {"file_path": "C:/p/.env", "content": secret}}).json()["perm_id"]
    asyncio.run(A._emit(run, {"kind": "done", "ok": True}))
    assert client.get(f"/api/perm/{pid}").json() == {"decision": "deny", "reason": "run_ended"}
    assert secret not in json.dumps(_row(pid), ensure_ascii=False)
    assert all(secret not in json.dumps(e, ensure_ascii=False) for e in S.events_for("run-end"))


def test_second_card_let_through_by_allow_everything_is_scrubbed_too(client):
    """對第一張卡按「這次工作剩下的全部允許」時同時開著的另一張卡：它不會有自己的答案，放行的同時也要清。"""
    _phone_run("run-all")
    secret = "SECOND-CARD-" + "S8" * 800
    first = client.post("/api/perm", json={"run_id": "run-all", "tool_name": "Bash",
                                           "tool_input": {"command": "ls"}}).json()["perm_id"]
    second = client.post("/api/perm", json={"run_id": "run-all", "tool_name": "Write",
                                            "tool_input": {"file_path": "C:/b", "content": secret}}).json()["perm_id"]
    assert client.post(f"/api/perm/{first}/answer", json={"decision": "allow_all"}).json()["ok"]
    assert client.get(f"/api/perm/{second}").json()["decision"] == "allow"
    assert secret not in json.dumps(_row(second), ensure_ascii=False)
