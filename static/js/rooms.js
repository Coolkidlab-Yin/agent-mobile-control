/* claude-chat 前端 — rooms：聊天室清單：載入、專案篩選、全文搜尋、左滑／長按動作
   拆自 app.js；瀏覽器拿到的 /static/app.js 是伺服器把 static/js/ 依序接起來的（順序見 api.py 的 JS_PARTS）。 */
"use strict";

/* ---------- 聊天室清單 ---------- */
/* 桌面 session 在等授權的卡（hook 丟過來的），清單頂端提示 */
let pendingPerms = [];
function renderPermBanner() {
  let bar = $("#perm-banner");
  if (!pendingPerms.length) { if (bar) bar.remove(); return; }
  if (!bar) {
    bar = document.createElement("div");
    bar.id = "perm-banner";
    bar.className = "perm-banner";
    listEl.parentNode.insertBefore(bar, listEl);
  }
  // 2 張以上：數的是卡（同一個對話可能有好幾張、問題和授權混著），點了打開一次清完的抽屜，不是只進第一間
  if (pendingPerms.length > 1) {
    const allAsk = pendingPerms.every((x) => x.tool === "AskUserQuestion");
    bar.innerHTML = (allAsk ? icon("help") : icon("alert")) + pendingPerms.length + " 張卡在等你 · <span>點這裡去按</span>";
    // 不能直接掛 openInbox：點擊事件會被當成對話編號。allProj：這條數的是所有專案的卡，抽屜也要全列，
    // 不然首頁選了別的專案時這裡寫 2 張、點開卻是 0 張
    bar.onclick = () => openInbox(null, true);
    return;
  }
  const p = pendingPerms[0];
  const room = rooms.find((r) => (r.gen_sids || [r.sid]).includes(p.sid));
  const isAsk = p.tool === "AskUserQuestion";
  // 不只危險指令：電腦跳的任何確認框（改檔、讀網頁、外掛工具、核准計畫）都會在這裡等
  bar.innerHTML = (isAsk ? icon("help") : icon("alert")) + "「" + esc(room ? room.title : "某個對話") + "」" +
    (isAsk ? "在等你回答問題" : "在等你授權") + " <span>點這裡去按</span>";
  bar.onclick = () => { if (room) openRoom(room); };
}

/* 電腦上的 Claude 登入快過期／已過期（伺服器看憑證檔與通行證存檔日判斷），清單頂端提示怎麼修 */
function renderAuthBanner(msg) {
  let bar = $("#auth-banner");
  if (!msg) { if (bar) bar.remove(); return; }
  if (!bar) {
    bar = document.createElement("div");
    bar.id = "auth-banner";
    bar.className = "perm-banner auth-banner";
    $("#screen-list").insertBefore(bar, $("#pane-home"));   // 標題列下方：工作台與全部對話兩頁都看得到
  }
  bar.innerHTML = icon("alert") + esc(msg);
}

let homeLast = "";     // 上次 /api/home 的內容（去掉每次都變的 synced）：一模一樣就不重畫，左滑露出的按鈕、開著的下拉選單不被打斷
let homeLoading = 0;  // 進行中的請求數：25 秒輪詢看到還有在跑就跳過，慢網路下不疊請求
async function loadRooms(silent) {
  // /api/home 一趟帶回：清單用的 room 欄位＋工作台用的分段與徽章＋橫幅用的 pending_perms
  homeLoading++;
  try {
    const data = await api("/api/home" + (showAll() ? "?all=1" : ""));
    homeSynced = Date.now();
    homeFailed = "";
    const same = JSON.stringify(Object.assign({}, data, { synced: 0 }));
    if (same === homeLast) { renderConn(); return; }
    homeLast = same;
    rooms = data.cards;
    pendingPerms = data.pending_perms || [];
    renderChips();
    renderRooms();
    renderPermBanner();
    renderAuthBanner(data.auth_warning);
    renderHome();
    renderConn();
  } catch (e) {
    homeFailed = e.message || String(e);
    homeLast = "";   // 畫面可能換成錯誤字了，下次拿到同一份也要重畫
    renderConn();
    if (!silent) {
      listEl.innerHTML = '<div class="empty-hint">連不上伺服器：' + esc(e.message) + "</div>";
      renderHome();
    }
  } finally {
    homeLoading--;
  }
}

