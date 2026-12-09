"""手機房間跟上電腦那邊的實際狀態：
A. 桌面對話清過（/clear、自動交接）換了新的紀錄檔 → history／tail 回 moved_to，send 不接舊段；
B. history／tail 多回「電腦那邊現況」（模型、思考力度、權限模式、開著沒、在不在跑），執行中優先聽 mod 的。"""
import os
import time

import pytest
from fastapi.testclient import TestClient
from helpers import user, write_jsonl

from claude_chat import api as A
from claude_chat import history as Hh
from claude_chat import peer as P
from claude_chat import rooms as R
from claude_chat.config import CONFIG

OLD = "aaaaaaaa-0000-0000-0000-0000000000a1"
NEW = "aaaaaaaa-0000-0000-0000-0000000000a2"


def asst(text, model="claude-opus-5-5", **extra):
    return {"type": "assistant", "timestamp": "2026-12-01T01:00:00.000Z",
            "message": {"role": "assistant", "model": model, "content": [{"type": "text", "text": text}]}, **extra}


@pytest.fixture
def client(monkeypatch):
    monkeypatch.setitem(CONFIG, "auth_token", "")
    monkeypatch.setattr(P, "OBS", {})
    monkeypatch.setattr(P, "MODE_SEEN", {})
    monkeypatch.setattr(A, "live_peer_for", lambda sid: None)
    monkeypatch.setattr(Hh, "_desk_cache", {})
    return TestClient(A.app)


@pytest.fixture
def cleared(tmp_path, monkeypatch):
    """OLD 是桌面對話 local_x 清之前那段，NEW 是它現在這段。"""
    monkeypatch.setattr(R, "PROJECTS_DIR", tmp_path)
    write_jsonl(tmp_path / "slug" / (OLD + ".jsonl"), [user("舊段"), asst("舊段的回覆")])
    write_jsonl(tmp_path / "slug" / (NEW + ".jsonl"), [user("新段"), asst("新段的回覆")])
    reg = {NEW: {"local_id": "local_x", "pm": ""}}
    gens = {OLD: "local_x", NEW: "local_x"}
    monkeypatch.setattr(R, "desktop_registry", lambda: reg)
    monkeypatch.setattr(R, "desktop_gens", lambda: gens)
    return tmp_path, reg, gens


# ---------- A. 清過對話之後跟到新的一段 ----------

def test_history_and_tail_point_an_old_segment_to_the_new_one(client, cleared):
    want = {"sid": NEW, "slug": "slug"}
    assert client.get("/api/history/slug/" + OLD).json()["moved_to"] == want
    assert client.get("/api/tail/slug/" + OLD).json()["moved_to"] == want
    # 新段自己不會被指去別處
    assert client.get("/api/history/slug/" + NEW).json()["moved_to"] is None
    assert client.get("/api/tail/slug/" + NEW).json()["moved_to"] is None


def test_new_segment_in_another_project_folder_is_found(client, cleared):
    tmp, _, _ = cleared
    (tmp / "other").mkdir()
    (tmp / "slug" / (NEW + ".jsonl")).rename(tmp / "other" / (NEW + ".jsonl"))
    assert client.get("/api/tail/slug/" + OLD).json()["moved_to"] == {"sid": NEW, "slug": "other"}


@pytest.mark.parametrize("case", ["no_gens", "two_candidates", "old_still_current", "new_file_missing"])
def test_moved_to_stays_quiet_when_the_mapping_is_not_certain(client, cleared, case):
    tmp, reg, gens = cleared
    if case == "no_gens":
        gens.pop(OLD)
    elif case == "two_candidates":   # 同一個桌面對話對到兩筆一樣新的登錄：真的分不出哪段是目前的
        reg[NEW]["last"] = 500.0
        reg["aaaaaaaa-0000-0000-0000-0000000000a3"] = {"local_id": "local_x", "last": 500.0}
        write_jsonl(tmp / "slug" / "aaaaaaaa-0000-0000-0000-0000000000a3.jsonl", [user("另一段")])   # 兩段的檔都在
    elif case == "old_still_current":   # 登錄檔裡它自己就是這個對話最新的那段
        reg[NEW]["last"] = 200.0
        reg[OLD] = {"local_id": "local_x", "last": 300.0}
    elif case == "new_file_missing":
        (tmp / "slug" / (NEW + ".jsonl")).unlink()
    assert client.get("/api/history/slug/" + OLD).json()["moved_to"] is None
    assert client.get("/api/tail/slug/" + OLD).json()["moved_to"] is None


