"""伺服器端的幾個邊界情況：
電腦正忙時送的第一句被別的回合的收尾提早收工、排隊中電腦那個行程不在了、打斷後新的一輪同一秒回完、
被引擎當成重複丟掉時的說法。夾具與小工具沿用 test_peer.py。"""
# ruff: noqa: F811  （夾具從 test_peer 匯入、再當成測試函式的參數：pyflakes 會當成重複定義）
import asyncio
import importlib
import time

from test_peer import (  # noqa: F401  （busy_mod、peer_env 是夾具，靠名字注入）
    DONE_OK,
    PEER,
    SID,
    append,
    assistant_rec,
    busy_mod,
    drive,
    landed,
    last_sent,
    mk_run,
    peer_env,
    queued_events,
    receipt,
    said,
    stays_open,
    texts,
    until,
)

# 夾具把時間常數縮短了；要用正式常數的測試從這裡拿回原值（這個檔載入時夾具還沒動手）
REAL_IDLE_GAP, REAL_FIRST_WAIT = PEER.PEER_IDLE_GAP, PEER.PEER_FIRST_WAIT
REAL_SLEEP = importlib.import_module("asyncio.tasks").sleep


def queued_ev(run, mid):
    return [e for e in run.events if e["kind"] == "queued" and e["mid"] == mid]


def dones(run):
    return [e for e in run.events if e["kind"] == "done"]


def behind_run():
    """電腦那邊正在跑一輪時從手機送的第一句：mod 報過那一輪開跑，/api/send 回手機 queued:"main" 並在 run 上標 behind。"""
    PEER.observe(SID, "turn.start", turn_id="desk")
    run = mk_run()
    run.behind = True
    return run


# ---------- 電腦正忙時送的第一句（回應帶 queued:"main"）：別的回合的收尾不是它的收尾 ----------

def test_first_sentence_sent_while_busy_outlives_the_other_turns_end_with_the_real_timing(busy_mod, monkeypatch):
    """正式常數（尾讀每秒一圈、end_turn 後安靜 2.5 秒收工）。電腦那一輪寫下 end_turn 之後先跑本機的 Stop hook，
    4 秒多之後手機那句才落地（回合收尾超過 4 秒並不少見）。這段空檔工作不能先收，那句的回覆要進事件流。"""
    box = busy_mod
    monkeypatch.setattr(asyncio, "sleep", REAL_SLEEP)
    monkeypatch.setattr(PEER, "PEER_IDLE_GAP", REAL_IDLE_GAP)
    monkeypatch.setattr(PEER, "PEER_FIRST_WAIT", REAL_FIRST_WAIT)
    run = behind_run()

    async def flow():
        append(box["path"], assistant_rec("電腦自己那一輪做完"))   # end_turn；接著 Stop hook 跑 4 秒多
        await REAL_SLEEP(4.5)
        assert dones(run) == [], "別的回合收尾後、手機那句落地前，工作就收了"
        PEER.observe(SID, "turn.complete", turn_id="desk", reason="answer")
        PEER.observe(SID, "turn.start", turn_id="mine")
        append(box["path"], landed(last_sent(box)["msg_id"]), assistant_rec("手機那句的回覆"))
    events = asyncio.run(drive(box, run, "排在後面的第一句", flow))
    assert events[-1] == DONE_OK and texts(run) == ["電腦自己那一輪做完", "手機那句的回覆"]
    assert queued_events(run, main=True) == [("main", "landed")]


def test_first_sentence_sent_while_busy_is_followed_until_it_lands_and_is_answered(busy_mod, monkeypatch):
    box = busy_mod
    monkeypatch.setattr(PEER, "PEER_FIRST_WAIT", 60)
    run = behind_run()

    async def flow():
        append(box["path"], assistant_rec("電腦自己那一輪做完"))
        await until(lambda: texts(run) == ["電腦自己那一輪做完"], "別的回合的輸出")
        await stays_open(run, 0.5)                       # PEER_IDLE_GAP（0.05）的十倍
        assert queued_events(run, main=True) == []
        PEER.observe(SID, "turn.complete", turn_id="desk", reason="answer")
        PEER.observe(SID, "turn.start", turn_id="mine")
        append(box["path"], landed(last_sent(box)["msg_id"]))
        await until(lambda: queued_events(run, main=True) == [("main", "landed")], "第一句落地")
        await stays_open(run, 0.3)                       # 落地了但還沒回完
        append(box["path"], assistant_rec("手機那句的回覆"))
    events = asyncio.run(drive(box, run, "排在後面的第一句", flow))
    assert events[-1] == DONE_OK and texts(run)[-1] == "手機那句的回覆"


