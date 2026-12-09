"""伺服器端路由層的兩件事——電腦正忙時送的第一句要在工作上標記、
對話是小外掛更新前開的時候換模型與停止怎麼說。"""
import pytest
from fastapi.testclient import TestClient
from helpers import assistant, write_jsonl

from claude_chat import api as A
from claude_chat import peer as PEER
from claude_chat import rooms as R
from claude_chat.config import CONFIG
from claude_chat.runs import BY_SESSION

OLD = "這個對話是在小外掛更新前打開的，把它關掉重開就可以。"


@pytest.fixture
def client(monkeypatch):
    monkeypatch.setitem(CONFIG, "auth_token", "")
    return TestClient(A.app)


def test_first_send_to_a_busy_desktop_marks_the_run_as_queued_behind_that_turn(client, tmp_path, monkeypatch):
    """回給手機 queued:"main" 的同一個判斷要寫在工作上（run.behind）：run_peer 憑它知道電腦那一輪的收尾不是這句的收尾。"""
    sid = "dddddddd-0000-0000-0000-000000000032"
    monkeypatch.setattr(R, "PROJECTS_DIR", tmp_path)
    write_jsonl(tmp_path / "slug" / (sid + ".jsonl"), [assistant("之前的")])
    peer = {"pid": 1, "sock": "x", "token": "t", "name": "d", "cwd": str(tmp_path), "started": 5}
    monkeypatch.setattr(A, "live_peer_for", lambda s: peer)
    busy, seen = {"v": True}, []
    monkeypatch.setattr(A, "_busy", lambda s, p: busy["v"])

    async def fake_run_peer(run, text, peer, path, fallback=None, priority="next"):
        seen.append((text, run.behind))
    monkeypatch.setattr(A, "run_peer", fake_run_peer)

    def send(**kw):
        BY_SESSION.pop(sid, None)   # 假的 run_peer 不會自己收工
        return client.post("/api/send", json=dict({"sid": sid, "slug": "slug"}, **kw)).json()
    try:
        assert send(text="排我")["queued"] == "main"
        busy["v"] = None             # 沒有 mod 可問：一般的送出
        assert "queued" not in send(text="直接做")
        busy["v"] = True             # 明講打斷：不是排隊
        assert "queued" not in send(text="先做這個", interrupt=True)
        assert seen == [("排我", True), ("直接做", False), ("先做這個", False)]
    finally:
        BY_SESSION.pop(sid, None)
        for rid in [k for k, v in A.RUNS.items() if v.sid == sid]:
            A.RUNS.pop(rid, None)


def test_switching_model_on_a_conversation_opened_before_the_mod_update_says_to_reopen_it(client, monkeypatch):
    monkeypatch.setattr(PEER, "live_peer_for", lambda sid: {"pid": 1, "sock": "x", "token": "t", "started": 5})
    monkeypatch.setattr(PEER, "ctl_ready", lambda peer: False)
    r = client.post("/api/peer-set", json={"sid": "s-old", "effort": "low"})
    assert r.status_code == 409 and r.json()["detail"] == OLD


def test_stop_on_a_watched_conversation_that_cannot_take_the_ticket_says_the_same_sentence(client, monkeypatch):
    async def no_ticket(sid):
        return None
    monkeypatch.setattr(A, "stop_send", no_ticket)
    r = client.post("/api/peer-stop", json={"sid": "s-old"}).json()
    assert r["ok"] is False and OLD in r["error"] and "Esc" in r["error"] and "上線前" not in r["error"]
    # 票沒被處理的原因不只這一種：不能講成肯定句，害本人去重開一個其實沒問題的對話
    assert r["error"].startswith("手機停不了這個對話。常見的原因：") and "也可能是它現在沒有在電腦上開著" in r["error"]