def test_frozen_entry_left_in_the_old_account_folder_does_not_block_the_move(client, cleared):
    """換過帳號：舊帳號資料夾還留著同一個桌面對話的一筆凍結登錄（舊的 cli id、很久沒動）。
    取最近有動靜的那筆當目前那段，不因為對到兩筆就放棄。"""
    _, reg, _ = cleared
    reg[NEW]["last"] = 2000.0
    reg["aaaaaaaa-0000-0000-0000-0000000000a0"] = {"local_id": "local_x", "last": 1000.0}
    want = {"sid": NEW, "slug": "slug"}
    assert client.get("/api/history/slug/" + OLD).json()["moved_to"] == want
    assert client.get("/api/tail/slug/" + OLD).json()["moved_to"] == want


def test_the_frozen_segment_itself_follows_to_the_newest_one(client, cleared):
    """手機停在的正好是凍結在舊帳號資料夾的那段（它自己也在登錄檔裡，只是比較舊）。"""
    _, reg, _ = cleared
    reg[NEW]["last"] = 2000.0
    reg[OLD] = {"local_id": "local_x", "last": 1000.0}
    assert client.get("/api/tail/slug/" + OLD).json()["moved_to"] == {"sid": NEW, "slug": "slug"}


def test_tail_does_not_move_while_the_phone_is_still_running_the_old_segment(client, cleared):
    from claude_chat.runs import BY_SESSION, RUNS, Run
    run = Run("r-old-t", "slug", OLD, "C:\\w")
    RUNS[run.id], BY_SESSION[OLD] = run, run.id
    try:
        assert client.get("/api/tail/slug/" + OLD).json()["moved_to"] is None
    finally:
        RUNS.pop(run.id, None)
        BY_SESSION.pop(OLD, None)


def test_no_move_while_the_phone_is_still_running_the_old_segment(client, cleared):
    from claude_chat.runs import BY_SESSION, RUNS, Run
    run = Run("r-old", "slug", OLD, "C:\\w")
    RUNS[run.id], BY_SESSION[OLD] = run, run.id
    try:
        assert client.get("/api/history/slug/" + OLD).json()["moved_to"] is None
    finally:
        RUNS.pop(run.id, None)
        BY_SESSION.pop(OLD, None)


def test_send_to_old_segment_is_refused_while_the_new_one_is_open_on_the_desktop(client, cleared, monkeypatch):
    started = []

    async def fake_claude(run, text, mode, extra):
        started.append(run.sid)

    async def fake_peer(*a, **k):
        started.append("peer")

    monkeypatch.setattr(A, "run_claude", fake_claude)
    monkeypatch.setattr(A, "run_peer", fake_peer)
    monkeypatch.setattr(A, "live_peer_for", lambda sid: {"pid": 1, "started": 5} if sid == NEW else None)
    r = client.post("/api/send", json={"text": "接著做", "sid": OLD, "slug": "slug", "client_msg_id": "m-old"})
    assert r.status_code == 409 and "新的一段" in r.json()["detail"]
    assert started == []   # 沒有另起行程去接舊段
    # 被拒的那句編號放掉：手機接到新段後用同一句再送，不算衝突
    from claude_chat import store
    assert store.message_claim("m-old", NEW, "x")[0] == "new"


def test_send_to_old_segment_still_works_when_the_new_one_is_not_open(client, cleared, monkeypatch):
    started = []

    async def fake_claude(run, text, mode, extra):
        started.append(run.sid)

    monkeypatch.setattr(A, "run_claude", fake_claude)
    r = client.post("/api/send", json={"text": "接著做", "sid": OLD, "slug": "slug"})
    assert r.status_code == 200 and started == [OLD]


# ---------- B. 電腦那邊現況 ----------

def test_desk_state_reads_model_effort_and_mode_from_the_transcript(client, tmp_path, monkeypatch):
    monkeypatch.setattr(R, "PROJECTS_DIR", tmp_path)
    write_jsonl(tmp_path / "slug" / (OLD + ".jsonl"), [
        user("改這個", permissionMode="bypassPermissions"),
        user("再改", permissionMode="acceptEdits"),
        asst("好", effort="high"),
        asst("系統插的", model="<synthetic>"),   # 不是真的模型回的，跳過
    ])
    d = client.get("/api/history/slug/" + OLD).json()["desk"]
    assert d["model"] == "claude-opus-5-5" and d["model_name"] == "Opus 5.5" and d["model_key"] == "opus55"
    assert d["effort"] == "high" and d["mode"] == "acceptEdits"
    assert d["live"] is False and d["executing"] is False
    assert client.get("/api/tail/slug/" + OLD).json()["desk"] == d