def test_only_a_sentence_the_api_marked_as_queued_waits_past_another_turns_end(busy_mod, monkeypatch):
    """排不排在後面只有 /api/send 那一份判斷（它回給手機 queued:"main"，同時寫在 run.behind）。沒標的照舊：
    讀到 end_turn、安靜一下就收工——就算 mod 這時說電腦正在跑。"""
    box = busy_mod
    monkeypatch.setattr(PEER, "PEER_FIRST_WAIT", 60)
    PEER.observe(SID, "turn.start", turn_id="desk")
    run = mk_run()

    async def flow():
        append(box["path"], assistant_rec("回完了"))
    assert asyncio.run(drive(box, run, "x", flow))[-1] == DONE_OK


def test_first_sentence_sent_while_busy_waits_as_long_as_the_mod_says_busy(busy_mod):
    """電腦那一輪跑很久、紀錄檔好一陣子沒長：只要 mod 還說在跑，排隊是正常的，不算失敗也不收工。"""
    box = busy_mod
    run = behind_run()

    async def flow():
        await stays_open(run, 1.0)                       # PEER_FIRST_WAIT（0.3）的好幾倍
        assert queued_events(run, main=True) == []
        PEER.observe(SID, "turn.complete", turn_id="desk", reason="answer")
        append(box["path"], assistant_rec("電腦自己那一輪做完"), landed(last_sent(box)["msg_id"]), assistant_rec("輪到了"))
    events = asyncio.run(drive(box, run, "x", flow))
    assert events[-1] == DONE_OK and texts(run)[-1] == "輪到了"


def test_first_sentence_that_never_lands_after_the_desktop_went_idle_fails_once_and_ends(busy_mod):
    """上限還在：電腦那一輪收尾了、也閒下來了，那句卻一直沒落地——在那句泡泡上講明，工作收掉，不能無限期顯示工作中。"""
    box = busy_mod
    run = behind_run()

    async def flow():
        append(box["path"], assistant_rec("電腦自己那一輪做完"))
        PEER.observe(SID, "turn.complete", turn_id="desk", reason="answer")
    events = asyncio.run(drive(box, run, "x", flow))
    ev = queued_ev(run, "main")
    assert [e["state"] for e in ev] == ["failed"] and "沒有被處理" in ev[0]["text"] and "unrun" not in ev[0]
    assert events[-1] == DONE_OK and len(dones(run)) == 1   # 說明只講一次（在那句泡泡上），收尾不再重複一段


def test_first_sentence_never_lands_and_the_other_turn_left_no_end_mark_still_ends(busy_mod):
    """電腦那一輪是被按 Esc 停掉的（紀錄檔不留收尾記號）、有輸出過：那句沒落地時一樣要收工，不能等到 45 分鐘上限。"""
    box = busy_mod
    run = behind_run()

    async def flow():
        append(box["path"], assistant_rec("講到一半", stop_reason=None))
        PEER.observe(SID, "turn.complete", turn_id="desk", reason="aborted")
    events = asyncio.run(asyncio.wait_for(drive(box, run, "x", flow), 8))
    assert [e["state"] for e in queued_ev(run, "main")] == ["failed"] and events[-1] == DONE_OK


def test_first_sentence_behind_an_old_mod_gets_the_neutral_come_back_later_and_ends(busy_mod, monkeypatch):
    """那個行程載到的是舊版 mod：「正在跑」可信、「沒在跑」不可信。分不出還在忙還是沒收到，就中性地說、不追了。"""
    box = busy_mod
    run = behind_run()

    async def flow():
        monkeypatch.setattr(PEER, "ctl_ready", lambda peer: False)
        PEER.observe(SID, "turn.complete", turn_id="desk", reason="answer")
        append(box["path"], assistant_rec("電腦自己那一輪做完"))
    events = asyncio.run(drive(box, run, "x", flow))
    ev = queued_ev(run, "main")
    assert [e["state"] for e in ev] == ["unknown"] and "先別重送" in ev[0]["text"] and events[-1] == DONE_OK


