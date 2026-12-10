/* claude-chat 前端 — home：工作台（首頁）：大標題、三分頁卡片、頂端圓鈕切頁、連線與同步時間
   瀏覽器拿到的 /static/app.js 是伺服器把 static/js/ 依序接起來的（順序見 api.py 的 JS_PARTS）。
   資料跟清單頁共用：loadRooms()（rooms.js）打 /api/home，rooms 就是卡片（room 欄位＋section/badge），這裡只負責畫。 */
"use strict";

let homeSynced = 0;          // 最近一次成功拿到資料的本機時間（手機→伺服器那一層）
let homeFailed = "";         // 最近一次拿資料失敗的訊息；成功就清空
let homeTab = localStorage.getItem("cc-home-tab") || "todo";
let listTab = "home";        // home（工作台）／all（全部對話）
const HOME_STALE_MS = 60000; // 兩個輪詢週期沒拿到新資料＝可能過期
const homeListEl = $("#home-list");
const TAB_EMPTY = { todo: "沒有在等你的事，24 小時內也沒有動過的對話",running: "現在沒有在跑的工作", done: "還沒有紀錄" };
const TAB_HINT = { todo: "等你回答、授權，或 24 小時內動過的對話", running: "正在跑的工作，不用一直盯著", done: "做完的對話，一次看一個專案" };

function ago(epoch) {
  if (!epoch) return "";
  const s = Math.max(0, Date.now() / 1000 - epoch);
  if (s < 60) return "剛剛";
  if (s < 3600) return Math.floor(s / 60) + " 分鐘前";
  if (s < 86400) return Math.floor(s / 3600) + " 小時前";
  if (s < 86400 * 7) return Math.floor(s / 86400) + " 天前";
  return new Date(epoch * 1000).toLocaleDateString("zh-TW", { month: "numeric", day: "numeric" });
}

function renderHome() {
  const pool = projFilter === "全部" ? rooms : rooms.filter((r) => r.project_name === projFilter);
  // 分頁上的數字跟底下的卡片用同一份資料算，選了專案數字就跟著縮
  const counts = { todo: 0, running: 0, done: 0 };
  for (const r of pool) if (r.section in counts) counts[r.section]++;
  // 待處理的數字只在「有卡片在等你回答或授權」時亮：24 小時內動過的對話都算待處理，數字大於 0 不代表有事要你做
  const cardsWaiting = pool.some((r) => r.n_pending > 0);
  $("#home-tabs").querySelectorAll("button").forEach((b) => {
    b.classList.toggle("on", b.dataset.v === homeTab);
    const i = b.querySelector("i");
    i.textContent = counts[b.dataset.v] || 0;
    i.classList.toggle("hot", b.dataset.v === "todo" && cardsWaiting);
  });
  // 大標題：目前分段的名字＋數量，下面一行白話說明這一段是什麼
  $("#home-hero").innerHTML = esc(SECTION_NAME[homeTab] || "") + " <em>" + (counts[homeTab] || 0) + "</em>";
  $("#home-hero-sub").textContent = TAB_HINT[homeTab] || "";
  const q = $("#home-search").value.trim().toLowerCase();
  if (q) return renderHomeSearch(pool, q);
  // 已完成一律只看一個專案：全部專案倒在一起幾十張太多，沒有專案時改放各專案的按鈕，一點就切
  if (homeTab === "done" && projFilter === "全部" && counts.done) {
    const per = {};
    for (const r of pool) if (r.section === "done") per[r.project_name || "?"] = (per[r.project_name || "?"] || 0) + 1;
    homeListEl.innerHTML = '<div class="empty-hint pick-hint">已完成只列一個專案的對話，先選專案：</div><div class="proj-pick"></div>';
    const wrap = homeListEl.querySelector(".proj-pick");
    for (const name of Object.keys(per).sort((a, b) => per[b] - per[a])) {
      const b = document.createElement("button");
      b.className = "proj-pick-btn";
      b.innerHTML = esc(name) + "<i>" + per[name] + "</i>";
      b.onclick = () => { const sel = $("#proj-select"); sel.value = name; sel.onchange(); };
      wrap.appendChild(b);
    }
    return;
  }
  const shown = pool.filter((r) => r.section === homeTab);
  shown.sort((a, b) => (b.last_epoch || 0) - (a.last_epoch || 0));
  if (!shown.length) {
    homeListEl.innerHTML = '<div class="empty-hint">' +
      (homeFailed && !homeSynced ? "連不上伺服器：" + esc(homeFailed) : TAB_EMPTY[homeTab]) + "</div>";
    return;
  }
  homeListEl.innerHTML = "";
  // 待處理頂端：在等你的卡加總 ≥1 就給一條「一次清完」，不用一間一間點進去
  const waiting = homeTab === "todo" ? shown.reduce((n, r) => n + (r.n_pending || 0), 0) : 0;
  if (waiting) {
    const bar = document.createElement("button");
    bar.className = "inbox-bar";
    bar.textContent = waiting + " 張卡在等你 · 一次清完 ›";   // 有問題也有授權，不一律說「回答」
    bar.onclick = () => openInbox();   // 不能直接掛 openInbox：點擊事件會被當成對話編號
    homeListEl.appendChild(bar);
  }
  const inList = new Set(shown.map((r) => r.sid)), isDup = dupTitles(shown);
  for (const [r, depth] of nestForks(shown)) homeListEl.appendChild(homeCard(r, depth, inList, isDup(r)));
}

