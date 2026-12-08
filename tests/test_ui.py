"""手機介面：用 headless Chromium 模擬 iPhone，對著真的伺服器實際點。
蓋的是這幾週每次改完都得手動重做一遍的三件事：右滑返回（含程式碼區塊裡不能誤觸發）、
看圖層與檔案檢視層（三種關法、返回鍵先關檢視層不關房間）、開房間時早就在等的問題卡要出現（10-06 的洞）。

跑法：check.cmd ui（預設的 check.cmd 跳過這組，因為要起瀏覽器）。缺 Playwright 或 Chromium 就整組 skip。
所有磁碟位置都指到暫存目錄；伺服器在同一個行程裡另起 port，不碰 8899。"""
import json
import os
import re
import socket
import struct
import threading
import time
import zlib
from types import SimpleNamespace

import httpx
import pytest
import uvicorn
from helpers import assistant, tool_result, tool_use, write_jsonl

from claude_chat import api as A
from claude_chat import perm as P
from claude_chat import rooms as R
from claude_chat.config import CONFIG
from claude_chat.runs import BY_SESSION, RUNS, Run

pw_api = pytest.importorskip("playwright.sync_api")
expect = pw_api.expect

pytestmark = pytest.mark.ui

SID = "dddddddd-0000-0000-0000-000000000004"
SLUG = "C--work-uiproj"
QUESTION = "要推上去嗎？"
LONG_CODE = "x" * 400   # 比 iPhone 寬度長得多的一行 → <pre> 可橫向捲動


def png_bytes(w, h):
    """不靠 Pillow 的最小 PNG（純色），夠大到點得到。"""
    def chunk(tag, data):
        return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF)
    raw = b"".join(b"\x00" + b"\x30\x60\xa0" * w for _ in range(h))
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", w, h, 8, 2, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(raw)) + chunk(b"IEND", b""))


def free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@pytest.fixture(scope="module")
def server(tmp_path_factory):
    tmp = tmp_path_factory.mktemp("ui")
    if " " in str(tmp):
        pytest.skip("暫存路徑含空白，回覆裡的檔案路徑偵測（FILE_RE）本來就不吃空白")
    mp = pytest.MonkeyPatch()
    proj = tmp / "projects"
    for name in ("LIVE_DIR", "APP_SESSIONS", "WEB_ARCHIVE", "TITLES_FILE", "SNAP_FILE", "CODEX_SESSIONS", "API_CHATS"):
        mp.setattr(R, name, tmp / name.lower())
    mp.setattr(R, "PROJECTS_DIR", proj)
    mp.setattr(P, "PROJECTS_DIR", proj)
    mp.setattr(R, "desktop_registry", lambda: {})
    mp.setattr(A, "_peer_register", lambda: False)   # 不把測試伺服器登記成桌面 app 的 peer
    mp.setitem(CONFIG, "auth_token", "")
    files = tmp / "files"
    files.mkdir()
    mp.setattr(A, "ALLOWED_FILE_ROOTS", (str(files.resolve()).casefold() + "\\",))
    R._room_cache.clear()
    for cache in (R._app_sids_cache, R._titles_cache, R._overlay_cache, R._snap_cache):
        cache["mtime"] = None

    pic = files / "pic.png"
    pic.write_bytes(png_bytes(240, 160))
    note = files / "note.txt"
    note.write_text("這是文件檢視層要顯示的內容", "utf-8")
    recs = [{"type": "user", "cwd": "C:\\work\\uiproj", "entrypoint": "cli",
             "message": {"role": "user", "content": "手機介面測試"}, "timestamp": "2026-10-06T01:00:00Z"}]
    # 第二階段的成果抽屜：這個對話改過一個檔（留下一個差異塊）、跑過一次測試。工具呼叫在歷史裡是小晶片，不算泡泡。
    recs.append(assistant([tool_use("Edit", {"file_path": str(note), "old_string": "x", "new_string": "y"}, "ue1")],
                          ts="2026-10-06T01:00:05Z"))
    r = tool_result("ue1", "The file %s has been updated successfully." % note, ts="2026-10-06T01:00:06Z")
    r["toolUseResult"] = {"filePath": str(note), "type": "update", "structuredPatch": [
        {"oldStart": 1, "oldLines": 2, "newStart": 1, "newLines": 3, "lines": [" a", "+b", " c"]}]}
    recs.append(r)
    recs.append(assistant([tool_use("Bash", {"command": "pytest -q"}, "ub1")], ts="2026-10-06T01:00:10Z"))
    r = tool_result("ub1", "....\n4 passed in 0.3s\n", ts="2026-10-06T01:00:12Z")
    r["toolUseResult"] = {"stdout": "....\n4 passed in 0.3s\n", "stderr": "", "interrupted": False}
    recs.append(r)
    recs.append(assistant("看圖：%s\n\n文件：%s\n\n```\n%s\n```\n\n最後一句。" % (pic, note, LONG_CODE)))
    f = write_jsonl(proj / SLUG / (SID + ".jsonl"), recs)
    old = time.time() - 3600
    os.utime(f, (old, old))   # 剛寫的檔會被當成「桌面工作中」（15 秒內有寫入）而多出打字泡泡，推到一小時前

    port = free_port()
    srv = uvicorn.Server(uvicorn.Config(A.app, host="127.0.0.1", port=port, log_level="warning"))
    th = threading.Thread(target=srv.run, daemon=True)
    th.start()
    for _ in range(100):
        if srv.started:
            break
        time.sleep(0.05)
    assert srv.started, "測試伺服器沒起來"
    yield SimpleNamespace(url="http://127.0.0.1:%d" % port, pic=pic, note=note)
    srv.should_exit = True
    th.join(5)
    mp.undo()


@pytest.fixture(scope="module")
def browser():
    pw = pw_api.sync_playwright().start()
    try:
        b = pw.chromium.launch(headless=True)
    except pw_api.Error as e:
        pw.stop()
        pytest.skip("Chromium 沒裝（python -m playwright install chromium）：%s" % str(e).splitlines()[0])
    device = dict(pw.devices["iPhone 13"])
    device.pop("default_browser_type", None)
    yield SimpleNamespace(browser=b, device=device)
    b.close()
    pw.stop()


@pytest.fixture
def page(browser, server):
    ctx = browser.browser.new_context(**browser.device)
    pg = ctx.new_page()
    # CSS 轉場（滑入 0.42 秒、面板、看圖層）加速 10 倍，等同給動畫用的假時鐘：起點終點與中間狀態都一樣，只是跑得快。
    # 前端 JS 不看 transitionend／animationend，畫面邏輯不受影響；open_room 照樣等滑入跑完才摸。
    cdp = ctx.new_cdp_session(pg)
    cdp.send("Animation.enable")
    cdp.send("Animation.setPlaybackRate", {"playbackRate": 10})
    errors = []
    pg.on("pageerror", lambda e: errors.append(str(e)))
    pg.goto(server.url)
    yield pg
    ctx.close()
    P.PERMS.clear()
    assert errors == [], "頁面有 JS 錯誤：%s" % errors


def open_room(page):
    # 首頁是工作台；清單在「活動」面板，先切過去再點。已經在活動就不點：目前所在那頁的頂端圓鈕不顯示
    if page.evaluate("listTab") != "all":
        page.locator("#bottom-nav [data-tab='all']").click()
    expect(page.locator("#pane-all")).to_be_visible()
    page.locator(".room").first.click()
    expect(page.locator("#screen-chat")).not_to_have_class(re.compile(r"hidden-right"))
    expect(page.locator("#messages .bubble:not(.typing)")).to_have_count(2)   # 問題卡與打字泡泡不算
    # 對話頁是從右邊滑進來的：動畫沒跑完就去摸，手指落在底下的清單上，對話頁根本沒收到 touch（第一版測試就這樣空過）
    page.wait_for_function("['none', 'matrix(1, 0, 0, 1, 0, 0)'].includes(getComputedStyle(chatScreen).transform)")
    return page.locator("#screen-chat")


def touch_swipe(page, points, step_ms=25, probe=None, guard=True):
    """真的 touch 事件（page.touchscreen 只有 tap）；一路 touchmove 才會觸發跟手與放開判斷。
    probe：每次 touchmove 後算一次的 JS 表達式，回傳各次的結果，拿來證明手勢真的有被接到（或刻意沒接）。
    guard：起手點要在對話頁、看圖層或面板上（活動頁的左滑不在這些地方，傳 False）。"""
    cdp = page.context.new_cdp_session(page)
    x, y = points[0]
    assert not guard or page.evaluate("([x, y]) => chatScreen.contains(document.elementFromPoint(x, y)) || "
                         "!lightbox.classList.contains('hidden') || "
                         "!!document.querySelector('.sheet-mask:not(.hidden) .sheet')?.contains(document.elementFromPoint(x, y))",
                         [x, y]), "起手點不在對話頁、看圖層或面板上"
    cdp.send("Input.dispatchTouchEvent", {"type": "touchStart", "touchPoints": [{"x": x, "y": y}]})
    seen = []
    for x, y in points[1:]:
        page.wait_for_timeout(step_ms)
        cdp.send("Input.dispatchTouchEvent", {"type": "touchMove", "touchPoints": [{"x": x, "y": y}]})
        if probe:
            seen.append(page.evaluate(probe))
    cdp.send("Input.dispatchTouchEvent", {"type": "touchEnd", "touchPoints": []})
    cdp.detach()
    return seen