def test_first_sentence_held_for_approval_keeps_the_old_explanation(busy_mod):
    """被扣住等核准的那套不變（那句不是在排隊，是等人按同意）：不套排隊句的說法。"""
    box = busy_mod
    PEER.observe(SID, "mode", mode="bypassPermissions")
    run = behind_run()

    async def flow():
        receipt(last_sent(box)["msg_id"])
    events = asyncio.run(drive(box, run, "x", flow))
    assert len(said(run, "扣住等你核准")) == 1 and queued_ev(run, "main") == []
    assert events[-1]["ok"] is True and "還沒開始處理" in events[-1]["error"]


# ---------- 排隊中電腦那個行程不在了：那句不可能再被執行，要明講 ----------

GONE = "電腦那邊的對話已經關了，這句沒有執行。重開對話後再送一次。"


def test_queued_sentence_whose_desktop_process_is_gone_fails_as_not_run_and_the_run_ends(busy_mod, monkeypatch):
    """排隊的句子還沒輪到，電腦上那個對話被關掉（或 App 重開、當掉）。以前跟「不知道」混在一起，說「之後回來會看到結果；
    先別重送」——照做那句就無聲消失。時限設成 60 秒：行程不在是當下就知道的事，不用等「沒動靜」。"""
    box = busy_mod
    monkeypatch.setattr(PEER, "PEER_FIRST_WAIT", 60)
    alive = {"v": True}
    monkeypatch.setattr(PEER, "_pid_alive", lambda pid: alive["v"])
    run, seen = mk_run(), {}

    async def flow():
        PEER.observe(SID, "turn.start", turn_id="t1")
        append(box["path"], landed(last_sent(box)["msg_id"]), assistant_rec("做第一句", stop_reason="tool_use"))
        await until(lambda: texts(run) == ["做第一句"], "第一句的輸出")
        seen["mid"] = await PEER.peer_interrupt(run, "第二句", "next")
        await stays_open(run, 0.3)
        alive["v"] = False                               # 行程不在了；紀錄檔沒有收尾記號
    events = asyncio.run(asyncio.wait_for(drive(box, run, "第一句", flow), 8))
    ev = queued_ev(run, seen["mid"])
    assert ev == [{"kind": "queued", "mid": seen["mid"], "state": "failed", "unrun": True, "text": GONE}]
    assert events[-1] == DONE_OK
    assert PEER._peer["sent"] == {} and not run.queued and run.interrupt_mids == []


def test_first_sentence_sent_while_busy_whose_desktop_process_is_gone_fails_as_not_run(busy_mod, monkeypatch):
    box = busy_mod
    monkeypatch.setattr(PEER, "PEER_FIRST_WAIT", 60)
    alive = {"v": True}
    monkeypatch.setattr(PEER, "_pid_alive", lambda pid: alive["v"])
    run = behind_run()

    async def flow():
        append(box["path"], assistant_rec("電腦那一輪做到一半", stop_reason="tool_use"))
        await until(lambda: texts(run) == ["電腦那一輪做到一半"], "別的回合的輸出")
        alive["v"] = False
    events = asyncio.run(asyncio.wait_for(drive(box, run, "x", flow), 8))
    assert queued_ev(run, "main") == [{"kind": "queued", "mid": "main", "state": "failed", "unrun": True, "text": GONE}]
    assert events[-1] == DONE_OK


def test_a_sentence_that_landed_just_before_the_process_went_is_not_called_unrun(busy_mod, monkeypatch):
    """行程不在之前那句已經寫進紀錄（同一圈才讀到）：它執行過了，不能說沒有執行。"""
    box = busy_mod
    monkeypatch.setattr(PEER, "PEER_FIRST_WAIT", 60)
    alive = {"v": True}
    monkeypatch.setattr(PEER, "_pid_alive", lambda pid: alive["v"])
    run = behind_run()

    async def flow():
        append(box["path"], landed(last_sent(box)["msg_id"]), assistant_rec("回到一半", stop_reason="tool_use"))
        alive["v"] = False                               # 中間沒有 await：迴圈下一圈才一起看到
        await until(lambda: texts(run) == ["回到一半"], "那句的輸出")
        run.proc = "stop"
    asyncio.run(asyncio.wait_for(drive(box, run, "x", flow), 8))
    assert queued_events(run, main=True) == [("main", "landed")]