/* 工作台搜尋：不分待處理／執行中／已完成，標題、預覽、專案、父對話名字就地比對，再加上伺服器的全文搜尋（對話內容）命中；
   每張卡標出它在哪個分頁。全文搜尋跟「活動」頁共用 scheduleSearch（rooms.js）。 */
const HOME_SEARCH_MAX = 60;
function renderHomeSearch(pool, q) {
  if (searchHits.q !== q) scheduleSearch(q);
  const hits = searchHits.q === q ? searchHits.map : {};
  let found = pool.filter((r) => hits[r.sid] ||
    [r.title, r.preview, r.note, r.project_name, r.parent_title].join(" ").toLowerCase().includes(q));
  found.sort((a, b) => (b.last_epoch || 0) - (a.last_epoch || 0));
  found = found.map((r) => {
    const h = hits[r.sid];
    return h && h.hits.length ? Object.assign({}, r, { note: "", preview: "找到：" + (h.hits[0].role === "user" ? "你：" : "") + h.hits[0].snippet }) : r;
  });
  const waitingServer = q.length >= 2 && searchHits.q !== q;
  homeListEl.innerHTML = '<div class="empty-hint search-hint">' +
    (found.length ? "搜尋「" + esc(q) + "」：" + found.length + " 個對話" + (found.length > HOME_SEARCH_MAX ? "，先列最近 " + HOME_SEARCH_MAX + " 個" : "")
                  : waitingServer ? "搜尋對話內容中…" : "沒有符合的對話") +
    (waitingServer && found.length ? "（還在找對話內容）" : "") + "</div>";
  const shown = found.slice(0, HOME_SEARCH_MAX), inList = new Set(shown.map((r) => r.sid)), isDup = dupTitles(shown);
  for (const r of shown) homeListEl.appendChild(homeCard(r, 0, inList, isDup(r), true));
}

/* 一次清完：/api/pending 的卡（桌面授權、桌面選擇題、手機工作的授權與提問）依時間排好，就地作答；
   卡片本體跟對話頁同一套（cards.js），答完一樣上鎖；工作台 25 秒才輪詢一次，所以在抽屜裡按了就順手刷新。 */
let inboxFor = null;   // 抽屜載好時記下從哪開的（""＝工作台、sid＝某間房）；null＝還在載入，答卡不改標題
async function openInbox(sid, allProj) {   // sid：從房裡開，只列這間的卡；allProj：不套首頁的專案篩選
  const mask = $("#sheet-inbox"), body = $("#inbox-body");
  inboxFor = null;
  body.innerHTML = '<div class="empty-hint">載入中…</div>';
  mask.classList.remove("hidden");
  let d;
  try { d = await api("/api/pending"); }
  catch (e) { body.innerHTML = '<div class="empty-hint">拿不到：' + esc(e.message) + "</div>"; return; }
  const bySid = {};
  for (const r of rooms) for (const s of r.gen_sids || [r.sid]) bySid[s] = r;   // 卡可能掛在這間清過之前的舊段編號上
  const items = d.items.filter((it) => !it.waiter_gone && (sid ? it.sid === sid :
    allProj || projFilter === "全部" || (bySid[it.sid] && bySid[it.sid].project_name === projFilter)));
  if (sid && current && current.sid === sid) lockStalePerms(items.map((it) => it.perm_id).filter(Boolean));   // 房裡的按鈕跟抽屜對得上
  $("#inbox-title").textContent = (sid ? "這個對話在等你（" : "等你回答（") + items.length + "）";
  body.innerHTML = items.length ? "" : '<div class="empty-hint">現在沒有卡在等你</div>';
  body.onclick = (e) => { if (e.target.closest("button")) setTimeout(() => loadRooms(true), 800); };
  for (const it of items) {
    const r = bySid[it.sid];
    const head = document.createElement("div");
    head.className = "inbox-from";
    head.textContent = (r ? (r.project_name || "") + " · " + (r.title || "對話") : "某個對話") + " · " + ago(it.created);
    if (r && !sid) head.onclick = () => { mask.classList.add("hidden"); openRoom(r); };
    body.appendChild(head);
    if (it.kind === "ask") renderAskCard(it, body);
    else renderPermCard(it, body);
  }
  inboxFor = sid || "";
}
/* 抽屜開著時答掉一張（cards.js lockCard 加 .done），標題的數字跟著減；格式跟打開時一樣 */
new MutationObserver(() => {
  if (inboxFor === null || $("#sheet-inbox").classList.contains("hidden")) return;
  const n = $("#inbox-body").querySelectorAll(".ask-card:not(.done)").length;
  $("#inbox-title").textContent = (inboxFor ? "這個對話在等你（" : "等你回答（") + n + "）";
}).observe($("#inbox-body"), { childList: true, subtree: true, attributes: true, attributeFilter: ["class"] });