/* 專案篩選：標題列右側的原生下拉選單（從一排 chips 改成下拉；iOS 會跳系統選單，不用自己畫） */
function renderChips() {
  const names = [];
  for (const r of rooms) {
    if (r.project_name && !names.includes(r.project_name)) names.push(r.project_name);
  }
  if (projFilter !== "全部" && !names.includes(projFilter)) projFilter = "全部";
  const sel = $("#proj-select");
  sel.innerHTML = "";
  for (const name of ["全部", ...names]) {
    const op = document.createElement("option");
    op.value = name;
    op.textContent = name === "全部" ? "全部專案" : name;
    sel.appendChild(op);
  }
  sel.value = projFilter;
  sel.onchange = () => {
    projFilter = sel.value;
    localStorage.setItem("cc-proj", projFilter);
    renderRooms();
    renderHome();
  };
}

/* 全文搜尋（對話內容命中）：輸入 ≥2 字後 400ms 問一次伺服器 */
let searchHits = { q: "", map: {} };
let searchTimer = null;
function scheduleSearch(q) {
  clearTimeout(searchTimer);
  if (q.length < 2) { searchHits = { q: "", map: {} }; return; }
  searchTimer = setTimeout(async () => {
    try {
      const r = await api("/api/search?q=" + encodeURIComponent(q) + (showAll() ? "&all=1" : ""));
      const map = {};
      for (const room of r.rooms) map[room.sid] = room;
      searchHits = { q, map };
      if ($("#search").value.trim().toLowerCase() === q) renderRooms();
      if ($("#home-search").value.trim().toLowerCase() === q) renderHome();
    } catch (e) { /* 搜不到就只留標題過濾 */ }
  }, 400);
}

function renderRooms() {
  const q = $("#search").value.trim().toLowerCase();
  let shown = projFilter === "全部" ? rooms : rooms.filter((r) => r.project_name === projFilter);
  if (q) {
    if (searchHits.q !== q) scheduleSearch(q);
    const hits = searchHits.q === q ? searchHits.map : {};
    shown = shown.filter((r) => hits[r.sid] || (r.title + r.preview + r.project_name).toLowerCase().includes(q));
    shown = shown.map((r) => {
      const h = hits[r.sid];
      if (!h || !h.hits.length) return r;
      const first = h.hits[0];
      return Object.assign({}, r, { preview: "找到：" + (first.role === "user" ? "你：" : "") + first.snippet });
    });
  }
  if (!shown.length) {
    listEl.innerHTML = '<div class="empty-hint">' + (q ? (q.length >= 2 && searchHits.q !== q ? "搜尋對話內容中…" : "沒有符合的聊天室") : "這個專案還沒有聊天室") + "</div>";
    return;
  }
  listEl.innerHTML = "";
  const inList = new Set(shown.map((r) => r.sid)), isDup = dupTitles(shown);
  for (const [r, depth] of nestForks(shown)) {
    const el = document.createElement("div");
    el.className = "room";
    const h = hueFor(r.project_name);
    const initial = (r.project_name || "?").slice(0, 1).toUpperCase();
    const eng = r.engine || "claude";
    el.innerHTML =
      '<div class="avatar' + (eng !== "claude" ? " eng-" + eng : "") + '" style="--h:' + h + '">' +
        esc(eng === "claude" ? initial : (ENGINE_ICON[eng] || "?")) +
        (r.running || r.busy ? '<span class="dot"></span>' : "") +
      "</div>" +
      '<div class="room-main">' + forkLine(r, inList) +
        '<div class="room-top"><div class="room-title">' + esc(r.title) + '</div>' +
        '<div class="room-time">' + fmtTime(r.ts) + "</div></div>" +
        '<div class="room-bottom">' +
          '<div class="room-preview">' + esc(r.running ? "正在工作中…" : r.busy ? "桌面工作中… " + (r.preview || "") : r.preview || "") + "</div>" +
          (eng !== "claude" ? '<span class="tag eng">' + esc(ENGINE_NAME[eng] || eng) + "</span>" : "") +
          '<span class="tag">' + esc(r.project_name) + "</span>" +
          (isDup(r) || r.child_kind ? '<span class="tag">' + esc(startedText(r)) + "</span>" : "") +
          forkCountTag(r) +
          (r.archived ? '<span class="tag arch">封存</span>' : "") +
          (r.live ? '<span class="tag live">桌機開著</span>' : "") +
          (eng === "claude" && r.app && !r.desktop ? '<span class="tag phone">只在手機</span>' : "") +
          (r.perm ? '<span class="tag perm">' + icon("lock") + "等你授權</span>" : "") +
          (r.ask ? '<span class="tag perm">' + icon("help") + "等你回答</span>" : "") +
        "</div>" +
      "</div>";
    const wrap = document.createElement("div");
    wrap.className = "room-wrap" + (depth ? " child" : "");
    const acts = document.createElement("div");
    acts.className = "room-actions";
    acts.innerHTML =
      '<button class="ra-arch">' + (r.archived ? "解封" : "封存") + "</button>" +
      '<button class="ra-del">刪除</button>';
    acts.querySelector(".ra-arch").onclick = () => doArchive(r);
    acts.querySelector(".ra-del").onclick = () => doDelete(r);
    wrap.appendChild(acts);
    wrap.appendChild(el);
    attachRoomHandlers(el, r);
    bindForkLine(el);
    listEl.appendChild(wrap);
  }
}