# ---------- 打斷（先處理這句）：新的一輪在同一秒內整輪回完 ----------

def test_interrupt_whose_new_turn_is_fully_answered_within_the_same_pass_still_ends(peer_env, monkeypatch):
    """打斷後要把「打斷之前」讀到的收尾記號作廢。以前是等迴圈下一圈才整個清掉——新的一輪要是在這一圈之內就整輪回完
    （它的 end_turn 跟著被清掉、之後再也沒有紀錄可讀），手機就一直顯示工作中，要再按停止或等 45 分鐘上限。"""
    box = peer_env
    monkeypatch.setattr(PEER, "PEER_FIRST_WAIT", 60)
    monkeypatch.setattr(PEER, "PEER_MAX_TAIL", 3)
    run, t = mk_run(), {}
    plain_send = PEER._pipe_send

    def send_and_answer_at_once(sock, frames):
        plain_send(sock, frames)
        if frames[1]["priority"] == "now":               # 電腦那邊收到打斷，新的一輪立刻整輪寫完
            append(box["path"], assistant_rec("插話的回覆"))
            t["end"] = time.time()

    async def flow():
        append(box["path"], landed(last_sent(box)["msg_id"]), assistant_rec("做到一半", stop_reason="tool_use"))
        await until(lambda: texts(run) == ["做到一半"], "輸出")
        monkeypatch.setattr(PEER, "_pipe_send", send_and_answer_at_once)
        await PEER.peer_interrupt(run, "先處理這句", "now")
    events = asyncio.run(drive(box, run, "x", flow))
    assert events[-1] == DONE_OK and texts(run) == ["做到一半", "插話的回覆"]
    assert time.time() - t["end"] < 1.5, "打斷後拖到追蹤上限才收工"


def test_interrupt_still_discards_an_end_mark_written_before_it_even_if_read_after(peer_env, monkeypatch):
    """反過來也要守：打斷之前電腦那一輪剛好收尾（紀錄已寫、迴圈還沒讀到）。那個收尾記號是舊的，不能拿來收工。"""
    box = peer_env
    monkeypatch.setattr(PEER, "PEER_FIRST_WAIT", 60)
    monkeypatch.setattr(PEER, "PEER_IDLE_GAP", 0.2)
    run = mk_run()

    async def flow():
        append(box["path"], landed(last_sent(box)["msg_id"]), assistant_rec("做到一半", stop_reason="tool_use"))
        await until(lambda: texts(run) == ["做到一半"], "輸出")
        append(box["path"], assistant_rec("舊的一輪做完"))   # 中間沒有 await：打斷送出時迴圈還沒讀到這筆
        await PEER.peer_interrupt(run, "先處理這句", "now")
        await stays_open(run, 0.8)                           # 新的一輪還沒有任何輸出
        append(box["path"], assistant_rec("插話的回覆"))
    events = asyncio.run(drive(box, run, "x", flow))
    assert events[-1] == DONE_OK and texts(run)[-1] == "插話的回覆"


# ---------- 被引擎丟掉（dropped）：確定是「跟上一句一字不差」才說白話 ----------

AFTER_STOP = "剛按完停止就送一模一樣的句子，電腦那邊會當成重複而丟掉，這句沒有執行。等幾秒再送，或改幾個字。"


def dropped(msg_id, why=None):
    """收件端 CLI 的 dropped 回條。drop_reason 是引擎自己寫的原因（2.1.335：duplicate、rate-limited、queue-full、
    hop-loop、hop-runaway）；舊版沒有這一欄。"""
    proto = PEER._PeerProtocol()
    proto.authed = True
    rec = {"type": "control", "action": "peer_message_status", "status": "dropped", "orig_msg_id": msg_id,
           "reason": "Your message was dropped at the recipient session's inbox."}
    if why:
        rec["drop_reason"] = why
    proto._handle(rec)


def _dropped_first_sentence(box, why, before=None):
    run = mk_run()
    if before:
        before()

    async def flow():
        dropped(last_sent(box)["msg_id"], why)
    return asyncio.run(drive(box, run, "x", flow))[-1]