def run_clock_until(page, done, budget_ms, step_ms=250):
    """頁面先 page.clock.install()（假時鐘）再叫這個：頁面裡的 setTimeout／setInterval 照原本的毫秒數排、照順序觸發，
    只是不用真的等。每步回到 Python 一次，讓頁面的 fetch 回來、route 處理器跑完（下一個計時器常是 fetch 回來才排的）。
    budget_ms 是頁面時間的上限，照原本真等的上限給，慢了一樣判失敗。"""
    for _ in range(budget_ms // step_ms):
        if done():
            return
        page.clock.run_for(step_ms)
    assert done(), "頁面時間過了 %d ms 還沒等到" % budget_ms


def chat_closed(page):
    expect(page.locator("#screen-chat")).to_have_class(re.compile(r"hidden-right"))
    page.wait_for_function("current === null")


# ---------- 右滑返回 ----------

def test_swipe_right_on_messages_returns_to_list(page):
    open_room(page)
    box = page.locator("#messages").bounding_box()
    y = box["y"] + box["height"] - 40   # 訊息下方的空白處
    seen = touch_swipe(page, [(30, y), (60, y), (120, y), (200, y), (280, y)], probe="chatScreen.style.transform")
    assert any(s.startswith("translateX(") for s in seen), "畫面沒有跟手：%s" % seen   # 超過三分之一寬（390/3）就回清單
    chat_closed(page)
    expect(page.locator(".room").first).to_be_visible()


def touch_hold(page, points, step_ms=16):
    """按著不放拖到最後一點，回傳 (cdp, 放開函式)；中途可以檢查畫面。"""
    cdp = page.context.new_cdp_session(page)
    cdp.send("Input.dispatchTouchEvent", {"type": "touchStart", "touchPoints": [{"x": points[0][0], "y": points[0][1]}]})
    for x, y in points[1:]:
        page.wait_for_timeout(step_ms)
        cdp.send("Input.dispatchTouchEvent", {"type": "touchMove", "touchPoints": [{"x": x, "y": y}]})

    def release(back=()):
        for x, y in back:
            cdp.send("Input.dispatchTouchEvent", {"type": "touchMove", "touchPoints": [{"x": x, "y": y}]})
        page.wait_for_timeout(150)   # 停住再放，不算甩
        cdp.send("Input.dispatchTouchEvent", {"type": "touchEnd", "touchPoints": []})
        cdp.detach()
    return release


def test_second_finger_during_swipe_back_does_not_leave_the_room_stuck(page):
    """拖曳中第二根手指碰到畫面（握機的手指、手掌邊緣）：不可以把拖曳狀態洗掉，放手後照常收尾。
    洗掉的話聊天室會停在半開、清單露一條在左邊，按返回後聊天室的殘影還蓋在清單上。"""
    open_room(page)
    box = page.locator("#messages").bounding_box()
    y = box["y"] + box["height"] - 40
    cdp = page.context.new_cdp_session(page)
    touch = lambda kind, pts: cdp.send("Input.dispatchTouchEvent", {"type": kind, "touchPoints": pts})  # noqa: E731
    touch("touchStart", [{"x": 30, "y": y, "id": 0}])
    for x in (60, 100, 140):
        page.wait_for_timeout(16)
        touch("touchMove", [{"x": x, "y": y, "id": 0}])
    assert page.evaluate("document.body.classList.contains('swiping')")
    touch("touchStart", [{"x": 140, "y": y, "id": 0}, {"x": 320, "y": 300, "id": 1}])   # 第二根手指
    page.wait_for_timeout(150)
    touch("touchEnd", [{"x": 140, "y": y, "id": 0}])
    touch("touchEnd", [])
    cdp.detach()
    page.wait_for_timeout(500)
    got = page.evaluate("[document.body.classList.contains('swiping'), chatScreen.style.transform, "
                        "chatScreen.style.transition, Math.round(chatScreen.getBoundingClientRect().left)]")
    assert got == [False, "", "", 0], got
    expect(page.locator("#screen-chat")).not_to_have_class(re.compile(r"hidden-right"))   # 沒拖過三分之一：彈回原位


def test_swipe_back_mid_drag_shows_the_list_only_where_the_room_has_moved_away(page):
    """兩個畫面都透明：拖曳中清單要現形（不然左邊只看得到背景），但只露出聊天室讓開的那段（整片現形會兩層疊字）。"""
    open_room(page)
    box = page.locator("#messages").bounding_box()
    y = box["y"] + box["height"] - 40
    hit = ("([x, y]) => { const e = document.elementFromPoint(x, y); "
           "return e && e.closest('.screen') && e.closest('.screen').id; }")
    release = touch_hold(page, [(30, y), (60, y), (100, y), (140, y), (170, y)])
    assert page.evaluate("document.querySelector('#screen-list').style.getPropertyValue('--swipe-dx')") != ""
    dx = page.evaluate("parseFloat(chatScreen.style.transform.slice(11))")
    assert 120 < dx < 160, dx
    st = page.evaluate("(() => { const c = getComputedStyle(document.querySelector('#screen-list')); "
                       "return [c.visibility, c.opacity]; })()")
    assert st == ["visible", "1"], st
    assert page.evaluate(hit, [dx / 2, 300]) == "screen-list"          # 聊天室讓開的那段點得到清單
    assert page.evaluate(hit, [dx + 60, 300]) == "screen-chat"         # 聊天室還在的地方是聊天室
    # 清單是被裁掉、不是被透明的聊天室蓋住：那一點往下穿透也碰不到清單的任何東西
    under = "([x, y]) => document.elementsFromPoint(x, y).some((e) => e.closest('#screen-list'))"
    assert page.evaluate(under, [dx / 2, 300]) and not page.evaluate(under, [dx + 60, 300])
    release(back=[(120, y), (80, y), (50, y), (40, y)])                 # 拖回去才放：彈回
    # 彈回那一刻清單就藏起來，不淡出：聊天室是透明的，慢慢淡會看到整份清單疊在訊息後面
    assert page.evaluate("getComputedStyle(document.querySelector('#screen-list')).opacity") == "0"
    page.wait_for_timeout(500)
    expect(page.locator("#screen-chat")).not_to_have_class(re.compile(r"hidden-right"))
    assert page.evaluate("[document.body.classList.contains('swiping'), "
                         "document.querySelector('#screen-list').style.getPropertyValue('--swipe-dx'), "
                         "document.querySelector('#screen-list').style.transition]") == [False, "", ""]
    assert page.evaluate("getComputedStyle(document.querySelector('#screen-list')).visibility") == "hidden"   # 彈回後清單又藏起來
    release = touch_hold(page, [(30, y), (80, y), (140, y), (200, y), (260, y)])
    release()                                                           # 拖過三分之一放開：回清單
    chat_closed(page)
    assert not page.evaluate("document.body.classList.contains('swiping')")
    # 平常不裁（Chromium 實測：清單畫面一掛 clip-path，分段膠囊的背景模糊就失效）
    assert page.evaluate("getComputedStyle(document.querySelector('#screen-list')).clipPath") == "none"
    expect(page.locator(".room").first).to_be_visible()


def test_swipe_too_short_snaps_back(page):
    open_room(page)
    box = page.locator("#messages").bounding_box()
    y = box["y"] + box["height"] - 40
    seen = touch_swipe(page, [(30, y), (50, y), (70, y), (90, y)], step_ms=150, probe="chatScreen.style.transform")   # 又短又慢
    assert any(s.startswith("translateX(") for s in seen), "畫面沒有跟手：%s" % seen
    page.wait_for_timeout(300)
    expect(page.locator("#screen-chat")).not_to_have_class(re.compile(r"hidden-right"))
    assert page.evaluate("current !== null")
    assert page.evaluate("chatScreen.style.transform") == ""   # 彈回原位


def test_swipe_inside_scrollable_code_block_does_not_close(page):
    """程式碼區塊自己能橫向捲，手勢不接手；瀏覽器的「橫向捲到底就回上一頁」也被關掉（10-03 踩到）。"""
    open_room(page)
    # 原生那個返回手勢在 headless 用合成 touch 重現不出來（突變測試驗過：拿掉樣式這組照樣綠），只能守住樣式本身
    assert page.evaluate("getComputedStyle(document.documentElement).overscrollBehaviorX") == "none"
    pre = page.locator("#messages pre").first
    assert page.evaluate("(el) => el.scrollWidth > el.clientWidth + 2", pre.element_handle()), "程式碼區塊要能橫向捲才測得到"
    box = pre.bounding_box()
    y = box["y"] + box["height"] / 2
    seen = touch_swipe(page, [(box["x"] + 20, y), (box["x"] + 80, y), (box["x"] + 160, y), (box["x"] + 260, y)],
                       probe="chatScreen.style.transform")
    assert seen == ["", "", ""], "程式碼區塊裡的手勢被對話頁接走了：%s" % seen
    page.wait_for_timeout(400)
    expect(page.locator("#screen-chat")).not_to_have_class(re.compile(r"hidden-right"))
    assert page.evaluate("current !== null")


# ---------- 看圖層 ----------

def test_image_opens_lightbox_and_closes_by_button_backdrop_and_swipe_down(page):
    open_room(page)
    lightbox = page.locator(".lightbox")
    img = page.locator("#messages .bubble img").first

    img.click()
    expect(lightbox).to_be_visible()
    assert "/api/file?path=" in page.locator(".lightbox img").get_attribute("src")
    assert page.evaluate("history.state && history.state.viewer === 1")
    page.locator(".lb-close").click()
    expect(lightbox).to_be_hidden()
    expect(page.locator("#screen-chat")).not_to_have_class(re.compile(r"hidden-right"))

    img.click()
    expect(lightbox).to_be_visible()
    shown = page.locator(".lightbox img").bounding_box()
    page.mouse.click(shown["x"] + shown["width"] / 2, shown["y"] + shown["height"] / 2)   # 點圖＝切換原尺寸
    expect(lightbox).to_have_class(re.compile(r"zoom"))
    page.mouse.click(shown["x"] + shown["width"] / 2, shown["y"] + shown["height"] / 2)
    expect(lightbox).not_to_have_class(re.compile(r"zoom"))
    page.mouse.click(8, 420)   # 黑底
    expect(lightbox).to_be_hidden()

    img.click()
    expect(lightbox).to_be_visible()
    touch_swipe(page, [(20, 300), (20, 360), (20, 420), (20, 480)])   # 往下滑超過 120px
    expect(lightbox).to_be_hidden()
    expect(page.locator("#screen-chat")).not_to_have_class(re.compile(r"hidden-right"))


def test_back_navigation_closes_viewer_before_room(page):
    """看圖時按返回（左上鍵、系統邊緣手勢、安卓返回鍵都是 popstate）：先關看圖層，房間要還在；再按一次才回清單。"""
    open_room(page)
    page.locator("#messages .bubble img").first.click()
    expect(page.locator(".lightbox")).to_be_visible()
    page.evaluate("history.back()")
    expect(page.locator(".lightbox")).to_be_hidden()
    expect(page.locator("#screen-chat")).not_to_have_class(re.compile(r"hidden-right"))
    assert page.evaluate("current !== null")
    page.evaluate("history.back()")
    chat_closed(page)


# ---------- 檔案檢視層 ----------

def test_text_file_link_opens_docview(page, server):
    open_room(page)
    page.locator("#messages a.file-link", has_text="note.txt").click()
    docview = page.locator(".docview")
    expect(docview).to_be_visible()
    expect(page.locator(".docview .dv-title")).to_have_text("note.txt")
    expect(page.locator(".docview .dv-text")).to_contain_text(server.note.read_text("utf-8"))
    page.locator(".docview .dv-close").click()
    expect(docview).to_be_hidden()
    expect(page.locator("#screen-chat")).not_to_have_class(re.compile(r"hidden-right"))


# ---------- 工作台（首頁） ----------

def test_home_opens_on_workbench_with_three_tabs_and_the_room_under_done(page):
    expect(page.locator("#list-title")).to_have_text("工作台")
    expect(page.locator("#home-tabs button")).to_have_count(3)
    expect(page.locator("#home-tabs button.on")).to_have_attribute("data-v", "todo")
    expect(page.locator("#home-list .empty-hint")).to_have_text("沒有在等你的事，24 小時內也沒有動過的對話")
    expect(page.locator("#home-conn")).to_contain_text("已連線")
    page.locator("#home-tabs button[data-v='done']").click()
    # 「全部專案」時已完成不倒卡片，放各專案的按鈕；點了就等於在下拉選單選那個專案
    expect(page.locator(".hcard")).to_have_count(0)
    pick = page.locator(".proj-pick-btn")
    expect(pick).to_have_count(1)
    expect(pick).to_contain_text("uiproj")
    pick.click()
    expect(page.locator("#proj-select")).to_have_value("uiproj")
    card = page.locator(".hcard").first
    expect(card).to_be_visible()
    expect(card.locator(".hc-meta")).to_contain_text("uiproj")
    expect(card.locator(".badge")).to_have_count(0)   # 沒有 run 紀錄就不掛徽章，不編狀態
    card.click()
    expect(page.locator("#screen-chat")).not_to_have_class(re.compile(r"hidden-right"))


def test_home_pending_question_shows_in_todo_with_badge_and_cta(page, server):
    r = httpx.post(server.url + "/api/perm", json={
        "session_id": SID, "tool_name": "AskUserQuestion", "event": "PermissionRequest",
        "tool_input": {"questions": [{"question": QUESTION, "options": [{"label": "推"}, {"label": "先不要"}]}]},
    }, timeout=10)
    perm_id = r.json()["perm_id"]
    page.reload()
    expect(page.locator("#home-tabs button[data-v='todo'] i")).to_have_text("1")
    expect(page.locator("#home-tabs button[data-v='todo'] i")).to_have_class(re.compile(r"\bhot\b"))   # 有卡片在等才亮
    card = page.locator(".hcard.k-ask").first
    expect(card.locator(".badge")).to_have_text("等你回答")
    expect(card.locator(".hc-body")).to_have_text(QUESTION)
    card.locator(".hc-cta").click()
    expect(page.locator("#screen-chat")).not_to_have_class(re.compile(r"hidden-right"))
    expect(page.locator(".ask-card.perm-card[data-perm-id='%s']" % perm_id)).to_be_visible()


def test_project_dropdown_filters_cards_and_remembers_choice(page):
    sel = page.locator("#proj-select")
    expect(sel).to_be_visible()
    expect(sel.locator("option")).to_have_count(2)   # 全部專案 + uiproj
    page.locator("#home-tabs button[data-v='done']").click()
    expect(page.locator(".hcard")).to_have_count(0)          # 全部專案：已完成不列卡片
    expect(page.locator("#home-tabs button[data-v='done'] i")).to_have_text("1")   # 數字照算
    sel.select_option("uiproj")
    expect(page.locator(".hcard")).to_have_count(1)
    assert page.evaluate("localStorage.getItem('cc-proj')") == "uiproj"
    page.reload()
    expect(page.locator("#proj-select")).to_have_value("uiproj")
    expect(page.locator(".hcard")).to_have_count(1)           # 重載後記得專案，已完成直接列
    page.locator("#proj-select").select_option("全部")
    assert page.evaluate("localStorage.getItem('cc-proj')") == "全部"
    expect(page.locator(".proj-pick-btn")).to_have_count(1)   # 切回全部，又變回專案按鈕


def test_activity_row_swipe_left_reveals_archive_and_delete_then_scrolling_closes_it(page):
    """活動頁的列往左拖過門檻：露出「封存／刪除」，而且按鈕中心真的點得到按鈕本身（沒被半透明的列或別的層蓋住）；
    面板一捲動就收回去。只看不點：不真的封存或刪除。"""
    page.locator("#bottom-nav [data-tab='all']").click()
    room = page.locator(".room").first
    box = room.bounding_box()
    y = box["y"] + box["height"] / 2
    x0 = box["x"] + box["width"] - 30
    touch_swipe(page, [(x0, y), (x0 - 20, y), (x0 - 60, y), (x0 - 100, y), (x0 - 140, y), (x0 - 160, y)], guard=False)
    expect(room).to_have_attribute("data-open", "1")
    page.wait_for_timeout(300)   # 收到定位的轉場
    acts = page.locator(".room-actions").first
    assert acts.evaluate("e => getComputedStyle(e).opacity") == "1"
    for sel in (".ra-arch", ".ra-del"):
        btn = acts.locator(sel)
        expect(btn).to_be_visible()
        b = btn.bounding_box()
        top = page.evaluate("([x, y]) => { const e = document.elementFromPoint(x, y); return e && e.className; }",
                            [b["x"] + b["width"] / 2, b["y"] + b["height"] / 2])
        assert top == sel[1:], (sel, top)
    # 面板捲動就收合（測試資料列數少，先把清單撐高才捲得動）
    page.evaluate("document.querySelector('#room-list').style.paddingBottom = '2000px'; "
                  "document.querySelector('#pane-all').scrollTop = 60")
    expect(room).not_to_have_attribute("data-open", "1")
    page.wait_for_timeout(300)
    assert acts.evaluate("e => getComputedStyle(e).opacity") == "0"


def test_bottom_nav_switches_to_all_conversations_and_back(page):
    page.locator("#bottom-nav [data-tab='all']").click()
    expect(page.locator("#list-title")).to_have_text("全部對話")
    expect(page.locator("#pane-all")).to_be_visible()
    expect(page.locator(".room").first).to_be_visible()
    page.locator("#bottom-nav [data-tab='home']").click()
    expect(page.locator("#list-title")).to_have_text("工作台")
    expect(page.locator("#pane-home")).to_be_visible()


def test_top_orbs_hide_the_current_page_and_keep_labels_for_screen_readers(page):
    """底部導覽改成頂端圓鈕：目前所在的那顆不顯示；字視覺隱藏但還在（螢幕閱讀器要念得到）。"""
    nav = page.locator("#bottom-nav")
    expect(nav.locator("[data-tab='home']")).to_be_hidden()
    expect(nav.locator("[data-tab='all']")).to_be_visible()
    expect(nav.locator("[data-tab='settings']")).to_be_visible()
    expect(nav.locator("[data-tab='all'] span")).to_have_text("活動")
    assert page.evaluate("getComputedStyle(document.querySelector('#bottom-nav [data-tab=all] span')).display") != "none"
    for tab in ("all", "settings"):   # 字還在，但真的看不到：寬高不超過 1px，或 clip 生效
        w, h, clip = page.evaluate("t => { const e = document.querySelector('#bottom-nav [data-tab=' + t + '] span'); "
                                   "const r = e.getBoundingClientRect(); "
                                   "return [r.width, r.height, getComputedStyle(e).clip]; }", tab)
        assert (w <= 1 and h <= 1) or clip.replace(" ", "") in ("rect(0px,0px,0px,0px)", "rect(0px0px0px0px)"), (tab, w, h, clip)
    # 在工作台：活動在左、設定在右，標題膠囊在中間
    x = lambda sel: page.locator(sel).bounding_box()["x"]  # noqa: E731
    assert x("#bottom-nav [data-tab='all']") < x("#screen-list .cap") < x("#bottom-nav [data-tab='settings']")
    nav.locator("[data-tab='all']").click()
    expect(nav.locator("[data-tab='all']")).to_be_hidden()
    expect(nav.locator("[data-tab='home']")).to_be_visible()
    assert x("#bottom-nav [data-tab='home']") < x("#screen-list .cap") < x("#bottom-nav [data-tab='settings']")
    # 專案膠囊只有一顆，跟著搬到活動頁的搜尋框旁
    expect(page.locator("#pane-all #proj-select")).to_be_visible()
    nav.locator("[data-tab='settings']").click()
    expect(page.locator("#sheet-settings")).to_be_visible()   # 設定是彈出面板，不是分頁
    expect(page.locator("#pane-all")).to_be_visible()


def test_hero_title_follows_the_selected_section_and_its_count(page):
    hero, sub = page.locator("#home-hero"), page.locator("#home-hero-sub")
    expect(hero).to_have_text("待處理 0")
    first_sub = sub.text_content()
    assert first_sub
    page.locator("#home-tabs button[data-v='done']").click()
    expect(hero).to_have_text("已完成 1")   # 跟分頁上的數字同一份
    expect(page.locator("#home-tabs button[data-v='done'] i")).to_have_text("1")
    assert sub.text_content() and sub.text_content() != first_sub
    page.locator("#home-tabs button[data-v='running']").click()
    expect(hero).to_have_text("執行中 0")
    # 數字不能掉到第二行：360 寬、最長的「已完成 138」也是一行
    page.set_viewport_size({"width": 360, "height": 780})
    page.evaluate("document.querySelector('#home-hero').innerHTML = '已完成 <em>138</em>'")
    h, lh = page.evaluate("(() => { const e = document.querySelector('#home-hero'); "
                          "return [e.getBoundingClientRect().height, parseFloat(getComputedStyle(e).lineHeight)]; })()")
    assert h < lh * 1.5, (h, lh)
    assert page.evaluate("(() => { const e = document.querySelector('#home-hero'); return e.scrollWidth <= e.clientWidth; })()")


@pytest.mark.parametrize("w", [360, 390])
def test_bottom_row_puts_new_button_beside_the_section_tabs(page, w):
    """「+」跟分段膠囊同一列：膠囊在左、圓鈕在右，垂直置中、中間約 10px；不會蓋到卡片的那一列以外。活動頁留在同一個位置。"""
    page.set_viewport_size({"width": w, "height": 800})
    tabs, fab = page.locator("#home-tabs").bounding_box(), page.locator("#btn-new").bounding_box()
    assert abs((tabs["y"] + tabs["height"] / 2) - (fab["y"] + fab["height"] / 2)) <= 1, (tabs, fab)
    assert 8 <= fab["x"] - (tabs["x"] + tabs["width"]) <= 12, (tabs, fab)
    assert fab["x"] + fab["width"] <= w - 10
    for b in page.locator("#home-tabs button").all():   # 360 寬三格也放得下「數字＋名稱」
        assert b.evaluate("e => e.scrollWidth <= e.clientWidth && e.scrollHeight <= e.clientHeight")
    # 清單底部留白夠：捲到底時最後一張卡在底部那一列之上（測試資料卡片少，先塞幾張高卡讓清單捲得動）
    page.evaluate("""for (let i = 0; i < 6; i++) { const d = document.createElement('div');
      d.className = 'hcard filler'; d.style.height = '220px'; document.querySelector('#home-list').appendChild(d); }""")
    page.evaluate("document.querySelector('#pane-home').scrollTop = 1e6")
    assert page.evaluate("document.querySelector('#pane-home').scrollTop") > 0
    last = page.locator("#home-list > .filler").last.bounding_box()
    assert last["y"] + last["height"] <= tabs["y"] - 8, (last, tabs)
    page.evaluate("document.querySelectorAll('.filler').forEach((e) => e.remove())")
    page.locator("#bottom-nav [data-tab='all']").click()
    fab2 = page.locator("#btn-new").bounding_box()
    assert (fab2["x"], fab2["y"]) == (fab["x"], fab["y"])


def test_full_bleed_top_matches_theme_color_and_content_fades_before_status_bar(page):
    """滿版：狀態列那一帶跟畫面同一片底（theme-color＝頁面底色），浮動列沒有底色，捲動內容在狀態列前被遮罩淡掉。"""
    page.evaluate("document.documentElement.style.setProperty('--safe-top', '47px')")
    for theme in ("dark", "light"):
        page.evaluate("t => { localStorage.setItem('cc-theme', t); applyTheme(); }", theme)
        got = page.evaluate("""(() => {
          const m = document.querySelector('meta[name=theme-color]').content;
          const p = document.createElement('i'); p.style.color = m; document.body.appendChild(p);
          const c = getComputedStyle(p).color; p.remove();
          return [c, getComputedStyle(document.documentElement).backgroundColor,
                  getComputedStyle(document.body).backgroundColor]; })()""")
        assert got[0] == got[1] == got[2], (theme, got)   # html 被 body 整片蓋住：真正畫在最底層的是 body 的底色
    for sel in ("#screen-list .float", "#screen-chat .float"):
        st = page.evaluate("""s => {
          const e = document.querySelector(s), c = getComputedStyle(e), b = getComputedStyle(e, '::before');
          return [c.backgroundColor, c.borderBottomWidth, c.boxShadow, c.backdropFilter,
                  b.content === 'none' || b.backgroundColor === 'rgba(0, 0, 0, 0)']; }""", sel)
        assert st == ["rgba(0, 0, 0, 0)", "0px", "none", "none", True], (sel, st)
    assert page.locator("#screen-list .cap").bounding_box()["y"] >= 47   # 頂端膠囊在安全區下面

    def mask_stops(sel):
        """遮罩前兩個色標的位置（px）：第一個是透明到哪裡、第二個是哪裡開始全不透明。"""
        mask = page.evaluate("s => { const c = getComputedStyle(document.querySelector(s)); "
                             "return c.maskImage || c.webkitMaskImage; }", sel)
        m = re.match(r"linear-gradient\((?:to bottom, )?(?:transparent|rgba\(0, 0, 0, 0\)) ([\d.]+)px, "
                     r"(?:#000|black|rgb\(0, 0, 0\)) ([\d.]+)px", mask)
        assert m, (sel, mask)
        return float(m.group(1)), float(m.group(2))

    def stack_bottom(scope):
        return page.evaluate("""s => Math.max(...[...document.querySelectorAll(s)].map((e) => {
          const r = e.getBoundingClientRect(); return r.height ? r.bottom : 0; }))""", scope)
    # 工作台與活動：在頂端那列圓鈕與膠囊的下緣之前淡掉（不從它們後面透字），透明區當然也蓋滿安全區
    row = stack_bottom("#screen-list .float > *, #screen-list .float .orb")
    for sel in ("#pane-home", "#pane-all"):
        clear, solid = mask_stops(sel)
        assert clear >= 47 and clear >= row - 4 and solid - clear <= 24, (sel, clear, solid, row)
    # 聊天室：透明區跟著浮動那一疊（頂端列、上下文膠囊、背景小標）的下緣走
    open_room(page)
    # 收起（info-min）時那一疊只剩標題列加把手，遮罩也要跟著縮回去
    both = ["#ctx-bar", "#bg-chip"]
    for extra, folded in (([], False), (["#ctx-bar"], False), (both, False), (both, True)):
        page.evaluate("([ids, min]) => { for (const id of ['#ctx-bar', '#bg-chip']) "
                      "document.querySelector(id).classList.toggle('hidden', !ids.includes(id)); setInfoMin(min); }",
                      [extra, folded])
        bottom = stack_bottom("#screen-chat .float > *, #ctx-bar, #bg-chip, #info-toggle")
        clear, solid = mask_stops("#messages")
        assert bottom <= clear <= bottom + 8 and solid - clear <= 24, (extra, folded, clear, solid, bottom)   # 不從把手後面透字
    page.evaluate("setInfoMin(false)")


def test_context_and_background_pills_fold_into_a_handle_and_stay_folded(page):
    """上下文膠囊與背景任務小標可以收起來：點把手兩顆都消失、訊息區往上長；把手變成用量條；重新整理後還是收著；再點展開。
    兩顆都沒有的時候不顯示把手。"""
    open_room(page)
    # 進房後晚到的回應（上下文用量、背景任務清單）會把這兩顆重畫成「沒有」：先把重畫的入口關掉，兩顆由這條測試自己擺
    show = ("() => { window.realCtx = window.realCtx || setCtx; setCtx = renderBg = () => {}; "
            "realCtx({tokens: 310000, window: 1000000, pct: 31}); const b = document.querySelector('#bg-chip'); "
            "b.classList.remove('hidden'); b.textContent = '背景任務 3 個，都已結束 ›'; }")
    page.evaluate(show)
    toggle = page.locator("#info-toggle")
    expect(toggle).to_be_visible()
    expect(toggle).to_have_attribute("aria-expanded", "true")
    pad = "parseFloat(getComputedStyle(document.querySelector('#messages')).paddingTop)"
    open_pad = page.evaluate(pad)
    box = toggle.bounding_box()
    page.mouse.click(box["x"] + box["width"] / 2, box["y"] + box["height"] + 20)   # 點在把手下方 20px：點擊範圍有 44px 高
    expect(page.locator("#ctx-bar")).to_be_hidden()
    expect(page.locator("#bg-chip")).to_be_hidden()
    expect(toggle).to_have_attribute("aria-expanded", "false")
    assert open_pad - page.evaluate(pad) >= 80                                     # 兩顆膠囊的高度都還給訊息區
    fill = page.evaluate("(() => { const i = document.querySelector('#info-toggle i'); "
                         "return i.getBoundingClientRect().width / i.parentElement.getBoundingClientRect().width; })()")
    assert 0.25 < fill < 0.37, fill                                                # 把手變成 31% 的用量條
    col = """([sel, pseudo, v]) => { const p = document.createElement('i'); p.style.color = `var(${v})`;
      document.body.appendChild(p); const want = getComputedStyle(p).color; p.remove();
      const s = getComputedStyle(document.querySelector(sel), pseudo); return [s.content, s.backgroundColor, want]; }"""
    chip = "document.querySelector('#bg-chip').classList"
    assert page.evaluate(col, ["#info-toggle", "::before", "--teal"])[0] == "none"  # 背景任務都結束：沒有小點
    page.evaluate(f"{chip}.add('on')")                                            # 收起後背景任務還在跑：把手旁邊一顆小點
    c, bg, want = page.evaluate(col, ["#info-toggle", "::before", "--teal"])
    assert c != "none" and bg == want, (c, bg, want)
    page.evaluate(f"{chip}.add('quiet')")                                         # 太久沒動靜：小點變警示色
    _, bg, want = page.evaluate(col, ["#info-toggle", "::before", "--warn"])
    assert bg == want, (bg, want)
    page.evaluate(f"{chip}.remove('on', 'quiet')")
    for pct, var in ((75, "--warn"), (90, "--bad")):                               # 用量偏高：收起時的用量條也變色
        page.evaluate(f"realCtx({{tokens: {pct}0000, window: 1000000, pct: {pct}}})")
        _, bg, want = page.evaluate(col, ["#info-toggle i", None, var])
        assert bg == want, (pct, bg, want)
    page.evaluate("realCtx({tokens: 310000, window: 1000000, pct: 31})")
    page.reload()
    open_room(page)
    page.evaluate(show)
    expect(page.locator("#ctx-bar")).to_be_hidden()                                # 記住了
    # 停在最底時展開：訊息區上方內距變大，要跟著補捲回最底，最新那則不能被推出畫面
    page.evaluate("for (let i = 0; i < 30; i++) "
                  "msgsEl.insertAdjacentHTML('beforeend', '<div class=\"bubble\">填充<br>填充<br>填充</div>')")
    page.evaluate("msgsEl.scrollTop = msgsEl.scrollHeight")
    page.wait_for_function("stickBottom && msgsEl.scrollHeight - msgsEl.scrollTop - msgsEl.clientHeight < 2")
    page.locator("#info-toggle").click(force=True)
    assert page.evaluate("msgsEl.scrollHeight - msgsEl.scrollTop - msgsEl.clientHeight") < 2
    expect(page.locator("#ctx-bar")).to_be_visible()
    expect(page.locator("#bg-chip")).to_be_visible()
    page.evaluate("() => { realCtx(null); document.querySelector('#bg-chip').classList.add('hidden'); }")
    expect(page.locator("#info-toggle")).to_be_hidden()                            # 沒東西可收就沒有把手


def _backdrop_rows(page):
    """只看背景（把畫面與提示藏起來）截一張 CSS 像素的圖，回傳 (取某一列像素的函式, 圖高)。"""
    import io

    from PIL import Image
    # transition 要一起關：.screen 的 visibility 有轉場，不關的話截圖當下畫面還在（浮動元件的陰影會壓到邊緣那幾列）
    page.add_style_tag(content=".screen, .toast { visibility: hidden !important; transition: none !important; }")
    img = Image.open(io.BytesIO(page.screenshot(scale="css"))).convert("RGB")
    return (lambda y: {img.getpixel((x, y)) for x in range(0, img.width, 3)}), img.height


def _page_colour(page):
    return tuple(int(n) for n in re.findall(r"\d+", page.evaluate("getComputedStyle(document.body).backgroundColor"))[:3])


def test_backdrop_is_flat_page_colour_at_the_top_edge_so_the_status_bar_band_has_no_seam(page):
    """iPhone 主畫面 App 的狀態列那一帶是系統畫的平色（取頁面底色）：光暈在頁面最上緣要淡成同一個平色，交界才看不出來。"""
    page.evaluate("document.documentElement.style.setProperty('--safe-top', '47px')")
    for theme in ("dark", "light"):
        page.evaluate("t => { localStorage.setItem('cc-theme', t); applyTheme(); }", theme)
        row, height = _backdrop_rows(page)
        bg = _page_colour(page)
        for y in (0, 23, 46):
            assert row(y) == {bg}, (theme, y, row(y))             # 安全區整段都是平的底色
        assert len(row(height // 2)) > 8, theme                  # 往下光暈還在：不是整片被蓋掉
        assert len(row(height - 1)) > 1, theme                   # 版面鋪到螢幕底時，底緣的光暈不動


def test_short_home_screen_layout_fades_the_bottom_edge_and_stops_reserving_the_home_bar(page):
    """iPhone 主畫面 App 的版面比螢幕短一個狀態列高（WebKit 的老問題），最底下一條是系統填的底色：量到就掛 html.short，
    光暈在版面底緣淡成底色、底部不再替手勢橫條留白。版面有鋪滿、或不是主畫面 App，就不補償。"""
    fake = ("([app, gap]) => { Object.defineProperty(navigator, 'standalone', { configurable: true, get: () => app }); "
            "Object.defineProperty(screen, 'height', { configurable: true, get: () => innerHeight + gap }); fitLayout(); "
            "return [document.documentElement.classList.contains('short'), "
            "getComputedStyle(document.documentElement).getPropertyValue('--safe-bottom').trim()]; }")
    page.evaluate("document.documentElement.style.setProperty('--safe-top', '47px')")
    page.add_style_tag(content=":root { --safe-bottom: 34px; }")   # 手機上手勢橫條那一段的留白
    assert page.evaluate(fake, [True, 0]) == [False, "34px"]     # 主畫面 App、版面鋪滿
    assert page.evaluate(fake, [False, 47]) == [False, "34px"]   # 瀏覽器分頁（螢幕比視窗高是正常的）
    assert page.evaluate(fake, [True, 47]) == [True, "0px"]      # 主畫面 App、版面短一個狀態列高
    mask = page.evaluate("(() => { const c = getComputedStyle(document.querySelector('#pane-home')); "
                         "return c.maskImage || c.webkitMaskImage; })()")
    assert "calc(100% - 56px)" in mask, mask                     # 捲動內容在版面底緣前淡掉，不被硬切一刀
    row, height = _backdrop_rows(page)
    bg = _page_colour(page)
    assert row(height - 1) == {bg} and row(0) == {bg}, (row(height - 1), row(0))
    assert len(row(height // 2)) > 8
    page.locator("#btn-settings").evaluate("b => b.click()")
    line = re.compile(r"^版面 \d+×\d+ · 螢幕 \d+×\d+ · 安全區 上 47 下 \d+ · .*已補償 · 補到底：開$")   # 短版面時預設撐開
    expect(page.locator("#layout-line")).to_have_text(line)
    assert page.evaluate(fake, [True, 0]) == [False, "34px"]     # 版面恢復全高：補償自動關掉
    assert page.evaluate(fake, [True, 300]) == [False, "34px"]   # iPad 分割畫面：視窗比螢幕矮很多是正常的
    assert page.evaluate(fake, [True, 47]) == [True, "0px"]
    page.set_viewport_size({"width": 844, "height": 390})        # 轉橫：靠瀏覽器自己發的 resize 重算
    page.wait_for_function("!document.documentElement.classList.contains('short')", timeout=3000)
    assert page.evaluate("getComputedStyle(document.documentElement).getPropertyValue('--safe-bottom').trim()") == "34px"
    page.evaluate("document.documentElement.style.setProperty('--safe-top', '0px')")
    page.set_viewport_size({"width": 390, "height": 844})
    for gap in (0, 59):                                           # 頂端安全區是 0（狀態列不透明、Android PWA）：不補償
        assert page.evaluate(fake, [True, gap]) == [False, "34px"], gap


def test_docview_top_edge_is_flat_and_body_fades_early_on_short_layout(page, server):
    """檔案檢視層自己畫背景：頂端安全區一樣是平的底色；短版面時內容一樣在底緣前提早淡掉。"""
    page.evaluate("document.documentElement.style.setProperty('--safe-top', '47px')")
    open_room(page)
    page.locator("#messages a.file-link", has_text="note.txt").click()
    expect(page.locator(".docview")).to_be_visible()
    page.add_style_tag(content=".dv-bar, .dv-body { visibility: hidden !important; }")
    row, height = _backdrop_rows(page)
    bg = _page_colour(page)
    for y in (0, 23, 46):
        assert row(y) == {bg}, (y, row(y))
    assert len(row(height // 2)) > 8                                 # 往下光暈還在
    page.evaluate("() => { Object.defineProperty(navigator, 'standalone', { configurable: true, get: () => true }); "
                  "Object.defineProperty(screen, 'height', { configurable: true, get: () => innerHeight + 47 }); fitLayout(); }")
    mask = page.evaluate("(() => { const c = getComputedStyle(document.querySelector('.dv-body')); "
                         "return c.maskImage || c.webkitMaskImage; })()")
    assert "calc(100% - 56px)" in mask, mask
    row, height = _backdrop_rows(page)
    assert row(height - 1) == {bg}, row(height - 1)                 # 短版面：檢視層的光暈也在版面底緣淡成底色


PHONE_INIT = """(() => {
  Object.defineProperty(navigator, 'standalone', { configurable: true, get: () => true });
  Object.defineProperty(screen, 'height', { configurable: true, get: () => innerHeight + 47 });
  const set = () => document.documentElement.style.setProperty('--safe-top', '47px');
  if (document.documentElement) set();
  else new MutationObserver((_, o) => { if (document.documentElement) { set(); o.disconnect(); } })
         .observe(document, { childList: true });
})()"""


def test_fill_to_bottom_is_applied_on_load_and_old_trial_off_is_ignored(page):
    """主畫面 App 短版面：一載入就撐（iOS 要看到 <html> 變高才會放大版面），不靠手動量；
    試驗期（預設關）存下的 cc-grow="0" 不算主動關掉；新的關掉（cc-fill="0"）載入當下就不撐。"""
    page.add_init_script(PHONE_INIT)
    # DOMContentLoaded：app.js（body 最後的同步 script）跑完、load／pageshow 之前，那時就要撐開了
    page.add_init_script("document.addEventListener('DOMContentLoaded', () => "
                         "{ window.grewEarly = document.documentElement.classList.contains('grow'); })")
    page.evaluate("localStorage.setItem('cc-grow', '0')")
    page.reload()
    assert page.evaluate("window.grewEarly") is True
    st = page.evaluate("[document.documentElement.classList.contains('grow'), "
                       "document.documentElement.classList.contains('short'), "
                       "document.documentElement.offsetHeight, screen.height, localStorage.getItem('cc-grow')]")
    assert st[0] and st[1] and st[2] == st[3] and st[4] is None, st
    page.evaluate("localStorage.setItem('cc-fill', '0')")
    page.reload()
    assert page.evaluate("[document.documentElement.classList.contains('grow'), "
                         "document.documentElement.classList.contains('short')]") == [False, True]


def test_theme_is_set_before_first_paint_and_fill_to_bottom_is_on_by_default(page):
    """深淺色在 app.js 載入前就定好（系統色帶在啟動當下取頁面底色）；「補到螢幕最底」在 iPhone 主畫面 App 預設開：
    <html> 撐到剛好螢幕高（真機實測這樣 iOS 會把版面放大到整個螢幕），分割畫面、橫向、瀏覽器分頁不撐；
    設定面板可以關，關掉記得住。"""
    page.route("**/static/app.js*", lambda r: r.abort())
    same = ("(() => { const m = document.querySelector('meta[name=theme-color]').content; "
            "const d = document.createElement('div'); d.style.color = m; document.body.append(d); "
            "const r = [getComputedStyle(d).color, getComputedStyle(document.body).backgroundColor]; d.remove(); "
            "return [document.documentElement.dataset.theme, r[0] === r[1], typeof applyTheme]; })()")
    cases = (("light", "light", "dark"), ("dark", "dark", "light"), (None, "dark", "dark"), (None, "light", "light"))
    for stored, want, scheme in cases:   # 存的主題蓋過系統設定；沒存（auto）跟著系統
        page.emulate_media(color_scheme=scheme)
        page.evaluate("t => t ? localStorage.setItem('cc-theme', t) : localStorage.removeItem('cc-theme')", stored)
        page.reload()
        assert page.evaluate(same) == [want, True, "undefined"], (stored, scheme)   # app.js 沒載入，是 <head> 那段先定好的
    page.unroute("**/static/app.js*")
    page.reload()
    grown = "document.documentElement.classList.contains('grow')"
    phone = ("gap => { document.documentElement.style.setProperty('--safe-top', '47px'); "
             "Object.defineProperty(navigator, 'standalone', { configurable: true, get: () => true }); "
             "Object.defineProperty(screen, 'height', { configurable: true, get: () => innerHeight + gap }); }")
    page.locator("#btn-settings").evaluate("b => b.click()")
    expect(page.locator("#grow-opt")).to_be_hidden()             # 瀏覽器分頁：用不上，不出現這個選項
    assert page.evaluate(grown) is False                         # 預設開，但不是主畫面 App 就不撐
    expect(page.locator("#layout-line")).not_to_contain_text("補到底")         # 量測行印的是實際有沒有撐
    page.locator("[data-close='sheet-settings']").evaluate("b => b.click()")
    page.evaluate("() => { document.documentElement.style.setProperty('--safe-top', '47px'); "
                  "Object.defineProperty(screen, 'height', { configurable: true, get: () => innerHeight + 47 }); fitLayout(); }")
    assert page.evaluate(grown) is False                         # 數字跟手機一樣，但是瀏覽器分頁：不撐
    page.evaluate(phone, 300)
    page.evaluate("fitLayout()")
    assert page.evaluate(grown) is False                         # iPad 分割畫面：不撐
    page.locator("#btn-settings").evaluate("b => b.click()")
    expect(page.locator("#grow-opt")).to_be_hidden()             # 用不上，不出現
    page.locator("[data-close='sheet-settings']").evaluate("b => b.click()")
    for gap, want in ((50, False), (49, True)):                  # 上限釘在 top + 2
        page.evaluate(phone, gap)
        page.evaluate("fitLayout()")
        assert page.evaluate(grown) is want, gap
    page.evaluate(phone, 300)
    page.evaluate("fitLayout()")                                 # 回到沒補償的狀態，下面驗「沒收到 resize」那一段
    page.evaluate(phone, 47)
    page.locator("#btn-settings").evaluate("b => b.click()")
    expect(page.locator("#grow-opt")).to_be_visible()
    expect(page.locator("#layout-line")).to_contain_text("量到短版面但未補償")   # 沒收到 resize：先印出不一致
    expect(page.locator("#layout-line")).not_to_contain_text("已補償")         # 印的是 <html> 實際狀態，不是重量的結果
    assert page.evaluate("document.documentElement.classList.contains('short')")   # 再校正
    assert page.evaluate(grown) is True                          # 預設就撐到螢幕高
    expect(page.locator("#chk-grow")).to_be_checked()
    assert page.evaluate("document.documentElement.offsetHeight") == page.evaluate("screen.height")   # 剛好螢幕高，不多不少
    page.evaluate(phone, 0)
    page.evaluate("fitLayout()")
    assert page.evaluate(grown) is True                          # 撐開之後（版面＝螢幕高）還是掛著，不會來回跳
    assert page.evaluate("document.documentElement.offsetHeight") == page.evaluate("innerHeight")   # 版面已滿：等於沒寫
    page.evaluate("document.documentElement.classList.add('short'); dispatchEvent(new PageTransitionEvent('pageshow'))")
    assert not page.evaluate("document.documentElement.classList.contains('short')")   # 放大時的 resize 被吞：回前景補量
    page.set_viewport_size({"width": 844, "height": 390})        # 轉橫：不撐（screen.height 是直向的值）
    page.wait_for_function("!document.documentElement.classList.contains('grow')", timeout=3000)
    page.set_viewport_size({"width": 390, "height": 844})
    page.locator("[data-close='sheet-settings']").evaluate("b => b.click()")
    page.evaluate(phone, 0)
    page.evaluate("fitLayout()")                                 # 已撐開以後才打開設定
    page.locator("#btn-settings").evaluate("b => b.click()")
    expect(page.locator("#grow-opt")).to_be_visible()            # 看得到，才關得掉
    expect(page.locator("#chk-grow")).to_be_checked()
    page.locator("#chk-grow").uncheck()
    assert page.evaluate(grown) is False
    expect(page.locator("#grow-opt")).to_be_visible()            # 關掉的當下這一列還在，不會從手指底下消失
    expect(page.locator("#layout-line")).not_to_contain_text("補到底：開")
    page.reload()
    page.evaluate(phone, 47)
    page.evaluate("fitLayout()")
    assert page.evaluate(grown) is False                         # 關掉記得住
    page.locator("#btn-settings").evaluate("b => b.click()")
    page.locator("#chk-grow").check()
    assert page.evaluate(grown) is True
    expect(page.locator("#layout-line")).to_contain_text("補到底：開")


# ---------- 問題卡 ----------

def test_pending_question_card_shows_on_room_open_and_answers(page, server):
    """桌面對話早就在等的 AskUserQuestion：清單要有提示，開房間就要看到卡（不靠即時連線），點選項要送回伺服器。"""
    r = httpx.post(server.url + "/api/perm", json={
        "session_id": SID, "tool_name": "AskUserQuestion", "event": "PermissionRequest",
        "tool_input": {"questions": [{"question": QUESTION, "header": "推送",
                                      "options": [{"label": "推", "description": "現在就推上去"},
                                                  {"label": "先不要", "description": "再等等"}]}]},
    }, timeout=10)
    perm_id = r.json()["perm_id"]
    page.reload()
    expect(page.locator("#perm-banner")).to_contain_text("在等你回答問題")
    expect(page.locator(".room .tag.perm")).to_contain_text("等你回答")

    open_room(page)
    card = page.locator(".ask-card.perm-card[data-perm-id='%s']" % perm_id)
    expect(card).to_be_visible()
    expect(card.locator(".ask-head")).to_contain_text("桌面的對話想問你")
    expect(card.locator(".ask-question")).to_have_text(QUESTION)
    expect(card.locator(".ask-opt")).to_have_count(2)
    expect(card.locator(".ask-opt b").first).to_have_text("推")

    card.locator(".ask-opt").first.click()
    expect(card).to_have_class(re.compile(r"done"))
    expect(card.locator(".ask-note")).to_have_text("已回答")
    for _ in range(40):
        if P.PERMS[perm_id]["answer"] is not None:
            break
        time.sleep(0.05)
    p = P.PERMS[perm_id]
    assert p["answer"] == "allow" and p["by"] == "phone" and p["answers"] == {QUESTION: "推"}


def test_pending_question_card_shows_when_room_has_live_run(page, server):
    """10-06 真正的情境：這房間有一條手機端起的即時連線（例如背景重連），卡片是在連線期間送出的。
    開房間時事件流從 n_events 之後接，早先的 ask 事件不會重播——卡片得靠 /api/history 的 pending 補回來，不然只看到轉圈圈。"""
    run = Run("ui-live-run", SLUG, SID, "C:\\work\\uiproj")
    RUNS[run.id] = run
    BY_SESSION[SID] = run.id
    try:
        r = httpx.post(server.url + "/api/perm", json={
            "session_id": SID, "tool_name": "AskUserQuestion", "event": "PermissionRequest",
            "tool_input": {"questions": [{"question": QUESTION, "options": [{"label": "推"}, {"label": "先不要"}]}]},
        }, timeout=10)
        perm_id = r.json()["perm_id"]
        assert len(run.events) == 1 and run.events[0]["kind"] == "perm"   # 卡片已經塞進事件流，接上去時不會再來一次
        h = httpx.get(server.url + "/api/history/%s/%s" % (SLUG, SID), timeout=10).json()
        assert h["run"] == {"run_id": run.id, "n_events": 1, "peer": False}
        page.reload()
        open_room(page)
        card = page.locator(".ask-card.perm-card[data-perm-id='%s']" % perm_id)
        expect(card).to_be_visible()
        expect(card.locator(".ask-opt")).to_have_count(2)
    finally:
        RUNS.pop(run.id, None)
        BY_SESSION.pop(SID, None)


# ---------- 底部面板往下滑關閉 ----------

def open_settings(page):
    page.locator("#btn-settings").click()
    mask = page.locator("#sheet-settings")
    expect(mask).not_to_have_class(re.compile(r"hidden"))
    # 設定面板比 iPhone 螢幕高，才測得到「捲到一半不該關」那條
    assert page.evaluate("(() => { const s = document.querySelector('#sheet-settings .sheet');"
                         " return s.scrollHeight > s.clientHeight + 50; })()")
    return mask


def sheet_point(page, dy=0):
    """面板標題的中心點；標題在面板最頂，起手在這裡保證 scrollTop 是 0 那層的語意"""
    box = page.locator("#sheet-settings .sheet-title").bounding_box()
    return (box["x"] + box["width"] / 2, box["y"] + box["height"] / 2 + dy)


def test_settings_sheet_closes_on_pull_down(page):
    mask = open_settings(page)
    x, y = sheet_point(page)
    seen = touch_swipe(page, [(x, y), (x, y + 30), (x, y + 90), (x, y + 160), (x, y + 230)],
                       probe="document.querySelector('#sheet-settings .sheet').style.transform")
    assert any(t.startswith("translateY(") for t in seen), "面板沒跟手：%s" % seen
    expect(mask).to_have_class(re.compile(r"hidden"))


def test_settings_sheet_snaps_back_when_pull_is_short(page):
    mask = open_settings(page)
    x, y = sheet_point(page)
    touch_swipe(page, [(x, y), (x, y + 20), (x, y + 40), (x, y + 60)], step_ms=150)   # 又短又慢
    expect(mask).not_to_have_class(re.compile(r"hidden"))
    assert page.evaluate("document.querySelector('#sheet-settings .sheet').style.transform") == ""   # 彈回原位


def test_changes_line_opens_drawer_then_diff_view(page):
    """第二階段：卡片上的成果一行 → 抽屜（檔案、測試） → 點檔案開整份差異（逐行上色），關掉後抽屜還在。"""
    page.locator("#proj-select").select_option("uiproj")
    page.locator("#home-tabs button[data-v='done']").click()
    card = page.locator(".hcard").first
    line = card.locator(".hc-changes")
    expect(line).to_contain_text("1 個檔")
    expect(line).to_contain_text("✓ 4 過")
    line.click()
    sheet = page.locator("#sheet-changes")
    expect(sheet).not_to_have_class(re.compile(r"hidden"))
    expect(page.locator("#screen-chat")).to_have_class(re.compile(r"hidden-right"))   # 點成果行不是進房間
    rows = page.locator("#chg-body .chg-row")
    expect(rows.first).to_contain_text("note.txt")
    expect(rows.first).to_contain_text("不在 git 裡")        # 測試專案的 cwd 不是 repo，就老實說
    expect(page.locator("#chg-body")).to_contain_text("✓ 4 過")
    rows.first.click()
    expect(page.locator(".docview")).not_to_have_class(re.compile(r"hidden"))
    expect(page.locator(".dv-title")).to_have_text("note.txt")
    expect(page.locator(".dv-diff .d-add").first).to_have_text(re.compile(r"\+b"))
    page.locator(".dv-close").click()
    expect(page.locator(".docview")).to_have_class(re.compile(r"hidden"))
    expect(sheet).not_to_have_class(re.compile(r"hidden"))   # 關差異回到抽屜，不是整個收掉
    page.locator("#sheet-changes .sheet-cancel").click()
    expect(sheet).to_have_class(re.compile(r"hidden"))


def test_settings_sheet_scrolled_down_keeps_scrolling_instead_of_closing(page):
    mask = open_settings(page)
    page.evaluate("document.querySelector('#sheet-settings .sheet').scrollTop = 200")
    assert page.evaluate("document.querySelector('#sheet-settings .sheet').scrollTop") > 0
    box = page.locator("#sheet-settings .sheet").bounding_box()
    x, y = box["x"] + box["width"] / 2, box["y"] + 60
    seen = touch_swipe(page, [(x, y), (x, y + 30), (x, y + 90), (x, y + 160), (x, y + 230)],
                       probe="document.querySelector('#sheet-settings .sheet').style.transform")
    assert not any(t.startswith("translateY(") for t in seen), "捲到一半往下滑不該被當成關閉：%s" % seen
    expect(mask).not_to_have_class(re.compile(r"hidden"))


QUOTA_ERR = ("You've hit your monthly spend limit · raise it at claude.ai/settings/usage · "
             "your session limit resets 12am (Asia/Taipei)")   # 10 月真實出現過的原文


def test_quota_error_offers_codex_takeover_with_recent_messages(page, server):
    """Claude 額度用完：那句回覆下面長出「改用 Codex 接著做」，按下去在同一個專案開 Codex 新對話，
    帶最後幾則訊息、完整紀錄路徑、恢復時間；額度錯誤本身不帶過去。送出攔下來不真的跑 codex。"""
    sent = []

    def fake_send(route):
        sent.append(route.request.post_data_json)
        route.fulfill(json={"run_id": "fake%d" % len(sent)})

    def history_with_quota(route):
        # 紀錄檔裡那句額度錯誤（-p 也會寫成一句 isApiErrorMessage 的回覆）：交給 Codex 時要濾掉
        data = route.fetch().json()
        data["items"].append({"role": "assistant", "kind": "text", "text": QUOTA_ERR})
        route.fulfill(json=data)

    page.route("**/api/send", fake_send)
    page.route("**/api/run/fake*/events*", lambda route: route.fulfill(
        status=200, headers={"Content-Type": "text/event-stream"}, body=""))
    page.route("**/api/history/**limit=60*", history_with_quota)
    open_room(page)
    old_title = page.locator("#chat-title").text_content()
    page.evaluate("t => msgsEl.appendChild(renderItem({role: 'assistant', kind: 'text', text: t}))", QUOTA_ERR)
    box = page.locator("#messages .quota-go")
    expect(box).to_have_count(1)
    expect(box.locator(".quota-note")).to_contain_text("12am (Asia/Taipei) 恢復")
    # 結束事件也帶同一個錯誤：畫面上已經有按鈕就不再補第二個
    page.evaluate("t => finishRun({ok: false, error: t})", QUOTA_ERR)
    expect(page.locator("#messages .quota-go")).to_have_count(1)

    box.locator(".quota-cta").click()
    # 先抓紀錄才開新房：舊房本來就有使用者泡泡，要等的是 Codex 新房裡送出的那句
    page.wait_for_function("current && current.engine === 'codex' && "
                           "document.querySelectorAll('#messages .msg.user').length >= 1")
    expect(page.locator("#chat-title")).to_have_text(old_title)
    assert len(sent) == 1
    body = sent[0]
    assert body["engine"] == "codex" and "sid" not in body
    assert body["project"] == "C:\\work\\uiproj"
    text = body["text"]
    assert text.startswith("【Claude 額度用完・改由 Codex 接手】") and "12am (Asia/Taipei) 恢復" in text
    assert "[本人] 手機介面測試" in text and "最後一句" in text   # 歷史裡第一句與最後一句都帶到
    assert SID + ".jsonl" in text and "hit your" not in text


FINISH_AND_COUNT = ("t => { finishRun({ok: false, error: t}); "
                    "return document.querySelectorAll('#messages .quota-go').length; }")


def test_quota_button_only_for_claude_rooms(page):
    open_room(page)
    page.evaluate("current.engine = 'codex'")
    # 當下就數：finishRun 0.4 秒後會重載紀錄把畫面清掉，用 expect 等「變成 0」會空過
    n = page.evaluate(FINISH_AND_COUNT, QUOTA_ERR)
    assert n == 0
    page.evaluate("current.engine = 'claude'")
    n = page.evaluate(FINISH_AND_COUNT, QUOTA_ERR)
    assert n == 1


# ---------- 切房不帶東西過去（A 房送出後切到 B 房，A 的指令不能跟著跑到 B） ----------
def test_send_in_flight_then_switch_room_does_not_attach_run_to_new_room(page):
    """送出要等伺服器回（Tailscale 常要好幾秒）；這段時間切到別房，回來的 run 不能接進新房的畫面。"""
    held = []
    page.route("**/api/send", lambda route: held.append(route))
    page.route("**/api/run/fake*/events*", lambda route: route.fulfill(
        status=200, headers={"Content-Type": "text/event-stream"}, body=""))
    open_room(page)
    page.locator("#input").fill("A 房的指令")
    page.locator("#btn-send").click()
    page.wait_for_function("document.querySelectorAll('#messages .msg.user').length >= 1")
    # 切到 B 房（新聊天室），A 的送出還卡在半路
    page.evaluate("openRoom({slug: null, sid: null, engine: 'claude', title: 'B 房', project: current.project, "
                  "project_name: current.project_name})")
    expect(page.locator("#chat-title")).to_have_text("B 房")
    for _ in range(50):
        if held:
            break
        page.wait_for_timeout(50)
    held[0].fulfill(json={"run_id": "fakeA"})
    page.wait_for_timeout(400)
    assert page.evaluate("activeRun") is None
    assert page.evaluate("document.querySelectorAll('#messages .msg.user').length") == 0
    expect(page.locator("#btn-send")).to_be_visible()


def test_draft_and_attachments_stay_with_their_room(page):
    open_room(page)
    page.locator("#input").fill("A 房打到一半")
    page.evaluate("attachments = [{path: 'C:/x/a.png', name: 'a.png', url: '/static/icon-192.png'}]; renderAttachStrip()")
    page.evaluate("openRoom({slug: null, sid: null, engine: 'claude', title: 'B 房', project: current.project, "
                  "project_name: current.project_name})")
    assert page.locator("#input").input_value() == ""
    assert page.evaluate("attachments.length") == 0
    page.locator("#input").fill("B 房的字")
    page.evaluate("history.back()")   # 回清單，再開 A 房
    page.wait_for_function("current === null")
    open_room(page)
    assert page.locator("#input").input_value() == "A 房打到一半"
    assert page.evaluate("attachments.length") == 1


def test_send_discards_pending_dictation(page):
    """語音辨識 stop() 後還會補一次結果，把剛送出的整段字填回輸入框；送出要直接丟掉。"""
    page.route("**/api/send", lambda route: route.fulfill(json={"run_id": "fakeV"}))
    page.route("**/api/run/fake*/events*", lambda route: route.fulfill(
        status=200, headers={"Content-Type": "text/event-stream"}, body=""))
    open_room(page)
    page.evaluate("window.fakeRec = {onresult: () => { inputEl.value = '剛送出的字'; }, aborted: false, "
                  "abort() { this.aborted = true; }, stop() {}}; rec = window.fakeRec")
    page.locator("#input").fill("剛送出的字")
    page.locator("#btn-send").click()
    page.wait_for_function("document.querySelectorAll('#messages .msg.user').length >= 1")
    assert page.evaluate("fakeRec.aborted && fakeRec.onresult === null && rec === null")
    assert page.locator("#input").input_value() == ""


# ---------- 一次清完、一鍵交接 ----------

def wait_answer(perm_id):
    for _ in range(40):
        if P.PERMS[perm_id]["answer"] is not None:
            break
        time.sleep(0.05)
    return P.PERMS[perm_id]


def test_inbox_lists_every_waiting_card_and_answers_in_place(page, server):
    """待處理頂端「N 張卡在等你回答」→ 抽屜裡每張卡標明來自哪個對話，就地作答，伺服器收到的跟在對話頁按的一樣。"""
    ask = httpx.post(server.url + "/api/perm", json={
        "session_id": SID, "tool_name": "AskUserQuestion", "event": "PermissionRequest",
        "tool_input": {"questions": [{"question": QUESTION, "options": [{"label": "推"}, {"label": "先不要"}]}]},
    }, timeout=10).json()["perm_id"]
    bash = httpx.post(server.url + "/api/perm", json={
        "session_id": SID, "tool_name": "Bash", "event": "PermissionRequest",
        "tool_input": {"command": "git push origin main"},
    }, timeout=10).json()["perm_id"]
    page.reload()
    page.locator("#home-tabs button[data-v='todo']").click()
    bar = page.locator(".inbox-bar")
    expect(bar).to_have_text("2 張卡在等你回答 · 一次清完 ›")
    bar.click()
    sheet = page.locator("#sheet-inbox")
    expect(sheet).not_to_have_class(re.compile(r"hidden"))
    expect(page.locator("#inbox-title")).to_have_text("等你回答（2）")
    expect(page.locator("#inbox-body .inbox-from")).to_have_count(2)
    expect(page.locator("#inbox-body .inbox-from").first).to_contain_text("uiproj")
    expect(page.locator("#screen-chat")).to_have_class(re.compile(r"hidden-right"))   # 沒進任何房間

    page.clock.install()   # 作答後清單是 setTimeout(800) 才重抓：假時鐘快轉
    qcard = page.locator("#inbox-body .perm-card[data-perm-id='%s']" % ask)
    qcard.locator(".ask-opt").nth(1).click()
    expect(qcard).to_have_class(re.compile(r"done"))
    bcard = page.locator("#inbox-body .perm-card[data-perm-id='%s']" % bash)
    expect(bcard.locator(".ask-question, .perm-preview").first).to_contain_text("git push")
    bcard.locator(".perm-deny").click()
    expect(bcard.locator(".ask-note")).to_have_text("已拒絕")
    assert wait_answer(ask)["answers"] == {QUESTION: "先不要"}
    p = wait_answer(bash)
    assert p["answer"] == "deny" and p["by"] == "phone"
    page.locator("#sheet-inbox .sheet-cancel").click()
    page.clock.run_for(800)
    expect(page.locator(".inbox-bar")).to_have_count(0)   # 答完刷新，條就收掉


def test_inbox_bar_absent_when_nothing_waits(page):
    page.locator("#home-tabs button[data-v='todo']").click()
    expect(page.locator(".inbox-bar")).to_have_count(0)


def test_relay_sends_handoff_prompt_then_resume_opens_new_room(page):
    """一鍵交接：面板按鈕把交接指令送進這個對話；回覆最後一行有 HANDOFF_PATH 時長出「在新對話接手」，
    按下去在同一個專案開新對話、帶交接檔路徑。送出攔下來不真的跑 claude。"""
    sent = []

    def fake_send(route):
        sent.append(route.request.post_data_json)
        route.fulfill(json={"run_id": "fake%d" % len(sent)})

    page.route("**/api/send", fake_send)
    page.route("**/api/run/fake*/events*", lambda route: route.fulfill(
        status=200, headers={"Content-Type": "text/event-stream"}, body=""))
    open_room(page)
    old_title = page.locator("#chat-title").text_content()
    page.locator("#btn-room").click()
    page.locator("#btn-relay").click()
    expect(page.locator("#sheet-room")).to_have_class(re.compile(r"hidden"))
    page.wait_for_function("document.querySelectorAll('#messages .msg.user').length >= 1")
    assert len(sent) == 1
    assert sent[0]["sid"] == SID and sent[0]["text"].startswith("【手機一鍵交接】")
    assert "HANDOFF_PATH:" in sent[0]["text"]

    # 交接寫好的回覆：路徑包在反引號裡也要認得
    reply = "交接檔寫好了。\\nHANDOFF_PATH: `C:/work/uiproj/handoff.md`"
    page.evaluate("msgsEl.appendChild(renderItem({role: 'ai', text: '%s'}))" % reply)
    go = page.locator("#messages .relay-go")
    expect(go).to_have_count(1)
    go.click()
    expect(page.locator("#chat-title")).to_have_text(old_title)   # 交接後名字不變
    page.wait_for_function("document.querySelectorAll('#messages .msg.user').length >= 1")
    assert len(sent) == 2
    body = sent[1]
    assert "sid" not in body and body["project"] == "C:\\work\\uiproj" and body["name"] == old_title
    assert "讀 C:/work/uiproj/handoff.md 接手" in body["text"]


def test_relay_button_absent_on_normal_replies(page):
    open_room(page)
    expect(page.locator("#messages .relay-go")).to_have_count(0)
    expect(page.locator("#messages .quota-go")).to_have_count(0)


def test_desktop_child_sessions_sit_under_their_parent_in_both_lists(page, monkeypatch):
    """桌面 app 分出的子對話排在父對話正下方、縮排；卡片最上面一行寫「↳ 分支自「父」」，父對話標「分出 N 個」；
    父對話不在清單（封存）就照時間排、那一行只寫名字不能點。scan_rooms 換成假的五間房，不碰真的對話紀錄。"""
    from claude_chat import api as A
    now = time.time()
    base = dict(slug="C--work-ui", project_name="uiproj", preview="", running=True, busy=False, live=False,
                engine="claude", app=False, desktop=True, archived=False, child_kind="")
    fake = [dict(base, sid="s-new", title="最新的", last_epoch=now),
            dict(base, sid="s-kid", title="父 (fork)", last_epoch=now - 10, parent_sid="s-par", parent_title="父",
                 child_kind="fork", started_epoch=now - 600),
            dict(base, sid="s-mid", title="中間的", last_epoch=now - 20),
            dict(base, sid="s-par", title="父", last_epoch=now - 30),
            dict(base, sid="s-orphan", title="孤兒", last_epoch=now - 40, parent_sid="", parent_title="封存的父",
                 child_kind="side")]
    monkeypatch.setattr(A, "scan_rooms", lambda show_all=False: [dict(r) for r in fake])
    page.reload()
    page.locator("#home-tabs button[data-v='running']").click()
    expect(page.locator(".hcard .hc-title")).to_have_text(["最新的", "中間的", "父", "父 (fork)", "孤兒"])
    expect(page.locator(".hcard.child .hc-title")).to_have_text(["父 (fork)"])
    expect(page.locator(".hcard.child .fork-line")).to_have_text("↳ 分支自「父」")
    expect(page.locator(".hcard.child .hc-meta")).to_contain_text("開始")   # 分支一律標開始時間
    expect(page.locator(".hcard", has_text="孤兒").locator(".fork-line")).to_have_text("↳ 子任務自「封存的父」")
    expect(page.locator(".hcard", has_text="孤兒").locator(".fork-line.go")).to_have_count(0)
    expect(page.locator(".hcard").nth(2).locator(".tag.fork")).to_have_text("分出 1 個")
    page.locator("#bottom-nav [data-tab='all']").click()
    expect(page.locator(".room-title")).to_have_text(["最新的", "中間的", "父", "父 (fork)", "孤兒"])
    expect(page.locator(".room-wrap.child .room-title")).to_have_text(["父 (fork)"])
    expect(page.locator(".room-wrap.child .fork-line")).to_have_text("↳ 分支自「父」")


def test_fork_in_another_tab_says_where_its_parent_is_and_opens_it(page, monkeypatch):
    """手機上分支不明顯。分支在「執行中」、父對話在「已完成」：
    那一行要說父對話在哪個分頁，點那一行開父對話（不是開分支）。"""
    from claude_chat import api as A
    now = time.time()
    base = dict(slug="C--work-ui", project_name="uiproj", preview="", busy=False, live=False, engine="claude",
                app=False, desktop=True, archived=False, child_kind="")
    fake = [dict(base, sid="s-kid2", title="分出來的", last_epoch=now, running=True, parent_sid="s-old",
                 parent_title="老對話", child_kind="fork", started_epoch=now - 60),
            dict(base, sid="s-old", title="老對話", last_epoch=now - 2 * 86400, running=False)]
    monkeypatch.setattr(A, "scan_rooms", lambda show_all=False: [dict(r) for r in fake])
    page.reload()
    page.locator("#home-tabs button[data-v='running']").click()
    line = page.locator(".hcard .fork-line.go")
    expect(line).to_have_text("↳ 分支自「老對話」（在已完成）")
    line.click()
    expect(page.locator("#chat-title")).to_have_text("老對話")


def test_same_name_cards_show_when_each_started(page, monkeypatch):
    """同專案同名（排程每天跑、同一句提示開的）要分得出來：撞名的卡標開始時間，不撞名的不標，免得每張都多一串字。"""
    from claude_chat import api as A
    now = time.time()
    base = dict(slug="C--work-ui", project_name="uiproj", preview="", running=True, busy=False, live=False,
                engine="claude", app=False, desktop=True, archived=False, child_kind="")
    fake = [dict(base, sid="s-a", title="每天整理信箱", last_epoch=now, started_epoch=now - 3600),
            dict(base, sid="s-b", title="每天整理信箱", last_epoch=now - 10, started_epoch=now - 90000),
            dict(base, sid="s-c", title="獨一無二", last_epoch=now - 20, started_epoch=now - 50)]
    monkeypatch.setattr(A, "scan_rooms", lambda show_all=False: [dict(r) for r in fake])
    page.reload()
    page.locator("#home-tabs button[data-v='running']").click()
    expect(page.locator(".hcard", has_text="每天整理信箱").locator(".hc-meta")).to_contain_text(["開始", "開始"])
    expect(page.locator(".hcard", has_text="獨一無二").locator(".hc-meta")).not_to_contain_text("開始")
    metas = page.locator(".hcard", has_text="每天整理信箱").locator(".hc-meta").all_inner_texts()
    assert metas[0] != metas[1]


def test_workbench_search_finds_by_name_and_content_across_tabs(page, monkeypatch):
    """工作台搜尋框：不分待處理／執行中／已完成，名字就地比對、對話內容問伺服器；每張卡標出在哪個分頁；清空回到原本的分頁。"""
    from claude_chat import api as A
    now = time.time()
    base = dict(slug="C--work-ui", project_name="uiproj", preview="", busy=False, live=False, engine="claude",
                app=False, desktop=True, archived=False, child_kind="")
    fake = [dict(base, sid="s-run", title="翻譯擴充功能", last_epoch=now, running=True),
            dict(base, sid="s-done", title="舊的翻譯工作", last_epoch=now - 2 * 86400, running=False),
            dict(base, sid="s-other", title="完全無關", last_epoch=now - 100, running=True)]
    monkeypatch.setattr(A, "scan_rooms", lambda show_all=False: [dict(r) for r in fake])
    monkeypatch.setattr(A, "search_rooms", lambda q, show_all=False: {"q": q, "rooms": [
        {"slug": "C--work-ui", "sid": "s-other", "title": "完全無關", "project_name": "uiproj", "engine": "claude",
         "ts": None, "hits": [{"role": "assistant", "snippet": "這段提到翻譯", "ts": None}]}] if "翻譯" in q else []})
    page.reload()
    page.clock.install()   # 內容搜尋是輸入後 setTimeout(400) 才問伺服器：假時鐘快轉
    box = page.locator("#home-search")
    box.fill("翻譯")
    page.clock.run_for(400)
    expect(page.locator(".hcard .hc-title")).to_have_text(["翻譯擴充功能", "完全無關", "舊的翻譯工作"])
    expect(page.locator(".hcard", has_text="舊的翻譯工作").locator(".tag.sec")).to_have_text("已完成")
    expect(page.locator(".hcard", has_text="完全無關").locator(".hc-body")).to_contain_text("找到：這段提到翻譯")
    expect(page.locator(".search-hint")).to_contain_text("3 個對話")
    box.fill("")
    page.locator("#home-search").dispatch_event("input")
    expect(page.locator(".hcard .tag.sec")).to_have_count(0)


# ---------- 網路不穩：慢、斷、失敗都不能把畫面弄錯或把東西弄丟 ----------

def sse(*events):
    """伺服器事件流的原文：每則帶 id: 序號（跟 api.py 的 run_events 一樣）"""
    import json
    return "".join("id: %d\ndata: %s\n\n" % (i, json.dumps(ev, ensure_ascii=False)) for i, ev in events)


def test_event_stream_reconnect_resumes_without_replaying(page):
    """事件流斷線重接要從下一則接：以前一律從 0 重播，每斷一次，這輪的回覆與授權卡就重複一份。"""
    starts, held = [], []
    evs = [{"role": "assistant", "kind": "text", "text": "斷線前那句"},
           {"kind": "perm", "perm_id": "pdup", "tool": "Bash", "detail": "ls"},
           {"role": "assistant", "kind": "text", "text": "重接後那句"}]

    def events(route):
        # 跟真的伺服器一樣照 start 重播；第一條送到第 2 則就斷，第二條送完第 3 則又斷，之後的連線掛著不再斷
        start = int(re.search(r"start=(\d+)", route.request.url).group(1))
        starts.append(str(start))
        if len(starts) > 2:
            held.append(route)
            return
        upto = 2 if len(starts) == 1 else 3
        route.fulfill(status=200, headers={"Content-Type": "text/event-stream"},
                      body=sse(*[(i, evs[i]) for i in range(start, upto)]))

    page.route("**/api/send", lambda route: route.fulfill(json={"run_id": "fakeR"}))
    page.route("**/api/run/fakeR/events*", events)
    page.route("**/api/status", lambda route: route.fulfill(
        json={"running": {SID: {"run_id": "fakeR", "n_events": 3, "peer": False}}, "observed": {}}))
    # 每次斷線後 retryRun 等 1.5 秒（setTimeout）才問 /api/status：假時鐘快轉同樣的頁面時間。
    # 開房前裝：開房時起的旁觀輪詢、背景任務輪詢也掛在假時鐘上，之後才清得掉（假 clearInterval 清不到裝之前的原生計時器）
    page.clock.install()
    open_room(page)
    page.locator("#input").fill("跑一下")
    page.locator("#btn-send").click()
    run_clock_until(page, lambda: len(starts) >= 3, 10000)   # 原本：等泡泡最多 5 秒＋等第三條連線最多 5 秒
    expect(page.locator("#messages .bubble", has_text="重接後那句")).to_have_count(1)
    expect(page.locator("#messages .bubble", has_text="斷線前那句")).to_have_count(1)
    expect(page.locator(".perm-card[data-perm-id='pdup']")).to_have_count(1)
    assert starts[:3] == ["0", "2", "3"]


def test_event_stream_drop_with_status_unreachable_keeps_retrying(page):
    """斷線後連 /api/status 也問不到（手機斷網幾秒）：不能直接收成「連線中斷」放棄，要顯示重連中、等網路回來接著看。"""
    starts, held, status_calls = [], [], []

    def events(route):
        starts.append(re.search(r"start=(\d+)", route.request.url).group(1))
        if len(starts) > 1:
            held.append(route)
            return
        route.fulfill(status=200, headers={"Content-Type": "text/event-stream"},
                      body=sse((0, {"role": "assistant", "kind": "text", "text": "斷線前那句"})))

    def status(route):
        status_calls.append(1)
        if len(status_calls) <= 2:
            route.abort("internetdisconnected")
        else:
            route.fulfill(json={"running": {SID: {"run_id": "fakeR", "n_events": 1, "peer": False}}, "observed": {}})

    page.route("**/api/send", lambda route: route.fulfill(json={"run_id": "fakeR"}))
    page.route("**/api/run/fakeR/events*", events)
    page.route("**/api/status", status)
    page.clock.install()   # 退避 1.5→3→6 秒都是 setTimeout：假時鐘快轉同樣的頁面時間，順序與間隔不變（開房前裝，理由同上）
    open_room(page)
    page.locator("#input").fill("跑一下")
    page.locator("#btn-send").click()
    run_clock_until(page, lambda: status_calls, 5000)   # 原本 expect 最多等 5 秒
    expect(page.locator("#chat-sub")).to_contain_text("連線中斷，重連中…")
    run_clock_until(page, lambda: len(starts) >= 2, 10000)   # 1.5 + 3 + 6 秒內會問到第三次；原本最多等 10 秒
    assert starts[:2] == ["0", "1"]
    expect(page.locator("#chat-sub")).to_contain_text("Claude 工作中")
    expect(page.locator("#messages .sys-note.err")).to_have_count(0)
    assert page.evaluate("!!activeRun && activeRun.id === 'fakeR'")


def test_slow_history_then_switch_room_does_not_show_old_room(page):
    """慢網路下進 A 房、紀錄還沒回來就換到 B 房：A 的紀錄晚到也不能蓋掉 B 房的畫面。"""
    held = []
    page.route("**/api/history/%s/%s" % (SLUG, SID), lambda route: held.append(route))
    page.route("**/api/history/*/fake-b-sid*", lambda route: route.fulfill(json={
        "items": [{"role": "user", "kind": "text", "text": "B 房的話"}], "more": False, "size": 0}))
    page.locator("#bottom-nav [data-tab='all']").click()
    page.locator(".room").first.click()
    for _ in range(50):
        if held:
            break
        page.wait_for_timeout(50)
    assert held, "A 房的紀錄請求沒發出去"
    expect(page.locator("#messages .sys-note.loading")).to_have_text("載入中…")
    page.evaluate("openRoom({slug: '%s', sid: 'fake-b-sid', engine: 'claude', title: 'B 房', "
                  "project: current.project, project_name: current.project_name})" % SLUG)
    expect(page.locator("#messages .bubble", has_text="B 房的話")).to_have_count(1)
    held[0].continue_()
    page.wait_for_timeout(600)
    expect(page.locator("#chat-title")).to_have_text("B 房")
    expect(page.locator("#messages .bubble", has_text="B 房的話")).to_have_count(1)
    expect(page.locator("#messages .bubble", has_text="最後一句")).to_have_count(0)


def test_perm_card_post_failure_unlocks_and_can_retry(page, server):
    """斷網時按「允許」：以前畫面先寫已允許、錯誤吞掉，伺服器沒收到，agent 一直等。沒送到就要能再按。"""
    perm_id = httpx.post(server.url + "/api/perm", json={
        "session_id": SID, "tool_name": "Bash", "event": "PermissionRequest",
        "tool_input": {"command": "git push origin main"},
    }, timeout=10).json()["perm_id"]
    page.reload()
    open_room(page)
    card = page.locator(".perm-card[data-perm-id='%s']" % perm_id)
    expect(card).to_be_visible()
    page.route("**/api/perm/*/answer", lambda route: route.fulfill(status=500, json={"detail": "壞了"}))
    card.locator(".perm-allow").click()
    expect(card.locator(".card-status")).to_contain_text("沒送到，再按一次")
    expect(card).not_to_have_class(re.compile(r"done"))
    expect(card.locator(".perm-allow")).to_be_enabled()
    assert P.PERMS[perm_id]["answer"] is None
    page.unroute("**/api/perm/*/answer")
    card.locator(".perm-allow").click()
    expect(card).to_have_class(re.compile(r"done"))
    expect(card.locator(".ask-note")).to_have_text("已允許")
    assert wait_answer(perm_id)["answer"] == "allow"


def test_send_failure_keeps_draft_and_resends_with_same_id(page):
    """送出失敗：打好的字放回輸入框、那句泡泡標成沒送出；再按一次沿用同一個 client_msg_id（伺服器其實收到了也不會跑兩次）。"""
    sent = []

    def send(route):
        sent.append(route.request.post_data_json)
        if len(sent) == 1:
            route.fulfill(status=500, json={"detail": "伺服器忙"})
        else:
            route.fulfill(json={"run_id": "fakeS"})

    page.route("**/api/send", send)
    page.route("**/api/run/fake*/events*", lambda route: route.fulfill(
        status=200, headers={"Content-Type": "text/event-stream"}, body=""))
    open_room(page)
    page.locator("#input").fill("這句會先失敗")
    page.locator("#btn-send").click()
    expect(page.locator("#messages .msg.user.failed")).to_have_count(1)
    expect(page.locator("#messages .msg.user.failed .msg-time")).to_contain_text("沒送出")
    assert page.locator("#input").input_value() == "這句會先失敗"
    page.locator("#btn-send").click()
    page.wait_for_function("document.querySelectorAll('#messages .msg.user').length >= 2")
    assert len(sent) == 2 and sent[0]["client_msg_id"] == sent[1]["client_msg_id"]
    assert page.locator("#input").input_value() == ""


def test_watch_poll_does_not_stack_while_previous_request_hangs(page):
    """旁觀輪詢每 2.5 秒一次：上一個還沒回來就跳過，不然慢網路下請求一路疊，回來時同一段訊息畫兩次。"""
    held = []
    page.route("**/api/tail/**", lambda route: held.append(route))
    page.clock.install()   # 開房前裝：startWatch 的 setInterval(2500) 才會掛在假時鐘上
    open_room(page)
    for _ in range(60):
        if held:
            break
        page.wait_for_timeout(50)
    assert held, "旁觀輪詢沒開始"
    page.clock.run_for(5600)   # 頁面時間過 5.6 秒：期間又到了兩次輪詢時間（2.5、5.0 秒），tick 照樣被叫兩次
    page.wait_for_timeout(600)   # 那兩次若真的發出請求，給它跟原本一樣（最後一次輪詢後 0.6 秒）的時間走到 route
    assert len(held) == 1, "上一個請求沒回來就又發了：%d 個" % len(held)


def _home_card(page):
    page.locator("#home-tabs button[data-v='done']").click()
    page.locator(".proj-pick-btn").click()
    card = page.locator(".hcard").first
    expect(card).to_be_visible()
    return card


def test_long_press_on_home_card_opens_actions_not_the_room(page):
    # iPhone 長按不送 contextmenu，卡片要自己計時（不然長按只跳出系統的「拷貝」）
    card = _home_card(page)
    assert card.evaluate("el => getComputedStyle(el).webkitUserSelect") == "none"
    card.dispatch_event("pointerdown", {"clientX": 100, "clientY": 300})
    expect(page.locator("#sheet-actions")).not_to_have_class(re.compile(r"hidden"), timeout=2000)
    card.dispatch_event("pointerup")
    card.dispatch_event("click")   # 手指放開補上的那一下不能把房間打開
    expect(page.locator("#screen-chat")).to_have_class(re.compile(r"hidden-right"))


def test_long_press_cancelled_by_scrolling_finger(page):
    card = _home_card(page)
    page.clock.install()
    card.dispatch_event("pointerdown", {"clientX": 100, "clientY": 300})
    card.dispatch_event("pointermove", {"clientX": 100, "clientY": 340})
    page.clock.run_for(800)   # 頁面時間過 0.8 秒（原本真等 0.8 秒）：沒被取消的話 550ms 的計時已觸發、選單已同步打開
    expect(page.locator("#sheet-actions")).to_have_class(re.compile(r"hidden"))


def _fixed_health(page, **over):
    """桌面 App 有沒有裝，/api/health 回的是這台機器的實況：攔下來改成固定值再重載，換一台機器跑結果也一樣。
    不能只在頁面上改 serverInfo：頁面一開就送出的 /api/health 晚回來會把它蓋掉。"""
    def handle(route):
        resp = route.fetch()
        route.fulfill(response=resp, json={**resp.json(), **over})
    page.route("**/api/health", handle)
    page.reload()
    page.wait_for_function("'desktop_app' in serverInfo")


def test_open_in_desktop_from_chat_header_and_from_list(page):
    calls = []
    page.route("**/api/room/*/*/desktop", lambda route: (calls.append(1), route.fulfill(json={"ok": True, "result": "switched"})))
    _fixed_health(page, desktop_app=True, desktop_sync="auto")
    # 清單長按選單：人不在對話裡，結果用浮動提示講
    card = _home_card(page)
    page.clock.install()
    card.dispatch_event("pointerdown", {"clientX": 100, "clientY": 300})
    page.clock.run_for(550)   # 長按的 550ms 計時快轉過去（click 照樣會等按鈕出現）
    page.locator("#btn-desktop").click()
    expect(page.locator(".toast")).to_have_text("桌面 App 已切到這個對話")
    # 對話裡右上角的螢幕圖示：結果寫進對話
    page.locator("#sheet-actions").evaluate("el => el.classList.add('hidden')")
    card.dispatch_event("pointerup")
    card.click()
    btn = page.locator("#btn-chat-desktop")
    expect(btn).to_be_visible()
    btn.click()
    expect(page.locator("#messages .sys-note").last).to_have_text("桌面 App 已切到這個對話")
    assert len(calls) == 2


def test_desktop_button_hidden_when_desktop_app_absent(page):
    _fixed_health(page, desktop_app=False, desktop_sync="auto")
    _home_card(page).click()
    expect(page.locator("#btn-chat-desktop")).to_be_hidden()


def test_rooms_touched_in_the_last_day_sit_in_todo_until_dismissed(page, monkeypatch):
    """待處理＝24 小時內動過的對話（不管最後一句像不像在等你）；卡片上有「沒事了」，按了就進已完成。"""
    from claude_chat import api as A
    now = time.time()
    base = dict(slug="C--work-ui", project_name="uiproj", preview="", running=False, busy=False, live=False,
                engine="claude", app=False, desktop=True, archived=False, child_kind="", last_role="ai")
    fake = [dict(base, sid="s-plain", title="剛跑完沒在問", last_epoch=now - 3600, last_tail="都改好了。"),
            dict(base, sid="s-ask", title="剛跑完在問", last_epoch=now - 7200, last_tail="都改好了。要推上去嗎？"),
            dict(base, sid="s-old", title="兩天前的", last_epoch=now - 2 * 86400, last_tail="要推上去嗎？")]
    monkeypatch.setattr(A, "scan_rooms", lambda show_all=False: [dict(r) for r in fake])
    page.reload()
    page.locator("#home-tabs button[data-v='todo']").click()
    expect(page.locator("#home-tabs button[data-v='todo'] i")).to_have_text("2")
    expect(page.locator("#home-tabs button[data-v='todo'] i")).not_to_have_class(re.compile(r"\bhot\b"))   # 沒有卡片在等：不亮
    expect(page.locator(".hcard .hc-title")).to_have_text(["剛跑完沒在問", "剛跑完在問"])   # 兩天前的問句不留
    plain = page.locator(".hcard", has_text="剛跑完沒在問")
    expect(plain.locator(".badge")).to_have_text("24 小時內")
    expect(plain.locator(".hc-cta")).to_have_count(0)
    expect(page.locator(".hcard", has_text="剛跑完在問").locator(".badge")).to_have_text("等你回話")
    plain.locator(".hc-ack").click()
    expect(page.locator(".hcard .hc-title")).to_have_text(["剛跑完在問"])
    expect(page.locator("#home-tabs button[data-v='todo'] i")).to_have_text("1")
    expect(page.locator("#screen-chat")).to_have_class(re.compile(r"hidden-right"))   # 按「沒事了」不會順便開房間
    page.locator("#home-tabs button[data-v='done']").click()
    page.locator(".proj-pick-btn").click()
    expect(page.locator(".hcard .hc-title")).to_have_text(["剛跑完沒在問", "兩天前的"])


# ---------- 送出按一次就要送出（注音輸入時，箭頭鈕每次都要按兩次） ----------

def _fake_send(page):
    sent = []

    def send(route):
        sent.append(route.request.post_data_json)
        route.fulfill(json={"run_id": "fakeO%d" % len(sent)})

    page.route("**/api/send", send)
    page.route("**/api/run/fake*/events*", lambda route: route.fulfill(
        status=200, headers={"Content-Type": "text/event-stream"}, body=""))
    return sent


def _wait_sent(page, sent, n=1):
    for _ in range(40):
        if len(sent) >= n:
            break
        page.wait_for_timeout(50)


def test_enter_on_phone_keyboard_is_newline_not_send(page):
    """手機鍵盤的 Enter 是換行（試過直送，想換行時會誤送）；鍵盤標籤也不能再寫「傳送」。"""
    sent = _fake_send(page)
    open_room(page)
    assert page.locator("#input").get_attribute("enterkeyhint") != "send"
    page.locator("#input").focus()
    page.keyboard.type("line1")
    page.keyboard.press("Enter")
    page.keyboard.type("line2")
    page.wait_for_timeout(300)
    assert sent == []
    assert page.locator("#input").input_value().splitlines() == ["line1", "line2"]


def test_tapping_send_keeps_keyboard_up_and_sends_in_one_tap(page):
    """點箭頭鈕：輸入框不能失焦。失焦＝iPhone 鍵盤收起、輸入列往下掉，注音選字中還會被拿去確認選字，第一下就這樣被吃掉。"""
    sent = _fake_send(page)
    open_room(page)
    page.locator("#input").focus()
    page.keyboard.type("one tap")
    box = page.locator("#btn-send").bounding_box()
    page.touchscreen.tap(box["x"] + box["width"] / 2, box["y"] + box["height"] / 2)
    _wait_sent(page, sent)
    assert [s["text"] for s in sent] == ["one tap"]
    assert page.evaluate("document.activeElement === inputEl")


def test_tapping_send_while_composing_sends_the_whole_word_once(page):
    """注音字還有底線（選字中）就點箭頭：一下送出整段，送完輸入框是空的，不會把選字又填回來。"""
    sent = _fake_send(page)
    open_room(page)
    page.locator("#input").focus()
    page.keyboard.type("hi ")
    cdp = page.context.new_cdp_session(page)
    cdp.send("Input.imeSetComposition", {"text": "你好", "selectionStart": 2, "selectionEnd": 2})
    box = page.locator("#btn-send").bounding_box()
    page.touchscreen.tap(box["x"] + box["width"] / 2, box["y"] + box["height"] / 2)
    _wait_sent(page, sent)
    page.wait_for_timeout(300)
    assert [s["text"] for s in sent] == ["hi 你好"]
    assert page.locator("#input").input_value() == ""
    cdp.detach()


# ---------- 房間面板：電腦上開著的對話，選了就直接換掉電腦那邊的模型／思考力度 ----------

def _peer_room(page, live=True, ready=True, answer=None, status=200, started=111, hold=None, before_open=None):
    """假裝這個對話在電腦上開著；回傳手機送出的 /api/peer-set 請求清單。
    hold＝{"settings": [], "set": []}：把對應的回應扣住（route 丟進清單），由測試自己放行。"""
    posts = []
    settings = {"live": live, "ready": ready, "started": started}

    def peer_settings(route):
        if hold is not None and "settings" in hold:
            hold["settings"].append(lambda: route.fulfill(json=settings))
        else:
            route.fulfill(json=settings)

    def peer_set(route):
        posts.append(route.request.post_data_json)
        if hold is not None and "set" in hold:
            hold["set"].append(lambda: route.fulfill(status=status, json=answer))
        else:
            route.fulfill(status=status, json=answer)

    page.route("**/api/peer-settings/*", peer_settings)
    page.route("**/api/peer-set", peer_set)
    open_room(page)
    if before_open:
        before_open()
    page.locator("#btn-room").click()
    expect(page.locator("#sheet-room")).to_be_visible()
    return posts


PEER_OK = {"ok": True, "pending": False,
           "results": [{"what": "model", "ok": True, "text": "Set model to `Opus 5.5` for this session only"}]}
ON = re.compile(r"\bon\b")


def test_room_sheet_switches_the_desktop_conversation_and_lights_the_choice_only_on_success(page):
    ok = {"ok": True, "pending": False,
          "results": [{"what": "model", "ok": True, "text": "Set model to `Opus 5.5` for this session only"}]}
    posts = _peer_room(page, answer=ok)
    note = page.locator("#room-note")
    expect(note).to_contain_text("在電腦上開著")
    page.locator("#seg-room-model [data-v='opus55']").click()
    expect(note).to_contain_text("換好了")
    expect(note).to_contain_text("Opus 5.5")
    assert posts == [{"sid": SID, "model": "opus55"}]
    expect(page.locator("#seg-room-model [data-v='opus55']")).to_have_class(re.compile(r"\bon\b"))
    assert page.evaluate("localStorage.getItem('cc-room-model:' + current.sid)") == "opus55"
    # 「預設」對電腦上的對話沒有意義：不送請求、原本的選擇不動
    page.locator("#seg-room-effort [data-v='default']").click()
    expect(note).to_contain_text("沒有「預設」")
    assert len(posts) == 1


def test_room_sheet_failed_switch_says_why_and_leaves_the_choice_alone(page):
    bad = {"ok": False, "pending": False, "results": [{"what": "model", "ok": False, "text": "Model 'x' not found"}]}
    posts = _peer_room(page, answer=bad)
    expect(page.locator("#room-note")).to_contain_text("在電腦上開著")
    page.locator("#seg-room-model [data-v='haiku']").click()
    expect(page.locator("#room-note")).to_contain_text("沒換成：Model 'x' not found")
    expect(page.locator("#room-note")).to_have_class(re.compile(r"\berr\b"))
    assert len(posts) == 1
    expect(page.locator("#seg-room-model [data-v='haiku']")).not_to_have_class(re.compile(r"\bon\b"))
    assert page.evaluate("localStorage.getItem('cc-room-model:' + current.sid)") is None


def test_room_sheet_server_refusal_shows_its_reason(page):
    posts = _peer_room(page, answer={"detail": "電腦那邊沒有回應，沒有換成。"}, status=504)
    expect(page.locator("#room-note")).to_contain_text("在電腦上開著")
    page.locator("#seg-room-effort [data-v='high']").click()
    expect(page.locator("#room-note")).to_contain_text("沒換成：電腦那邊沒有回應")
    assert posts == [{"sid": SID, "effort": "high"}]
    assert page.evaluate("localStorage.getItem('cc-room-effort:' + current.sid)") is None


def test_room_sheet_queued_switch_is_remembered_and_says_it_waits_for_the_turn(page):
    _peer_room(page, answer={"ok": True, "pending": True, "results": []})
    expect(page.locator("#room-note")).to_contain_text("在電腦上開著")
    page.locator("#seg-room-effort [data-v='max']").click()
    expect(page.locator("#room-note")).to_contain_text("正在忙")
    expect(page.locator("#seg-room-effort [data-v='max']")).to_have_class(re.compile(r"\bon\b"))


def test_room_sheet_for_a_conversation_opened_before_the_feature_explains_instead_of_sending(page):
    posts = _peer_room(page, ready=False)
    expect(page.locator("#room-note")).to_contain_text("在電腦上開著")
    page.locator("#seg-room-model [data-v='opus55']").click()
    expect(page.locator("#room-note")).to_contain_text("上線前打開的")
    assert posts == []
    assert page.evaluate("localStorage.getItem('cc-room-model:' + current.sid)") is None


def test_room_sheet_for_a_phone_only_conversation_still_stores_the_phone_preference(page):
    posts = _peer_room(page, live=False)
    page.locator("#seg-room-model [data-v='haiku']").click()
    expect(page.locator("#seg-room-model [data-v='haiku']")).to_have_class(re.compile(r"\bon\b"))
    assert page.evaluate("localStorage.getItem('cc-room-model:' + current.sid)") == "haiku"
    expect(page.locator("#room-note")).to_contain_text("全域選擇")
    assert posts == []


def test_room_sheet_tap_before_the_server_says_its_a_desktop_room_still_switches_the_desktop(page):
    """連線慢：還沒查完這個對話是不是在電腦上開著就點了——不能當成手機自己的偏好記下來、亮起來，然後什麼都沒換。"""
    hold = {"settings": []}
    posts = _peer_room(page, answer=PEER_OK, hold=hold)
    page.locator("#seg-room-model [data-v='opus55']").click()
    page.wait_for_timeout(200)
    assert posts == []
    assert page.evaluate("localStorage.getItem('cc-room-model:' + current.sid)") is None
    expect(page.locator("#seg-room-model [data-v='opus55']")).not_to_have_class(ON)
    hold["settings"][0]()
    expect(page.locator("#room-note")).to_contain_text("換好了")
    assert posts == [{"sid": SID, "model": "opus55"}]
    expect(page.locator("#seg-room-model [data-v='opus55']")).to_have_class(ON)


def test_room_sheet_does_not_light_the_phones_own_old_preference_for_a_desktop_room(page):
    """手機以前替這個聊天室選過 Haiku（那時電腦沒開）；現在電腦開著，手機看不到電腦用哪個——不能亮 Haiku 裝作知道。
    從手機換成功過的，要是同一個電腦行程才算；電腦重開過（啟動時間變了）就不亮。"""
    posts = _peer_room(page, answer=PEER_OK, started=111, before_open=lambda: page.evaluate(
        "localStorage.setItem('cc-room-model:' + current.sid, 'haiku');"
        "localStorage.setItem('cc-peer-effort:' + current.sid, JSON.stringify({v: 'high', started: 111}));"
        "localStorage.setItem('cc-peer-model:' + current.sid, JSON.stringify({v: 'sonnet', started: 99}))"))
    expect(page.locator("#room-note")).to_contain_text("在電腦上開著")
    expect(page.locator("#seg-room-model button.on")).to_have_count(0)
    expect(page.locator("#seg-room-effort [data-v='high']")).to_have_class(ON)
    expect(page.locator("#seg-room-effort button.on")).to_have_count(1)
    assert posts == []


def test_room_sheet_switch_that_lands_after_leaving_the_room_is_still_remembered(page):
    """請求還在路上人就離開這個聊天室：電腦那邊真的換了，回來要看得到（照 sid 記，不靠畫面還在不在）。"""
    hold = {"set": []}
    posts = _peer_room(page, answer=PEER_OK, hold=hold)
    expect(page.locator("#room-note")).to_contain_text("在電腦上開著")
    page.locator("#seg-room-model [data-v='opus55']").click()
    page.wait_for_function("() => true")
    for _ in range(40):
        if hold["set"]:
            break
        page.wait_for_timeout(50)
    page.evaluate("document.querySelector('#sheet-room').classList.add('hidden'); closeRoom()")
    hold["set"][0]()
    page.wait_for_function("localStorage.getItem('cc-peer-model:%s') !== null" % SID)
    assert json.loads(page.evaluate("localStorage.getItem('cc-peer-model:%s')" % SID)) == {"v": "opus55", "started": 111}
    assert len(posts) == 1


def test_room_sheet_ignores_taps_while_a_switch_is_still_on_its_way(page):
    """電腦那邊最多要等 20 秒；這段期間再點別顆不送第二個請求（兩個請求誰先回來不一定，亮的會跟電腦實際的不一致）。"""
    hold = {"set": []}
    posts = _peer_room(page, answer=PEER_OK, hold=hold)
    expect(page.locator("#room-note")).to_contain_text("在電腦上開著")
    page.locator("#seg-room-model [data-v='opus55']").click()
    expect(page.locator("#room-note")).to_contain_text("正在請電腦那邊換")
    page.locator("#seg-room-model [data-v='haiku']").click()
    page.locator("#seg-room-effort [data-v='high']").click()
    page.wait_for_timeout(200)
    assert posts == [{"sid": SID, "model": "opus55"}]
    hold["set"][0]()
    expect(page.locator("#room-note")).to_contain_text("換好了")
    page.locator("#seg-room-effort [data-v='high']").click()      # 回來之後又能點了
    for _ in range(40):
        if len(posts) == 2:
            break
        page.wait_for_timeout(50)
    assert posts[1] == {"sid": SID, "effort": "high"}
