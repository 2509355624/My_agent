/* 工作台「删除一条聊天记录」（2026-11-30 用户要的）。

   ## 口径（用户拍板的两条）

   · **只有单条删除**，没有「清空全部」；
   · **只删聊天记录，不删磁盘上的图**：`output/` 和画廊里的文件一个都不动，
     删完还能在图库里把那张图捡回来。

   ## 删的是「这一轮」

   一张图卡 + 它的用户气泡（`img` 记录里的 `userId` 指着的那条）+ 本地那份 +
   服务端档位里同 id 的那几条。`data-rec` 是记录号打在节点上的标签（见 chat.js
   `addUser` / `newCard`、archive.js 的 `replay` / `restoreShell`），删的时候
   按它找 DOM，不用再维护一张「记录 → 节点」的表。

   ## 正在跑的那张

   先掐任务再删记录：不掐的话它还在画，画完还会投递 QQ、还会回写档位——用户
   删了记录却发现 QQ 又收到一张，等于白删。掐不动（其实已经结束了）也照删。

   这段单独一个文件是为了守住 `test_workspace_chat.py` 的「模块不超过 600 行」：
   逻辑都在这里，chat.js 只把内部零件递过来（`bindDelete`）。 */
(function (global) {

  function idsOf(card) {
    var ids = [];
    var rec = card.rec || null;
    var id = (rec && rec.id) || (card.node && card.node.dataset.rec) || "";
    if (id) ids.push(String(id));
    if (rec && rec.userId) ids.push(String(rec.userId));
    return ids;
  }

  /* 全部零件都从 WSChat 已导出的那几个拿（`msgs` / `cards` / `box`），
     不再往 chat.js 里塞一份绑定——那边的行数卡着 600 的上限。 */
  function turn(card) {
    if (!card || !global.WSChat) return;
    var rec = card.rec || null;
    var ids = idsOf(card);
    var msgs = global.WSChat.msgs();

    if (card.job && global.WSGen && global.WSGen.cancel) {
      try { global.WSGen.cancel(card.job); } catch (e) { /* 掐不动就算了 */ }
    }
    /* 先从轮询里摘干净：不摘的话下一轮 tick 会往一个已经删掉的卡上写状态，
       而且「重挂巡检」会把它当成漏挂的任务重新捡回来。 */
    if (global.WSGenFlow && global.WSGenFlow.forget) global.WSGenFlow.forget(card);
    if (rec && global.WSChat.cards) global.WSChat.cards.delete(rec);

    /* 就地剔记录（不换数组）：store / redraw 那边都是按这个数组取的。 */
    for (var i = msgs.length - 1; i >= 0; i--) {
      var m = msgs[i];
      if (!m) { msgs.splice(i, 1); continue; }
      if (rec && m === rec) { msgs.splice(i, 1); continue; }
      if (ids.indexOf(String(m.id || "")) >= 0) msgs.splice(i, 1);
    }

    var sc = global.WSChat.box ? global.WSChat.box() : null;
    if (sc) {
      ids.forEach(function (rid) {
        Array.prototype.forEach.call(
          sc.querySelectorAll('[data-rec="' + rid + '"]'),
          function (n) { n.remove(); });
      });
    }
    /* 气泡：`userId` 有的话节点已经被上面的 data-rec 摘掉了；老记录没 id
       就对不着，退回 `card.userNode`（重放时是按原话配出来的）。失败那行挂在
       气泡外面，得跟着一起走。 */
    if (card.userNode) {
      if (card.userNode._failLine && card.userNode._failLine.parentNode) {
        card.userNode._failLine.remove();
      }
      if (card.userNode.parentNode) card.userNode.remove();
    }
    if (card.node && card.node.parentNode) card.node.remove();

    if (global.WSStore) {
      global.WSStore.save({ msgs: msgs });
      if (global.WSStore.remove) global.WSStore.remove(ids);
    }
    var empty = document.getElementById("chat-empty");
    if (!msgs.length && empty) empty.hidden = false;
  }

  global.WSDelete = { turn: turn };
})(window);