def test_desk_state_leaves_missing_fields_empty_and_falls_back_to_registry_mode(client, tmp_path, monkeypatch):
    monkeypatch.setattr(R, "PROJECTS_DIR", tmp_path)
    monkeypatch.setattr(A, "desktop_registry", lambda: {OLD: {"pm": "plan"}})
    write_jsonl(tmp_path / "slug" / (OLD + ".jsonl"), [user("hi"), asst("沒記力度", model="claude-haiku-4-5-20251001")])
    d = client.get("/api/history/slug/" + OLD).json()["desk"]
    assert d["model_name"] == "Haiku 4.5" and d["model_key"] == "haiku" and d["effort"] == "" and d["mode"] == "plan"


def test_desk_mode_prefers_the_mod_report_from_the_same_process(client, tmp_path, monkeypatch):
    monkeypatch.setattr(R, "PROJECTS_DIR", tmp_path)
    write_jsonl(tmp_path / "slug" / (OLD + ".jsonl"), [user("hi", permissionMode="acceptEdits"), asst("好")])
    monkeypatch.setattr(A, "live_peer_for", lambda sid: {"pid": 1, "started": 1000})
    P.MODE_SEEN[OLD] = ("bypassPermissions", 999)   # 上一個行程報的：不算
    d = client.get("/api/history/slug/" + OLD).json()["desk"]
    assert d["mode"] == "acceptEdits" and d["live"] is True and d["started"] == 1000
    P.MODE_SEEN[OLD] = ("bypassPermissions", 1000)
    assert client.get("/api/tail/slug/" + OLD).json()["desk"]["mode"] == "bypassPermissions"


def test_busy_follows_the_mod_when_this_process_has_it(client, tmp_path, monkeypatch):
    monkeypatch.setattr(R, "PROJECTS_DIR", tmp_path)
    f = write_jsonl(tmp_path / "slug" / (OLD + ".jsonl"), [user("hi"), asst("好")])
    old = time.time() - 600
    os.utime(f, (old, old))   # 檔案十分鐘沒動
    monkeypatch.setattr(A, "live_peer_for", lambda sid: {"pid": 1, "started": 1_000_000})
    P.OBS[OLD] = {"executing": True, "turn_id": "t", "since": 2000.0, "last": 2000.0, "last_kind": "turn.start", "reason": ""}
    for url in ("/api/history/slug/", "/api/tail/slug/"):
        d = client.get(url + OLD).json()
        assert d["busy"] is True and d["desk"]["executing"] is True, url
    # mod 說跑完了：就算檔案剛被寫過（壓縮、背景通知）也不算執行中——前提是那個行程載到新版 mod
    P.observe(OLD, "turn.complete", ts=2001.0)
    os.utime(f, None)
    monkeypatch.setattr(P, "ctl_ready", lambda peer: True)
    d = client.get("/api/tail/slug/" + OLD).json()
    assert d["busy"] is False and d["desk"]["executing"] is False
    # 舊版 mod 會把子代理做完報成整個對話停了：它說「沒在跑」不算數，退回看檔案時間（跟排隊、停止鍵同一個判斷）
    monkeypatch.setattr(P, "ctl_ready", lambda peer: False)
    assert client.get("/api/tail/slug/" + OLD).json()["busy"] is True


def test_busy_ignores_reports_from_a_process_that_is_gone(client, tmp_path, monkeypatch):
    monkeypatch.setattr(R, "PROJECTS_DIR", tmp_path)
    f = write_jsonl(tmp_path / "slug" / (OLD + ".jsonl"), [user("hi"), asst("好")])
    old = time.time() - 600
    os.utime(f, (old, old))
    P.OBS[OLD] = {"executing": True, "turn_id": "t", "since": 2000.0, "last": 2000.0, "last_kind": "turn.start", "reason": ""}
    # 桌面沒開：回報的行程不在了
    d = client.get("/api/tail/slug/" + OLD).json()
    assert d["busy"] is False and d["desk"]["executing"] is False
    # 開著的是後來才起的另一個行程（沒有 mod 回報過）：退回看檔案時間
    monkeypatch.setattr(A, "live_peer_for", lambda sid: {"pid": 1, "started": 3_000_000})
    assert client.get("/api/tail/slug/" + OLD).json()["busy"] is False
    os.utime(f, None)
    assert client.get("/api/tail/slug/" + OLD).json()["busy"] is True
    # 舊行程報過「回合結束」（真的走 observe，留下回合回報的時間）、新行程什麼都沒報：一樣不能聽那筆舊回報說「沒在跑」
    monkeypatch.setattr(P, "ctl_ready", lambda peer: True)
    P.observe(OLD, "turn.complete", ts=2001.0)
    assert client.get("/api/tail/slug/" + OLD).json()["busy"] is True