function homeCard(r, depth, inList, dup, showSection) {
  const el = document.createElement("div");
  el.className = "hcard" + (r.badge_kind && r.badge_kind !== "none" ? " k-" + r.badge_kind : "") + (depth ? " child" : "");
  el.dataset.sid = r.sid;
  const eng = r.engine || "claude";
  const initial = (r.project_name || "?").slice(0, 1).toUpperCase();
  const body = r.note || r.preview || "";
  const tags =
    (showSection && SECTION_NAME[r.section] ? '<span class="tag sec">' + SECTION_NAME[r.section] + "</span>" : "") +
    forkCountTag(r) +
    (r.live ? '<span class="tag live">桌機開著</span>' : "") +
    (eng !== "claude" ? '<span class="tag eng">' + esc(ENGINE_NAME[eng] || eng) + "</span>" : "") +
    (eng === "claude" && r.app && !r.desktop ? '<span class="tag phone">只在手機</span>' : "") +
    (r.archived ? '<span class="tag arch">封存</span>' : "");
  const cta = r.badge_kind === "ask" ? "去回答" : r.badge_kind === "perm" ? "去授權" : r.badge_kind === "next" ? "去回話" : "";
  // 24 小時內動過的對話都在待處理（不管最後一句像不像在等你）：都給「沒事了」提前收進已完成
  const ackable = r.badge_kind === "next" || r.badge_kind === "recent";
  el.innerHTML =
    '<div class="hc-head">' +
      '<div class="hc-icon' + (eng !== "claude" ? " eng-" + eng : "") + '" style="--h:' + hueFor(r.project_name) + '">' +
        esc(eng === "claude" ? initial : (ENGINE_ICON[eng] || "?")) + "</div>" +
      '<div class="hc-main">' + forkLine(r, inList) + '<div class="hc-title">' + esc(r.title || "新聊天室") + "</div>" +
        '<div class="hc-meta">' + esc(r.project_name || "") + " · " + (dup || r.child_kind ? esc(startedText(r)) + " · " : "") +
        esc(ago(r.last_epoch)) + "更新</div></div>" +
      (r.badge ? '<span class="badge ' + esc(r.badge_kind) + '">' + esc(r.badge) + "</span>" : "") +
    "</div>" +
    (body ? '<div class="hc-body' + (r.note ? "" : " dim") + '">' + esc(body) + "</div>" : "") +
    (r.changes ? '<button class="hc-changes">' + changesLine(r.changes) + " ›</button>" : "") +
    (tags ? '<div class="hc-tags">' + tags + "</div>" : "") +
    (cta || ackable ? '<div class="hc-actions">' + (cta ? '<button class="hc-cta">' + cta + "</button>" : "") +
           (ackable ? '<button class="hc-ack">沒事了</button>' : "") + "</div>" : "");
  // iOS 長按不會觸發 contextmenu，自己計時（同 rooms.js）；手指移動就當捲動取消
  let lp = null, lpFired = false, lx = 0, ly = 0;
  el.addEventListener("pointerdown", (e) => {
    lpFired = false; lx = e.clientX; ly = e.clientY;
    lp = setTimeout(() => { lpFired = true; openActions(r); }, 550);
  });
  el.addEventListener("pointermove", (e) => {
    if (Math.abs(e.clientX - lx) > 10 || Math.abs(e.clientY - ly) > 10) clearTimeout(lp);
  });
  ["pointerup", "pointercancel"].forEach((t) => el.addEventListener(t, () => clearTimeout(lp)));
  el.onclick = () => { if (lpFired) { lpFired = false; return; } openRoom(r); };
  el.oncontextmenu = (e) => { e.preventDefault(); if (!lpFired) openActions(r); };
  bindForkLine(el);
  const chg = el.querySelector(".hc-changes");
  if (chg) chg.onclick = (e) => { e.stopPropagation(); openChanges(r); };
  const ack = el.querySelector(".hc-ack");
  if (ack) ack.onclick = async (e) => {
    // 按了就記到伺服器：這一句以前的不再算，卡片進已完成；之後這個對話又動過會再回到待處理
    e.stopPropagation();
    ack.disabled = true;
    try {
      await api("/api/home/ack", { method: "POST", headers: { "Content-Type": "application/json" },
                                   body: JSON.stringify({ sid: r.sid, upto: r.last_epoch }) });
    } catch (err) { ack.disabled = false; ack.textContent = "沒記到：" + err.message; return; }
    loadRooms();
  };
  return el;
}

