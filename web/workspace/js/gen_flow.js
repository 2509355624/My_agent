/* 生图这一趟「干活的」部分：提交、轮询、挂/摘「终止」。
   这里不画任何东西——卡片长相在 card.js，图在 shot.js，存档怎么落由 chat.js
   的回调决定。两条硬口径：同一份词连点「重画」不许越点越多张空卡；排队中 /
   报错只是一行字，不占 3:4 的大壳（is-idle，见 card.js）。 */

(function (global) {
  "use strict";

  var POLL_MS = 2000, NOTE_RUN = "正在跑，画好会自动弹出来";
  var MAX_FAIL = 5;         // 连续失败这么多次就停轮询，别无限打接口
  /* status 里查不到这张时的宽容期（两台设备开着，一台刷新不该判死） */
  var GHOST_MS = 15 * 1000;
  /* 状态只认服务端（2026-11-27）：和跑图台 / 漫画台同构，前端不再自己
     计时判死——图画好了就是画好了，隔多久重进、谁的本地时钟都一样。 */

  /* chat.js 注入的回调（都必需：少一个这里就该报错，不能静默死循环） */
  var H = {
    state: null,      // () → {pending, timer, fails, msgs, cards}
    save: null,       // () → 落盘存档
    patch: null,      // (rec, fields) → 回写服务端那条
    newCard: null,    // (prompt, skill, rec) → 卡片
    spawn: null,      // (card) → 挂 3:4 占位
    showImage: null,  // (card, job) → 出图
    fail: null,       // (card, msg, stuck) → 失败态
    sysNote: null,
    newId: null,      // (prefix) → 记录稳定 id（存档按它原位更新）
    busyTip: null,    // 限流这类一次性提示：闪一下就消失，不落存档
    dropCard: null,   // 撤掉一张没排上队的临时卡（连用户气泡一起）
    scroll: null,     // () → 滚到底（出图 / 判失败之后）
    say: null,        // (text) → 大大怪说的一句话（见 sayBack）
    redraw: null      // (card) → 重画（失败提示上那颗按钮）
  };

  function bind(hooks) {
    Object.keys(hooks || {}).forEach(function (k) {
      if (k in H) H[k] = hooks[k];
    });
  }

  function S() { return H.state(); }

  /* 写卡片上的状态行（带不带转圈由 `run` 定，见 card.js 的 setNote）。
     `card.noted` 记最后一次写进去的那句，用来避免每 2 秒重置一次动画。 */
  function paintNote(card, text, bad, run, queue) {
    if (!card || !card.note) return;
    /* `queue` 是**徽章文字**（"正在排队" / "正在画了" / "正在跑"），false = 不用
       胶囊。比较要连徽章一起比：正文没变、徽章变了（排队 → 开画）也得重画。 */
    var q = queue === true ? "正在排队" : (queue || "");
    if (card.noted !== text || String(card.notedQ || "") !== q) {
      if (global.WSCard && global.WSCard.setNote) {
        global.WSCard.setNote(card.note, text,
                             { bad: !!bad, run: run !== false, queue: queue });
      } else {
        card.note.hidden = false;
        card.note.className = "note" + (bad ? " err" : "") + (q ? " queue" : "");
        card.note.textContent = text;
      }
      card.noted = text;
      card.notedQ = q;
    }
  }

  /* ── 卡片收尾：出图 / 失败（2026-11-25 从 chat.js 搬过来）

     这两件事本来就是「一张卡走到终点」的收尾，跟轮询/判超时是同一条命；
     放在 chat.js 那边只能靠 `H.showImage` / `H.fail` 两个钩子回跳，绕一圈
     还让那边顶着 600 行上限。搬过来之后 `H` 上那两个位置只留「测试或别处
     想改口径时覆盖」的作用，不注入就用这里默认的实现。 */

  /* 出图：把占位块换成真图，记下 file，挂上三个按钮。 */
  function showImage(card, job) {
    /* 同一张卡可能被两条路同时认领（tick 里看 status + 回到前台时的 heal），
       两边都走到这里就会往卡里塞第二张图。已经有图 / 没有文件名就直接收工。 */
    if (!card || !job || !job.file || card.img) return;
    var img = global.WSShot.shotEl(job.file);
    /* 这一次 error 多半不是图丢了（2026-11-27 实测）：`fit=1m` 要现场把
       9.6 MB 的原图缩成 WebP，服务端到 22:40:32 才回 200，手机端加载先
       超时判死，用户看到的就是「图不在了」。等两秒换一条新地址重取——那时
       缩略图已经写进 `state/gallery_cache`，第二次是秒回；只有第二次还
       失败才算真的取不到。
       重取必须换 URL（加 `&r=`）：同一条地址浏览器可能直接复用那份失败
       结果，根本不会重发请求。`loading` 也改 eager——懒加载会压着不请求。 */
    var retried = false;
    img.addEventListener("error", function () {
      if (!retried) {
        retried = true;
        img.loading = "eager";
        global.setTimeout(function () {
          img.src = global.WSGen.img(job.file, global.WSShot.FIT)
                    + "&r=" + Date.now();
        }, 2500);
        return;
      }
      /* 第二次还失败：别再引导「重画」——原图一直在盘上，刷新就能看到，
         重画只会白跑一张 GPU。 */
      if (global.WSChat && global.WSChat.sysNote) {
        global.WSChat.sysNote("这张图没加载出来，刷新页面就能看到");
      } else {
        failUserLine(card, "这张图没加载出来，刷新页面就能看到");
      }
    });
    if (card.ph) card.ph.parentNode.replaceChild(img, card.ph);
    else card.body.appendChild(img);
    card.ph = null;
    card.img = img;                 // 留个引用：下载/预览都靠它
    if (card.fill) card.fill();     // 有图了：空壳变回真卡片
    card.note.hidden = true;
    /* 把状态行**彻底**收掉：隐藏之外还要摘掉 `running`（那一类带着转圈
       图标的动画）和转圈图标本身。只 hidden 的话，下一轮 tick 万一又把这张
       卡捞回来，画出来的第一帧还是「图标在转」的样子——用户看到的就是
       「图已经出来了，卡片还在转圈」。 */
    if (global.WSCard && global.WSCard.setNote) {
      global.WSCard.setNote(card.note, "", { run: false });
      card.note.hidden = true;
    }
    if (card.stop) card.stop.hidden = true;
    if (card.userNode && global.WSCard) {
      global.WSCard.clearFailLine(card.userNode);
    }
    card.file = job.file || "";
    card.since = 0;
    card.noted = "";
    /* 复制源以**服务端实际喂给工作流的那串 tags** 为准（2026-11-27 用户
       实测：点复制拿到的是用户原话，不是出图用的英文提示词）。提交那一刻
       `submit()` 先 H.save(rec) 把原话推上去，`attach()` 再改成 tags，两次
       写档并发时原话版可能后落地把 tags 盖掉；刷新 / 换设备从档恢复就是
       原话。出图这一刻拿 status 回执里的 `job.prompt`（权威 tags）再覆盖
       一次，并跟 file 一起原子落档——当场复制、重进复制都是 tags。*/
    if (job.prompt) {
      card.prompt = job.prompt;
      if (card.rec) card.rec.prompt = job.prompt;
    }
    buildActs(card);
    if (card.rec) {
      card.rec.file = job.file;
      card.rec.note = "";
      card.rec.err = false;
      /* 先在服务端存档里把这条从「排队中」改成「已出图」，再清掉 job：
         只清本地不写服务端的话，换设备登录读回来的还是「排队中…」
         （用户 2026-11-24 看到的那张假卡就是这样留下的）。 */
      if (H.patch) H.patch(card.rec, { file: job.file, note: "", err: false,
                                       prompt: card.rec.prompt, job: "" });
      card.rec.job = "";
      if (H.save) H.save(null);
    }
    clearFrom(card);
    if (H.scroll) H.scroll();
  }

  /* 重画出来的那张有结果了：把「源头」那张卡下留着的「已提交重画，正在
     排队…」收掉（2026-11-28）。没有这一步，那行会一直挂成假消息——图已经
     出来了它还说在排队。失败时同样收：新卡自己会往新气泡下挂新的提示。 */
  function clearFrom(card) {
    if (card && card.fromCard && card.fromCard.userNode && global.WSCard) {
      global.WSCard.clearFailLine(card.fromCard.userNode);
    }
  }

  /* 失败 / 超时：卡住给重试，普通失败给重画。 */
  function fail(card, msg, stuck, noRetry) {
    disarmStop(card);
    card.since = 0;
    card.noted = "";
    /* 失败提示只挂在用户那条消息下面、且只留一条（用户 2026-11-25：
       「红色警告会刷屏……点重画按钮就消失」）。AI 卡片这边不再写红字、
       不再放重试按钮——反复点重画时原来每次都会刷一行红字 + 一颗按钮。 */
    card.note.hidden = true;
    card.note.textContent = "";
    /* 同 showImage：收尾就把转圈动画类一起摘掉，别留一个「停不下来」的容器 */
    if (global.WSCard && global.WSCard.setNote) {
      global.WSCard.setNote(card.note, "", { run: false });
      card.note.hidden = true;
    }
    if (card.acts) { card.acts.innerHTML = ""; card.acts.hidden = true; }
    failUserLine(card, msg || "这张没画出来，点重画再来一次", noRetry);
    /* 没出图的卡退回空闲态，别留 3:4 的大空壳；出过图的留图不动。 */
    if (card.ph) {
      card.ph.remove();
      card.ph = null;
      if (card.node) card.node.classList.add("is-idle");
    }
    if (card.rec) {
      card.rec.note = msg || "这张没画出来";
      card.rec.err = true;
      if (H.patch) H.patch(card.rec, { job: card.rec.job || "",
                                       note: card.rec.note, err: true });
      card.rec.job = "";
      if (H.save) H.save(null);
    }
    clearFrom(card);
    if (H.scroll) H.scroll();
  }

  /* 大大怪回了一句话（2026-11-26 用户拍板：「聊天气泡回一句」）。

     这张图卡没排上任务，留着只会是个空壳——撤掉它，把用户那条气泡留下来
     （他确实说了这句话），下面接一条 AI 消息。存档里把这条 img 记录换成
     `k:"say"`，刷新后还是一问一答的样子，而不是「说了句话、卡片没了」。 */
  function sayBack(card, rec, text) {
    disarmStop(card);
    if (card && card.rec) card.rec.job = "";
    /* ⚠️ 不能用 `H.dropCard`（那是 redraw.drop）：它会把用户那条气泡一起
       删掉。这里用户是**说了话的**，只是这句不用画，气泡得留着——否则
       屏幕上只剩大大怪一句没头没尾的话。 */
    if (card && card.node && card.node.parentNode) {
      card.node.parentNode.removeChild(card.node);
    }
    if (rec) {
      var at = S().msgs.indexOf(rec);
      if (at >= 0) {
        S().msgs.splice(at, 1);
        if (H.save) H.save(null);
      }
      if (S().cards) S().cards["delete"](rec);
    }
    if (H.say) H.say(text);
    if (H.scroll) H.scroll();
  }

  /* 把失败提示贴到这张卡对应的用户消息下。找不到（存档重放还没配对）
     就不画——宁可少一条提示，也不刷屏。点重画时由重排流程撤掉它。 */
  function failUserLine(card, msg, noRetry) {
    var host = card.userNode;
    if (!host || !global.WSCard) return;
    global.WSCard.failLine(host, msg, function () {
      if (card && H.redraw) H.redraw(card);
    }, noRetry);
  }

  /* 出图后那三个按钮（「重画 / 下载」的落点在 chat.js），这里只转发。 */
  function buildActs(card) {
    if (global.WSChat && global.WSChat.buildActs) global.WSChat.buildActs(card);
  }

  // ── 提交 ──────────────────────────────────────────────

  /* refs：这一轮要带上的参考图 id。生图接口本身是按描述出图，参考图随请求
     一起交给后端（它按渠道能力决定用不用），前端不自己拼提示词。
     `described`（2026-11-24）：这些参考图**已经读成描述写进 prompt 了**
     （「画同款」就是这种）。带上它，后端就不再识一次图——用户确认过的
     口径是「不再识，用输入栏那段」。 */
  /* `route`（2026-11-26）：走哪条接口。
       - 默认 `"submit"`：翻译后直通。「词已经定了、就是要这张图」的请求
         （重画 / 画同款 / 失败重排）走它，不再让模型判一遍意图。
       - `"ask"`：聊天页那句话，交给大大怪判意图——跟 QQ 私聊同一条转译、
         同一份 6 轮历史。它可能回一句「这轮不用画」，那时卡片撤掉、
         把那句显示成一条 AI 消息（用户 2026-11-26 拍板选的那条口径）。 */
  function submit(prompt, skill, refs, described, userNode, defer, finalPrompt,
                  route) {
    if (!skill) {
      H.sysNote("还没拿到渠道列表，去跑图台看一眼再回来");
      return null;
    }
    /* 每条消息独立提交，数量限制由后端按用户执行。 */
    /* `anchor`（2026-11-27）：这一轮是从哪串提示词改的。卡片上的「引用」
       记的是「这张图当初的提示词」，不是图的字节——用户接着说一句需求，
       模型在这串词上改写、纯文生图重跑。读一次就清掉输入栏那个引用，
       存进 rec 里，重画（restart）还能带着同一份。 */
    var anchor = (global.WSRef && global.WSRef.quotePrompt)
      ? global.WSRef.quotePrompt() : "";
    if (anchor && global.WSRef.clearQuote) global.WSRef.clearQuote();
    var rec = { k: "img", cls: "", prompt: prompt, ask: prompt, skill: skill,
                id: H.newId ? H.newId("img") : "",
                refs: (refs || []).slice(),
                anchor: anchor,
                described: !!described,
                route: route === "ask" ? "ask" : "",
                userId: userNode ? (userNode._wsUserId || "") : "",
                userText: userNode ? (userNode._wsUserText || "") : "",
                job: "", file: "", note: "正在提交…", err: false };
    var card = H.newCard(prompt, skill, rec);
    card.rec = rec; S().cards.set(rec, card);
    // 卡片自己记住参考图：点「重画」要按同一份角色重来，不能悄悄丢图
    card.refs = rec.refs;
    card.described = !!described;
    if (userNode) card.userNode = userNode;
    /* 气泡节点只挂在卡片上，**不进记录**（2026-11-25 修）：记录会被
       JSON.stringify 推到服务端存档，DOM 节点一旦挂进去，存档里就多出一份
       `{"_wsUserId":…,"_wsUserText":…,"_failLine":null}`——那串 `_wsUserText`
       正是整段提示词，用户随手一问「反推」就能把 500 字的 tags 存两遍。
       存档里只有 userId / userText 这两个字符串，见下面几行。 */
    card.since = Date.now();       // 超时从这里起算，见 tick()
    card.noted = "正在提交…";
    rec.userText = userNode ? (userNode._wsUserText || "") : "";
    rec.userId = userNode ? (userNode._wsUserId || "") : "";
    rec.finalPrompt = !!finalPrompt;
    H.save(rec);
    if (defer) { card.submitting = true; return card; }
    fire(card, rec, refs, described);
    return card;     // 只有真新建了卡片，调用方才该留下那条蓝色消息
  }

  function continueSubmit(card, refs, described) {
    if (!card || !card.rec || S().cards.get(card.rec) !== card) return null;
    fire(card, card.rec, refs || card.rec.refs, described);
    return card;
  }

  /* 复用一张已有的卡再排一次（restore 与「失效了就重排」还留着）。
     注意：用户点「重画」不走这里——那条路径一律在列表底部新开一张，
     见 redraw.js 头注释（2026-11-25 用户实测的 bug）。 */
  function restart(card, rec, refs, described) {
    if (refs && refs.length) {
      rec.refs = refs.slice();
      rec.described = !!described;
    }
    if (!card) {
      var fresh = H.newCard(rec.prompt, rec.skill, rec);
      fresh.rec = rec;
      fresh.refs = rec.refs || [];
      fresh.described = !!rec.described;
      /* `rec.userNode` 是**存档里的旧版**（早期代码把 DOM 节点写进了记录，
         见 submit 里的注释），不认它；气泡由调用方按 userId 重新配。 */
      fresh.userNode = null;
      fresh.since = Date.now();
      S().cards.set(rec, fresh);
      rec.job = "";
      rec.file = "";
      rec.note = "正在提交…";
      rec.err = false;
      fire(fresh, rec, rec.refs, rec.described);
      return;
    }
    if (card.userNode) global.WSCard.clearFailLine(card.userNode);
    card.refs = rec.refs || [];
    card.described = !!rec.described;
    card.since = Date.now();
    card.noted = "正在提交…";
    rec.job = "";
    rec.file = "";
    rec.note = "正在提交…";
    rec.err = false;
    if (card.img) { card.img.remove(); card.img = null; }
    card.acts.innerHTML = "";
    card.acts.hidden = true;
    card.say("排上队就告诉你", false, true, "正在提交");   // 等判意图这段也是胶囊
    global.WSCard.flash(card);
    H.save(rec);
    H.patch(rec, { job: "", file: "", note: "正在提交…", err: false });
    fire(card, rec, rec.refs, rec.described);
  }

  /* 真正把请求发出去（submit / restart 共用）。

     `rec.route === "ask"` 时走 `/api/gen/ask`：那是聊天页那句话，交给
     大大怪判意图（跟 QQ 私聊同一条转译、同一份 6 轮历史）。它可能回一句
     「这轮不用画」——那时这张卡不该留（用户没要到图，留个空壳只会碍事），
     把那句话播成一条 AI 消息，并把这条记录标成 `k:"say"` 收进存档。 */
  function fire(card, rec, refs, described) {
    card.submitting = true; card.say("排上队就告诉你", false, true, "正在提交");
    var ask = rec.route === "ask";
    var body = { skill: card.skill, prompt: card.prompt };
    if (refs && refs.length) {
      body.refs = refs;
      // 读过了就别让后端再读一遍，也别把同一段描述拼第二遍
      if (described) body.ref_described = true;
    }
    if (rec.finalPrompt) body.prompt_is_final = true;
    // 记录 id 一起交上去（2026-11-26）：结束那一刻服务端靠它把图盖回档位。
    if (rec.id) body.rec = rec.id;
    // 「同步发 QQ」（2026-11-27）：开关在输入区右端，登录用户默认勾上。
    if (global.WSSync && global.WSSync.on()) body.qq_sync = true;
    // ask 吃的是**用户原话**（判意图、判是不是在改上一张）；submit 不看它。
    if (ask) {
      body.text = rec.ask || card.prompt;
      /* 引用提示词（2026-11-27）：原词随请求交上去，后端把它当「上一张的
         提示词」喂给主模板——模型改词、纯文生图重跑。**不带图**，所以
         不会掉进图生图那条路，也不会再报「这个渠道不支持图生图」。 */
      if (rec.anchor) body.anchor = rec.anchor;
    }
    var sent = ask ? global.WSGen.ask(body) : global.WSGen.submit(body);
    sent.then(function (d) {
      card.submitting = false;
      if (d && d.ok && d.say && d.reply) {
        sayBack(card, rec, d.reply);
        return;
      }
      if (!d || !d.ok) {
        /* 限流（还在画 / 人太多）：只是一次性提示，不落失败行、不留卡。
           否则连点几下就挂一摞「上一张还在画」的红字，越积越多。 */
        if (d && d.busy) {
          clearFrom(card);          // 旧卡那行「已提交重画…」别留着假排队
          if (H.dropCard) H.dropCard(card, rec);
          if (H.busyTip) H.busyTip(d.error || "前面还有图在画，等一下再发");
          return;
        }
        /* 服务端说「访客额度用完了」（2026-11-28）：把本地的额度数一起归零，
           输入栏那两个发送键才会跟着变灰。否则它会一直亮着，用户还能接着点，
           只是每次都被后端退一张小字——就是这次实测的那条 bug。 */
        if (d && d.visitor && global.WSVisitor) {
          global.WSVisitor.syncLeft(0);
        }
        /* 没拿到应答 ≠ 服务端说不行（2026-11-26）。这条必须先分流，否则
           一次断网就把「其实已经排上队、甚至已经出图」的那张写成了失败卡
           ——用户实测：图在 output 里好好的，回来只有一句「网络断了」。 */
        if (d && d.offline) {
          if (global.WSArchive && global.WSArchive.revive) {
            global.WSArchive.revive(card, rec);
          } else {
            fail(card, "提交没成功，检查网络后点重试", true);
          }
          return;
        }
        fail(card, (d && d.error) || "没排上队");
        return;
      }
      if (!d.job || !d.job.id) {
        // 接口说 ok 却没给任务号，也没给一句回话：不能留一张永远转圈的卡。
        fail(card, "没排上队，重发一次试试");
        return;
      }
      /* 访客额度（2026-11-26）：服务端在提交那一刻扣，回执里带 `left`。
         这里只做显示，不做判断——额度真不够时上面那条 `!d.ok` 已经接住了。 */
      if (d.job.visitor && global.WSVisitor) {
        global.WSVisitor.syncLeft(d.job.visitor_left);
      }
      /* 挂牌 → 进 pending → 开始轮询：和「断网后按时间认领回来」是同一段，
         放在 archive.js 的 `attach`（两处各写一份，早晚一处改了一处没改）。 */
      global.WSArchive.attach(card, rec, d.job);
    })["catch"](function () {
      card.submitting = false;
      /* 这一支是**代码自己炸了**（不是网络），照旧判失败——真没排上。 */
      fail(card, "提交失败，检查网络后点重试", true);
    });
  }

  // ── 终止 ──────────────────────────────────────────────

  /* 挂上「终止」：只有在卡片真的还挂着任务时才露出来（出图 / 失败时
     `disarmStop` 收起来）。点了就把本台的 job 取消——服务端会把排队中那张
     摘掉、正在跑那张定向掐停，并且**不投递**。 */
  function armStop(card) {
    var b = card.stop;
    if (!b) return;
    b.hidden = false;
    b.disabled = false;
    b.textContent = "终止";
    b.onclick = function () {
      if (!card.job) { b.hidden = true; return; }
      b.disabled = true;
      b.textContent = "停止中…";
      global.WSGen.cancel(card.job).then(function (d) {
        if (!d || !d.ok) {
          b.disabled = false;
          b.textContent = "终止";
          if (d && /结束了/.test(d.error || "")) disarmStop(card);
          return;
        }
        card.note.hidden = false;
        paintNote(card, "正在停，稍等…");
      })["catch"](function () {
        b.disabled = false;
        b.textContent = "终止";
      });
    };
  }

  function disarmStop(card) {
    if (card.stop) { card.stop.hidden = true; card.stop.onclick = null; }
    card.job = "";
  }

  // ── 轮询 ──────────────────────────────────────────────

  function startPoll() {
    if (S().timer) return;
    S().fails = 0;
    S().timer = setInterval(tick, POLL_MS);
  }

  function stopPoll() {
    if (S().timer) { clearInterval(S().timer); S().timer = null; }
  }

  /* 把一张卡从「还在跑」里摘干净（按卡片认，不按 id 认）。

     为什么不能只 `delete S().pending[id]`：同一张卡可能同时挂在多个
     id 下（认领回来时会换一次号，`restore` 也会按它自己的键塞进去），
     只删一个键，剩下的那个下一次 tick 还会把它捞出来，于是图出来了卡片
     仍在转圈。这里按对象身份清，一次清干净。 */
  function forget(card) {
    var pending = S().pending;
    Object.keys(pending).forEach(function (k) {
      if (pending[k] === card) delete pending[k];
    });
    card.since = 0;
    card.job = "";
  }

  /* 兜底巡检（2026-11-29）：pending 被误清空时把卡重新挂回来。

     什么时候会误清：① 同一张卡先后挂了两个任务号（`continueSubmit` /
     `restart` 复用卡片），旧任务出图那一刻 `forget(card)` 按对象身份清键，
     把新任务的键一起摘掉；② 重进页面时 `pending[""]` 这种空任务号被塞进来，
     GHOST_MS 到点判死又删键。两种情况下 `pending` 都会变空 → `stopPoll()`
     收工，而真正还在跑的那张再也没人问状态，永远停在「正在跑」。

    判据只看 `card.job`：出图 / 失败 / 终止收尾时 `forget()` 会把它清空，
     所以这里不会把已经走完的卡复活成「还在跑」。 */
  function rewatch() {
    var cards = S().cards, n = 0;
    if (!cards || !cards.forEach) return 0;
    cards.forEach(function (c) {
      if (!c || !c.job) return;
      if (S().pending[c.job] === c) return;
      S().pending[c.job] = c;
      n += 1;
    });
    return n;
  }

  /* 回到前台先自愈一次（2026-12-01）。

     用户的实际用法：提交完把浏览器滑到后台，等 QQ 收到图再回来。手机 / 浏览器
     在后台会把下面这个 2 秒定时器停掉，等于「没人去问状态」；回来那一刻，内存
     里的任务可能已经被淘汰、或服务端重启过，tick 一查就是「查不到」——可图其实
     早就写进账本和服务端存档了。

     所以回到前台别先信 status：拿每张卡的记录 id（+ 任务号）去 `/api/gen/adopt`
     精确认一次。认到 done 直接铺图，认到还在跑就把任务号接回来继续轮询。同一张
     卡 60 秒内只问一次，别每次切页都打接口。 */
  var HEAL_MIN_MS = 60 * 1000, HEAL_MAX = 8;

  function heal() {
    var cards = S().cards, todo = [], now = Date.now();
    if (!cards || !cards.forEach) return 0;
    cards.forEach(function (c) {
      if (!c || !c.rec || c.img) return;
      if (c.rec.err || c.rec.file) return;
      if (!c.rec.job && !c.rec.id) return;
      if (c.healAt && now - c.healAt < HEAL_MIN_MS) return;
      todo.push(c);
    });
    todo.slice(0, HEAL_MAX).forEach(function (c) {
      c.healAt = now;
      global.WSGen.adopt(0, c.rec.id || "", c.rec.job || c.job || "")
        .then(function (d) {
          if (!d || !d.ok || !d.job) return;
          var j = d.job;
          if (j.state === "done" && j.file) {
            disarmStop(c); showImage(c, j); forget(c);
            return;
          }
          if (j.state === "error" || j.state === "cancelled") {
            disarmStop(c); fail(c, j.error || "这张没出来"); forget(c);
            return;
          }
          if (!j.id) return;
          /* 还在跑：把任务号接回来（可能和原来那个不是同一个），继续轮询 */
          if (c.job && c.job !== j.id) delete S().pending[c.job];
          c.job = j.id;
          c.rec.job = j.id;
          S().pending[j.id] = c;
          armStop(c);
          startPoll();
          tick();
        })["catch"](function () { /* 问不到就交给 tick 那条宽容期，别在这里猜 */ });
    });
    return todo.length;
  }

  /* 宽容期到了、status 里还是没有这张：别直接判死。

     先按记录 id / 任务号去 `adopt` 精确认一次（后端现在会翻账本，见
     `_ledger_find`）——页面挂后台时图往往已经画好了，只是内存里那张被淘汰。
     真认不到才给一句提示，而且**不挂「重画」按钮**：那颗按钮点一下就是一发
     真提交，用户就是这么「多跑一张」的。 */
  function judgeDead(card, id) {
    if (!card || card.judging) return;
    card.judging = true;
    var rec = card.rec || {};
    global.WSGen.adopt(0, rec.id || "", rec.job || card.job || id || "")
      .then(function (d) {
        card.judging = false;
        var j = d && d.ok && d.job;
        if (j && j.state === "done" && j.file) {
          disarmStop(card); showImage(card, j); forget(card);
          return;
        }
        if (j && (j.state === "error" || j.state === "cancelled")) {
          disarmStop(card); fail(card, j.error || "这张没出来"); forget(card);
          return;
        }
        if (j && j.id) {                 // 还活着，只是换了个任务号
          card.job = j.id;
          if (card.rec) card.rec.job = j.id;
          S().pending[j.id] = card;
          armStop(card);
          startPoll();
          return;
        }
        fail(card, "页面挂太久了，服务端已经查不到这张——先刷新一下页面看看，"
                 + "很可能图早就画好了", true, true);
        forget(card);
      })["catch"](function () {
        card.judging = false;
        fail(card, "查不到这张的状态，先刷新一下页面看看", true, true);
        forget(card);
      });
  }

  function tick() {
    var S0 = S();
    if (!Object.keys(S0.pending).length) {
      if (!rewatch()) { stopPoll(); return; }
    }
    global.WSGen.status().then(function (d) {
      if (!d || !d.ok) {
        S0.fails += 1;
        if (S0.fails >= MAX_FAIL) stopPoll();
        return;
      }
      S0.fails = 0;
      var byId = {};
      (d.jobs || []).forEach(function (j) { byId[j.id] = j; });
      /* 同一张卡可能挂在两个键下（认领换过号 / 存档也塞过一次）。不按卡
         去重的话，这一轮会把它处理两遍：第一遍出图收尾、第二遍又按「还在
         跑」把状态行写回去——用户看到的就是「图出来了，卡片还在转圈」。 */
      var seenCard = [];

      Object.keys(S0.pending).forEach(function (id) {
        var card = S0.pending[id];
        if (seenCard.indexOf(card) >= 0) return;
        seenCard.push(card);
        var job = byId[id];
        // 任务不在列表里 = 进程重启过，这张再也回不来，别让它一直转。
        // 但状态接口刚恢复的第一次不能这么说：进程重启后 /api/gen/status
        // 本来就是空的，而那张图可能还躺在队列里（服务端重启会从账本里
        // 把它接回来）。先给它一个宽容期，过了还没出现才判死。
        if (!job) {
          if (!card.graceUntil) card.graceUntil = Date.now() + GHOST_MS;
          if (Date.now() < card.graceUntil) {
            card.note.hidden = false;
            paintNote(card, "正在跑，画好会自动弹出来");
            return;
          }
          delete S0.pending[id];
          /* 宽容期到了：先精确问一次服务端（会翻账本），认不到再给提示。
             原来这里直接 fail + 「点重试」，页面挂后台回来时就是这么多跑一张的。 */
          judgeDead(card, id);
          return;
        }
        card.graceUntil = 0;
        if (job.state === "done") {
          disarmStop(card);
          showImage(card, job);
          /* 这一张到此为止：把它的卡片从这个轮询里彻底摘掉。
             ⚠️ 以前这里只 `delete pending[id]`，同一张卡要是还挂在别的
             键下（认领时换过号、`restore` 也按自己的键塞过），下一次 tick
             又把它当「还在跑」重画一遍状态行——用户看到的就是「图已经出来
             了，卡片还在转圈」。`forget()` 按对象身份清，一次清干净。 */
          forget(card);
        } else if (job.state === "error" || job.state === "cancelled") {
          disarmStop(card);
          if (job.state === "cancelled") {
            card.since = 0;
            card.note.hidden = false;
            paintNote(card, "已终止", false, false);   // 停下来了就别再转圈
            if (card.rec) {
              card.rec.job = "";
              card.rec.note = "已终止";
              card.rec.err = false; card.rec.stopped = true;   // 自己按的停
              H.patch(card.rec, { job: "", note: "已终止", err: false, stopped: true });
              H.save(null);
            }
            forget(card);
            return;
          }
          // stuck=true 是服务端判的「线程丢了，这张根本没跑」
          fail(card, job.error || "这张没出来", !!job.stuck);
          forget(card);
        } else {
          // 带上参考图时把它读图的结果说清楚：读到了就说「照着参考图画」，
          // 没读到就说「按描述画」——用户不该猜这张图到底用没用上。
          var refs = job.ref_note || "";
          var tail = refs ? "（" + refs + "）" : "";
          // 说清楚它**现在到底在哪**（2026-11-23）：`phase` 是后端去 ComfyUI
          // 现问的——排队 / 准备中 / 真在画 / 掉队了。`unknown` 是「问不到」，
          // 按「正在跑」显示：探不到 ComfyUI 不等于这张没了（2026-11-26）。
          var ph = job.phase || "";
          /* 「前面还有几张」由服务端算好给（`ahead`，2026-11-27）：本进程队列
             + 别的进程（QQ / 漫画台）压着的一起算，比前端自己数准。0 或不给 =
             下一个就轮到它，统一说「正在跑」（用户：「前面 0 张就统一正在跑」）。 */
          var ahead = (typeof job.ahead === "number") ? job.ahead : 0;
          /* 按来源拆的两栏（2026-11-29 用户要「哪边空就去哪边跑」）：
             `ahead_qq` / `ahead_web` 是服务端算的，`ahead_split_ok` 为假 =
             有认不出来源的老计数，这时只说总数，不硬拆（跟 QQ 回执同一口径）。 */
          var aheadSplit = "";
          if (ahead > 0 && job.ahead_split_ok
              && typeof job.ahead_qq === "number"
              && typeof job.ahead_web === "number") {
            aheadSplit = "（QQ " + job.ahead_qq + " 张，网页 " + job.ahead_web + " 张）";
          }
          /* 外观统一（2026-11-27 用户拍板）：「排队 → 开画」原来是胶囊掉回一行
             灰字，看着像坏了。现在从提交到出图始终是同一张粉紫胶囊，只有徽章
             和正文在变——排队说「前面还有 N 张」，开画说「画好会自动弹出来」。
             真开画才铺 3:4 底纹，排队阶段别先占一个大空壳（2026-11-24）。 */
          var qtag = ahead > 0 ? "正在排队"
                   : ph === "running" ? "正在画了" : "正在跑";
          var text = ph === "lost"
            ? "这一张没在跑了（服务那边已经没有它），重新发一次吧"
            : ahead > 0 ? "前面还有 " + ahead + " 张" + aheadSplit
            : "画好会自动弹出来" + tail;
          if (ph === "running") H.spawn(card);
          paintNote(card, text, ph === "lost", ph !== "lost",
                    ph === "lost" ? false : qtag);
          if (card.rec) card.rec.note = text;
        }
      });

      if (!Object.keys(S0.pending).length) {
        // 收工前再巡一遍（reason 见 rewatch）：还有卡挂着任务号就继续轮询。
        if (rewatch()) return;
        stopPoll();
        H.save(null);
      }
    });
  }

  global.addEventListener("pageshow", function () {
    /* 先自愈再轮询（2026-12-01）：切走期间没人问状态，回来这一下要把
       「已经画完但没接上」的接回来，而不是一进去就按 status 猜。 */
    if (H.state) heal();
    if (H.state && Object.keys(S().pending).length) { startPoll(); tick(); }
    // 手机把标签页挂起过：这期间产生的记录可能没推上去，回来先补一次。
    if (global.WSStore && global.WSStore.resync) global.WSStore.resync();
  });
  document.addEventListener("visibilitychange", function () {
    if (!document.hidden) {
      if (H.state) heal();
    }
    if (!document.hidden && H.state && Object.keys(S().pending).length) {
      startPoll();
      tick();
    }
    if (!document.hidden && global.WSStore && global.WSStore.resync) {
      global.WSStore.resync();
    }
  });

  global.WSGenFlow = {
    bind: bind,
    submit: submit,
    continueSubmit: continueSubmit,
    restart: restart,
    armStop: armStop,
    disarmStop: disarmStop,
    linkBatch: function (d, t, u) { return global.WSDirect.linkBatch(d, t, u); },
    newCard: function (p, s, r) { return H.newCard(p, s, r); },
    save: function (rec) { H.save(rec); }, fail: fail,
    dropCard: function (c, t) { if (H.dropCard) H.dropCard(c, t); },
    busyTip: function (t) { if (H.busyTip) H.busyTip(t); },
    newId: function (p) { return H.newId ? H.newId(p) : ""; },
    claim: function (card) {          // 直达卡接进轮询（挂终止 + 塞 pending）
      if (!card || !card.job) return;
      armStop(card);
      S().pending[card.job] = card;
      card.say(NOTE_RUN, false, true); paintNote(card, NOTE_RUN);
    },
    kick: function () { startPoll(); tick(); },
    /* 交给 archive.js 的 `attach`（2026-11-29）：同一张卡换任务号前先把旧键
       清干净，否则旧键会在旧任务收尾时把新任务的键一起带走。 */
    forget: forget,
    rewatch: rewatch,
    heal: heal,
    startPoll: startPoll,
    stopPoll: stopPoll,
    tick: tick,
    showImage: showImage
  };
})(window);
