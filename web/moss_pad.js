/* MOSS 跑图台 · 共享件（作品集页 / 画风库页共用）
   接口、卡片、放大、画风选择弹窗、LoRA 面板、参数行、底部输入栏。 */
(function () {
  'use strict';

  const STATE_TXT = { empty: '空', queued: '排队中', running: '生成中', done: '完成', error: '失败' };
  const THUMB = '&w=480';

  // 手机浏览器键盘弹起时，visualViewport 会缩小而布局视口不一定变；把可见高度和
  // 键盘占位写到 CSS 变量，底部生图栏/抽屉就不会被键盘挡住（2026-12-24 手机适配）。
  function syncViewport() {
    const vv = window.visualViewport;
    if (!vv || !vv.height) return;
    const kb = Math.max(0, window.innerHeight - (vv.height + (vv.offsetTop || 0)));
    document.documentElement.style.setProperty('--m-vh', vv.height + 'px');
    document.documentElement.style.setProperty('--m-kb', Math.round(kb) + 'px');
  }
  if (window.visualViewport) {
    window.visualViewport.addEventListener('resize', syncViewport);
    window.visualViewport.addEventListener('scroll', syncViewport);
  }
  window.addEventListener('resize', syncViewport);
  syncViewport();

  const pad2 = (n) => String(n).padStart(2, '0');
  const short = (name) => String(name || '').replace(/\.safetensors$/i, '').slice(0, 22);
  const fmtN = (v) => (Math.round(Number(v) * 100) / 100).toString();
  const fmtSecs = (s) => (s === null || s === undefined ? '' : (Math.round(s * 10) / 10) + 's');

  // 图片比例选项（跟跑图台 runbench 同一套；空串 = 按底模模板，不碰尺寸）。
  const RATIO_LIST = [["", "按渠道"], ["1:1", "1:1"], ["4:5", "4:5"], ["3:4", "3:4"],
    ["2:3", "2:3"], ["9:16", "9:16"], ["16:9", "16:9"]];
  const RATIO_KEY = "mosspad.ratio";
  const _RATIO_PAIR = { "1:1": [1, 1], "4:5": [4, 5], "3:4": [3, 4], "2:3": [2, 3],
    "9:16": [9, 16], "16:9": [16, 9] };
  const SIZE_LO = 256, SIZE_HI = 4096, SIZE_ALIGN = 8;
  // 保面积换算（对齐后端 gen_params.ratio_size）：面积不变、//8 对齐、钳进边界。
  function ratioSize(w0, h0, ratio) {
    const pair = _RATIO_PAIR[ratio];
    if (!pair || !w0 || !h0 || w0 <= 0 || h0 <= 0) return null;
    const area = w0 * h0, [aw, ah] = pair;
    const al = (v) => Math.min(SIZE_HI, Math.max(SIZE_LO, Math.round(v / SIZE_ALIGN) * SIZE_ALIGN));
    return [al(Math.sqrt(area * aw / ah)), al(Math.sqrt(area * ah / aw))];
  }

  // 底模清单（/api/mosspad/bases）：底部「一次采样底模」下拉要用；各页加载完后
  // 调 setBases 塞进来。三套底模槽位排布不完全相同（1~3 号槽不同），所以跨底模
  // 套预设时按 LoRA 文件名重新映射槽位，不按旧槽号硬套。
  let BASES = [];
  function setBases(list) { BASES = (list || []).slice(); }
  function getBases() { return BASES; }
  function remapLoras(loras, targetBase) {
    const slots = (targetBase && targetBase.slots) || [];
    const byName = new Map(slots.map((s) => [String(s.name || ''), s]));
    const kept = [], dropped = [], seen = new Set();
    (loras || []).forEach((l) => {
      if (!l || l.on === false) return;
      const name = String(l.name || '');
      const t = name ? byName.get(name) : null;
      if (!t || seen.has(t.slot)) { if (name) dropped.push(name); return; }
      seen.add(t.slot);
      kept.push({ slot: t.slot, name: t.name,
        strength: (l.strength === undefined || l.strength === null) ? t.strength : l.strength });
    });
    return { loras: kept, dropped: dropped };
  }

  function el(tag, attrs, ...kids) {
    const node = document.createElement(tag);
    if (attrs) {
      for (const k of Object.keys(attrs)) {
        const v = attrs[k];
        if (v === null || v === undefined || v === false) continue;
        if (k === 'class') node.className = v;
        else if (k === 'for') node.htmlFor = v;
        else if (k === 'text') node.textContent = v;
        else if (k === 'dataset') Object.assign(node.dataset, v);
        else if (k.slice(0, 2) === 'on' && typeof v === 'function') node.addEventListener(k.slice(2), v);
        else if (k in node) node[k] = v;
        else node.setAttribute(k, v === true ? '' : v);
      }
    }
    for (const kid of kids.flat()) {
      if (kid === null || kid === undefined || kid === false) continue;
      node.append(kid.nodeType ? kid : document.createTextNode(String(kid)));
    }
    return node;
  }

  async function api(path, opts) {
    const o = Object.assign({ headers: {} }, opts || {});
    if (o.body && typeof o.body !== 'string') {
      o.headers['Content-Type'] = 'application/json';
      o.body = JSON.stringify(o.body);
    }
    const r = await fetch(path, o);
    let d = null;
    try { d = await r.json(); } catch (e) { d = null; }
    if (!r.ok || !d || d.ok === false) {
      const err = new Error((d && d.error) || ('请求失败（' + r.status + '）'));
      err.status = r.status;
      throw err;
    }
    return d;
  }

  let toastTimer = 0;
  function toast(msg, kind) {
    let t = document.getElementById('toast');
    if (!t) { t = el('div', { id: 'toast', role: 'status' }); document.body.append(t); }
    t.textContent = msg;
    t.className = 'show' + (kind ? ' ' + kind : '');
    clearTimeout(toastTimer);
    toastTimer = setTimeout(() => { t.className = ''; }, 3200);
  }

  function loraTitle(loras) {
    return (loras || []).map((l) => short(l.name) + ' ' + fmtN(l.strength)).join(' · ');
  }

  // ─── 卡片 ───────────────────────────────────────────────
  function sigOf(c) {
    return [c.state, c.rev, c.error, c.secs, c.seed, c.is_cover ? 1 : 0].join('|');
  }

  function card(cid, c, hooks, keep) {
    hooks = hooks || {};
    const st = c.state || (c.img ? 'done' : 'empty');
    const root = el('article', { class: 'card', dataset: { no: String(c.no) } });
    root._sig = sigOf(c);

    const head = el('header', null,
      el('span', { class: 'no', text: pad2(c.idx || c.no) }),
      el('span', { class: 'badge s-' + st, text: STATE_TXT[st] || st }),
      c.origin_no ? el('span', { class: 'from', title: '归档前是生图页的 ' + c.origin_no + ' 号',
        text: '原' + c.origin_no + '号' }) : null,
      el('span', { class: 'seed', text: c.seed === null || c.seed === undefined ? '' : 'seed ' + c.seed }),
      el('span', { class: 'secs', text: fmtSecs(c.secs) }));

    const media = c.img
      ? el('button', { class: 'zoom', type: 'button', title: '点开看大图',
          onclick: () => hooks.onZoom && hooks.onZoom(c.no) },
        el('img', { src: c.img + THUMB, alt: '', loading: 'lazy' }))
      : el('div', { class: 'ph', text: st === 'error' ? '没出来'
        : (st === 'empty' ? (c.base ? '空位 · 可以重跑' : '空位 · 点「跑这张」')
          : '生成中…') });

    // 2026-12-20 按钮压缩：字改成最短的（重跑 / 改词 / 复制），配合 css 的小号
    // 内边距，一排能放下 7 个按钮还不撑大卡片；完整说明放 title。
    const btnRerun = el('button', { class: 'btn', type: 'button',
      text: c.base ? '重跑' : '跑这张',
      title: c.base ? '换种子重跑这一格' : '用当前画风跑这张' });
    const btnEdit = el('button', { class: 'btn', type: 'button', text: '改词',
      title: '改画面词 / 提示词' });
    const btnCopy = el('button', { class: 'btn', type: 'button', text: '复制',
      title: '复制这一格的提示词' });
    const btnDel = el('button', { class: 'btn danger', type: 'button', text: '删除',
      title: '删掉这一格' });
    const ro = !!hooks.readonly;          // 水印作品：只能看图和删页，不能重画/改词
    // 手机端主操作只留「重跑 / 改词 / ⋯ 更多」，复制、扩展、预设、存画风、删除收进底部操作表；
    // 桌面端 .more-btn 隐藏、.card-more display:contents，按钮顺序和原来完全一样。
    const btnMore = el('button', { class: 'btn more-btn', type: 'button', text: '⋯ 更多',
      title: '更多操作', 'aria-label': '更多操作' });
    const moreExtra = (!ro && hooks.extra) ? hooks.extra(c) : null;
    const moreBox = el('div', { class: 'card-more' },
      el('div', { class: 'm-more-head' },
        el('span', { text: '更多操作' }),
        el('button', { class: 'btn ghost tiny', type: 'button', text: '收起',
          onclick: () => root.classList.remove('show-more') })),
      ro ? null : btnCopy, moreExtra, btnDel);
    const moreBg = el('div', { class: 'card-more-bg',
      onclick: () => root.classList.remove('show-more') });
    btnMore.onclick = () => root.classList.add('show-more');
    const foot = el('footer', null,
      ro ? null : btnRerun, ro ? null : btnEdit, ro ? btnCopy : null, btnMore, moreBox);

    const ta = el('textarea', { rows: 4, placeholder: '这一格的画面提示词', spellcheck: false });
    ta.value = keep ? keep.p : (c.prompt || '');
    const seedIn = el('input', { class: 'seed-in', type: 'text', inputMode: 'numeric',
      placeholder: 'seed（空 = 随机）' });
    seedIn.value = keep ? keep.s : '';
    const btnSave = el('button', { class: 'btn primary', type: 'button', text: '保存并重画这一格' });
    const panel = el('div', { class: 'edit', hidden: !keep }, ta,
      el('div', { class: 'row' }, seedIn, btnSave));

    const styleP = el('p', { class: 'style', title: loraTitle(c.loras), text: c.style || '' });
    const errP = st === 'error' && c.error ? el('p', { class: 'err', text: c.error }) : null;
    root.append(...[head, media, styleP, errP, foot, moreBg, ro ? null : panel].filter(Boolean));
    if (keep) root.classList.add('editing');

    async function run(prompt, seed) {
      // 卡片自己带着画风组合就跑自己的；扩展出来的空页没有组合，用**当前选的画风**
      // 和输入栏那套参数跑——这正是「换画风重画这一页」的用法。
      const st = c.base
        ? { base: c.base, loras: c.loras, width: c.width, height: c.height,
            steps: c.steps, cfg: c.cfg, hires: c.hires }
        : (hooks.styleOf ? hooks.styleOf() : null);
      if (!st || !st.base) { toast('先选一个画风', 'err'); return; }
      root.classList.add('busy');
      try {
        const d = await api('/api/mosspad/gen', { method: 'POST', body: {
          col: cid, no: c.no, prompt: prompt, base: st.base, loras: st.loras,
          width: st.width, height: st.height, steps: st.steps, cfg: st.cfg,
          hires: st.hires, seed: seed } });
        hooks.onCard && hooks.onCard(d.card);
      } catch (e) { toast(e.message, 'err'); }
      finally { root.classList.remove('busy'); }
    }

    btnRerun.onclick = () => run(c.prompt || '', null);
    btnCopy.onclick = async () => {
      const txt = c.prompt || '';
      if (!txt) { toast('这一格还没有提示词', 'err'); return; }
      try {
        if (navigator.clipboard && navigator.clipboard.writeText) {
          await navigator.clipboard.writeText(txt);
        } else {                                     // 老内核（QQ 内置浏览器）没有剪贴板 API
          const tmp = el('textarea', { class: 'clip' });
          tmp.value = txt;
          document.body.append(tmp);
          tmp.select();
          document.execCommand('copy');
          tmp.remove();
        }
        toast('提示词已复制');
      } catch (e) { toast('复制失败，手动选中吧', 'err'); }
    };
    btnSave.onclick = () => {
      const p = ta.value.trim();
      if (!p) { toast('提示词是空的', 'err'); ta.focus(); return; }
      run(p, seedIn.value.trim() || null);
    };
    btnEdit.onclick = () => {
      panel.hidden = !panel.hidden;
      root.classList.toggle('editing', !panel.hidden);
      if (!panel.hidden) ta.focus();
    };
    btnDel.onclick = async () => {
      const ok = await confirmDlg('删掉这一格？',
        '图、提示词和画风组合都一起删，删完不留空位（编号不会重排）。', '删除');
      if (!ok) return;
      try {
        await api('/api/mosspad/col/' + encodeURIComponent(cid) + '/card/' + c.no,
          { method: 'DELETE' });
        hooks.onDrop && hooks.onDrop(c.no);
      } catch (e) { toast(e.message, 'err'); }
    };
    return root;
  }

  /** 逐格 diff：没变的卡片节点一个字节不动（不闪图、不丢展开中的输入）。 */
  function renderCards(box, cid, cards, hooks) {
    const old = new Map();
    Array.from(box.children).forEach((n) => {
      if (n.dataset && n.dataset.no) old.set(n.dataset.no, n);
    });
    const want = cards.map((c) => {
      const prev = old.get(String(c.no));
      if (prev && prev._sig === sigOf(c)) return prev;      // 没变就原样留着
      const keep = prev && prev.classList.contains('editing')
        ? { p: prev.querySelector('textarea').value, s: prev.querySelector('.seed-in').value }
        : null;
      return card(cid, c, hooks, keep);
    });
    // 第 i 位不是想要的节点就插到当前第 i 位前面 → 前 i+1 位一定是 want[0..i]
    want.forEach((node, i) => {
      const cur = box.children[i];
      if (cur !== node) box.insertBefore(node, cur || null);
    });
    const keepSet = new Set(want);
    Array.from(box.children).forEach((n) => { if (!keepSet.has(n)) n.remove(); });
    if (!cards.length) {
      box.append(el('p', { class: 'hint', text: (hooks && hooks.emptyText) || '还没有图' }));
    }
  }

  // ─── 弹窗 ───────────────────────────────────────────────
  /** `closedby="any"`（点框外 + Esc）能用就用；不支持的浏览器按**指针位置**自己判
      「点在框外」——不能只看 `event.target`，那样点对话框自己的内边距也会被当成点外面。 */
  function setupDismiss(dlg) {
    if ('closedBy' in HTMLDialogElement.prototype) {
      dlg.setAttribute('closedby', 'any');
      return;
    }
    const outside = (e) => {
      const r = dlg.getBoundingClientRect();
      return e.clientX < r.left || e.clientX > r.right ||
        e.clientY < r.top || e.clientY > r.bottom;
    };
    let pressed = false;
    dlg.addEventListener('pointerdown', (e) => { pressed = outside(e); });
    dlg.addEventListener('pointerup', (e) => { if (pressed && outside(e)) dlg.close(); });
  }

  function openDlg(dlg) {
    document.body.append(dlg);
    setupDismiss(dlg);
    dlg.showModal();
  }

  function confirmDlg(title, body, okText) {
    return new Promise((resolve) => {
      const ok = el('button', { class: 'btn danger', type: 'button', text: okText || '确定' });
      const cancel = el('button', { class: 'btn', type: 'button', text: '取消' });
      const dlg = el('dialog', { class: 'confirm', 'aria-label': title },
        el('h3', { text: title }),
        body ? el('p', { text: body }) : null,
        el('div', { class: 'row end' }, cancel, ok));
      let settled = false;
      const done = (v) => {
        if (settled) return;
        settled = true;
        if (dlg.contains(document.activeElement)) document.activeElement.blur(); // 别把焦点还给打开它的按钮
        if (dlg.open) dlg.close();
        dlg.remove();
        resolve(v);
      };
      ok.onclick = () => done(true);
      cancel.onclick = () => done(false);
      dlg.addEventListener('close', () => done(false));     // Esc / 点框外都算「取消」
      openDlg(dlg);
      cancel.focus();                    // 危险确认的默认焦点放在「取消」，回车不会误删
    });
  }

  function nameDlg(title, value, okText) {
    return new Promise((resolve) => {
      const inp = el('input', { type: 'text', value: value || '', maxLength: 60 });
      const ok = el('button', { class: 'btn primary', type: 'button', text: okText || '创建' });
      const cancel = el('button', { class: 'btn', type: 'button', text: '取消' });
      const dlg = el('dialog', { class: 'confirm', 'aria-label': title },
        el('h3', { text: title }), inp, el('div', { class: 'row end' }, cancel, ok));
      let settled = false;
      const done = (v) => {
        if (settled) return;
        settled = true;
        if (dlg.contains(document.activeElement)) document.activeElement.blur(); // 别把焦点还给打开它的按钮
        if (dlg.open) dlg.close();
        dlg.remove();
        resolve(v);
      };
      cancel.onclick = () => done(null);
      ok.onclick = () => done(inp.value);
      // 回车提交必须拦掉默认动作：弹窗关掉后焦点会回到「扩展/改名」按钮上，
      // 同一次回车会再点它一次，把命名弹窗重新打开（2026-12-20 站主报的 bug）。
      inp.addEventListener('keydown', (e) => {
        if (e.key !== 'Enter' || e.isComposing) return;   // 输入法选字中的回车不算提交
        e.preventDefault();
        ok.click();
      });
      dlg.addEventListener('close', () => done(null));
      openDlg(dlg);
      inp.select();
    });
  }

  /** 画风选择弹窗：点「选择该画风」选中并自动退出。 */
  // 选画风：铺满整页的画布，图够大才看得清线条和上色；顶部可按底模筛。
  // opts.onDel：给了才在每张图上带一个删除按钮（画风库页面用）。
  // opts.onChange：改名 / 收藏后会回调一次（参数是服务端回来的最新画风对象），
  //               调用方据此刷新自己页面上的画风名。
  function stylePicker(current, onPick, baseLabel, bases, opts) {
    opts = opts || {};
    const grid = el('div', { class: 'grid' });
    const chips = el('div', { class: 'chips' });
    const count = el('span', { class: 'ct' });
    const dlg = el('dialog', { class: 'picker', 'aria-label': '选画风' },
      el('header', null, el('h3', { text: '选一个画风' }), count,
        el('span', { class: 'spacer' }),
        el('button', { class: 'btn ghost', type: 'button', text: '关闭', onclick: () => dlg.close() })),
      chips, grid);
    dlg.addEventListener('close', () => dlg.remove());
    openDlg(dlg);

    let all = [];
    let only = 'all';
    const curId = current && current.id;

    const changed = (s) => { if (opts.onChange) opts.onChange(s); };

    async function toggleFav(s) {
      try {
        const d = await api('/api/mosspad/styles/' + s.id, { method: 'PATCH',
          body: { fav: !s.fav } });
        Object.assign(s, d.style);
        changed(s);
        toast(s.fav ? '已收藏「' + s.name + '」' : '已取消收藏「' + s.name + '」');
        paintChips();
        paint();
      } catch (e) { toast(e.message, 'err'); }
    }

    async function rename(s) {
      const name = await nameDlg('给这个画风改个名字', s.name, '保存');
      if (name === null) return;
      const nm = name.replace(/\s+/g, ' ').trim();
      if (!nm || nm === s.name) return;
      try {
        const d = await api('/api/mosspad/styles/' + s.id, { method: 'PATCH',
          body: { name: nm } });
        Object.assign(s, d.style);
        changed(s);
        toast('已改名为「' + s.name + '」');
        paint();
      } catch (e) { toast(e.message, 'err'); }
    }

    function paint() {
      // 收藏按底模筛也叠着用；「画风库全部」里收藏的排最前
      let list = all.filter((s) => only === 'all' || (only === 'fav' ? s.fav : s.base === only));
      if (only === 'all') list = list.slice().sort((a, b) => (b.fav ? 1 : 0) - (a.fav ? 1 : 0));
      count.textContent = list.length + ' 个';
      grid.replaceChildren();
      if (!list.length) {
        grid.append(el('p', { class: 'hint', text: only === 'fav'
          ? '还没有收藏的画风 · 点图片右上角的 ☆ 就能收藏'
          : '画风库还是空的，先去画风库存一个' }));
        return;
      }
      list.forEach((s) => {
        const item = el('div', { class: 'item' + (curId === s.id ? ' on' : '') });
        item.append(el('button', {
          class: 'pick', type: 'button', title: loraTitle(s.loras),
          onclick: () => { onPick(s); dlg.close(); } },
        el('img', { src: s.cover, alt: '', loading: 'lazy' }),
        el('span', { class: 'nm', text: (baseLabel ? baseLabel(s.base) + ' · ' : '') + s.name }),
        el('span', { class: 'cta', text: '点这张选它' })));
        const acts = el('div', { class: 'acts' },
          el('button', { class: 'act star' + (s.fav ? ' on' : ''), type: 'button',
            title: s.fav ? '取消收藏' : '收藏这个画风',
            'aria-label': s.fav ? '取消收藏' : '收藏这个画风', 'aria-pressed': s.fav ? 'true' : 'false',
            text: s.fav ? '★' : '☆', onclick: () => toggleFav(s) }),
          el('button', { class: 'act rename', type: 'button', title: '重命名这个画风',
            'aria-label': '重命名这个画风', text: '✎', onclick: () => rename(s) }));
        if (opts.onDel) {
          acts.append(el('button', { class: 'act del', type: 'button', title: '删除这个画风',
            'aria-label': '删除这个画风', text: '✕',
            onclick: async () => {
              const ok = await confirmDlg('删除这个画风？',
                '只删画风库里的登记和封面，已经存下来的图不受影响。', '删除');
              if (!ok) return;
              try {
                await opts.onDel(s);
                all = all.filter((x) => x.id !== s.id);
                paintChips();
                paint();
              } catch (e) { toast(e.message, 'err'); }
            } }));
        }
        item.append(acts);
        grid.append(item);
      });
    }

    function paintChips() {
      const favN = all.filter((s) => s.fav).length;
      const arr = [];
      arr.push({ id: 'fav', label: (favN ? '★ 我的收藏 · ' + favN : '★ 我的收藏') });
      arr.push({ id: 'all', label: '画风库全部' });
      (bases || []).forEach((b) => arr.push({ id: b.id, label: baseLabel ? baseLabel(b.id) : b.id }));
      chips.replaceChildren();
      arr.forEach((o) => chips.append(el('button', {
        class: 'chip' + (only === o.id ? ' on' : ''), type: 'button', text: o.label,
        onclick: () => { only = o.id; paintChips(); paint(); } })));
    }

    api('/api/mosspad/styles').then((d) => {
      all = (d.styles || []).slice().reverse();      // 新的在上
      paintChips();
      paint();
    }).catch((e) => grid.append(el('p', { class: 'hint', text: e.message })));
  }

  // ─── 加对比图：三个来源 —— 本集卡片 / 画风库 / 任意作品集的某一页 ───
  // o: { cid, ownNo, ownCards, bases, baseLabel, onStyle(s), onCard({cid,no}) }
  function comparePicker(o) {
    o = o || {};
    const grid = el('div', { class: 'grid' });
    const srcChips = el('div', { class: 'chips' });
    const subChips = el('div', { class: 'chips' });
    const count = el('span', { class: 'ct' });
    const dlg = el('dialog', { class: 'picker withsub', 'aria-label': '加一张对比图' },
      el('header', null, el('h3', { text: '加一张对比图' }), count, el('span', { class: 'spacer' }),
        el('button', { class: 'btn ghost', type: 'button', text: '关闭', onclick: () => dlg.close() })),
      srcChips, subChips, grid);
    dlg.addEventListener('close', () => dlg.remove());
    openDlg(dlg);

    let source = 'cards';                // cards / spaces / style / cols
    let baseOnly = 'all';
    let colId = '';
    let spId = '';                       // 预设空间选择
    let styles = [];
    let cols = [];                       // [{id, name, count}]
    let spaces = [];                     // 预设空间 [{id, name, source_no, count}]
    let cards = {};                      // colId -> 卡片
    const spaceList = () => spaces.filter((x) => x.id !== o.cid);
    const spaceName = (sp) => '预设 ' + (sp.source_no || '?') + ' 号';

    const tile = (img, cap, pick, title) => el('div', { class: 'item' },
      el('button', { class: 'pick', type: 'button', title: title || '',
        onclick: () => { pick(); dlg.close(); } },
      el('img', { src: img, alt: '', loading: 'lazy' }),
      el('span', { class: 'nm', text: cap }),
      el('span', { class: 'cta', text: '点这张选它' })));

    const loadCol = (id) => {
      if (cards[id]) return Promise.resolve(cards[id]);
      return api('/api/mosspad/col/' + encodeURIComponent(id)).then((d) => {
        cards[id] = d.cards || [];
        return cards[id];
      });
    };
    const colName = (id) => (cols.find((c) => c.id === id) || {}).name || id;
    const imgOf = (id, no, rev) => '/api/mosspad/img/' + encodeURIComponent(id) + '/' + no +
      (rev ? '?v=' + rev : '');

    function paintChips() {
      srcChips.replaceChildren();
      [['cards', '本集卡片 · ' + (o.ownCards || []).length],
       ['spaces', '预设空间 · ' + spaceList().length],
       ['style', '画风库'], ['cols', '作品集 · 页']].forEach(([id, label]) =>
        srcChips.append(el('button', {
          class: 'chip' + (source === id ? ' on' : ''), type: 'button', text: label,
          onclick: () => { source = id; paint(); } })));
      subChips.replaceChildren();
      subChips.hidden = source === 'cards';
      if (source === 'spaces') {
        spaceList().forEach((sp) => subChips.append(el('button', {
          class: 'chip' + (spId === sp.id ? ' on' : ''), type: 'button',
          text: spaceName(sp) + ' · ' + sp.count + ' 张',
          onclick: () => { spId = sp.id; paint(); } })));
      } else if (source === 'style') {
        [{ id: 'all', label: '画风库全部' }].concat(
          (o.bases || []).map((b) => ({ id: b.id, label: o.baseLabel ? o.baseLabel(b.id) : b.id })))
          .forEach((c) => subChips.append(el('button', {
            class: 'chip' + (baseOnly === c.id ? ' on' : ''), type: 'button', text: c.label,
            onclick: () => { baseOnly = c.id; paint(); } })));
      } else if (source === 'cols') {
        cols.forEach((c) => subChips.append(el('button', {
          class: 'chip' + (colId === c.id ? ' on' : ''), type: 'button',
          text: c.name + (c.count ? ' · ' + c.count + ' 页' : ''),
          onclick: () => { colId = c.id; paint(); } })));
      }
    }

    function paint() {
      paintChips();
      grid.replaceChildren();
      if (source === 'cards') {
        const list = o.ownCards || [];
        count.textContent = list.length + ' 张';
        if (!list.length) {
          grid.append(el('p', { class: 'hint', text: '本集没有别的卡片可以对比' }));
          return;
        }
        list.forEach((c) => grid.append(tile(c.src,
          c.cap || ('第 ' + pad2(c.idx || c.no) + ' 格 · ' + (c.style || '')), () => o.onCard(c), c.prompt)));
        return;
      }
      if (source === 'spaces') {
        const list = spaceList();
        count.textContent = '';
        if (!list.length) {
          grid.append(el('p', { class: 'hint', text: '还没有别的预设空间可以对比' }));
          return;
        }
        if (!spId || !list.some((x) => x.id === spId)) spId = list[0].id;
        const sp = list.find((x) => x.id === spId);
        loadCol(spId).then(() => {
          if (source !== 'spaces' || !dlg.open) return;
          const cs = (cards[spId] || []).filter((c) => c.img);
          count.textContent = cs.length + ' 张';
          grid.replaceChildren();
          if (!cs.length) {
            grid.append(el('p', { class: 'hint', text: '这个预设空间还没有出过图' }));
            return;
          }
          cs.forEach((c) => grid.append(tile(imgOf(spId, c.no, c.rev),
            spaceName(sp) + ' · 第 ' + pad2(c.idx || c.no) + ' 格',
            () => o.onCard({ cid: spId, no: c.no, idx: c.idx || c.no }), c.prompt)));
        }).catch((e) => toast(e.message, 'err'));
        return;
      }
      if (source === 'style') {
        const list = styles.filter((s) => baseOnly === 'all' || s.base === baseOnly);
        count.textContent = list.length + ' 个';
        if (!list.length) {
          grid.append(el('p', { class: 'hint', text: '画风库还是空的，先去画风库存一个' }));
          return;
        }
        list.forEach((s) => grid.append(tile(s.cover,
          (o.baseLabel ? o.baseLabel(s.base) + ' · ' : '') + s.name, () => o.onStyle(s),
          loraTitle(s.loras))));
        return;
      }
      // 作品集 · 页：先挑作品集，再挑它里面某一页
      if (!cols.length) {
        count.textContent = '';
        grid.append(el('p', { class: 'hint', text: '还没有别的作品集' }));
        return;
      }
      if (!colId) colId = cols[0].id;
      loadCol(colId).then(() => {
        if (source !== 'cols' || !dlg.open) return;
        const list = (cards[colId] || []).filter((c) => c.img &&
          !(colId === o.cid && c.no === o.ownNo));
        count.textContent = list.length + ' 张';
        grid.replaceChildren();
        if (!list.length) {
          grid.append(el('p', { class: 'hint', text: '这个作品集还没有出过图' }));
          return;
        }
        const cn = colName(colId);
        list.forEach((c) => grid.append(tile(imgOf(colId, c.no, c.rev),
          cn + ' · 第 ' + pad2(c.idx || c.no) + ' 格',
          () => o.onCard({ cid: colId, no: c.no, idx: c.idx || c.no }), c.prompt)));
      }).catch((e) => toast(e.message, 'err'));
    }

    api('/api/mosspad/styles').then((d) => {
      styles = (d.styles || []).slice().reverse();
      paint();
    }).catch(() => {});
    api('/api/mosspad/cols').then((d) => {
      cols = (d.cols || []).filter((c) => c.count);
      if (!colId && cols.length) colId = cols[0].id;
      paint();
    }).catch(() => {});
    api('/api/mosspad/preset-spaces').then((d) => {
      spaces = d.spaces || [];
      paint();
    }).catch(() => {});
    paint();
  }

  // ─── 大图：可开「对比」，左边原图 + 右边最多 3 张已有画风封面（纯展示）──
  let lb = null;
  function lightbox() {
    if (lb) return lb;
    const st = { items: [], i: 0, cmp: false, styles: null, onCmp: null, bases: null,
      cards: null, cid: null, spaces: null, spaceNo: 0 };

    const mainImg = el('img', { alt: '' });
    const mainCap = el('span', { class: 'cap' });
    const mainFig = el('figure', { class: 'main' }, mainImg, mainCap);
    const slots = el('div', { class: 'slots' });
    const body = el('div', { class: 'lbbody' }, mainFig, slots);
    const title = el('h3');
    const toggle = el('input', { type: 'checkbox' });
    const toggleWrap = el('label', { class: 'lbtoggle' }, toggle,
      el('span', { text: '对比' }));
    const prev = el('button', { class: 'nav prev', type: 'button', 'aria-label': '上一张', text: '‹' });
    const next = el('button', { class: 'nav next', type: 'button', 'aria-label': '下一张', text: '›' });
    const dlg = el('dialog', { class: 'lightbox', 'aria-label': '大图' },
      el('header', { class: 'lbhead' }, title, el('span', { class: 'spacer' }), toggleWrap,
        el('button', { class: 'btn ghost', type: 'button', text: '关闭', onclick: () => dlg.close() })),
      body, prev, next);

    const baseLabel = (id) => {
      const b = (st.bases || []).find((x) => x.id === id);
      return b ? b.label : id;
    };
    const styleById = (sid) => (st.styles || []).find((s) => s.id === sid);

    function loadStyles() {
      if (st.styles) return Promise.resolve(st.styles);
      return api('/api/mosspad/styles').then((d) => {
        st.styles = d.styles || [];
        return st.styles;
      });
    }

    // 本集的卡片：对比图可以直接拿之前跑出来的那张图，不靠画风库封面
    function loadCards() {
      if (!st.cid) return Promise.resolve([]);
      if (st.cards) return Promise.resolve(st.cards);
      return api('/api/mosspad/col/' + encodeURIComponent(st.cid)).then((d) => {
        st.cards = d.cards || [];
        return st.cards;
      });
    }

    // 对比图引用：
    //   `sty:<画风id>`        画风库的封面
    //   `card:<编号>`         本集（当前打开的这个作品集）里的某一页
    //   `p:<作品集id>/<编号>` 任意作品集（含别的作品集）里的某一页
    // 老数据里的裸画风 id 也认。
    const parseRef = (ref) => {
      const s = String(ref || '');
      if (s.slice(0, 5) === 'card:') return { kind: 'card', no: parseInt(s.slice(5), 10) };
      if (s.slice(0, 2) === 'p:') {
        const body = s.slice(2);
        const cut = body.lastIndexOf('/');
        return { kind: 'page', cid: body.slice(0, cut), no: parseInt(body.slice(cut + 1), 10) };
      }
      return { kind: 'sty', id: s.slice(0, 4) === 'sty:' ? s.slice(4) : s };
    };
    const cardByNo = (n) => (st.cards || []).find((c) => c.no === n);
    // 别的作品集那一页的页序号（按作品从 01 数），要读一次那个集才知道；
    // 读回来之前先用内部编号顶着，读到后 paint() 会重画。
    function pageIdxOf(cid, no) {
      st.pageCards = st.pageCards || {};
      if (st.pageCards[cid]) {
        const c = st.pageCards[cid].find((x) => x.no === no);
        return c ? (c.idx || c.no) : no;
      }
      api('/api/mosspad/col/' + encodeURIComponent(cid)).then((d) => {
        st.pageCards[cid] = d.cards || [];
        paint();
      }).catch(() => { st.pageCards[cid] = []; });
      return no;
    }
    const colName = (cid) => {
      const c = (st.cols || []).find((x) => x.id === cid);
      return c ? c.name : cid;
    };
    const imgOf = (cid, no, rev) => '/api/mosspad/img/' + encodeURIComponent(cid) + '/' + no +
      (rev ? '?v=' + rev : '');

    // 作品集列表只为对比图上的名字，读不到就退回用集 id 当名字
    function loadCols() {
      if (st.cols) return Promise.resolve(st.cols);
      return api('/api/mosspad/cols').then((d) => {
        st.cols = d.cols || [];
        return st.cols;
      });
    }

    // 预设空间列表：对比图/大图上写明「来自 N 号预设」，跨空间对比才分得清
    function loadSpaces() {
      if (st.spaces) return Promise.resolve(st.spaces);
      return api('/api/mosspad/preset-spaces').then((d) => {
        st.spaces = d.spaces || [];
        return st.spaces;
      });
    }
    const spaceOf = (cid) => (st.spaces || []).find((x) => x.id === cid);

    // 统一解析成一张图的地址 + 说明；一律用原图，不用缩略图
    function refView(ref) {
      const r = parseRef(ref);
      if (r.kind === 'card') {
        const c = cardByNo(r.no);
        if (!c || !c.img) return null;
        return { src: c.img, cap: '第 ' + pad2(c.idx || c.no) + ' 格 · ' + (c.style || '') };
      }
      if (r.kind === 'page') {
        if (!r.cid || !r.no) return null;
        const sp = spaceOf(r.cid);
        const srcName = sp ? ('预设 ' + (sp.source_no || '?') + ' 号')
          : (r.cid.indexOf('ps_') === 0 ? r.cid : colName(r.cid));
        return { src: imgOf(r.cid, r.no),
                 cap: srcName + ' · 第 ' + pad2(pageIdxOf(r.cid, r.no)) + ' 格' };
      }
      const s = styleById(r.id);
      if (!s) return null;
      return { src: s.cover, cap: (baseLabel(s.base) || '') + ' · ' + s.name };
    }

    const curCmp = () => (st.items[st.i] && st.items[st.i].cmp) || [];

    async function saveCmp(ids) {
      const it = st.items[st.i];
      if (!it || !it.no || !st.onCmp) return;
      const next = ids.slice(0, 3);
      try {
        await st.onCmp(it.no, next);
        it.cmp = next;
        paint();
      } catch (e) { toast(e.message, 'err'); }
    }

    function addSlot() {
      Promise.all([loadStyles(), loadCards(), loadCols(), loadSpaces()]).then(() => {
        const ids = curCmp();
        const it = st.items[st.i] || {};
        // 本集卡片来源：已经出图、不是当前这张、也没加过的
        const cand = (st.cards || [])
          .filter((c) => c.img && c.no !== it.no && ids.indexOf('card:' + c.no) < 0)
          .map((c) => ({ cid: st.cid, no: c.no, idx: c.idx || c.no, src: c.img,
                         style: c.style, prompt: c.prompt,
                         cap: (st.spaceNo ? ('预设 ' + st.spaceNo + ' 号 · ') : '') +
                           '第 ' + pad2(c.idx || c.no) + ' 格' }));
        comparePicker({
          cid: st.cid,
          ownNo: it.no,
          ownCards: cand,          bases: st.bases,
          baseLabel,
          onStyle: (s) => {
            const now = curCmp();
            if (now.indexOf('sty:' + s.id) >= 0 || now.indexOf(s.id) >= 0) {
              toast('这张已经在对比里了');
              return;
            }
            saveCmp(now.concat('sty:' + s.id));
          },
          onCard: (c) => {
            // 同一个作品集用短引用，别的作品集用 p: 带上集名
            const ref = c.cid === st.cid ? 'card:' + c.no : 'p:' + c.cid + '/' + c.no;
            const now = curCmp();
            if (now.indexOf(ref) >= 0) { toast('这一页已经在对比里了'); return; }
            saveCmp(now.concat(ref));
          },
        });
      }).catch((e) => toast(e.message, 'err'));
    }

    function paintSlots() {
      slots.replaceChildren();
      if (!st.cmp) return;
      const ids = curCmp();
      let shown = 0;
      ids.forEach((ref) => {
        const v = refView(ref);                           // 画风删了 / 卡片删了 → 跳过
        if (!v) return;
        shown++;
        slots.append(el('figure', { class: 'slot' },
          el('img', { src: v.src, alt: '' }),
          el('span', { class: 'cap', text: v.cap }),
          el('button', { class: 'drop', type: 'button', 'aria-label': '去掉这张对比图', text: '✕',
            title: '去掉这张对比图',
            onclick: () => saveCmp(curCmp().filter((x) => x !== ref)) })));
      });
      if (shown < 3) {
        slots.append(el('button', { class: 'slot add', type: 'button', onclick: addSlot },
          el('span', { class: 'plus', text: '＋' }),
          el('span', { text: '添加对比图' })));
      }
    }

    function paint() {
      const it = st.items[st.i];
      if (!it) return;
      mainImg.src = it.src;
      mainCap.textContent = it.label || '';
      title.textContent = it.title || (it.no ? '第 ' + pad2(it.idx || it.no) + ' 格' : '大图');
      dlg.classList.toggle('cmp', !!st.cmp);
      slots.hidden = !st.cmp;
      paintSlots();
    }

    const show = (i) => {
      if (!st.items.length) return;
      st.i = (i + st.items.length) % st.items.length;
      paint();
    };
    prev.onclick = () => show(st.i - 1);
    next.onclick = () => show(st.i + 1);
    // 手机单图模式：左右滑动切上一张/下一张；对比模式交给横向滚动，不抢手势。
    let tx = 0, ty = 0, tracking = false;
    body.addEventListener('touchstart', (e) => {
      if (st.cmp || e.touches.length !== 1) return;
      tracking = true;
      tx = e.touches[0].clientX; ty = e.touches[0].clientY;
    }, { passive: true });
    body.addEventListener('touchend', (e) => {
      if (!tracking || st.cmp || !e.changedTouches.length) return;
      tracking = false;
      const dx = e.changedTouches[0].clientX - tx;
      const dy = e.changedTouches[0].clientY - ty;
      if (Math.abs(dx) > 50 && Math.abs(dx) > Math.abs(dy) * 1.2) {
        show(st.i + (dx < 0 ? 1 : -1));
      }
    }, { passive: true });
    toggle.onchange = () => {
      st.cmp = toggle.checked;
      // 记住上次开没开对比，下次点开大图直接是这个状态
      try { localStorage.setItem('mosspad.cmp', st.cmp ? '1' : '0'); } catch (e) { /* 隐私模式 */ }
      if (st.cmp) {
        loadStyles().then(paint).catch(() => paint());
        loadCards().then(paint).catch(() => {});
        loadCols().then(paint).catch(() => {});
        loadSpaces().then(paint).catch(() => {});
      } else paint();
    };
    dlg.addEventListener('keydown', (e) => {
      if (e.key === 'ArrowLeft') { e.preventDefault(); show(st.i - 1); }
      if (e.key === 'ArrowRight') { e.preventDefault(); show(st.i + 1); }
    });
    document.body.append(dlg);
    setupDismiss(dlg);
    lb = {
      open(items, i, opts) {
        st.items = (items || []).slice();
        if (!st.items.length) return;
        st.i = i || 0;
        opts = opts || {};
        st.onCmp = opts.onCmp || null;
        st.bases = opts.bases || null;
        st.cid = opts.cid || null;
        st.spaceNo = opts.spaceNo || 0;
        st.cols = null;
        st.spaces = null;
        st.cmp = !!opts.cmp;
        if (opts.cmp === undefined) {
          try { st.cmp = localStorage.getItem('mosspad.cmp') === '1'; } catch (e) { st.cmp = false; }
        }
        toggle.checked = st.cmp;
        // 画风 / 卡片列表都是异步的：读到再画一次，否则打开就是空的对比槽
        loadStyles().then(paint).catch(() => {});
        loadCards().then(paint).catch(() => {});
        loadSpaces().then(paint).catch(() => {});
        paint();
        if (!dlg.open) dlg.showModal();
      },
      close() { if (dlg.open) dlg.close(); },
    };
    return lb;
  }

  // ─── LoRA 面板：默认收起，展开就是跑图台那一整排 ──────
  function loraPanel() {
    const sum = el('span', { class: 'sum' });
    const rows = el('div', { class: 'rows' });
    const root = el('details', { class: 'lora' },
      el('summary', null, el('span', { class: 'tag', text: 'LoRA' }), sum), rows);
    const st = { slots: [] };

    const paint = () => {
      const on = st.slots.filter((s) => s.on);
      sum.textContent = on.length + '/' + st.slots.length +
        (on.length ? ' · ' + on.map((s) => short(s.name) + ' ' + fmtN(s.strength)).join(' · ')
          : ' · 全关');
    };
    const rowOf = (s) => {
      const cb = el('input', { type: 'checkbox', checked: !!s.on });
      const num = el('input', { type: 'number', min: '0', max: '2', step: '0.05', value: s.strength });
      cb.onchange = () => { s.on = cb.checked; paint(); };
      num.onchange = () => {
        const v = parseFloat(num.value);
        if (!isNaN(v)) s.strength = Math.min(2, Math.max(0, v));
        num.value = s.strength;
        paint();
      };
      return el('label', { class: 'row', title: s.name }, cb,
        el('span', { class: 'nm', text: short(s.name) }), num);
    };
    const repaint = () => { rows.replaceChildren(...st.slots.map(rowOf)); paint(); };

    return {
      root,
      setSlots(slots) {
        st.slots = (slots || []).map((s) => ({ slot: s.slot, name: s.name,
          strength: s.strength, on: !!s.on }));
        repaint();
      },
      setEnabled(list) {
        const want = new Map((list || []).map((l) => [l.slot, l]));
        st.slots.forEach((s) => {
          const l = want.get(s.slot);
          s.on = !!l;
          if (l) s.strength = l.strength;
        });
        repaint();
      },
      get() {
        return st.slots.map((s) => ({ slot: s.slot, name: s.name, on: s.on, strength: s.strength }));
      },
      open() { root.open = true; },
    };
  }

  // ─── 参数行 + 底部输入栏 ────────────────────────────────
  // 参数持久化（2026-12-18 站主要：步长 30 / CFG 3 这类偏好要记住）：
  // 按底模各存一份，第一次进某个底模先落一遍它自己的模板值，之后改了就一直是改过的。
  // seed 不存——它是「这一次想复现哪张」，留空随机才是默认。
  const PARAM_KEY = 'mosspad.params.';
  function savedParams(key) {
    if (!key) return null;
    try {
      const v = JSON.parse(localStorage.getItem(PARAM_KEY + key) || 'null');
      return v && (v.width || v.height || v.steps || v.cfg || v.hires) ? v : null;
    } catch (e) { return null; }        // 隐私模式下 localStorage 不可用，忽略
  }

  function params(conf) {
    conf = conf || {};
    const w = el('input', { type: 'number', min: 256, max: 4096, step: 8 });
    const h = el('input', { type: 'number', min: 256, max: 4096, step: 8 });
    const st = el('input', { type: 'number', min: 1, max: 100 });
    const cf = el('input', { type: 'number', min: 0, max: 20, step: 0.1 });
    const sd = el('input', { class: 'sd', type: 'text', inputMode: 'numeric', placeholder: 'seed（空 = 随机）' });
    // 二次采样（2026-12-19 站主要求，MOSS 跑图台画风库测试用）：可开关，
    // 开了第二段默认 15 步、潜空间 ×1.2，第二段底模 官方 / YUME / Realskin 三选一。
    // 跟尺寸 / 步数 / CFG 一样按底模各存一份；老记录没有 hires 字段按默认关。
    const hiOn = el('input', { type: 'checkbox', class: 'hi-on' });
    const hiSt = el('input', { type: 'number', min: 1, max: 100, title: '二次采样步数' });
    const hiMo = el('select', { class: 'hi-mo', title: '二次采样用的底模' });
    const hiBox = el('span', { class: 'hires' },
      el('label', null, hiOn, '二次采样'),
      el('label', null, '步数', hiSt),
      el('label', null, '模型', hiMo));
    // 一次采样底模（2026-12-20）：只在画风库 / 作品集开放；预设空间继续用
    // 锁死的预设底模（不传 baseSwitch，就不渲染这个下拉）。
    const bsMo = conf.baseSwitch
      ? el('select', { class: 'bs-mo', title: '一次采样用的底模' }) : null;
    const bsBox = bsMo
      ? el('label', { class: 'bsel', title: '一次采样用的底模' }, '一次采样底模', bsMo) : null;
    const root = el('div', { class: 'params' }, bsBox,
      el('label', { class: 'p-size' }, '尺寸', w, '×', h),
      el('label', { class: 'p-steps' }, '步数', st),
      el('label', { class: 'p-cfg' }, 'CFG', cf),
      sd, hiBox);
    const num = (i) => { const v = parseFloat(i.value); return isNaN(v) ? null : v; };
    let curKey = '', curBase = '';

    // 比例选择条（2026-12-26）：平铺在画风条同行左侧；选比例按当前底模基准保面积
    // 换算填进下面宽高框，自定义分辨率框保留可手改。换算口径同后端 ratio_size。
    let curRatio = "";
    try { curRatio = localStorage.getItem(RATIO_KEY) || ""; } catch (e) { /* 隐私模式 */ }
    const rchips = el('div', { class: 'rchips' });
    const rbar = el('div', { class: 'ratiobar' },
      el('span', { class: 'rlabel', text: '比例' }), rchips);
    const baseSize = () => {
      const b = BASES.find((x) => x.id === curBase);
      if (b && b.width && b.height) return [b.width, b.height];
      return [num(w), num(h)];
    };
    const paintRatios = () => {
      rchips.replaceChildren(...RATIO_LIST.map(([v, t]) =>
        el('button', { type: 'button', class: 'rchip' + (v === curRatio ? ' on' : ''),
          dataset: { ratio: v }, text: t })));
    };
    const applyRatio = (v) => {
      curRatio = v || "";
      try { localStorage.setItem(RATIO_KEY, curRatio); } catch (e) { /* 隐私模式 */ }
      if (curRatio) {
        const sz = ratioSize(...baseSize(), curRatio);
        if (sz) { w.value = sz[0]; h.value = sz[1]; save(); }
      }
      paintRatios();
    };
    rchips.addEventListener('click', (e) => {
      const t = e.target && e.target.closest ? e.target.closest('.rchip') : null;
      if (!t) return;
      applyRatio(t.dataset.ratio || "");
    });
    paintRatios();
    const syncBaseOptions = () => {
      if (!bsMo) return;
      const list = getBases();
      if (!list.length) return;
      const sig = list.map((b) => b.id + ':' + (b.label || '')).join('|');
      if (bsMo.dataset.bsig === sig) return;
      bsMo.dataset.bsig = sig;
      bsMo.replaceChildren(...list.map((b) => el('option',
        { value: b.id, text: b.label || b.id })));
    };
    const syncHi = () => {
      hiSt.disabled = !hiOn.checked;
      hiMo.disabled = !hiOn.checked;
      hiBox.classList.toggle('on', hiOn.checked);
    };
    const save = () => {
      if (!curKey) return;
      const v = { width: num(w), height: num(h), steps: num(st), cfg: num(cf),
        hires: { on: hiOn.checked, steps: num(hiSt) || 15, model: hiMo.value || 'rs' } };
      try { localStorage.setItem(PARAM_KEY + curKey, JSON.stringify(v)); } catch (e) { /* 隐私模式 */ }
    };
    [w, h, st, cf, hiSt].forEach((i) => i.addEventListener('change', save));
    hiOn.addEventListener('change', () => { syncHi(); save(); });
    hiMo.addEventListener('change', save);
    if (bsMo) {
      syncBaseOptions();
      bsMo.disabled = true;            // 还没选画风 / 底模时先别点，等 params.set 启用
      bsMo.addEventListener('change', () => {
        const want = bsMo.value;
        if (!want || want === curBase) return;
        save();                         // 旧底模的尺寸/步数/CFG 先存回旧 key
        if (typeof conf.onBase === 'function') conf.onBase(want, curBase);
      });
    }
    return {
      root,
      ratioRoot: rbar,
      set(d, opt) {
        curKey = d.id || '';
        curBase = d.id || '';
        if (bsMo) {
          syncBaseOptions();
          const ok = Array.from(bsMo.options).some((o) => o.value === curBase);
          if (ok) bsMo.value = curBase;
          bsMo.disabled = !ok;
        }
        // 选项由后端 /api/mosspad/bases 的 hires 带下来；老后端没这字段时
        // 退回三选一写死名单，界面不至于空下拉。
        const hi = d.hires || {};
        const opts = hi.options || [{ id: 'qunyou', label: '官方' },
          { id: 'yume', label: 'YUME' }, { id: 'rs', label: 'Realskin' }];
        if (!hiMo.options.length) {
          opts.forEach((o) => hiMo.append(el('option', { value: o.id, text: o.label })));
        }
        // opt.seed：预设空间第一次进时按空间锁的预设参数打底，不套用全局那套偏好
        const saved = (opt && opt.seed) ? null : savedParams(curKey);
        const v = saved || d;
        w.value = v.width || '';
        h.value = v.height || '';
        if (curRatio) {
          const sz = ratioSize(...baseSize(), curRatio);
          if (sz) { w.value = sz[0]; h.value = sz[1]; }
        }
        st.value = v.steps || '';
        cf.value = (v.cfg === null || v.cfg === undefined) ? '' : v.cfg;
        const hv = v.hires || hi.default || { on: false, steps: 15, model: 'rs' };
        hiOn.checked = !!hv.on;
        hiSt.value = hv.steps || 15;
        hiMo.value = hv.model || 'rs';
        if (!hiMo.value && hiMo.options.length) hiMo.value = hiMo.options[0].value;
        syncHi();
        if (!saved) save();              // 这个底模第一次进，把它的模板值当默认落一份
      },
      get() {
        save();                          // 点生图时再落一遍，免得只改没失焦就丢了
        return { width: num(w), height: num(h), steps: num(st), cfg: num(cf),
          seed: sd.value.trim() || null,
          hires: { on: hiOn.checked, steps: num(hiSt) || 15, model: hiMo.value || 'rs' } };
      },
    };
  }

  /** 底部输入栏：`top` 是提示词上面那一行（画风条 / LoRA 面板）。
   * 桌面端保持原样（.sheet/.sheet-body display:contents 拆平）；手机端收成
   * 底部迷你栏 + 可上滑的底部抽屉，参数和 LoRA 进抽屉里，不再占满屏幕。 */
  function composer(top, onSubmit, conf) {
    const ta = el('textarea', { rows: 3, spellcheck: false,
      placeholder: '提示词：英文 tag 或自然句子' });
    const prm = params(conf || {});
    const btn = el('button', { class: 'btn primary go', type: 'button', text: '生图' });
    const isStyleTop = !!(top && top.classList && top.classList.contains('stylebar'));
    const mStyle = top ? el('button', {
      class: 'm-style', type: 'button',
      text: isStyleTop ? '画风' : (top.tagName === 'DETAILS' ? 'LoRA / 参数' : '设置'),
      title: isStyleTop ? '选择画风' : '展开设置',
    }) : null;
    const mPrompt = el('button', { class: 'm-prompt', type: 'button', text: '写提示词…' });
    const mGo = el('button', { class: 'btn primary m-go', type: 'button', text: '生图' });
    const closeBtn = el('button', { class: 'btn ghost m-close', type: 'button', text: '收起' });
    const sheetBg = el('div', { class: 'sheet-bg' });
    const sheet = el('div', { class: 'sheet' },
      el('div', { class: 'm-sheet-head' },
        el('span', { text: isStyleTop ? '提示词与参数' : '生成设置' }),
        el('span', { class: 'spacer' }), closeBtn),
      el('div', { class: 'sheet-body' },
        el('div', { class: 'top-row' }, prm.ratioRoot, top),
        ta, el('div', { class: 'bar' }, prm.root, btn)));
    const mbar = el('div', { class: 'm-bar' }, mStyle, mPrompt, mGo);
    const root = el('section', { class: 'composer' }, mbar, sheetBg, sheet);
    const openSheet = (focus) => {
      root.classList.add('open');
      if (focus) setTimeout(() => { try { ta.focus(); } catch (e) { /* 旧内核 */ } }, 60);
    };
    const closeSheet = () => { root.classList.remove('open'); };
    const syncPromptLabel = () => {
      const v = ta.value.trim();
      mPrompt.textContent = v ? v.slice(0, 36) : '写提示词…';
      mPrompt.classList.toggle('has', !!v);
    };
    mPrompt.onclick = () => openSheet(true);
    closeBtn.onclick = closeSheet;
    sheetBg.onclick = closeSheet;
    if (mStyle) {
      mStyle.onclick = () => {
        if (isStyleTop) {
          top.click();               // 手机上直接开选画风弹窗，不用先展开抽屉
        } else {
          openSheet(false);
          if (top.tagName === 'DETAILS') top.open = true;
        }
      };
      const sum = top.querySelector && top.querySelector('.sum');
      if (sum) {
        const sync = () => {
          const t = (sum.textContent || '').trim();
          if (t) mStyle.textContent = t;
        };
        if (window.MutationObserver) {
          new MutationObserver(sync).observe(sum,
            { childList: true, characterData: true, subtree: true });
        }
        sync();
      }
    }
    ta.addEventListener('input', syncPromptLabel);
    const submit = async () => {
      const prompt = ta.value.trim();
      if (!prompt) { toast('先写提示词', 'err'); openSheet(true); ta.focus(); return; }
      btn.disabled = true; mGo.disabled = true;
      try {
        await onSubmit(Object.assign({ prompt: prompt }, prm.get()));
        ta.value = '';
        syncPromptLabel();
        closeSheet();
      } catch (e) { toast(e.message, 'err'); }
      finally { btn.disabled = false; mGo.disabled = false; }
    };
    btn.onclick = submit;
    mGo.onclick = () => {
      if (!ta.value.trim()) { openSheet(true); return; }
      submit();
    };
    ta.addEventListener('keydown', (e) => {
      if ((e.ctrlKey || e.metaKey) && e.key === 'Enter') { e.preventDefault(); submit(); }
    });
    syncPromptLabel();
    return { root, ta, params: prm, button: btn, open: openSheet, close: closeSheet };
  }

  /** 有卡片在排队 / 在画时才轮询，跑完自己停。 */
  function poller(getCards, tick) {
    let timer = 0;
    const stop = () => { clearInterval(timer); timer = 0; };
    return {
      stop,
      kick() {
        if (timer) return;
        timer = setInterval(async () => {
          if (!getCards().some((c) => c.state === 'queued' || c.state === 'running')) { stop(); return; }
          try { await tick(); } catch (e) { /* 静默，下一轮再试 */ }
        }, 2500);
      },
    };
  }

  window.MossPad = { el, api, toast, pad2, short, loraTitle, card, renderCards,
    confirmDlg, nameDlg, stylePicker, lightbox, loraPanel, params, composer, poller,
    setBases, getBases, remapLoras };
})();