def test_same_sentence_resent_right_after_a_stop_is_explained_in_plain_words(busy_mod):
    def stopped_just_now():
        PEER.observe(SID, "turn.start", turn_id="t1")
        PEER.observe(SID, "turn.complete", turn_id="t1", reason="aborted")
    done = _dropped_first_sentence(busy_mod, "duplicate", stopped_just_now)
    assert done == {"kind": "done", "ok": False, "sid": SID, "error": AFTER_STOP, "unrun": True}


def test_duplicate_without_a_stop_does_not_blame_the_stop_button(busy_mod):
    """引擎的去重跟停止無關：手機上一句送的也是一模一樣的話、又隔得很近就會被丟。沒按過停止就不能說「剛按完停止」。"""
    def last_turn_ended_normally():
        PEER.observe(SID, "turn.start", turn_id="t1")
        PEER.observe(SID, "turn.complete", turn_id="t1", reason="answer")
    for before in (None, last_turn_ended_normally):
        busy_mod["sent"].clear()
        done = _dropped_first_sentence(busy_mod, "duplicate", before)
        assert done["ok"] is False and done["unrun"] is True
        assert "一模一樣" in done["error"] and "重複" in done["error"] and "沒有執行" in done["error"]
        assert "停止" not in done["error"] and "dropped" not in done["error"]


def test_a_stop_from_long_ago_is_not_blamed_either(busy_mod):
    def stopped_ten_minutes_ago():
        PEER.observe(SID, "turn.start", ts=time.time() - 620, turn_id="t1")
        PEER.observe(SID, "turn.complete", ts=time.time() - 600, turn_id="t1", reason="aborted")
    done = _dropped_first_sentence(busy_mod, "duplicate", stopped_ten_minutes_ago)
    assert "一模一樣" in done["error"] and "停止" not in done["error"]


def test_other_drops_are_still_told_as_they_are(busy_mod):
    def stopped_just_now():
        PEER.observe(SID, "turn.start", turn_id="t1")
        PEER.observe(SID, "turn.complete", turn_id="t1", reason="aborted")
    for why in (None, "rate-limited", "queue-full"):
        busy_mod["sent"].clear()
        done = _dropped_first_sentence(busy_mod, why, stopped_just_now)
        assert done == {"kind": "done", "ok": False, "sid": SID, "unrun": True,
                        "error": "電腦那邊沒有收下這句（dropped），沒有執行。"}, why


def test_queued_sentence_dropped_as_a_duplicate_gets_the_same_plain_words(busy_mod, monkeypatch):
    box = busy_mod
    monkeypatch.setattr(PEER, "PEER_FIRST_WAIT", 60)
    run, got = mk_run(), {}

    async def flow():
        PEER.observe(SID, "turn.start", turn_id="t1")
        append(box["path"], landed(last_sent(box)["msg_id"]), assistant_rec("做到一半", stop_reason="tool_use"))
        for name, why in (("dup", "duplicate"), ("other", "queue-full")):
            mid = got[name] = await PEER.peer_interrupt(run, "繼續", "next")
            dropped(mid, why)
            await until(lambda mid=mid: queued_ev(run, mid), "排隊那句的下場")
        PEER.observe(SID, "turn.complete", turn_id="t1", reason="answer")
        append(box["path"], assistant_rec("做完"))
    events = asyncio.run(drive(box, run, "繼續", flow))
    dup, other = queued_ev(run, got["dup"])[0], queued_ev(run, got["other"])[0]
    assert dup["state"] == "failed" and dup["unrun"] is True
    assert "一模一樣" in dup["text"] and "停止" not in dup["text"] and "dropped" not in dup["text"]
    assert other["text"] == "電腦那邊沒有收下排隊的那句（dropped），沒有執行。" and other["unrun"] is True
    assert events[-1] == DONE_OK


def test_first_sentence_behind_a_busy_turn_resent_after_a_hold_expired_gets_a_fresh_wait(busy_mod, monkeypatch):
    """排在別的回合後面的第一句被扣住（類別猜錯）、作廢後自動重送：「沒動靜」要從重送那一刻重新起算。
    不然扣住的那幾分鐘早就超過時限，重送的同一圈就被判成「沒有被處理」。"""
    box = busy_mod
    run = behind_run()

    async def flow():
        first = last_sent(box)
        receipt(first["msg_id"])
        await until(lambda: said(run, "扣住"), "扣住的說明")
        PEER.observe(SID, "turn.complete", turn_id="desk", reason="answer")   # 電腦那一輪做完了，現在閒著
        await stays_open(run, 0.5)                       # 扣住的時間已經超過 PEER_FIRST_WAIT（0.3）
        receipt(first["msg_id"], "expired", "Your held message expired without approval.")
        await until(lambda: len(box["sent"]) == 2, "作廢後重送")
        assert queued_ev(run, "main") == [], "重送的當下就被判成沒有被處理"
        append(box["path"], landed(last_sent(box)["msg_id"]), assistant_rec("重送的那句有回"))
    events = asyncio.run(drive(box, run, "x", flow))
    assert events[-1] == DONE_OK and texts(run) == ["重送的那句有回"]
    assert queued_events(run, main=True) == [("main", "landed")]


