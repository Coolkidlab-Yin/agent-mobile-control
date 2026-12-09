"""手機直送進桌面對話的那幾句：CLI 記成 isMeta 的 user 紀錄（origin.kind=peer、name=phone）。
回合結束、畫面重載後要照樣是本人的泡泡；歷史、尾讀、清單預覽與標題、搜尋四處同一個判斷。"""
from helpers import assistant, user, write_jsonl

from claude_chat import history as H
from claude_chat import jsonl as J
from claude_chat import peer as P
from claude_chat import search as S

WRAP = ('Another Claude session sent a message:\n<cross-session-message from="uds:x" from-name="phone" '
        'from-mode="bypass">\n{body}\n</cross-session-message>\n\nThis came from another Claude session …')


def phone(text, hint=True, name="phone", verified=None, ts=None):
    """照真實紀錄的欄位造一筆手機直送（verifiedLocal 是新版 CLI 才有的欄位，舊紀錄沒有）。"""
    body = text + "\n\n" + P.PEER_HINT if hint else text
    origin = {"kind": "peer", "from": "uds:x", "msg_id": "m1", "name": name, "fromMode": "bypass", "body": body}
    if verified is not None:
        origin["verifiedLocal"] = verified
    return dict(user(WRAP.format(body=body), ts), isMeta=True, origin=origin)


OLD_HINT = "（這句是使用者本人在手機介面打的字。舊版提示的後半段寫法不一樣。）"


def test_phone_lines_become_user_bubbles_and_hint_is_cut():
    assert J.user_view(phone("幫我看一下"), "") == {"kind": "text", "text": "幫我看一下"}
    # 提示文字改過：只認開頭的固定字樣；正文裡的換行與內容原樣保留
    old = phone("第一行\n\n第二行" + "\n\n" + OLD_HINT, hint=False)
    assert J.user_view(old, "") == {"kind": "text", "text": "第一行\n\n第二行"}
    assert J.user_view(phone("沒附提示", hint=False, verified=True), "")["text"] == "沒附提示"


def test_ticket_only_and_untrusted_lines_stay_hidden():
    assert J.user_view(phone('<cc-control id="' + "a" * 32 + '"/>', hint=False), "") is None
    assert J.user_view(phone("別的對話", name="other"), "") is None
    assert J.user_view(phone("收件端說不是本機", verified=False), "") is None
    # 一般使用者紀錄照舊：meta 雜訊藏起來、真的提問照顯示
    assert J.user_view(user("<system-reminder>x"), "<system-reminder>x") is None
    assert J.user_view(user("你好"), "你好") == {"kind": "text", "text": "你好"}


def test_stop_line_is_a_small_note_not_a_bubble():
    assert J.user_view(phone(P.PEER_STOP), "") == {"kind": "note", "text": "手機按了停止"}
    # 兩處字樣要跟送出去的一致（改了 peer.py 的字，這裡就要跟著改）
    assert P.PEER_HINT.startswith(J.PHONE_HINT_HEAD) and P.PEER_STOP.startswith(J.PHONE_STOP_HEAD)


def test_history_and_tail_show_phone_lines_in_record_order(tmp_path):
    p = write_jsonl(tmp_path / "h.jsonl", [
        user("桌面打的"), assistant("好"),
        phone("手機打的\n[手機傳圖，請用 Read 工具查看: C:\\x\\a.png]"), assistant("收到"),
        phone(P.PEER_STOP), assistant("停在這裡"),
        phone('<cc-control id="' + "b" * 32 + '"/>', hint=False),
    ])
    want = [("user", "text", "桌面打的"), ("assistant", "text", "好"),
            ("user", "text", "手機打的\n[手機傳圖，請用 Read 工具查看: C:\\x\\a.png]"), ("assistant", "text", "收到"),
            ("user", "note", "手機按了停止"), ("assistant", "text", "停在這裡")]
    got = H.load_history(p)["items"]
    assert [(i["role"], i["kind"], i["text"]) for i in got] == want
    assert [i["i"] for i in got] == [0, 1, 2, 3, 4, 5]
    tail, _ = H.tail_items(p, 0)
    assert [(i["role"], i["kind"], i["text"]) for i in tail] == want


