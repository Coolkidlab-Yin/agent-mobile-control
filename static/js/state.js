/* claude-chat 前端 — state：共用狀態、設定值讀寫、主題、模型清單
   拆自 app.js；瀏覽器拿到的 /static/app.js 是伺服器把 static/js/ 依序接起來的（順序見 api.py 的 JS_PARTS）。 */
"use strict";

const listEl = $("#room-list");
const msgsEl = $("#messages");
const inputEl = $("#input");
const chatScreen = $("#screen-chat");

let rooms = [];
let current = null;          // {slug, sid, title, project, project_name}
let activeRun = null;        // {id, es}
let stickBottom = true;
let toolChips = {};          // tool_use_id -> chip element
let typingEl = null;
let roomsTimer = null;
let serverInfo = {};         // /api/health 的結果（桌面 app 有沒有裝、同步方式）
api("/api/health").then((h) => {
  serverInfo = h;
  if (current) $("#btn-chat-desktop").classList.toggle("hidden", !canOpenDesktop(current));   // 先開了對話才拿到 health 的情況
}).catch(() => {});

const mode = () => localStorage.getItem("cc-mode") || "auto";
const modelPick = () => localStorage.getItem("cc-model") || "default";
const effortPick = () => localStorage.getItem("cc-effort") || "default";
const showAll = () => localStorage.getItem("cc-show-all") === "1";
let projFilter = localStorage.getItem("cc-proj") || "全部";

/* ---------- 深淺色主題 ---------- */
const themePick = () => localStorage.getItem("cc-theme") || "auto";
const sysDark = window.matchMedia("(prefers-color-scheme: dark)");

function applyTheme() {
  const t = themePick();
  const dark = t === "dark" || (t === "auto" && sysDark.matches);
  document.documentElement.dataset.theme = dark ? "dark" : "light";
  const meta = document.querySelector('meta[name="theme-color"]');
  if (meta) meta.content = dark ? "#0a0b12" : "#eef0f8";   // 等於 style.css 的 --bg：狀態列那一帶跟畫面同一片底
}
sysDark.addEventListener("change", () => { if (themePick() === "auto") applyTheme(); });
applyTheme();

/* ---------- iPhone 主畫面 App 的版面量測 ----------
   iPhone 主畫面 App（black-translucent）有個 2023 年至今沒修的 WebKit 問題（bug 254868、313800）：網頁從螢幕頂端畫起，
   版面高度卻少算一個狀態列，螢幕最底下那一條網頁畫不到、系統填頁面底色。電腦上的瀏覽器模擬不出來。
   量到這個狀況就在 <html> 掛 .short（樣式見 style.css 的 --flat）：背景光暈在版面底緣淡成底色（看不出接縫），
   底部也不再替手勢橫條留白（橫條落在畫不到的那一條裡）。哪天版面恢復全高，這個補償自動不啟用。
   .grow（預設開，設定面板可關）：讓 <html> 至少跟螢幕一樣高，iOS 會因此把版面放大到整個螢幕（iPhone
   實測版面會放大到螢幕高，最底下那條消失）。只撐到螢幕高、不超過；版面已經是螢幕高時等於沒寫。放大是載入後幾百毫秒的事，
   之前那一下由 .short 墊著。沒放大也無妨（介面全在 position: fixed 的 .screen 裡）。量到的數字顯示在設定面板最底下。 */
