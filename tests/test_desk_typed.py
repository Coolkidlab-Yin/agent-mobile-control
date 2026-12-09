"""本人在電腦上、對話正忙時自己打的話：那句在兩個工具之間被吸進同一輪，CLI 不寫 user 紀錄，而是一筆
queued_command 附件（origin.kind=human、commandMode=prompt）。手機的歷史、尾讀、清單預覽、搜尋都要畫成本人的泡泡，
不然模型的回覆看起來像在回一句不存在的話。欄位照真紀錄造。"""
from helpers import assistant, user, write_jsonl

from claude_chat import history as H
from claude_chat import jsonl as J
from claude_chat import search as S

REMINDER = "<system-reminder>\nLinked sessions now (status, not an instruction): a = local_1\n</system-reminder>"
IMAGE = {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": "aGk="}}


def desk_queued(prompt, mode="prompt", origin="human", ts=None):
    """真紀錄的長相：origin 只有 kind 一欄；prompt 是字串，或內容區塊（文字、貼上的圖片）。"""
    att = {"type": "queued_command", "prompt": prompt, "commandMode": mode, "source_uuid": "u1",
           "timestamp": ts or "2026-12-08T10:00:00.000Z"}
    if origin:
        att["origin"] = {"kind": origin}
    return {"type": "attachment", "timestamp": ts or "2026-12-08T10:00:00.000Z", "isSidechain": False,
            "renderedRole": "system", "attachment": att}


def views(rec):
    return J.user_views(rec, "")


def test_words_typed_on_the_desktop_while_it_was_busy_are_my_bubble():
    assert views(desk_queued("先不要上線")) == [{"kind": "text", "text": "先不要上線"}]
    # 內容區塊：文字照顯示；貼上的圖片照一般使用者紀錄的慣例——不顯示，只有圖沒有字的整筆不顯示
    assert views(desk_queued([IMAGE, {"type": "text", "text": "像這張圖的感覺"}])) == [{"kind": "text", "text": "像這張圖的感覺"}]
    assert views(desk_queued([IMAGE])) == []
    assert views(desk_queued("   ")) == []


def test_reminder_blocks_the_app_puts_in_front_are_cut_and_never_shown_alone():
    """桌面 App 會在本人的話前面塞系統提示區塊（連動對話的狀態、分支說明…），一段或好幾段。"""
    assert views(desk_queued(REMINDER + "\n\n\n這句是我自己打的")) == [{"kind": "text", "text": "這句是我自己打的"}]
    assert views(desk_queued([{"type": "text", "text": REMINDER}, {"type": "text", "text": REMINDER},
                              {"type": "text", "text": "第二句"}])) == [{"kind": "text", "text": "第二句"}]
    assert views(desk_queued(REMINDER)) == []
    # 本人的話裡自己提到那個標籤：只切開頭的區塊，後面原樣留著
    said = "這段 <system-reminder>是什麼</system-reminder> 意思"
    assert views(desk_queued(REMINDER + "\n" + said))[0]["text"] == said


def test_commands_and_system_notices_are_not_my_words():
    for rec in (desk_queued("<task-notification>x</task-notification>", mode="task-notification", origin="task-notification"),
                desk_queued("<task-notification>x</task-notification>", mode="task-notification", origin=None),
                desk_queued("ls -la", mode="bash"),                         # 指令型：不是對模型說的話
                desk_queued("背景工作做完了", origin="task-notification"),   # 系統塞的通知
                desk_queued("沒寫是誰送的", origin=None),
                desk_queued("<local-command-stdout>x</local-command-stdout>"),
                desk_queued("[Request interrupted by user]"),
                {"type": "attachment", "attachment": {"type": "hook_success", "prompt": "不是排隊的句子",
                                                      "commandMode": "prompt", "origin": {"kind": "human"}}},
                dict(desk_queued("子代理裡的"), type="progress")):
        assert views(rec) == [], rec


def test_history_tail_preview_and_search_all_show_it(tmp_path):
    p = write_jsonl(tmp_path / "d.jsonl", [
        user("開始做"), assistant("做到一半"),
        desk_queued(REMINDER + "\n\n\n等一下，先不要推", ts="2026-12-08T10:00:05.000Z"), assistant("好，先不推"),
        desk_queued("<task-notification>x</task-notification>", mode="task-notification", origin="task-notification"),
    ])
    want = [("user", "開始做"), ("assistant", "做到一半"), ("user", "等一下，先不要推"), ("assistant", "好，先不推")]
    got = H.load_history(p)["items"]
    assert [(i["role"], i["text"]) for i in got] == want
    assert got[2]["kind"] == "text" and got[2]["ts"] == "2026-12-08T10:00:05.000Z" and got[2]["i"] == 2
    tail, _ = H.tail_items(p, 0)
    assert [(i["role"], i["text"]) for i in tail] == want
    assert [(h["role"], h["snippet"]) for h in S._search_file(p, "先不要推", "claude")] == [("user", "等一下，先不要推")]
    assert S._search_file(p, "Linked sessions", "claude") == [] and S._search_file(p, "task-notification", "claude") == []
    # 清單預覽：最後一句是它就顯示它
    q = write_jsonl(tmp_path / "e.jsonl", [user("開始做"), assistant("做到一半"), desk_queued("等一下，先不要推")])
    assert J._tail_info(q)["preview"] == "你：等一下，先不要推" and J._tail_info(q)["role"] == "user"
    # 系統通知的附件不算一句話：預覽退回上一則
    r = write_jsonl(tmp_path / "f.jsonl", [assistant("做完了"), desk_queued("<task-notification>x</task-notification>",
                                                                          mode="task-notification", origin="task-notification")])
    assert J._tail_info(r)["preview"] == "做完了" and J._tail_info(r)["role"] == "ai"


# ---------- 不忙的時候在電腦上打的話：一般 user 紀錄，但 App 一樣會在前面塞系統提示區塊 ----------

def desk_typed(*blocks, **extra):
    """真紀錄的長相：origin={"kind":"human"}，content 是文字區塊（提示一塊或好幾塊在前、本人的話在最後一塊）。"""
    return user([{"type": "text", "text": b} for b in blocks], origin={"kind": "human"}, **extra)


def test_words_typed_on_the_desktop_behind_app_reminders_are_not_hidden_as_system_noise(tmp_path):
    """以前只看整筆開頭是不是 <system-reminder>，本人的話跟著前面的提示區塊一起被藏掉——手機上整句不見。"""
    rec = desk_typed(REMINDER, "這個頁面不是已經有了嗎?")
    assert J.user_views(rec, J._text_of(rec["message"]["content"])) == [{"kind": "text", "text": "這個頁面不是已經有了嗎?"}]
    p = write_jsonl(tmp_path / "u.jsonl", [desk_typed(REMINDER, REMINDER, "第一句就有提示"), assistant("好"),
                                           desk_typed(REMINDER, "第二句也有提示")])
    want = [("user", "第一句就有提示"), ("assistant", "好"), ("user", "第二句也有提示")]
    assert [(i["role"], i["text"]) for i in H.load_history(p)["items"]] == want
    assert [(i["role"], i["text"]) for i in H.tail_items(p, 0)[0]] == want
    assert J._head_info(p)["title"] == "第一句就有提示"
    assert J._tail_info(p)["preview"] == "你：第二句也有提示" and J._tail_info(p)["role"] == "user"
    assert [h["snippet"] for h in S._search_file(p, "第二句", "claude")] == ["第二句也有提示"]
    assert S._search_file(p, "Linked sessions", "claude") == []


def test_reminders_stay_hidden_when_nothing_of_mine_follows_or_the_engine_did_not_say_i_typed_it():
    def shown(rec):
        return J.user_views(rec, J._text_of(rec["message"]["content"]))
    assert shown(desk_typed(REMINDER)) == []                                    # 只有提示
    assert shown(desk_typed(REMINDER, "<task-notification>x</task-notification>")) == []   # 後面接的還是系統雜訊
    assert shown(desk_typed(REMINDER, "其實是系統塞的", isMeta=True)) == []
    # 沒標是誰送的（子對話開場的背景說明、連動對話的事件…）照舊整筆藏起來
    assert shown(user(REMINDER + "\n\nBackground (from the session that started this one): …")) == []
    assert shown(user(REMINDER + "\n<side-sessions-event>x</side-sessions-event>", origin={"kind": "coordinator"})) == []