def test_room_list_preview_and_title_use_phone_text(tmp_path):
    p = write_jsonl(tmp_path / "r.jsonl", [phone("從手機開頭"), assistant("回覆"), phone("最後一句")])
    assert J._head_info(p)["title"] == "從手機開頭"
    assert J._tail_info(p)["preview"] == "你：最後一句" and J._tail_info(p)["role"] == "user"
    # 停止那句不當成本人說的話：預覽退回上一則
    q = write_jsonl(tmp_path / "s.jsonl", [assistant("做到一半"), phone(P.PEER_STOP)])
    assert J._tail_info(q)["preview"] == "做到一半"


def test_search_finds_phone_text_but_not_the_hint(tmp_path):
    p = write_jsonl(tmp_path / "q.jsonl", [phone("找找看關鍵字")])
    hits = S._search_file(p, "關鍵字", "claude")
    assert [(h["role"], h["snippet"]) for h in hits] == [("user", "找找看關鍵字")]
    assert S._search_file(p, "AskUserQuestion", "claude") == []
    assert S._search_file(write_jsonl(tmp_path / "t.jsonl", [phone(P.PEER_STOP)]), "停止", "claude") == []


def test_only_peer_origin_counts_as_phone():
    rec = phone("不是直送")
    rec["origin"]["kind"] = "human"
    assert J.user_view(rec, "") is None   # isMeta 照舊藏起來，不畫成本人的泡泡


def test_hint_is_cut_at_the_last_occurrence_only():
    quoted = "我貼一下它說的：\n\n" + J.PHONE_HINT_HEAD + "……）\n\n這樣對嗎"
    assert J.user_view(phone(quoted), "")["text"] == quoted


def test_blank_phone_line_is_hidden():
    assert J.user_view(phone("   ", hint=False), "") is None
    assert J.user_view(phone("  \n "), "") is None


def test_stop_line_is_not_the_room_title(tmp_path):
    p = write_jsonl(tmp_path / "t.jsonl", [phone(P.PEER_STOP), phone("真正的第一句")])
    assert J._head_info(p)["title"] == "真正的第一句"


def test_history_items_carry_the_byte_offset_of_their_record(tmp_path, monkeypatch):
    """前端靠這個位置判斷「這筆是不是送出之後才寫進來的」，不靠手機與電腦的時鐘。檔案大到只讀尾段時也是整份檔案的位置。"""
    recs = [user("第一句"), assistant("好"), phone("手機那句"), assistant("收到")]
    p = write_jsonl(tmp_path / "o.jsonl", recs)
    raw = p.read_bytes()
    starts = [0]
    for line in raw.split(b"\n")[:-2]:
        starts.append(starts[-1] + len(line) + 1)
    got = H.load_history(p)["items"]
    assert [i["o"] for i in got] == starts
    monkeypatch.setattr(H, "MAX_HISTORY_BYTES", len(raw) - starts[2] + 5)   # 只讀得到後兩筆
    got = H.load_history(p)["items"]
    assert [(i["text"], i["o"]) for i in got] == [("手機那句", starts[2]), ("收到", starts[3])]


# ---------- 排隊的句子落地後的三種長相（照獨立行程的真紀錄欄位造） ----------

def queued_att(text, hint=True, ts=None):
    """排隊的句子在兩個工具之間被吸進同一輪：不是 user 紀錄，是一筆 queued_command 附件，origin 在 attachment 底下。"""
    body = text + "\n\n" + P.PEER_HINT if hint else text
    return {"type": "attachment", "timestamp": ts or "2026-01-01T00:00:00.000Z", "renderedRole": "system",
            "attachment": {"type": "queued_command", "commandMode": "prompt", "isMeta": True,
                           "prompt": '<cross-session-message from-name="phone">\n' + body + "\n</cross-session-message>",
                           "origin": {"kind": "peer", "from": "uds:x", "msg_id": "m2", "name": "phone",
                                      "fromMode": "prompting", "body": body, "verifiedLocal": True}}}


def merged(*texts):
    """兩句以上一起被排進下一輪：引擎併成一筆 user 紀錄，origin 沒有 body，各句在 origin.members[].body。"""
    bodies = [t + "\n\n" + P.PEER_HINT for t in texts]
    return dict(user(WRAP.format(body="\n".join(bodies))), isMeta=True,
                origin={"kind": "peer", "from": "uds:x", "msg_id": "m3", "name": "phone", "fromMode": "prompting",
                        "verifiedLocal": True, "members": [{"body": b} for b in bodies]})