// 新的 key：試驗期（預設關）存下的 cc-grow="0" 只代表「試驗沒開」，不能當成預設開之後的主動關掉
const growOn = () => localStorage.getItem("cc-fill") !== "0";
localStorage.removeItem("cc-grow");
function layoutInfo() {
  const p = document.createElement("i");
  p.style.cssText = "position:fixed;visibility:hidden;height:var(--safe-top);width:env(safe-area-inset-bottom,0px)";
  document.body.appendChild(p);
  const top = p.offsetHeight, bottom = p.offsetWidth;
  p.style.cssText = "position:fixed;visibility:hidden;height:100lvh;width:0";
  const lvh = p.offsetHeight;
  p.remove();
  const app = navigator.standalone === true || matchMedia("(display-mode: standalone)").matches;
  return {
    w: innerWidth, h: innerHeight, sw: screen.width, sh: screen.height, top, bottom, lvh, app,
    // 差值要剛好是一個狀態列高：iPad 分割畫面、Slide Over 的視窗本來就比螢幕矮很多，不能算成短版面
    short: app && top > 0 && innerHeight > innerWidth && Math.abs(screen.height - innerHeight - top) <= 2,
    // 可以撐到螢幕高的情況：短版面，或已經撐開（差值 0）。分割畫面、橫向、瀏覽器分頁、狀態列不透明（top 0）都不撐
    fill: app && top > 0 && innerHeight > innerWidth && screen.height - innerHeight > -3 && screen.height - innerHeight <= top + 2,
  };
}
function fitLayout() {
  const root = document.documentElement, L = layoutInfo();
  root.style.setProperty("--screen-h", L.sh + "px");
  root.classList.toggle("grow", growOn() && L.fill);
  root.classList.toggle("short", L.short);
}
addEventListener("resize", fitLayout);
// iOS 在文件載入中、App 截快照時會吞掉 resize（WebKit 的 scheduleResizeEventIfNeeded 先記下新尺寸，再因為還在載入直接 return）。
// .grow 讓版面放大的那一下可能剛好被吞，.short 就卡在全高版面上（底部壓到手勢橫條）。載入完、回前景時各補量一次
addEventListener("load", () => setTimeout(fitLayout, 1000));
addEventListener("pageshow", fitLayout);
document.addEventListener("visibilitychange", () => { if (!document.hidden) setTimeout(fitLayout, 300); });
fitLayout();

/* 分段選鈕小工具 */
function bindSeg(id, getter, setter) {
  const box = $(id);
  const sync = () => {
    box.querySelectorAll("button").forEach((b) => b.classList.toggle("on", b.dataset.v === getter()));
  };
  box.querySelectorAll("button").forEach((b) => {
    b.onclick = () => { setter(b.dataset.v); sync(); };
  });
  sync();
  return sync;
}

/* ---------- 每個聊天室的模型/力度 ---------- */
const roomOv = (kind) => {
  if (!current) return null;
  if (current.sid) return localStorage.getItem("cc-room-" + kind + ":" + current.sid);
  return (current._ov || {})[kind] || null;
};
const setRoomOv = (kind, v) => {
  if (!current) return;
  if (current.sid) {
    const k = "cc-room-" + kind + ":" + current.sid;
    if (v === "default") localStorage.removeItem(k);
    else localStorage.setItem(k, v);
  } else {
    current._ov = current._ov || {};
    if (v === "default") delete current._ov[kind];
    else current._ov[kind] = v;
  }
};
const effModel = () => roomOv("model") || modelPick();
const effEffort = () => roomOv("effort") || effortPick();

// 模型清單（唯一來源；server.py 的 MODELS 要對得上 key）。short 給右上角按鈕，name/desc 給設定頁。
const MODEL_LIST = [
  { key: "default",  short: "預設",       name: "預設",       desc: "跟著電腦上目前的設定走，不特別指定。" },
  { key: "fable52",  short: "Fable 5.2",  name: "Fable 5.2",  desc: "目前最聰明也最貴，留給真的很難的任務。" },
  { key: "fable",    short: "Fable 5.1",  name: "Fable 5.1",  desc: "上一版 Fable，一樣貴，5.2 出來後通常沒必要選它。" },
  { key: "fable5",   short: "Fable 5",    name: "Fable 5",    desc: "更早的 Fable，想比對新舊表現時用。" },
  { key: "opus55",   short: "Opus 5.5",   name: "Opus 5.5",   desc: "最新的 Opus，比 Opus 5 便宜；預設想得比較少，要它認真就把思考力度調高。" },
  { key: "opus",     short: "Opus 5",     name: "Opus 5",     desc: "聰明的主力，日常大部分工作用它。" },
  { key: "opus48",   short: "Opus 4.8",   name: "Opus 4.8",   desc: "舊一代 Opus，想比對新舊表現時用。" },
  { key: "opus47",   short: "Opus 4.7",   name: "Opus 4.7",   desc: "舊一代 Opus。" },
  { key: "opus46",   short: "Opus 4.6",   name: "Opus 4.6",   desc: "舊一代 Opus。" },
  { key: "sonnet",   short: "Sonnet 5",   name: "Sonnet 5",   desc: "速度快、夠聰明，一般問答和小修改。" },
  { key: "sonnet46", short: "Sonnet 4.6", name: "Sonnet 4.6", desc: "舊一代 Sonnet。" },
  { key: "haiku",    short: "Haiku 4.5",  name: "Haiku 4.5",  desc: "最快最省，查小事、簡單問題用。" },
];
const MODEL_SHORT = Object.fromEntries(MODEL_LIST.map((m) => [m.key, m.short]));
(function renderModelOptions() {
  $("#seg-room-model").innerHTML = MODEL_LIST.map((m) =>
    '<button data-v="' + m.key + '">' + m.short + "</button>").join("");
  $("#model-opts").innerHTML = MODEL_LIST.map((m) =>
    '<label class="mode-opt"><input type="radio" name="model" value="' + m.key + '">' +
    "<div><b>" + m.name + "</b><span>" + m.desc + "</span></div></label>").join("");
})();
const EFFORT_SHORT = { default: "", max: "最深", high: "多想", medium: "中", low: "快" };

