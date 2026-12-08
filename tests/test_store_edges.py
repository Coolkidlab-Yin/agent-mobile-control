"""SQLite 狀態庫的邊角：最近一個 run、清理範圍（卡、去重鍵、天數）、「沒事了」可更新。每個測試用自己的 tmp 資料庫。"""
import time

import pytest

from claude_chat import store as S

DAY = 86400


@pytest.fixture(autouse=True)
def db(tmp_path):
    S.init(tmp_path / "state.sqlite")
    yield
    S.init(tmp_path / "state2.sqlite")


def test_last_run_is_the_newest_one():
    S.run_open("first", "sid-x", "slug", "C:/x", "claude")
    S._q("UPDATE runs SET started=? WHERE run_id='first'", (time.time() - 60,))
    S.run_open("second", "sid-x", "slug", "C:/x", "claude")
    assert S.last_run_for("sid-x")["run_id"] == "second"


def test_prune_drops_old_cards_and_message_keys_but_keeps_recent_ones():
    S.pending_put("p-old", "perm", None, "s", {"tool": "Bash"})
    S.pending_put("p-new", "perm", None, "s", {"tool": "Bash"})
    S._q("UPDATE pending SET created=? WHERE id='p-old'", (time.time() - 10 * DAY,))
    S.message_claim("m-old", "s", "h")
    S.message_claim("m-new", "s", "h")
    S._q("UPDATE messages SET created=? WHERE client_msg_id='m-old'", (time.time() - 10 * DAY,))
    S.prune(days=7)
    assert S.pending_last_poll("p-old") is None and S._q("SELECT id FROM pending").fetchall() == [("p-new",)]
    assert S._q("SELECT client_msg_id FROM messages").fetchall() == [("m-new",)]


def test_prune_counts_in_days_not_hours():
    S.run_open("three-days", "s", "slug", "C:/x", "claude")
    S._q("UPDATE runs SET started=? WHERE run_id='three-days'", (time.time() - 3 * DAY,))
    S.prune(days=7)
    assert S.last_run_for("s", within=7 * DAY)["run_id"] == "three-days"


def test_ack_can_be_moved_forward():
    S.ack_put("s", 100.0)
    S.ack_put("s", 200.0)
    assert S.ack_for("s") == 200.0