def test_queued_line_absorbed_between_tools_is_a_user_bubble(tmp_path):
    p = write_jsonl(tmp_path / "a.jsonl", [
        phone("第一句"), assistant("做第一句"), queued_att("排隊那句"), assistant("看到排隊那句了"),
        {"type": "attachment", "attachment": {"type": "queued_command", "commandMode": "task-notification",
                                              "prompt": "<task-notification>x</task-notification>",
                                              "origin": {"kind": "task-notification"}}},
        {"type": "attachment", "attachment": {"type": "hook_success"}},
    ])
    want = [("user", "第一句"), ("assistant", "做第一句"), ("user", "排隊那句"), ("assistant", "看到排隊那句了")]
    got = H.load_history(p)["items"]
    assert [(i["role"], i["text"]) for i in got] == want
    raw = p.read_bytes().split(b"\n")
    assert got[2]["o"] == len(raw[0]) + len(raw[1]) + 2 and got[2]["ts"] == "2026-01-01T00:00:00.000Z"
    tail, _ = H.tail_items(p, 0)
    assert [(i["role"], i["text"]) for i in tail] == want
    assert [h["snippet"] for h in S._search_file(p, "排隊那句", "claude") if h["role"] == "user"] == ["排隊那句"]
    assert S._search_file(p, "task-notification", "claude") == []   # 別種附件照舊不算本人說的話


def test_queued_lines_merged_into_one_record_are_one_bubble_each(tmp_path):
    p = write_jsonl(tmp_path / "m.jsonl", [assistant("上一輪"), merged("排隊甲", "排隊乙"), assistant("兩句都看到了")])
    want = [("assistant", "上一輪"), ("user", "排隊甲"), ("user", "排隊乙"), ("assistant", "兩句都看到了")]
    got = H.load_history(p)["items"]
    assert [(i["role"], i["text"]) for i in got] == want
    assert got[1]["o"] == got[2]["o"] and got[1]["i"] == got[2]["i"] == 1   # 同一筆紀錄：位置一樣
    tail, _ = H.tail_items(p, 0)
    assert [(i["role"], i["text"]) for i in tail] == want
    assert J._tail_info(write_jsonl(tmp_path / "n.jsonl", [merged("排隊甲", "排隊乙")]))["preview"] == "你：排隊甲"
    assert [h["snippet"] for h in S._search_file(p, "排隊乙", "claude")] == ["排隊甲 排隊乙"]


def test_stop_fallback_without_the_hint_and_tickets_never_show_as_my_words(tmp_path):
    """停止票沒人處理時保底塞的那句不附提示（api.stop_run）：照樣是一行小字。票號（換模型、停止用同一種）不顯示，
    不管它是直接進來、被排隊吸進同一輪、還是跟別句併在一起。"""
    ticket = '<cc-control id="' + "c" * 32 + '"/>'
    assert J.user_views(phone(P.PEER_STOP, hint=False), "") == [{"kind": "note", "text": "手機按了停止"}]
    assert J.user_views(queued_att(P.PEER_STOP, hint=False), "") == [{"kind": "note", "text": "手機按了停止"}]
    assert J.user_views(queued_att(ticket, hint=False), "") == []
    p = write_jsonl(tmp_path / "s.jsonl", [assistant("做到一半"), phone(P.PEER_STOP, hint=False), assistant("停在這裡"),
                                           queued_att(ticket, hint=False)])
    assert [(i["kind"], i["text"]) for i in H.load_history(p)["items"]] == [
        ("text", "做到一半"), ("note", "手機按了停止"), ("text", "停在這裡")]


def test_record_with_a_line_separator_inside_is_read_whole_by_history_and_tail(tmp_path):
    """JSON 字串裡原樣出現 U+2028：照 splitlines 切會把這一筆切成兩半、整筆不見。歷史與尾讀都要讀得到。"""
    p = write_jsonl(tmp_path / "u.jsonl", [user("前一句"), assistant("第一行\u2028第二行"), user("後一句")])
    assert b"\xe2\x80\xa8" in p.read_bytes()   # 真的原樣寫進檔案了（沒被轉成 \u2028 跳脫）
    want = ["前一句", "第一行\u2028第二行", "後一句"]
    assert [i["text"] for i in H.load_history(p)["items"]] == want
    assert [i["text"] for i in H.tail_items(p, 0)[0]] == want