/* ---------- 成果與變更（第二階段）：卡片一行 → 抽屜 → 整份差異 ----------
   每個字都有來源：改了幾個檔來自對話紀錄的 Edit/Write；測試那段來自紀錄裡的指令結果；
   新鮮度只說「之後又改過／沒再改」，沒有指紋就不說。 */
const FRESH = { stale: "，之後又改過", current: "，之後沒再改", unverified: "" };

function changesLine(c) {
  let s = "";
  if (c.n_files) s += icon("pencil") + " " + c.n_files + " 個檔";
  if (c.test) s += (s ? " · " : "") + (c.test.ok ? "✓ " : "✗ ") + esc(c.test.verdict) + (FRESH[c.test.freshness] || "");
  return s;
}

function tsClock(ts) {
  return ts ? new Date(ts * 1000).toLocaleTimeString("zh-TW", { hour: "2-digit", minute: "2-digit" }) : "";
}

async function openChanges(r) {
  const mask = $("#sheet-changes"), body = $("#chg-body");
  $("#chg-title").textContent = r.title || "成果與變更";
  $("#chg-open").onclick = () => { mask.classList.add("hidden"); openRoom(r); };
  body.innerHTML = '<div class="empty-hint">載入中…</div>';
  mask.classList.remove("hidden");
  let d;
  try { d = await api("/api/changes/" + r.slug + "/" + r.sid); }
  catch (e) { body.innerHTML = '<div class="empty-hint">拿不到：' + esc(e.message) + "</div>"; return; }
  const base = "/api/changes/" + r.slug + "/" + r.sid + "/patch?";
  const repos = d.repos || [], many = repos.length > 1;   // 一個對話可能改到好幾個 repo（在工作區根目錄開的對話尤其如此）
  const gitUrl = (root, rel) => base + "src=git&root=" + encodeURIComponent(root) + "&rel=" + encodeURIComponent(rel);
  let h = "";
  // 1. 本對話改過的檔
  h += '<div class="setting-label">本對話改過的檔案（' + d.edits.length + "）</div>";
  if (!d.edits.length) h += '<div class="chg-empty">這個對話沒有改任何檔</div>';
  for (const e of d.edits) {
    const g = e.git;
    let st = "";
    if (!e.exists) st = "已不存在";
    else if (g) st = g.untracked ? "新檔，未加進 git" : g.status === "clean" ? "跟 HEAD 一樣" : "+" + (g.add ?? "?") + " −" + (g.del ?? "?");
    else st = "不在 git 裡";
    if (g && many) st += " · " + e.root.split("/").pop();
    const target = g && !g.untracked && g.status !== "clean" ? gitUrl(e.root, e.rel)
                   : base + "src=session&path=" + encodeURIComponent(e.path);
    h += '<button class="chg-row" data-url="' + esc(target) + '" data-name="' + esc(e.name) + '">' +
         '<span class="chg-name">' + esc(e.name) + "</span>" +
         '<span class="chg-sub">' + esc(e.kinds.join("/")) + " × " + e.n + " · " + esc(tsClock(e.last_ts)) + (st ? " · " + esc(st) : "") + "</span></button>";
  }
  // 2. 工作區其他變更：每個 repo 一段
  for (const rp of repos) {
    if (!rp.other.count) continue;
    h += '<div class="setting-label">' + esc(rp.name) + " 裡其他變更（" + rp.other.count + "，不一定跟這個對話有關）</div>";
    for (const rel of rp.other.files) {
      h += '<button class="chg-row" data-url="' + esc(gitUrl(rp.root, rel)) + '" data-name="' + esc(rel) + '">' +
           '<span class="chg-name">' + esc(rel) + "</span></button>";
    }
    if (rp.other.count > rp.other.files.length) h += '<div class="chg-empty">還有 ' + (rp.other.count - rp.other.files.length) + " 個沒列</div>";
  }
  // 3. 提交
  let commits = (d.commits || []).map((c) => (c.verified ? "✓ " : "? ") + c.sha + " " + c.subject);
  for (const rp of repos) {
    const cs = rp.commits_since.slice(0, 8);   // 跑了好幾天的對話每個 repo 都有一長串，抽屜只放前幾筆
    commits = commits.concat(cs.map((c) => "· " + (many ? rp.name + " " : "") + c.sha + " " + c.subject));
    if (rp.commits_since.length > cs.length) commits.push("· " + (many ? rp.name + " " : "") + "…還有 " + (rp.commits_since.length - cs.length) + " 筆（對話期間）");
  }
  if (commits.length) {
    h += '<div class="setting-label">提交（✓＝輸出裡的 sha 在 git 查得到；·＝對話期間 repo 裡出現的）</div>';
    for (const c of commits) h += '<div class="chg-text">' + esc(c) + "</div>";
  }
  // 4. 測試
  h += '<div class="setting-label">測試（最近 ' + d.tests.length + " 次）</div>";
  if (!d.tests.length) h += '<div class="chg-empty">這個對話沒有跑過測試指令</div>';
  for (const t of d.tests.slice().reverse()) {
    h += '<button class="chg-row" data-text="' + esc(t.tail) + '" data-name="' + esc(t.command.slice(0, 60)) + '">' +
         '<span class="chg-name">' + (t.ok ? "✓ " : "✗ ") + esc(t.verdict) + (FRESH[t.freshness] || "") + "</span>" +
         '<span class="chg-sub">' + esc(tsClock(t.ts)) + " · 指令結束狀態 " + (t.exit_code == null ? "不明" : "exit " + t.exit_code) +
         " · " + esc(t.command.slice(0, 80)) + "</span></button>";
  }
  body.innerHTML = h;
  body.querySelectorAll(".chg-row").forEach((b) => {
    b.onclick = () => {
      if (b.dataset.url) openDiff(b.dataset.name, b.dataset.url);
      else openTextView(b.dataset.name, b.dataset.text);
    };
  });
}

