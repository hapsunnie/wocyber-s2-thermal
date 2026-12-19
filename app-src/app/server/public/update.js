/**
 * 页面顶部更新提示条 —— 只做「有新版本就说一声」，安装动作统一在「在线升级」卡片里。
 * 样式全部沿用主面板：sticky 条用 --glass2/--stroke，文字用 --warn，按钮用原生 button。
 * 数据：GET /api/update/check?cached=1（只读本地缓存，页面打开时不联网）。
 */
(function () {
  "use strict";

  var BAR = "s2u-bar";
  var KEY = "s2u-dismiss";          /* 记住用户点过「忽略」的版本组合 */

  function esc(s) {
    return String(s == null ? "" : s).replace(/[&<>"']/g, function (c) {
      return { "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c];
    });
  }

  function api(url) {
    return fetch(url, { credentials: "same-origin" }).then(function (r) { return r.json(); });
  }

  function parts(info) {
    var out = [];
    if (info.has_update) out.push("S2 硬件管家 v" + esc(info.latest));
    var s = info.system || {}, h = info.heal || {};
    if (s.available) out.push("基础包 v" + esc(s.latest));
    if (h.available) out.push("自愈包 v" + esc(h.latest));
    return out;
  }

  function hide() {
    var b = document.getElementById(BAR);
    if (b) b.remove();
  }

  function goto() {
    hide();
    var sec = document.querySelector('main.grid > section[data-s2c-anchor="update"]');
    if (!sec || sec.hidden) {
      alert("「在线升级」卡片还没装。\n把卡片装到 /usr/local/share/s2-cards/update 后刷新本页即可。");
      return;
    }
    sec.scrollIntoView({ behavior: "smooth", block: "center" });
    sec.animate && sec.animate(
      [{ outline: "2px solid var(--warn)" }, { outline: "2px solid transparent" }],
      { duration: 1400 });
  }

  function show(info) {
    var ps = parts(info);
    if (!ps.length) return;
    var sig = ps.join("|");
    try { if (localStorage.getItem(KEY) === sig) return; } catch (e) {}

    hide();
    var b = document.createElement("div");
    b.id = BAR;
    b.className = "s2u-bar";
    b.style.cssText = [
      "position:sticky", "top:0", "z-index:60", "display:flex", "gap:12px",
      "align-items:center", "justify-content:center", "flex-wrap:wrap",
      "padding:9px 14px", "margin:0 0 10px",
      "background:var(--glass2)", "border-bottom:1px solid var(--stroke)",
      "font:600 12px/1.5 var(--mono)", "color:var(--warn)", "letter-spacing:.02em"
    ].join(";");
    b.innerHTML =
      '<span style="color:var(--warn)">↑ 有新版本</span>' +
      "<span>" + ps.join(" · ") + "</span>" +
      '<button type="button" data-a="go">去更新</button>' +
      '<button type="button" class="ghost" data-a="no">忽略</button>';
    document.body.insertBefore(b, document.body.firstChild);

    b.querySelector('[data-a="go"]').onclick = goto;
    b.querySelector('[data-a="no"]').onclick = function () {
      try { localStorage.setItem(KEY, sig); } catch (e) {}
      hide();
    };
  }

  function boot() {
    api("/api/update/check?cached=1").then(function (info) {
      if (!info) return;
      if (info.ok) show(info);
    }).catch(function () { /* 更新服务不可用不影响管家本身 */ });
  }

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", boot);
  } else {
    boot();
  }
})();