/* ---------- 左滑 / 長按聊天室 → 封存/刪除 ---------- */
let actionRoom = null;
let openRow = null;
const SWIPE_W = 136;

function closeOpenRow() {
  if (openRow && openRow._close) openRow._close();
  openRow = null;
}
$("#pane-all").addEventListener("scroll", closeOpenRow, { passive: true });   // 捲的是整個面板（內容從浮動頂鈕後面捲過去）

async function doArchive(r) {
  $("#sheet-actions").classList.add("hidden");
  closeOpenRow();
  try {
    await api("/api/room/" + r.slug + "/" + r.sid + "/archive", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ on: !r.archived }),
    });
    loadRooms(true);
  } catch (e) { alert("封存失敗：" + e.message); }
}

async function doDelete(r) {
  const ok = confirm("確定刪除「" + r.title + "」？\n\n對話紀錄會移到電腦上的垃圾桶資料夾（可救回），桌面 app 也會看不到這個對話。");
  $("#sheet-actions").classList.add("hidden");
  closeOpenRow();
  if (!ok) return;
  try {
    await api("/api/room/" + r.slug + "/" + r.sid + "/delete", { method: "POST" });
    loadRooms(true);
  } catch (e) { alert("刪除失敗：" + e.message); }
}

function attachRoomHandlers(el, r) {
  let sx = 0, sy = 0, dx = 0, base = 0;
  let dragging = false, fired = false, timer = null;
  const setX = (x, anim) => {
    el.style.transition = anim ? "" : "none";
    el.style.transform = "translateX(" + x + "px)";
  };
  const open = () => { closeOpenRow(); setX(-SWIPE_W, true); el.dataset.open = "1"; openRow = el; };
  const close = () => { setX(0, true); delete el.dataset.open; if (openRow === el) openRow = null; };
  el._close = close;

  el.addEventListener("pointerdown", (e) => {
    sx = e.clientX; sy = e.clientY; dx = 0;
    dragging = false; fired = false;
    base = el.dataset.open ? -SWIPE_W : 0;
    timer = setTimeout(() => { if (!dragging) { fired = true; openActions(r); } }, 550);
  });
  el.addEventListener("pointermove", (e) => {
    const mx = e.clientX - sx, my = e.clientY - sy;
    if (!dragging) {
      if (Math.abs(mx) > 10 && Math.abs(mx) > Math.abs(my)) {
        dragging = true;
        clearTimeout(timer);
        try { el.setPointerCapture(e.pointerId); } catch (err) { /* ignore */ }
      } else if (Math.abs(my) > 10) {
        clearTimeout(timer);
      }
    }
    if (dragging) {
      dx = mx;
      setX(Math.min(0, Math.max(-SWIPE_W - 20, base + mx)), false);
    }
  });
  const end = () => {
    clearTimeout(timer);
    if (dragging) {
      if (base + dx < -SWIPE_W / 2) open();
      else close();
    }
  };
  el.addEventListener("pointerup", end);
  el.addEventListener("pointercancel", end);
  el.addEventListener("contextmenu", (e) => { e.preventDefault(); openActions(r); });
  el.onclick = () => {
    if (fired || dragging) { fired = false; dragging = false; return; }
    if (openRow && openRow !== el) { closeOpenRow(); return; }
    if (el.dataset.open) { close(); return; }
    openRoom(r);
  };
}

