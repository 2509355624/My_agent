/* 强刷（2026-12-03 用户：「加一个强刷，现在依旧加载缓慢」）。
 *
 * 为什么需要：工作台的 css/js 现在按 `?v=` 做一年 immutable。好处是第二次
 * 进来零请求；坏处是「文件其实变了、版本号忘了改」，或者某次缓存里躺着一份
 * 坏的响应，就会一直拿到旧的那份，看着像「优化没生效」。隧道 + 手机浏览器
 * 的缓存层比桌面厚，出事也多半出在那儿。
 *
 * 做法：点按钮 → 跳到 `/workspace/?hb=<时间戳>`。5174 的壳子看到 `hb` 会把
 * 页面里所有 `?v=…` 改成 `?v=hb<时间戳>`，等于给整套前端换了新 URL，浏览器和
 * Cloudflare 都只能重新拉。画廊自己的接口也带上 `_h=<时间戳>`（列表、批量
 * 缩略图、直链），免得 ETag 协商又把旧的那份 304 回来。
 *
 * 只在带 `hb` 的那一次里生效；平时进页面 `WSHard.hb` 是空串，一个参数都不加。
 */
(function (global) {
  "use strict";

  var hb = (global.location.search.match(/[?&]hb=([0-9a-zA-Z]+)/) || [])[1] || "";

  function stamp() { return Date.now().toString(36); }

  function go() {
    global.location.href = "/workspace/?hb=" + stamp();
  }

  /* 给 URL 加 `_h`：已经有查询串就用 &，没有就用 ?。空 hb 原样返回。 */
  function bust(url) {
    if (!hb || !url) return url;
    return url + (url.indexOf("?") < 0 ? "?" : "&") + "_h=" + hb;
  }

  function mount() {
    var b = document.createElement("button");
    b.type = "button";
    b.id = "hardRefresh";
    b.title = "强刷：重新下载全部前端资源";
    b.textContent = "⟳ 强刷";
    /* 浮在右下、比输入栏高一点，别压住「AI 发送」。样式写死在这儿：
       这是个临时诊断入口，不值得为它加一条 css 依赖。 */
    b.style.cssText = [
      "position:fixed", "right:10px", "z-index:9999",
      "bottom:calc(env(safe-area-inset-bottom, 0px) + 84px)",
      "padding:7px 11px", "border-radius:15px", "cursor:pointer",
      "border:1px solid rgba(255,255,255,.18)",
      "background:rgba(20,20,26,.86)", "color:#e6e6ec",
      "-webkit-backdrop-filter:blur(6px)", "backdrop-filter:blur(6px)",
      "font:12px/1.2 -apple-system,'Segoe UI','Microsoft YaHei',sans-serif",
      "-webkit-tap-highlight-color:transparent"
    ].join(";");
    b.addEventListener("click", go);
    document.body.appendChild(b);
  }

  global.WSHard = { hb: hb, go: go, bust: bust };
  if (document.body) mount();
  else document.addEventListener("DOMContentLoaded", mount);
})(window);