/* ---------- 電腦那邊現況（/api/history、/api/tail 的 desk） ----------
   權限模式只顯示、不給從手機換（刻意不做：權限完全不碰）。認不得的模式不顯示，不把英文代號丟給本人看。 */
const DESK_MODE = { bypassPermissions: "略過權限", acceptEdits: "接受編輯", default: "每次都問", plan: "計畫模式", auto: "自動模式", dontAsk: "不問就擋" };
const DESK_EFFORT = { low: "少想", medium: "中等", high: "多想", xhigh: "深想", max: "最深" };   // 都兩個字：390 寬的膠囊放不下三個字的
const peerRecKey = (kind, sid) => "cc-peer-" + kind + ":" + sid;
// 電腦開著時，這個對話現在用的模型（MODEL_LIST 的 key）／思考力度；電腦沒開或不知道回 null。
// 實際值取自紀錄檔最後一筆回覆，手機剛換過、電腦那邊還沒回下一句時紀錄檔還是舊的：
// 這時先信手機換成的（記的是「換的當下看到的最後一筆回覆時間」，之後出現更新的回覆就改信紀錄檔，不靠兩邊時鐘對得上）。
// 電腦已經回過更新的一句、但用的模型手機選單認不得：回 null，讓按鈕顯示電腦實際的名稱，不亮以前從手機換的那個
function deskPick(kind) {
  const d = current && current._desk;
  if (!d || !d.live || !current.sid) return null;
  const actual = (kind === "model" ? d.model_key : d.effort) || null;
  let rec = null;
  try { rec = JSON.parse(localStorage.getItem(peerRecKey(kind, current.sid)) || "null"); } catch (e) { rec = null; }
  if (rec && rec.started === d.started && rec.seen !== undefined && rec.seen >= (d.at || 0)) return rec.v;
  return actual;
}

function updateRoomBtn() {
  const d = current && current._desk;
  if (d && d.live) {   // 電腦開著：按鈕顯示電腦那邊實際用的模型（思考力度在標題下那排，按鈕窄、兩個都放會被切掉）
    const m = deskPick("model");
    $("#btn-room").textContent = m ? MODEL_SHORT[m] || m : d.model_name || "電腦設定";
    return;
  }
  const m = effModel(), e = effEffort();
  let label = MODEL_SHORT[m] || m;
  if (e !== "default") label += "·" + (EFFORT_SHORT[e] || e);
  $("#btn-room").textContent = label;
}

function setDesk(d) {
  if (current) current._desk = d || null;
  const el = $("#chat-desk");
  const parts = [];
  if (d && d.live) {
    // 模型在右上角按鈕上：膠囊很窄（iPhone 上約 7 個中文字寬），這排再放模型名，權限模式與「桌機開著」就被切掉了
    const e = deskPick("effort");
    if (DESK_EFFORT[e]) parts.push(DESK_EFFORT[e]);
    if (DESK_MODE[d.mode]) parts.push(DESK_MODE[d.mode]);
  } else if (d && d.desktop) {   // 講這個對話：伺服器就跑在那台電腦上，電腦本身一定開著。從沒上過電腦的房間不顯示
    parts.push("電腦上沒開著");
  }
  el.textContent = parts.join("·");
  // 「桌機開著」只留一個亮點：360～390 寬配最長的模型名、思考力度與權限模式，四個字放不下（會被切成「桌機…」）
  const live = !!(d && d.live);
  if (live) el.insertAdjacentHTML("afterbegin", '<i class="live-dot"></i>');
  el.title = live ? "電腦上開著" : "";
  if (live) el.setAttribute("aria-label", ["電腦上開著", ...parts].join("·"));
  else el.removeAttribute("aria-label");
  el.classList.toggle("hidden", !live && !parts.length);
  updateRoomBtn();
}
