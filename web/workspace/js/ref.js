/* 参考图：输入栏上方那条缩略图、消息里的参考卡、上传、以及画廊的「画同款」。
   从 chat.js 拆出来的——那边原来是角色、上传、重放全挤在一起。

   口径（2026-11-27 用户拍板）：这里没有图生图，也**没有前端识图**。
   上传和「画同款」都只把图挂进这一轮的参考图；用户点发送时，图跟着他那句
   话一起交给后端的**多模态模型**，一次调用边看边写词
   （`direct_gen._tags_with_request`）。

   2026-11-27 之前是「前端先识一遍（填进输入框）+ 后端再拿这段中文转一遍」，
   两次调用而且第二次根本没看到图——用户原话：「一个识图模型，它本身就能
   拿到图片和用户的需求……两次调用反而是最亏的」。 */
(function (global) {
  "use strict";

  var S = { refs: [], quote: null };
  var el = {};
  /* 正在上传的张数：`send()` 见到 >0 就先别发——不然「图还没挂上就点了
     发送」会悄悄退化成一张纯文生图，用户只会觉得「我明明引用了它」。
     2026-11-27 之前它从没被加减过，`busy()` 恒 false，等于没挡。 */
  var pending = 0;

  function $(id) { return document.getElementById(id); }

  function isPrivateRef(id) {
    return typeof id === "string" && /^[A-Za-z0-9_-]{24,128}$/.test(id);
  }

  function imageUrl(item) {
    if (item.url) return item.url;
    return isPrivateRef(item.ref_id || item.id)
      ? "/api/gal/ref/" + encodeURIComponent(item.ref_id || item.id)
      : "/api/gal/img/" + item.id + "?s=t";
  }

  /* 参考卡一律挂在根消息区（跟 chat.js 的 box() 同一条规矩，理由见那边的
     注释：挂在子页里会被退页动画一起回收） */
  function box() {
    return document.getElementById("chat-scroll");
  }

  // ── 参考卡 ────────────────────────────────────────────

  /* 参考图挂在用户气泡后面，形状跟豆包一样：一条缩略图带，右上角能删。
     它只是「这一轮要带着的图」，真正发送时把 id 一起交给后端。 */

  /* 红字提示（2026-12-01 修）：以前只在「下一次报错」时才删旧的那条，
     上传成功、删图、发送都不会清，也没有超时——失败一次就永远挂在那儿，
     用户看到的「左下角红字一直在」就是这个。现在：
     · 成功/删图/发送都主动调 `killError()`
     · 12 秒自动消失
     · 右侧给个 ✕ 能立刻关掉 */
  var errTimer = null;

  function errHost() {
    return (el.bar && el.bar.parentNode) || null;
  }

  function killError(host) {
    var h = host || errHost();
    if (h) {
      var old = h.querySelector(".ref-error");
      if (old) old.remove();
    }
    if (errTimer) { clearTimeout(errTimer); errTimer = null; }
  }

  function localError(anchor, text, kind) {
    /* `anchor` 传进来的已经是「要挂红字的那一层」（upload 给的 `errHost()` 就是
       bar 的父节点）。这里**不能再往上取 parentNode**，否则红字挂到爷爷层、
       `killError()` 查爸爸层，成功/发送时清不掉——2026-12-01 实测就踩了：传大图
       成功之后旧红字一直不消失。 */
    var host = anchor || errHost();
    if (!host) return;
    killError(host);
    var msg = document.createElement("p");
    msg.className = "ref-error" + (kind ? " ref-error-" + kind : "");
    /* 文字和关闭键分开塞：`textContent` 赋值后 append 按钮，避免覆盖 */
    var span = document.createElement("span");
    span.textContent = text;
    msg.appendChild(span);
    var x = document.createElement("button");
    x.type = "button";
    x.className = "ref-error-x";
    x.setAttribute("aria-label", "关掉这条提示");
    x.textContent = "✕";
    x.addEventListener("click", function () { killError(host); });
    msg.appendChild(x);
    host.appendChild(msg);
    errTimer = setTimeout(function () { killError(host); }, 12000);
  }

  function paintRef(item) {
    global.WSChat.hideEmpty();
    var wrap = document.createElement("div");
    wrap.className = "refs";
    wrap.dataset.ref = item.id || "";
    /* `data-draft`：这张是「还没发出去的草稿」，发送后由 commit() 删掉。
       存档重放出来的参考卡（archive.js 的 restoreRef）不带这个标记——那是
       历史里那一轮的图，不该被发送动作顺手删掉。 */
    wrap.dataset.draft = "1";

    var img = document.createElement("img");
    img.alt = "参考图";
    img.src = imageUrl(item);
    img.addEventListener("click", function () {
      if (isPrivateRef(item.ref_id || item.id)) return;
      if (global.WSGallery) global.WSGallery.open({ id: item.wid }, item.id);
    });
    wrap.appendChild(img);

    var x = document.createElement("button");
    x.type = "button";
    x.className = "ref-x";
    x.setAttribute("aria-label", "移除这张参考图");
    x.textContent = "✕";
    x.addEventListener("click", function () {
      wrap.remove();
      drop(item.id);
    });
    wrap.appendChild(x);

    box().appendChild(wrap);
    global.WSChat.scrollBottom();
    return wrap;
  }

  /* 加一张参考图（画廊「画同款」、输入栏＋相册、替换漫画参考都走这里） */
  function addRef(item) {
    if (!item || !item.id) return;
    killError();   // 图挂上了，说明上一次失败已经翻篇
    /* 用户又选了一次同一张（相册重传、又点了一次画同款）：把之前恢复出来
       的「不算数」标记摘掉——他这次是真的要带上这张了。 */
    var had = S.refs.filter(function (r) { return r.id === item.id; })[0];
    if (had) { delete had.resumed; syncHint(); return; }
    S.refs.push(item);
    paintRef(item);
    global.WSChat.log({ k: "ref", wid: item.wid, id: item.id,
                        url: item.url || "" });
    /* 有图没字也能发（2026-11-27）：挂上图之后把发送键点亮。 */
    if (global.WSChat.syncSend) global.WSChat.syncSend();
  }

  /* 已经发出去的那张要留在「已发送」里，否则刷新后被 dropRef 一起删掉 */
  function clearRefs() {
    S.refs = [];
    syncHint();
  }

  /* 发送成功才把参考图从「待发送」移走：还压在输入栏里就等于下一句
     又带着同一张，用户会莫名其妙收到一张套着上一张图的图。

     顺手把存档里那几条 `k:"ref"` 记录删掉（2026-11-24 晚）：它们是「还没
     发出去的那张」的回执，发完了就没有意义。以前只从 S.refs 里摘掉、存档
     不动，于是每次刷新 restore 都会从存档尾巴把它们认回来——用户看到的
     就是「我什么都没选，引用图栏自己冒出来了」。

     **还要把消息区那张大缩略图删掉**（2026-11-25 用户报的 bug：「发送之后
     的图片还会留在我这个候选栏里面」）。`paintRef()` 把缩略图挂进了
     `#chat-scroll`（`.refs`，带 `data-ref`），那是「还没发出去的草稿」的
     样子；只清 `S.refs` 不清 DOM，气泡后面就永远杵着一张删不掉的图——
     而它对应的引用图栏（`#ref-bar`）已经空了，看着就像没发出去。

     已经拼进用户气泡的那份由 `addUser(text, refs)` 画的 `.bubble-refs`
     负责，它没有 `data-ref`，不会误删。 */
  function commit() {
    killError();   // 图已经发出去了，之前「没传上」的红字不该继续挂着
    global.sessionStorage.removeItem("ws_same_pending");
    global.sessionStorage.removeItem("ws_same_result");
    var ids = S.refs.map(function (r) { return r.id; });
    S.refs = [];
    /* 一次全查出来再按 id 挑：参考图通常只有一两张，但这里别为每张各扫一遍 DOM。 */
    var want = {};
    ids.forEach(function (id) { want[String(id)] = 1; });
    if (ids.length) {
      var host = box();
      Array.prototype.forEach.call(
        host ? host.querySelectorAll("[data-ref]") : [], function (n) {
          if (n.dataset.draft && want[String(n.dataset.ref)]) n.remove();
        });
    }
    if (ids.length && global.WSChat) global.WSChat.dropRefRecords(ids);
    syncHint();
    if (global.WSChat.syncSend) global.WSChat.syncSend();
  }

  /* 「画同款」：把画廊这张挂成这一轮参考图（用户 2026-11-23 定的口径——
     这里没有图生图）。调用方已经退回了聊天页，这里只负责挂图、切回图片
     生成、把光标放进输入框。

     **不再预读**（2026-11-27）：以前点一下就先调一次识图接口把描述填进
     输入框，用户点发送后后端又拿这段中文转一遍，两次调用里第二次根本没
     见过图。现在图跟着用户那句话一起交给多模态模型，一次出词。 */
  function useSame(work, itemId) {
    global.sessionStorage.removeItem("ws_same_pending");
    global.sessionStorage.removeItem("ws_same_result");
    if (global.WSCreate) global.WSCreate.setMode("img", true);
    addRef({ wid: (work && work.id) || 0, id: itemId || 0,
             url: itemId ? ("/api/gal/img/" + itemId + "?s=t") : "" });
    syncHint();
    var say = document.getElementById("say");
    if (say) {
      say.placeholder = "说说这张怎么改，不改就直接发送照着画";
      try { say.focus(); } catch (e) { /* 键盘弹不弹都不影响发送 */ }
    }
    global.dispatchEvent(new Event("resize"));
  }

  /* 撤掉一张：输入栏的缩略图、消息里那张参考卡、存档里那条记录一起删 */
  function drop(id) {
    killError();   // 换上别的图了，旧图那条失败提示就没意义
    global.sessionStorage.removeItem("ws_same_pending");
    global.sessionStorage.removeItem("ws_same_result");
    S.refs = S.refs.filter(function (o) { return o.id !== id; });
    global.WSChat.dropRef(id);
    syncHint();
    if (global.WSChat.syncSend) global.WSChat.syncSend();
  }

  /* 刷新时把存档里最后那条参考图认回来。**只记着，不显示。**

     以前这里会把那张挂回输入栏，等于「刷新一下，上一条消息用过的参考图
     又出现在待发送里」——用户 2026-11-24 报的就是这个。存档里那条 `ref`
     发送成功时就该用掉了，只是一直没人删它，于是每次都从存档尾巴上被
     认回来。现在恢复出来的带 `resumed`，syncHint 不画它。 */
  function rehydrate(m) {
    if (!m || !m.id) return;
    if (S.refs.some(function (r) { return r.id === m.id; })) return;
    S.refs.push({ wid: m.wid, id: m.id, url: m.url || "", resumed: true });
    if (!el.bar) el.bar = $("ref-bar");
    syncHint();
  }

  /* 输入框上方的小尾巴：显示这次带了哪些图、当前是什么模式。

     只画**真的在等发送**的那几张：恢复回来的（`resumed`）不算，用户碰过
     它们（再点一次、重新选图）才算自己的。 */
  function syncHint() {
    if (!el.bar) return;
    el.bar.innerHTML = "";
    var comic = global.WSCreate && global.WSCreate.mode() === "comic";
    var live = S.refs.filter(function (r) { return !r.resumed; });
    el.bar.hidden = !live.length && !S.quote;
    if (S.quote) {
      /* 引用：只挂缩略图 + 一行「引用提示词」，图本身不发给后端。
         发送时由 `gen_flow` 把 `quotePrompt()` 当 anchor 交上去。 */
      var qw = document.createElement("div");
      qw.className = "refs mini";
      var qimg = document.createElement("img");
      qimg.alt = "引用的图";
      qimg.src = global.WSGen ? global.WSGen.img(S.quote.file, "1m") : "";
      qw.appendChild(qimg);
      var qx = document.createElement("button");
      qx.type = "button";
      qx.className = "ref-x";
      qx.setAttribute("aria-label", "取消引用");
      qx.textContent = "✕";
      qx.addEventListener("click", function () { S.quote = null; syncHint(); });
      qw.appendChild(qx);
      el.bar.appendChild(qw);
      var qt = document.createElement("span");
      qt.className = "ref-mode";
      qt.textContent = "引用提示词";
      el.bar.appendChild(qt);
    }
    if (!live.length) return;
    live.forEach(function (r) {
      var wrap = document.createElement("div");
      wrap.className = "refs mini";
      var img = document.createElement("img");
      img.alt = "参考图";
      img.src = imageUrl(r);
      wrap.appendChild(img);
      var x = document.createElement("button");
      x.type = "button";
      x.className = "ref-x";
      x.setAttribute("aria-label", "移除这张参考图");
      x.textContent = "✕";
      x.addEventListener("click", function () { drop(r.id); });
      wrap.appendChild(x);
      el.bar.appendChild(wrap);
    });
    if (comic) {
      var tag = document.createElement("span");
      tag.className = "ref-mode";
      tag.textContent = "漫画参考";
      el.bar.appendChild(tag);
    }
  }

  /* 漫画卡片的记录由 create.js 改字段、这里统一落盘，免得两边各存一份 */
  function remember(rec) {
    S.msgs.push(rec);
    touch(rec);
  }

  function touch(rec) {
    if (global.WSStore) global.WSStore.save({ msgs: S.msgs });
    return rec;
  }

  // ── 上传参考图 ────────────────────────────────────────

  /* 浏览器里先缩到长边 1600 再传：原图几 MB 顺着上行推过隧道一张要十几秒，
     缩完 150KB 上下，服务端也就不用再编一次（见 gallery.append_upload）。

     2026-12-01 修（用户报「10MB 的图传不上去」）：原来是「缩一次就传，解不开就
     原样传」。两个漏洞：
     ① `im.onerror` 直接 `resolve(file)` —— 超大图（边长 >8192）或 HEIC 解不开时
        等于**完全没压缩**，原图顺着隧道硬推，推不动就报「网络断了」；
     ② 只有一档 1600/0.9，压完若仍偏大也照传，没有兜底。
     现在：三档梯度降（长边 / webp 质量），压到 ≤ 1.2MB 为止；解不开直接 reject，
     由调用方给一句「换 JPG/PNG」的人话，不再偷偷传原图。 */
  var MAX_UPLOAD_BYTES = 1.2 * 1024 * 1024;
  var SHRINK_STEPS = [[1600, 0.9], [1280, 0.8], [1024, 0.7]];

  function shrink(file) {
    return new Promise(function (resolve, reject) {
      var url = URL.createObjectURL(file);
      var im = new Image();
      im.onload = function () {
        var w = im.naturalWidth, h = im.naturalHeight;
        var i = 0;
        function step() {
          if (i >= SHRINK_STEPS.length) {
            URL.revokeObjectURL(url);
            reject(new Error("too_big"));
            return;
          }
          var cfg = SHRINK_STEPS[i++];
          var k = Math.min(1, cfg[0] / Math.max(w, h));
          var cv = document.createElement("canvas");
          cv.width = Math.max(1, Math.round(w * k));
          cv.height = Math.max(1, Math.round(h * k));
          cv.getContext("2d").drawImage(im, 0, 0, cv.width, cv.height);
          cv.toBlob(function (b) {
            if (!b) {
              /* 少数浏览器（老 Safari）不支持 canvas → webp，会回 null；
                 还有档就继续降，降到底仍拿不到就按「读不了」处理，
                 别谎报成「图太大」 */
              if (i >= SHRINK_STEPS.length) {
                URL.revokeObjectURL(url);
                reject(new Error("decode"));
                return;
              }
              step();
              return;
            }
            if (b.size <= MAX_UPLOAD_BYTES) {
              URL.revokeObjectURL(url);
              resolve(b);
              return;
            }
            step();
          }, "image/webp", cfg[1]);
        }
        step();
      };
      im.onerror = function () {
        URL.revokeObjectURL(url);
        reject(new Error("decode"));
      };
      im.src = url;
    });
  }

  function upload(file) {
    if (!file) return;
    pending++;
    /* 新一次上传先把上回的红字清掉：否则「传失败一次，再传成功」之后
       旧红字还挂着，看着像这次也没传上 */
    killError();
    var tip = global.WSChat.busyNote("正在传参考图…");
    var errorHost = errHost();
    shrink(file).then(function (blob) {
      var fd = new FormData();
      fd.append("file", blob, (file.name || "ref").replace(/\.[^.]+$/, "") + ".webp");
      /* `use=temp`（2026-11-24 用户定）：这张图只为「识图反推」活一下，
         不该进「我的作品」。服务端据此打上 use='temp'，所有作品列表都
         过滤掉它，24 小时后连文件带缓存一起清。
         以前不传这个字段，于是手机相册里的照片全被当成作品集攒在「我的」
         里——用户看到的是「我的作品里全是我拍的照片」。 */
      fd.append("use", "temp");
      return fetch("/api/gal/ref", {
        method: "POST", body: fd, credentials: "same-origin"
      }).then(function (r) { return r.json().catch(function () { return {}; }); });
    }).then(function (d) {
      if (tip) tip.remove();
      if (!d || !d.ok) {
        var e = (d && d.error) || "";
        if (/超过|太大|过大|too (large|big)/i.test(e)) {
          localError(errorHost, "参考图没传上去：" + e, "size");
        } else if (e) {
          localError(errorHost, "参考图没传上去：" + e, "server");
        } else {
          localError(errorHost, "参考图没传上去：服务端没回话，再点一次试试", "net");
        }
        return;
      }
      killError(errorHost);   // 成功就把上次的失败提示清掉
      // 私有 reference 不创建 work/item，前端只保存 ref_id 和私有 URL。
      if (d.ref_id) {
        addRef({ id: d.ref_id, ref_id: d.ref_id, url: d.url || imageUrl(d) });
        syncHint();
        return;
      }
      localError(errorHost, "参考图传上去了，但服务端没有返回 ref_id", "server");
    }).catch(function (err) {
      if (tip) tip.remove();
      /* 按真实原因分四种话，别一律说「网络断了」——用户看到的「网络有问题」
         很多时候其实是图太大或格式解不开 */
      var m = (err && err.message) || "";
      if (m === "too_big") {
        localError(errorHost, "这张图压完还是超过 1.2MB，先裁小或另存成 JPG 再传",
                   "size");
      } else if (m === "decode") {
        localError(errorHost, "这张图浏览器读不了（可能是 HEIC 或像素尺寸过大），"
                   + "先另存成 JPG/PNG 再传", "decode");
      } else {
        localError(errorHost, "参考图没传上去，网络断了一下，再点一次重试", "net");
      }
    }).then(function () { pending--; });
  }

  // ── 引用已出好的图（2026-11-27） ──────────────────────

  /* 卡片上的「引用」：引用的是**这张图当初用的那串提示词**，不是图的字节。

     用户 2026-11-27 定：AI 出一张图就有一串提示词；点引用 = 把那串词交给
     模型，我们接着说一句需求（「把这件衣服换成 JK 服」），模型在这串词上
     改写，然后**纯文生图重跑**。整条路没有图生图：不传图、不垫图、不识图，
     所以也不会因为渠道没有图生图骨架而报错。

     也因此这里既不取图也不上传（省掉一次 1MB 取图 + 一次 base64 上传），
     只记下 `{file, prompt}` 给输入栏上方挂个缩略图认人。 */
  function quoteCard(card) {
    var say = $("say");
    // 焦点必须在点击的同步栈里给；等异步回来再 focus，键盘不会弹。
    if (say) { try { say.focus(); } catch (e) { /* 忽略 */ } }
    var file = card && (card.file || (card.rec && card.rec.file));
    var prompt = card && (card.prompt || (card.rec && card.rec.prompt));
    if (!file) {
      if (global.WSChat) global.WSChat.sysNote("这张还没出来，等它画完再引用");
      return;
    }
    if (!prompt) {
      if (global.WSChat) global.WSChat.sysNote("这张没留下提示词，换一张引用");
      return;
    }
    S.quote = { file: file, prompt: prompt };
    syncHint();
  }

  /* 这一轮引用了哪串提示词（没引用就是空串）。`gen_flow` 提交时读它。 */
  function quotePrompt() {
    return S.quote ? S.quote.prompt : "";
  }


  function init() {
    el.bar = $("ref-bar");
    /* 两个老 key 是「画同款预读」留下的（描述、进行中标记）。2026-11-27
       起不预读了，也不跨刷新恢复那段描述——清掉，免得下次启动又冒出一段
       被自动填进输入框的旧文字。 */
    global.sessionStorage.removeItem("ws_same_pending");
    global.sessionStorage.removeItem("ws_same_result");
    syncHint();
  }

  global.WSRef = {
    init: init,
    add: addRef,
    clear: clearRefs,
    commit: function () { commit(); },
    list: function () { return S.refs.slice(); },
    useSame: useSame,
    upload: upload,
    quote: quoteCard,
    /* 引用的是「那张图的提示词」，提交时读一次、读走就清（gen_flow.submit）。 */
    quotePrompt: quotePrompt,
    clearQuote: function () { if (!S.quote) return; S.quote = null; syncHint(); },
    /* 还有引用图在路上：`send()` 拿它挡一下，别让用户发出没带图的请求。 */
    busy: function () { return pending > 0; },
    syncHint: syncHint,
    rehydrate: rehydrate
  };
})(window);