@pytest.mark.parametrize("kind", ["mode", "receive"])
def test_busy_falls_back_to_file_time_when_the_mod_never_reported_a_turn(client, tmp_path, monkeypatch, kind):
    """伺服器在電腦那一輪跑到一半時重啟（記憶體清空），之後那個行程只報了權限模式或手機訊息抵達、
    沒報過回合開始／結束：不知道它在不在跑，退回看檔案時間，不要一律當成沒在跑。"""
    monkeypatch.setattr(R, "PROJECTS_DIR", tmp_path)
    write_jsonl(tmp_path / "slug" / (OLD + ".jsonl"), [user("hi"), asst("好")])   # 檔案剛寫過
    monkeypatch.setattr(A, "live_peer_for", lambda sid: {"pid": 1, "started": 1_000_000})
    monkeypatch.setattr(P, "live_peer_for", lambda sid: {"pid": 1, "started": 1_000_000})
    P.observe(OLD, kind, ts=2000.0, mode="acceptEdits" if kind == "mode" else "")
    d = client.get("/api/tail/slug/" + OLD).json()
    assert d["busy"] is True, kind
    # 之後報了回合結束：改聽 mod 的，檔案再新也不算在跑
    P.observe(OLD, "turn.complete", ts=2001.0)
    monkeypatch.setattr(P, "ctl_ready", lambda peer: True)   # 那個行程載到的是新版 mod
    assert client.get("/api/tail/slug/" + OLD).json()["busy"] is False


def test_desk_says_whether_the_room_was_ever_on_the_desktop(client, cleared, monkeypatch):
    """從沒上過電腦的房間（登錄檔、對照表都沒有它）不顯示「電腦上沒開著」那行，desktop 給前端判斷。"""
    tmp, _, _ = cleared
    monkeypatch.setattr(A, "desktop_registry", lambda: {NEW: {"local_id": "local_x"}})
    monkeypatch.setattr(A, "desktop_gens", lambda: {OLD: "local_x"})   # NEW 只在登錄檔（對照表還沒寫到它）、OLD 只在對照表
    write_jsonl(tmp / "slug" / "bbbbbbbb-0000-0000-0000-0000000000b1.jsonl", [user("手機開的"), asst("好")])
    assert client.get("/api/tail/slug/" + NEW).json()["desk"]["desktop"] is True
    assert client.get("/api/history/slug/" + OLD).json()["desk"]["desktop"] is True
    assert client.get("/api/tail/slug/bbbbbbbb-0000-0000-0000-0000000000b1").json()["desk"]["desktop"] is False


def test_home_cards_ignore_executing_reported_by_a_process_that_is_gone(monkeypatch):
    """工作台卡片接的是 observed_live：回報說在跑、但回報的行程已經關了，就不算執行中。"""
    monkeypatch.setattr(P, "OBS", {"h1": {"executing": True, "since": 2000.0, "last": 2000.0, "turn_id": "t",
                                          "last_kind": "turn.start", "reason": ""}})
    monkeypatch.setattr(P, "MODE_SEEN", {})
    monkeypatch.setattr(P, "live_peer_for", lambda sid: None)
    monkeypatch.setattr(A, "scan_rooms", lambda show_all=False: [
        {"sid": "h1", "slug": "p", "title": "A", "project_name": "P", "last_epoch": 1.0, "preview": "",
         "running": False, "busy": False}])
    monkeypatch.setattr(A, "pending_cards", lambda sid=None: [])
    card = A._home_build(False)["cards"][0]
    assert card["executing"] is False
    monkeypatch.setattr(P, "live_peer_for", lambda sid: {"started": 1_000_000})
    assert A._home_build(False)["cards"][0]["executing"] is True