def test_held_first_sentence_whose_process_is_gone_still_gets_the_hold_explanation_not_a_silent_end(busy_mod, monkeypatch):
    """被扣住等核准的第一句不算在排隊：行程不在了也不能無聲收工，照舊留下扣住那套說明。"""
    box = busy_mod
    monkeypatch.setattr(PEER, "_pid_alive", lambda pid: False)
    PEER.observe(SID, "mode", mode="bypassPermissions")
    run = behind_run()

    async def flow():
        receipt(last_sent(box)["msg_id"])
    events = asyncio.run(drive(box, run, "x", flow))
    assert len(said(run, "扣住等你核准")) == 1 and queued_ev(run, "main") == []
    assert events[-1]["ok"] is True and "還沒開始處理" in events[-1]["error"]


def test_end_mark_written_before_the_interrupt_but_read_one_pass_later_is_not_counted(peer_env, monkeypatch):
    """更窄的一種：迴圈這一圈已經讀過紀錄檔、正在把事件送出去的空檔裡，電腦那一輪收尾＋本人按了打斷。
    這一圈消化掉「剛打斷」的旗標，下一圈才讀到那個舊的收尾記號——它寫在打斷之前，照位置認出來、不算數。"""
    box = peer_env
    monkeypatch.setattr(PEER, "PEER_FIRST_WAIT", 60)
    monkeypatch.setattr(PEER, "PEER_IDLE_GAP", 0.2)
    run, fired = mk_run(), []
    plain_emit = PEER._emit

    async def emit_then_interrupt(r, ev):
        await plain_emit(r, ev)
        if ev.get("kind") == "text" and ev.get("text") == "做到一半" and not fired:
            fired.append(1)
            append(box["path"], assistant_rec("舊的一輪做完"))
            await PEER.peer_interrupt(run, "先處理這句", "now")
    monkeypatch.setattr(PEER, "_emit", emit_then_interrupt)

    async def flow():
        append(box["path"], landed(last_sent(box)["msg_id"]), assistant_rec("做到一半", stop_reason="tool_use"))
        await until(lambda: "舊的一輪做完" in texts(run), "舊的收尾被讀到")
        assert run.ended_at_reset is False               # 旗標在上一圈就消化掉了
        await stays_open(run, 0.8)
        append(box["path"], assistant_rec("插話的回覆"))
    events = asyncio.run(drive(box, run, "x", flow))
    assert events[-1] == DONE_OK and texts(run)[-1] == "插話的回覆"


def test_first_sentence_behind_a_turn_keeps_waiting_while_the_transcript_is_still_growing(busy_mod):
    """電腦那一輪收尾後紀錄檔還在長（收尾的 hook 在寫紀錄），mod 已經說沒在跑：還有動靜就繼續等，
    不能因為「送出後超過時限、還沒有人回話」就照一般第一句的說法收工。"""
    box = busy_mod
    run = behind_run()

    async def flow():
        PEER.observe(SID, "turn.complete", turn_id="desk", reason="answer")
        for _ in range(8):                               # 共 0.8 秒，PEER_FIRST_WAIT 是 0.3
            append(box["path"], {"type": "system", "subtype": "stop_hook_summary"})
            await stays_open(run, 0.1)
        assert queued_ev(run, "main") == []
        append(box["path"], landed(last_sent(box)["msg_id"]), assistant_rec("輪到了"))
    events = asyncio.run(drive(box, run, "x", flow))
    assert events[-1] == DONE_OK and texts(run) == ["輪到了"]