function openActions(r) {
  actionRoom = r;
  $("#action-title").textContent = r.title;
  $("#btn-archive span").textContent = r.archived ? "解除封存" : "封存（從清單收起來，紀錄還在）";
  const isClaude = (r.engine || "claude") === "claude";
  $("#btn-desktop").classList.toggle("hidden", !isClaude || !serverInfo.desktop_app || serverInfo.desktop_sync === "off");
  $("#btn-desktop span").textContent = r.desktop ? "在桌面 App 打開" : "同步到桌面 App 並打開";
  $("#sheet-actions").classList.remove("hidden");
}

$("#btn-archive").onclick = () => { if (actionRoom) doArchive(actionRoom); };
$("#btn-delete").onclick = () => { if (actionRoom) doDelete(actionRoom); };
const canOpenDesktop = (r) => !!(r && r.sid) && (r.engine || "claude") === "claude" && serverInfo.desktop_app && serverInfo.desktop_sync !== "off";
$("#btn-desktop").onclick = () => { $("#sheet-actions").classList.add("hidden"); openInDesktop(actionRoom); };
$("#btn-chat-desktop").onclick = () => openInDesktop(current);   // 對話畫面上方的螢幕圖示
let desktopBusy = false;   // 叫桌面 app 起來最久要等一分鐘：等的時候再按不重送
async function openInDesktop(r) {
  if (!r || desktopBusy) return;
  desktopBusy = true;
  $("#btn-chat-desktop").classList.add("busy");
  // 人正在那個對話裡就寫進對話；從清單長按進來的看不到對話畫面，改用浮在上面的提示
  const say = (t, err) => (current && current.sid === r.sid && !chatScreen.classList.contains("hidden-right") ? sysNote : toast)(t, err);
  try {
    const d = await api("/api/room/" + r.slug + "/" + r.sid + "/desktop", { method: "POST", timeout: 60000 });   // 可能要先把桌面 app 叫起來
    say(d.result === "imported" ? "已登錄進桌面 App，電腦那邊已切到這個對話" : "桌面 App 已切到這個對話");
    setTimeout(() => loadRooms(true), 3000);
  } catch (e) {
    say("同步失敗：" + e.message, true);
  } finally {
    desktopBusy = false;
    $("#btn-chat-desktop").classList.remove("busy");
  }
}
$("#btn-rename").onclick = async () => {
  const r = actionRoom;
  if (!r) return;
  const t = prompt("聊天室名字（只改手機，桌面 App 不會跟著改；之後在桌面改名會換回桌面的名字。清空 = 還原）", r.title || "");
  if (t === null) return;
  $("#sheet-actions").classList.add("hidden");
  try {
    await api("/api/room/" + r.slug + "/" + r.sid + "/title", {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ title: t.trim() }),
    });
    if (current && current.sid === r.sid) $("#chat-title").textContent = t.trim() || r.title;
    loadRooms(true);
  } catch (e) {
    sysNote("改名失敗：" + e.message, true);
  }
};
