/* 画廊网格的取图策略：把「早期独立画廊页」那套批量取缩略图搬过来。
 *
 * 为什么另起一个文件：`gallery.js` 顶到 600 行硬线
 * （`tests/test_workspace_gallery.py`），这段有分批、有兜底、有超时，塞不进。
 *
 * ## 原来的问题（2026-12-03 用户实测）
 *
 * 工作台的网格是每张卡一个 `<img src="/api/gal/img/{id}?s=t">`，一页 24 张
 * 就是 24 次独立请求。本机 20 毫秒无所谓，但走隧道（`*.trycloudflare.com`）
 * 每个请求要 1.3 秒，一屏就是「一张一张往下冒」。
 *
 * 旧画廊页（`web/gallery.html`）早就解决过：`/api/gal/thumbs?ids=…` 一次把
 * 12 张缩略图塞进 JSON（base64），一次往返全拿到。这里把那套拿过来：
 *
 *   1. 隧道下，首屏（视口 1.5 屏内）最多 12 张**先不挂直链**，等一次批请求
 *      回来再一次性填。不然二十几个半截请求会先把窄上行堵住，等于白传。
 *   2. 首屏以外照旧走直链 + 原生 `loading=lazy`——不在视口就不发请求，
 *      而且直链带一年 immutable，第二次打开是 0 请求。
 *   3. 2.5 秒后还没出来的（视口内，最多 8 张）再补一次批请求。
 *   4. 本机/局域网直连照旧逐张直链：那边单张 30 毫秒，批取反而多花一次上行。
 *
 * 批量失败就当没做，一律退回直链——宁可慢一点，不能空着。
 */
(function (global) {
  "use strict";

  var MEM = {};                 // "<id>:<mode>" → data URI（本页生命周期内复用）
  var TUNNEL = /\.trycloudflare\.com$/i.test(global.location.hostname || "");
  var HEAD = 12;                // 首屏先批多少张
  var FALLBACK = 8;             // 2.5 秒兜底补多少张
  var CHUNK = 12;               // /thumbs 单次上限 24，按 12 走

  /* 强刷那一次给所有图片 URL 也加 `_h`：缩略图原本也是一年 immutable，
     URL 不变就永远拿缓存里那份（哪怕那份是坏的）。 */
  function bust(u) { return global.WSHard ? global.WSHard.bust(u) : u; }

  function direct(id, mode) { return bust("/api/gal/img/" + id + "?s=" + mode); }
  function memKey(id, mode) { return id + ":" + mode; }

  /* 把一批 id 取成 data URI，存进 MEM。永远 resolve，失败静默。 */
  function prefetch(ids, mode, ms) {
    var need = [], seen = {}, jobs = [];
    ids.forEach(function (id) {
      if (!id || seen[id] || MEM[memKey(id, mode)]) return;
      seen[id] = 1;
      need.push(id);
    });
    if (!need.length) return Promise.resolve();
    for (var i = 0; i < need.length; i += CHUNK) jobs.push(need.slice(i, i + CHUNK));
    var all = Promise.all(jobs.map(function (chunk) {
      return fetch(bust("/api/gal/thumbs?ids=" + chunk.join(",") + "&s=" + mode),
                   { credentials: "same-origin" })
        .then(function (r) { return r.json(); })
        .then(function (d) {
          if (!d || !d.ok || !d.items) return;
          Object.keys(d.items).forEach(function (k) {
            MEM[memKey(k, mode)] = d.items[k];
          });
        })
        .catch(function () {});          // 预取失败就当没做
    }));
    /* 超时也往下走：慢不能把首屏一直钉在骨架屏上 */
    return Promise.race([
      all,
      new Promise(function (res) { setTimeout(res, ms || 8000); })
    ]);
  }

  function inHead(el) {
    var vh = global.innerHeight || 800;
    var r = el.getBoundingClientRect();
    return r.top < vh * 1.5 && r.bottom > -vh;
  }

  /* 2.5 秒后兜底：视口里还没出来的，掐掉直链改走批取。 */
  function sweep(entries, mode) {
    var vh = global.innerHeight || 800;
    var need = [], i, e, r;
    for (i = 0; i < entries.length; i++) {
      e = entries[i];
      if (!e.el.isConnected || e.el.complete) continue;
      r = e.el.getBoundingClientRect();
      if (r.bottom <= 0 || r.top >= vh) continue;        // 不在视口就不管
      need.push(e);
      if (need.length >= FALLBACK) break;
    }
    if (!need.length) return;
    need.forEach(function (x) { x.el.removeAttribute("src"); });
    prefetch(need.map(function (x) { return x.id; }), mode, 8000).then(function () {
      need.forEach(function (x) {
        if (!x.el.isConnected) return;
        var u = MEM[memKey(x.id, mode)];
        x.el.src = u || direct(x.id, mode);
      });
    });
  }

  /* entries: `[{ el: <img>, id: 封面 id }]`；mode 目前只有 `t`（网格）。 */
  function fill(entries, mode) {
    mode = mode || "t";
    entries = entries || [];
    if (!entries.length) return;

    if (!TUNNEL) {
      entries.forEach(function (e) { e.el.src = direct(e.id, mode); });
      return;
    }

    var head = [];
    entries.forEach(function (e) {
      if (head.length < HEAD && inHead(e.el)) { head.push(e); return; }
      e.el.src = direct(e.id, mode);
    });
    if (head.length) {
      prefetch(head.map(function (x) { return x.id; }), mode, 6000)
        .then(function () {
          head.forEach(function (x) {
            if (!x.el.isConnected) return;
            x.el.src = MEM[memKey(x.id, mode)] || direct(x.id, mode);
          });
        });
    }
    setTimeout(function () { sweep(entries, mode); }, 2500);
  }

  /* 页面上新挂上来的一批卡：找出还没挂 src 的 `<img data-id=…>`，
     交给 `fill` 按「本机直链 / 隧道首屏批取」处理。
     只认没有 src 的——已经出过的卡不重取，翻页追加时也不会重排前面的。 */
  function fillGrid(grid, mode) {
    if (!grid) return;
    var entries = [];
    Array.prototype.forEach.call(
      grid.querySelectorAll("img[data-id]"), function (img) {
        if (!img.getAttribute("src") && img.dataset.id) {
          entries.push({ el: img, id: img.dataset.id });
        }
      });
    fill(entries, mode);
  }

  /* 详情页预热（钩子沿用早期画廊页）：让后端先把这几张的 1600 预览算好，
     后台队列立刻返回。隧道上一次一图，预览现算 0.3 秒 + 往返 1.3 秒，
     不预热就是翻一张顿一下。上限 24 由服务端兜。 */
  function warm(ids) {
    if (!ids || !ids.length) return;
    try {
      fetch("/api/gal/warm", {
        method: "POST", credentials: "same-origin",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ ids: ids })
      }).catch(function () {});
    } catch (e) { /* 预热失败不影响看图 */ }
  }

  global.WSPics = { fill: fill, fillGrid: fillGrid, warm: warm, tunnel: TUNNEL };
})(window);