def test_dropped_receipt_that_arrives_before_any_other_status_gets_the_same_words(busy_mod):
    """丟掉的回條比 mod 的「抵達」早到時，它就是第一個狀態，走的是另一條收尾（獨立行程實測是「抵達」先到）。"""
    box = busy_mod
    box["status"] = None             # drive 不先回「已收到」

    def stopped_just_now():
        PEER.observe(SID, "turn.start", turn_id="t1")
        PEER.observe(SID, "turn.complete", turn_id="t1", reason="aborted")
    done = _dropped_first_sentence(box, "duplicate", stopped_just_now)
    assert done == {"kind": "done", "ok": False, "sid": SID, "error": AFTER_STOP, "unrun": True}
    box["sent"].clear()
    done = _dropped_first_sentence(box, "queue-full", stopped_just_now)
    assert done == {"kind": "done", "ok": False, "sid": SID, "error": "桌面那邊拒收（dropped）", "unrun": True}


# ---------- 打斷當下舊那一輪剛好收尾；扣住的第一句加排隊句遇到行程不在 ----------

async def _real_wait(secs):
    t0 = time.time()
    while time.time() - t0 < secs:
        await asyncio.sleep(0.01)


def test_old_turn_that_ends_right_as_the_interrupt_is_sent_does_not_end_the_run_early(busy_mod, monkeypatch):
    """按下打斷的那一瞬間，被打斷的那一輪剛好自己收尾：那個收尾記號寫在「送出前的位置」之後，但在打斷那句落地之前，
    仍然是舊那一輪的。打斷那句另開一輪、模型想超過 PEER_IDLE_GAP 才有輸出時，工作不能先收。"""
    box = busy_mod
    monkeypatch.setattr(PEER, "PEER_FIRST_WAIT", 60)
    run = mk_run()
    real_send, n, seen = PEER._pipe_send, [], {}

    def send(sock, frames):
        n.append(1)
        if len(n) == 2:   # 打斷那一送：對方還沒處理到，舊那一輪自己寫下 end_turn
            append(box["path"], assistant_rec("舊那一輪剛好自己做完"))
        real_send(sock, frames)
    monkeypatch.setattr(PEER, "_pipe_send", send)

    async def flow():
        append(box["path"], landed(last_sent(box)["msg_id"]), assistant_rec("做第一句", stop_reason="tool_use"))
        await until(lambda: "做第一句" in texts(run), "第一句的輸出")
        mid = await PEER.peer_interrupt(run, "先處理這句", "now")
        append(box["path"], landed(mid))            # 打斷那句另開一輪
        await _real_wait(0.6)                       # 模型在想，比 PEER_IDLE_GAP 久
        seen["early"] = dones(run)[:]
        append(box["path"], assistant_rec("打斷那句的回覆"))
    events = asyncio.run(drive(box, run, "第一句", flow))
    assert seen["early"] == [], "打斷那句的回覆還沒出來，工作就收了"
    assert events[-1] == DONE_OK and texts(run)[-1] == "打斷那句的回覆"


def test_held_first_sentence_with_a_queued_one_behind_it_is_also_told_when_the_process_is_gone(busy_mod, monkeypatch):
    """第一句被扣住等核准、後面又排了一句，然後電腦那個行程不在了：兩句都不會再執行，兩句都要講。
    只講排隊的那句的話，工作安靜收掉，第一句的泡泡會被手機說成「之後回來會看到結果；先別重送」。"""
    box = busy_mod
    monkeypatch.setattr(PEER, "PEER_FIRST_WAIT", 60)
    PEER.observe(SID, "turn.start", turn_id="desk")
    run = mk_run()
    run.behind = True
    alive = {"v": True}
    monkeypatch.setattr(PEER, "_pid_alive", lambda pid: alive["v"])
    got = {}

    async def flow():
        PEER.MODE_SEEN[SID] = ("default", box["peer"]["started"])
        receipt(last_sent(box)["msg_id"], "held")
        await _real_wait(0.3)
        got["mid"] = await PEER.peer_interrupt(run, "第二句", "next")
        await _real_wait(0.2)
        alive["v"] = False
    events = asyncio.run(drive(box, run, "第一句", flow))
    gone = {"state": "failed", "unrun": True, "text": PEER.PEER_GONE}
    assert queued_ev(run, "main") == [{"kind": "queued", "mid": "main", **gone}]
    assert queued_ev(run, got["mid"]) == [{"kind": "queued", "mid": got["mid"], **gone}]
    assert events[-1] == DONE_OK