/* 連線三層裡的第一層：手機 → 伺服器。綠＝剛同步過；橘＝超過兩個輪詢週期沒拿到新資料；紅＝最近一次拿失敗 */
function renderConn() {
  const el = $("#home-conn");
  if (!el) return;
  if (!homeSynced) { el.innerHTML = homeFailed ? '<i class="conn-dot bad"></i>連不上伺服器' : "連線中…"; return; }
  const t = new Date(homeSynced).toLocaleTimeString("zh-TW", { hour: "2-digit", minute: "2-digit" });
  if (homeFailed) el.innerHTML = '<i class="conn-dot bad"></i>連不上伺服器 · 上次同步 ' + t;
  else if (Date.now() - homeSynced > HOME_STALE_MS) el.innerHTML = '<i class="conn-dot stale"></i>資料可能過期 · 上次同步 ' + t;
  else el.innerHTML = '<i class="conn-dot"></i>已連線 · 同步 ' + t;
}
setInterval(renderConn, 10000);

$("#home-tabs").querySelectorAll("button").forEach((b) => {
  b.onclick = () => { homeTab = b.dataset.v; localStorage.setItem("cc-home-tab", homeTab); renderHome(); };
});

function setListTab(tab) {
  listTab = tab;
  $("#pane-home").classList.toggle("hidden", tab !== "home");
  $("#pane-all").classList.toggle("hidden", tab !== "all");
  $("#list-title").textContent = tab === "home" ? "工作台" : "全部對話";
  $("#bottom-nav").querySelectorAll("button[data-tab]").forEach((b) => b.classList.toggle("on", b.dataset.tab === tab));
  $("#pane-" + tab + " .proj-slot").appendChild($("#proj-select"));   // 專案膠囊只有一顆：跟著所在的面板搬（兩頁都在搜尋框右邊）
}
$("#bottom-nav").querySelectorAll("button[data-tab]").forEach((b) => {
  if (b.dataset.tab === "settings") return;   // 設定鈕是 #btn-settings，由 sheets.js 綁
  b.onclick = () => setListTab(b.dataset.tab);
});