def test_observed_live_drops_executing_from_a_dead_or_older_process(monkeypatch):
    monkeypatch.setattr(P, "OBS", {"s": {"executing": True, "since": 2000.0, "last": 2000.0}})
    monkeypatch.setattr(P, "MODE_SEEN", {})
    monkeypatch.setattr(P, "live_peer_for", lambda sid: None)
    assert P.observed_live("s")["executing"] is False and P.OBS["s"]["executing"] is True   # 不改記憶體裡的原始回報
    monkeypatch.setattr(P, "live_peer_for", lambda sid: {"started": 1_000_000})
    assert P.observed_live("s")["executing"] is True
    monkeypatch.setattr(P, "live_peer_for", lambda sid: {"started": 3_000_000})
    assert P.observed_live("s")["executing"] is False
    assert P.observed_live("nobody") is None


def test_room_list_busy_follows_the_mod_for_live_desktop_rooms(monkeypatch):
    from conftest import SEED_SID_A
    monkeypatch.setattr(P, "OBS", {})
    monkeypatch.setattr(P, "MODE_SEEN", {})
    monkeypatch.setattr(P, "live_peer_for", lambda sid: {"started": 1000} if sid == SEED_SID_A else None)
    monkeypatch.setattr(P, "ctl_ready", lambda peer: True)   # 那個行程載到的是新版 mod：它說「沒在跑」才算數
    P.observe(SEED_SID_A, "turn.complete", ts=5.0)
    room = next(r for r in R.scan_rooms(show_all=True) if r["sid"] == SEED_SID_A)
    assert room["busy"] is False   # 這個行程報過回合結束、沒在跑：不管檔案多新
    P.observe(SEED_SID_A, "turn.start", ts=6.0)
    room = next(r for r in R.scan_rooms(show_all=True) if r["sid"] == SEED_SID_A)
    assert room["busy"] is True


def test_desk_meta_is_cached_by_size(tmp_path, monkeypatch):
    monkeypatch.setattr(Hh, "_desk_cache", {})
    f = write_jsonl(tmp_path / "x.jsonl", [asst("a", model="claude-sonnet-5", effort="low")])
    assert Hh.desk_meta(f)["model"] == "claude-sonnet-5"
    from helpers import append_jsonl
    append_jsonl(f, [asst("b", model="claude-fable-5-2", effort="max")])
    m = Hh.desk_meta(f)
    assert m["model"] == "claude-fable-5-2" and m["effort"] == "max"


def test_desk_meta_skips_sidechain_records(tmp_path, monkeypatch):
    """子代理的紀錄（isSidechain）用的模型與模式不是這個對話的。"""
    monkeypatch.setattr(Hh, "_desk_cache", {})
    f = write_jsonl(tmp_path / "x.jsonl", [
        user("主線", permissionMode="acceptEdits"),
        asst("主線回覆", model="claude-opus-5-5", effort="high"),
        user("子代理", permissionMode="plan", isSidechain=True),
        asst("子代理回覆", model="claude-haiku-4-5", effort="low", isSidechain=True),
    ])
    m = Hh.desk_meta(f)
    assert m["model"] == "claude-opus-5-5" and m["effort"] == "high" and m["mode"] == "acceptEdits"


def test_desk_meta_drops_the_half_line_at_the_start_of_the_scan_window(tmp_path, monkeypatch):
    """只讀檔尾一段時，視窗的第一行多半切在半中間，一律丟掉——就算那半行剛好解析得出來。"""
    import json
    monkeypatch.setattr(Hh, "_desk_cache", {})
    f = write_jsonl(tmp_path / "x.jsonl", [user("視窗裡只有使用者的話")])
    tail = f.read_bytes()
    half = json.dumps(asst("被切到的", model="claude-sonnet-5")).encode()   # 視窗從這裡開始：前面那截不在視窗裡
    f.write_bytes(b'{"type":"progress","data":' + half + b"\n" + tail)
    monkeypatch.setattr(Hh, "DESK_SCAN_BYTES", len(half) + 1 + len(tail))
    assert Hh.desk_meta(f)["model"] == ""   # 視窗裡沒有完整的模型回覆：不知道就空著，不拿半行充數


@pytest.mark.parametrize("mid,name", [("claude-opus-5-5", "Opus 5.5"), ("claude-sonnet-5", "Sonnet 5"),
                                      ("claude-haiku-4-5-20251001", "Haiku 4.5"), ("weird", "weird"), ("", "")])
def test_model_name_is_human_readable(mid, name):
    assert Hh.model_name(mid) == name
