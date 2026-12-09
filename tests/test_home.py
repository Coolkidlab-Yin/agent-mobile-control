"""工作台分段（claude_chat/home.py）：純函式，資料用參數餵；時間固定，不真等。"""
from claude_chat import home as H

NOW = 1_800_000_000.0
# 預設是三天前動過的房：不會因為「24 小時內動過」進待處理，各測試自己要的訊號才看得出來
ROOM = {"sid": "s1", "slug": "p", "title": "t", "project_name": "P", "last_epoch": NOW - 3 * 86400, "preview": "最後一句"}


def cls(room=None, pending=(), last_run=None, obs=None):
    return H.classify(dict(ROOM, **(room or {})), list(pending), last_run, obs, NOW)


def test_open_question_beats_everything_and_carries_the_question():
    ask = {"tool": "AskUserQuestion", "waiter_gone": False, "questions": [{"question": "要推嗎？"}]}
    got = cls(room={"running": True}, pending=[ask], last_run={"ok": 0, "ended": NOW - 10})
    assert got == ("todo", "等你回答", "ask", "要推嗎？")


def test_desktop_ask_card_reads_question_from_tool_input():
    ask = {"tool": "AskUserQuestion", "waiter_gone": False, "input": {"questions": [{"question": "哪個？"}]}}
    assert cls(pending=[ask])[3] == "哪個？"


def test_permission_card_summarises_the_command():
    perm = {"tool": "Bash", "waiter_gone": False, "input": {"command": "rm -rf build"}}
    assert cls(pending=[perm]) == ("todo", "等你授權", "perm", "rm -rf build")
    assert cls(pending=[{"tool": "Edit", "waiter_gone": False}]) == ("todo", "等你授權", "perm", "Edit")


def test_any_tool_card_shows_waiting_for_permission_with_plain_label():
    """不分工具都算「等你授權」；沒有一行重點可摘（核准計畫）就用白話工具名，不露 ExitPlanMode。"""
    plan = {"tool": "ExitPlanMode", "label": "核准計畫", "detail": "", "waiter_gone": False}
    assert cls(pending=[plan]) == ("todo", "等你授權", "perm", "核准計畫")
    edit = {"tool": "Edit", "label": "修改檔案", "detail": "C:/a.py", "waiter_gone": False}
    assert cls(pending=[edit]) == ("todo", "等你授權", "perm", "C:/a.py")


def test_cards_whose_waiter_is_gone_do_not_count():
    ask = {"tool": "AskUserQuestion", "waiter_gone": True, "questions": [{"question": "?"}]}
    assert cls(pending=[ask]) == ("done", "", "none", "")


def test_failed_and_unknown_runs_go_to_todo_within_the_window_only():
    failed = {"status": "failed", "ok": 0, "ended": NOW - 3600, "error": "boom"}
    assert cls(last_run=failed) == ("todo", "出了問題", "failed", "boom")
    assert cls(last_run={"status": "unknown", "ok": None, "ended": NOW - 3600})[:3] == ("todo", "結果不明", "unknown")
    old = NOW - H.FAILED_WINDOW - 1
    assert cls(last_run={"status": "failed", "ok": 0, "ended": old, "started": old}) == ("done", "", "none", "")


def test_running_signals_phone_run_observer_and_recent_write():
    assert cls(room={"running": True}) == ("running", "執行中", "running", "手機起的工作進行中")
    assert cls(obs={"executing": True}) == ("running", "執行中", "running", "桌面對話正在執行")
    assert cls(room={"busy": True}) == ("running", "執行中", "running", "桌面剛剛還在寫入紀錄")
    assert cls(obs={"executing": False}) == ("done", "", "none", "")


def test_done_badge_only_for_a_recent_successful_run():
    assert cls(last_run={"status": "ended", "ok": 1, "ended": NOW - 60}) == ("done", "已完成", "done", "")
    assert cls(last_run={"status": "ended", "ok": 1, "ended": NOW - H.DONE_WINDOW - 1}) == ("done", "", "none", "")


