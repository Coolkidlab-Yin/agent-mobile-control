/* claude-chat 前端 — main：啟動：事件綁定與第一次載入（必須最後載入）
   拆自 app.js；瀏覽器拿到的 /static/app.js 是伺服器把 static/js/ 依序接起來的（順序見 api.py 的 JS_PARTS）。 */
"use strict";

/* ---------- 啟動 ---------- */
$("#search").addEventListener("input", renderRooms);
$("#home-search").addEventListener("input", renderHome);
document.addEventListener("visibilitychange", () => {
  if (document.hidden) return;
  // 人在聊天室裡就不抓首頁（關房時會抓）；回前景不整份重載歷史，正在往上看的位置不會被拉到底
  if (!current) { loadRooms(true); return; }
  if (activeRun) {
    // iOS 切到背景後事件流常靜靜死掉、不會觸發 onerror：直接關掉，從已收到的下一則重接
    attachRun(activeRun.id, activeRun.next, true, activeRun.peer);
  } else if (watchTimer && watchTick) {
    watchTick();
  } else if (current.sid) {
    const room = current;
    api("/api/status").then((st) => {
      if (current !== room || activeRun) return;
      const info = st.running[current.sid];
      if (info) attachRun(info.run_id, info.n_events, true, info.peer);
      else loadHistory().then((d) => { if (d) startWatch(); }).catch(() => {});
    }).catch(() => {});
  }
});
roomsTimer = setInterval(() => { if (!document.hidden && !current && !homeLoading) loadRooms(true); }, 25000);
void roomsTimer;
loadRooms();