def test_anything_touched_in_the_last_24_hours_waits_in_todo_until_acked():
    """待處理＝24 小時內動過的對話，不靠最後一句像不像在等你來猜；按「沒事了」才提前進已完成。
    最後一句像在等你的，徽章照舊寫「等你回話」並引那一句；那只是標示，不決定分段。"""
    room = {"last_role": "ai", "last_tail": "改好了，都驗過了。要推上去嗎？", "last_epoch": NOW - 100}
    assert cls(room=room) == ("todo", "等你回話", "next", "要推上去嗎？")
    assert cls(room=dict(room, last_tail="改好了，都驗過了。")) == ("todo", "24 小時內", "recent", "")   # 沒在問也留著
    assert cls(room=dict(room, last_role="user")) == ("todo", "24 小時內", "recent", "")               # 最後一句是你說的也算動過
    assert cls(room=dict(room, last_epoch=NOW - H.RECENT_WINDOW + 60))[0] == "todo"
    assert cls(room=dict(room, last_epoch=NOW - H.RECENT_WINDOW - 1)) == ("done", "", "none", "")       # 超過一天：問句也不留
    ok = {"status": "ended", "ok": 1, "ended": NOW - 60}
    assert cls(room=room, last_run=ok)[0] == "todo"                                       # 剛正常跑完的也在待處理
    assert cls(room=dict(room, last_epoch=NOW - H.RECENT_WINDOW - 1), last_run=ok) == ("done", "已完成", "done", "")
    assert cls(room=room, obs={"executing": True})[0] == "running"                        # 正在跑就不算在等
    ask = {"tool": "AskUserQuestion", "waiter_gone": False, "questions": [{"question": "哪個？"}]}
    assert cls(room=room, pending=[ask])[2] == "ask"                                       # 真的卡片優先
    assert H.classify(dict(ROOM, **room), [], None, None, NOW, acked=NOW - 100) == ("done", "", "none", "")
    assert H.classify(dict(ROOM, **room), [], None, None, NOW, acked=NOW - 200)[0] == "todo"   # 按掉之後又有新回覆


def test_next_step_reads_the_closing_sentence_only():
    assert H.next_step("做完了。下一步要你決定：要不要推。") == "下一步要你決定：要不要推。"
    assert H.next_step("這是說明。沒有問題。") == ""
    assert H.next_step("好了\n要推跟我說") == "要推跟我說"
    assert H.next_step("早先問過要不要。" + "後面全是說明。" * 40) == ""   # 問句在很前面、結尾不是，就不算
    assert H.next_step("") == ""


def test_build_passes_acks_through():
    recent = dict(ROOM, last_epoch=NOW - 100, last_role="ai")
    rooms = [dict(recent, last_tail="要推嗎？"), dict(recent, sid="s2", last_tail="要推嗎？"),
             dict(recent, sid="s3", last_tail="都好了。"), dict(recent, sid="s4", last_tail="都好了。")]
    out = H.build(rooms, [], lambda sid, within: None, lambda sid: None, NOW,
                  ack_for=lambda sid: NOW if sid in ("s2", "s4") else None)
    by = {c["sid"]: c for c in out["cards"]}
    assert by["s1"]["section"] == "todo" and by["s1"]["badge_kind"] == "next"
    assert by["s3"]["section"] == "todo" and by["s3"]["badge_kind"] == "recent"
    assert by["s2"]["section"] == "done" and by["s4"]["section"] == "done"   # 兩種都能按「沒事了」收掉
    assert out["counts"] == {"todo": 2, "running": 0, "done": 2}


def test_build_matches_pending_and_runs_across_merged_generations_and_counts():
    rooms = [dict(ROOM), dict(ROOM, sid="s2", gen_sids=["s2", "s2old"]), dict(ROOM, sid="s3")]
    pending = [{"sid": "s2old", "tool": "AskUserQuestion", "waiter_gone": False, "questions": [{"question": "舊世代的卡"}]}]
    runs = {"s3": {"run_id": "r", "status": "ended", "ok": 1, "ended": NOW - 5, "started": NOW - 50, "error": None}}
    out = H.build(rooms, pending, lambda sid, within: runs.get(sid),
                  lambda sid: {"executing": True} if sid == "s1" else None, NOW)
    by = {c["sid"]: c for c in out["cards"]}
    assert by["s1"]["section"] == "running" and by["s1"]["executing"] is True
    assert by["s2"]["section"] == "todo" and by["s2"]["note"] == "舊世代的卡" and by["s2"]["n_pending"] == 1
    assert by["s3"]["section"] == "done" and by["s3"]["badge"] == "已完成"
    assert by["s3"]["last_run"] == {"status": "ended", "ok": 1, "ended": NOW - 5, "error": None}
    assert out["counts"] == {"todo": 1, "running": 1, "done": 1}
    assert by["s1"]["preview"] == "最後一句"   # room 欄位原樣帶著，清單頁照舊能用


def test_ack_follows_the_room_when_its_representative_generation_changes():
    """交接過的對話是好幾代合成一間房，代表它的 sid 會換；「沒事了」記在舊代表上也要算，不然按掉的卡又跳回待處理。"""
    room = dict(ROOM, sid="new", gen_sids=["new", "old"], last_epoch=NOW - 100, last_role="ai", last_tail="都好了。")
    acks = {"old": NOW - 50}
    out = H.build([room], [], lambda sid, within: None, lambda sid: None, NOW, ack_for=acks.get)
    assert out["cards"][0]["section"] == "done"
    acks["old"] = NOW - 500   # 按掉之後這間房又動過：照樣回到待處理
    out = H.build([room], [], lambda sid, within: None, lambda sid: None, NOW, ack_for=acks.get)
    assert out["cards"][0]["section"] == "todo"
