/* ============================================================
   cards.js —— 同子类多卡容器装配（hapsunnie 1.3.15 的卡片槽）

   规则（用户定的形态）：
   · 大卡（span>=6，交互复杂）→ 标签表头切换
   · 小卡（span<6，交互单一）→ 卡片头部下拉框
   · 只要该子类出现**外来卡**就装配，一张也装配：单卡同样出标签条（圆点高亮 + 「生效中」徽标）
   · 内置位只是挂载锚点：有外来卡时它的正文收进面板并永久隐藏，不占标签位
   · 切到某张卡 = 显示它 + POST /api/cards/activate（不卸载另一张）
   卡片自身的前端（card.html / card.js）由 .run 安装到卡片目录，服务器
   通过 /cards/<id>/... 提供，卡片只负责把自己的策略递到执行层。
   ============================================================ */
(function () {
  'use strict';
  if (window.__s2c) return;
  window.__s2c = true;

  var TITLE_OF_SUB = {
    'fan': '风扇控制',
    'power-led': '电源灯',
    'disk-led': '硬盘灯',
    'beeper': '蜂鸣器',
    'schedule': '定时开关机',
    'update': '在线升级'
  };

  function q(s, r) { return (r || document).querySelector(s); }
  function qa(s, r) { return Array.prototype.slice.call((r || document).querySelectorAll(s)); }

  /* 卡片前端可用的小工具；卡片脚本通过 S2Card.run / S2Card.toast 与后端交互 */
  var S2Card = window.S2Card || {};
  S2Card.run = function (id, op, params) {
    return window.api('/api/cards/run', { id: id, op: op, params: params || {} });
  };
  S2Card.activate = function (id) {
    return window.api('/api/cards/activate', { id: id });
  };
  S2Card.toast = function (msg, ok) {
    if (typeof window.toast === 'function') window.toast(msg, ok);
  };
  window.S2Card = S2Card;

  function sectionOf(sub) {
    var title = TITLE_OF_SUB[sub];
    if (!title) return null;
    return qa('main.grid > section.card').filter(function (s) {
      var h = q('.card-hd h2', s);
      return h && h.textContent.trim().indexOf(title) === 0;
    })[0] || null;
  }

  /* 把内置卡片的正文（.card-hd 之后的内容）收进一块面板，便于与外来卡并列 */
  function wrapBody(sec) {
    var pane = document.createElement('div');
    pane.className = 's2c-pane';
    pane.dataset.member = 'builtin';
    var hd = q('.card-hd', sec);
    var nodes = Array.prototype.slice.call(sec.childNodes);
    nodes.forEach(function (n) {
      if (n === hd) return;
      pane.appendChild(n);
    });
    sec.appendChild(pane);
    return pane;
  }

  function mkTabBar(presentation) {
    var bar = document.createElement('div');
    bar.className = 's2c-bar';
    return bar;
  }

  function mountLeader(group, sec) {
    var bar = null, sel = null;
    if (group.presentation === 'tabs') {
      bar = mkTabBar();
      var hd0 = q('.card-hd', sec);
      if (hd0 && hd0.parentNode === sec) sec.insertBefore(bar, hd0.nextSibling);
      else sec.insertBefore(bar, sec.firstChild);
    } else {
      sel = document.createElement('select');
      sel.className = 's2c-sel';
      sel.title = '同子类卡片切换';
      var hd = q('.card-hd', sec);
      if (hd) hd.appendChild(sel); else sec.insertBefore(sel, sec.firstChild);
    }
    return { bar: bar, sel: sel };
  }

  /* 把一张卡的 card.html + card.js 装进面板（两处共用：容器里的面板、直装的面板） */
  function loadCard(m, pane) {
    fetch('/cards/' + m.id + '/card.html', { cache: 'no-store' })
      .then(function (r) { if (!r.ok) throw new Error('card.html 缺失'); return r.text(); })
      .then(function (html) {
        pane.innerHTML = html;
        var s = document.createElement('script');
        s.src = '/cards/' + m.id + '/card.js?id=' + encodeURIComponent(m.id);
        s.async = false;
        document.head.appendChild(s);
      })
      .catch(function (e) {
        pane.innerHTML = '<div class="s2c-ext-loading">卡片加载失败：' + e.message + '</div>';
      });
  }

  /* 不控硬件的卡：不装配容器，正文直接铺在槽里（无标签条、无徽标） */
  function mountPlain(group, sec) {
    group.members.forEach(function (m) {
      if (m.builtin) return;
      var pane = document.createElement('div');
      pane.className = 's2c-pane s2c-ext';
      pane.dataset.member = m.id;
      pane.dataset.card = m.id;
      pane.innerHTML = '<div class="s2c-ext-loading">正在装入卡片 ' + m.id + ' …</div>';
      sec.appendChild(pane);
      loadCard(m, pane);
    });
  }

  function buildGroup(group) {
    var sec = sectionOf(group.subclass);
    if (!sec) return;

    /* 没有外来卡的子类不动 DOM（页面一字不变，老接口照旧） */
    var hasExt = false;
    for (var i = 0; i < group.members.length; i++) {
      if (!group.members[i].builtin) { hasExt = true; break; }
    }
    if (!hasExt) return;

    /* 装配成「容器卡（标签条 + radio 互锁）」的条件：本子类出现**控制类**外来卡。
       标签/互锁是控制类卡片扩展（例如风扇装多套风格互相让位），不是所有卡片都要：
       display / driver 类（如「在线升级」）不控硬件、没有切换对象，直装即可。 */
    var needContainer = false;
    for (var j = 0; j < group.members.length; j++) {
      var mj = group.members[j];
      if (!mj.builtin && isCtrlCard(mj)) { needContainer = true; break; }
    }
    if (!needContainer) { mountPlain(group, sec); return; }

    var builtinPane = wrapBody(sec);
    var ui = mountLeader(group, sec);
    var panes = {};          // 键必须是成员的真实 id（如 fan-builtin），不能写 'builtin'
    var ctrls = {};
    var pinned = {};         // 永久隐藏的面板：内置位只做锚点，不参与切换
    /* control=false 的卡不控制硬件（如「在线更新」）：它可以是 active（供 cards_guard 放行
       自己的写操作），但不该戴「生效中」徽标、也不该亮成 live 态。 */
    var ctrlOf = {};
    var titleOf = {};
    group.members.forEach(function (m) {
      ctrlOf[m.id] = m.control !== false;
      titleOf[m.id] = m.title || m.id;
    });
    function liveOf(id) { return (id && ctrlOf[id] !== false) ? id : ''; }
    /* active = 现在在看哪张；live = 现在哪张在实际控制硬件。这两件事必须分开：
       切换标签只是换个查看对象，不该改 live；只有点卡片里的应用按钮才改 live。 */
    var state = { active: group.active || '', live: liveOf(group.active), locked: group.locked || '' };
    function isBuiltin(id) {
      for (var i = 0; i < group.members.length; i++) {
        if (group.members[i].id === id) return !!group.members[i].builtin;
      }
      return false;
    }

    function firstId() {
      for (var i = 0; i < group.members.length; i++) {
        if (group.members[i].builtin) continue;          // 内置位不是可查看的目标
        if (panes[group.members[i].id]) return group.members[i].id;
      }
      return null;
    }

    /* 标签徽标：只有一种来源 —— 这张卡此刻真的在控制硬件，戴绿色「生效中」。
       卡片不再自报文案（「在线升级」这类不控硬件的卡已经走直装，不出标签也就没有徽标）。
       徽标**不是锁**：标签随时可以切走。 */
    function mark(el, need) {
      var lk = el.querySelector('.s2c-lk');
      if (!need) {
        if (lk) lk.parentNode.removeChild(lk);
        return;
      }
      if (!lk) {
        lk = document.createElement('b');
        lk.className = 's2c-lk on';
        el.appendChild(lk);
      }
      if (lk.textContent !== '生效中') lk.textContent = '生效中';
      var tip = '这张卡当前正在实际控制硬件；切到别的标签只是换个查看对象，不会改参数';
      if (lk.title !== tip) lk.title = tip;
    }

    /* 正在看的那张亮起、其余压暗；只有真正在控硬件的那张戴徽标 */
    function paint() {
      /* 面板上标出"这张卡是否正在控硬件"。卡片内部据此决定要不要亮自己的
         「生效中」框：没在控的那张一律不亮，免得与标签徽标指向打架。 */
      Object.keys(panes).forEach(function (k) {
        panes[k].hidden = pinned[k] ? true : (k !== state.active);
        panes[k].dataset.s2live = (k === state.live) ? '1' : '0';
      });
      Object.keys(ctrls).forEach(function (k) {
        var el = ctrls[k];
        if (el.tagName === 'SELECT') return;
        var on = (k === state.active);
        var lv = (k === state.live) && ctrlOf[k] !== false;
        el.classList.toggle('on', on);
        el.classList.toggle('standby', !on);
        el.classList.toggle('live', lv);
        mark(el, lv);
      });
      if (ui.sel) ui.sel.value = state.active;
      try {
        window.dispatchEvent(new CustomEvent('s2card:switch', {
          detail: { subclass: group.subclass, id: state.active, locked: state.locked }
        }));
      } catch (e) { /* 老浏览器没有 CustomEvent：无妨 */ }
    }

    /* 刷新打开时把激活的那张排到最前（只在初始化调用一次，切卡时不动位置） */
    function hoist() {
      if (!ui.bar || !ctrls[state.active]) return;
      var el = ctrls[state.active];
      if (el.parentNode === ui.bar && ui.bar.firstChild !== el) {
        ui.bar.insertBefore(el, ui.bar.firstChild);
      }
    }

    function show(id) {
      var hit = (id && panes[id] && !pinned[id]) ? id : firstId();
      if (!hit) return;
      state.active = hit;
      paint();
    }

    function syncFrom(r) {
      if (!r || !r.ok || !r.data || !r.data.groups) return;
      r.data.groups.forEach(function (g) {
        if (g.subclass !== group.subclass) return;
        state.locked = g.locked || '';
        /* 服务端的 active 只说明"哪张在控制硬件"，只更新 live；
           不回推用户正在看的那个标签，否则刷新会把视图拽走。 */
        if (g.active && !pinned[g.active] && ctrlOf[g.active] !== false) state.live = g.active;
      });
      if (!ctrls[state.active]) state.active = ctrls[state.live] ? state.live : firstId();
      paint();
    }

    function pick(id) {
      show(id);   /* 只是切标签查看，不宣告生效、不改服务端 active */
    }

    /* 点卡片里的"应用 / 保存并应用 / 应用并保存"这类确认按钮 = 这张卡当场生效。
       把 active 记成它，「生效中」徽标随之落到它头上、标签切过去。
       这里不再加锁：生效 ≠ 独占，标签照样能切到别的卡看。 */
    function commitActive() {
      var id = state.active || firstId();
      if (!id) return;
      show(id);
      var ctrl = ctrlOf[id] !== false;
      window.api('/api/cards/activate', { id: id }).then(function (r) {
        if (!r || !r.ok) return;
        if (ctrl) {
          state.live = id;    /* 从这一刻起，徽标才落到这张头上 */
          paint();
          S2Card.toast('「' + (titleOf[id] || id) + '」已生效，正在控制硬件', true);
        }
        syncFrom(r);
      }).catch(function () {});
    }

    /* 右键菜单：页面内自绘。原生 confirm 会被浏览器"阻止弹窗"静默拦掉，
       表现就是右键后什么都没发生——这正是之前"右键删除没反应"的原因。 */
    var menu = null;
    /* 只有点在菜单外面才关菜单。原来是把 closeMenu 直接挂成 document 的 pointerdown
       监听：手指/鼠标按下菜单项时菜单先被摘掉，随后的 click 就落在空气里——「移除这张卡」
       点了没反应正是这个原因（长按出菜单时必现，因为松开后才点）。 */
    function onDown(e) {
      if (menu && e.target && menu.contains(e.target)) return;
      closeMenu();
    }
    function closeMenu() {
      if (menu && menu.parentNode) menu.parentNode.removeChild(menu);
      menu = null;
      document.removeEventListener('pointerdown', onDown, true);
    }

    function openMenu(el, id) {
      closeMenu();
      menu = document.createElement('div');
      menu.className = 's2c-menu';
      var hd = document.createElement('div');
      hd.className = 's2c-menu-t';
      hd.textContent = titleOf[id] || id;
      menu.appendChild(hd);

      var del = document.createElement('button');
      del.type = 'button';
      del.className = 's2c-menu-i';
      if (isBuiltin(id)) {
        del.disabled = true;
        del.textContent = '内置底卡 · 不可移除';
      } else {
        del.textContent = '移除这张卡';
        del.addEventListener('click', function (e) {
          e.stopPropagation();
          closeMenu();
          doRemove(id);
        });
      }
      menu.appendChild(del);

      var cxl = document.createElement('button');
      cxl.type = 'button';
      cxl.className = 's2c-menu-i';
      cxl.textContent = '取消';
      cxl.addEventListener('click', function (e) { e.stopPropagation(); closeMenu(); });
      menu.appendChild(cxl);

      var r = el.getBoundingClientRect();
      menu.style.left = Math.max(8, r.left) + 'px';
      menu.style.top = (r.bottom + 6) + 'px';
      document.body.appendChild(menu);
      setTimeout(function () {
        if (menu) document.addEventListener('pointerdown', onDown, true);
      }, 0);
    }

    function doRemove(id) {
      window.api('/api/cards/remove', { id: id }).then(function (r) {
        if (!r || !r.ok) { S2Card.toast((r && r.msg) || '移除失败', false); return; }
        S2Card.toast(r.msg || '已移除', true);
        setTimeout(function () { location.reload(); }, 600);
      }).catch(function () { S2Card.toast('请求失败', false); });
    }

    /* 标签上的手势：单击切换 / 右键（或长按）弹出移除菜单。
       没有"锁定"这回事 —— 标签随便切，「生效中」只标谁在控制硬件。 */
    function wire(t, id) {
      t.addEventListener('click', function () { pick(id); });
      t.addEventListener('dblclick', function (e) { e.preventDefault(); pick(id); });
      t.addEventListener('contextmenu', function (e) {
        e.preventDefault();
        e.stopPropagation();
        openMenu(t, id);
      });
      var holdT = null;
      t.addEventListener('pointerdown', function () {
        if (holdT) clearTimeout(holdT);
        holdT = setTimeout(function () { holdT = null; openMenu(t, id); }, 650);
      });
      ['pointerup', 'pointerleave', 'pointercancel'].forEach(function (ev) {
        t.addEventListener(ev, function () {
          if (holdT) { clearTimeout(holdT); holdT = null; }
        });
      });
    }

    group.members.forEach(function (m) {
      if (m.builtin) {
        /* 内置位只做锚点：正文面板登记到它的真实 id，但永久隐藏，也不出标签/选项 */
        panes[m.id] = builtinPane;
        pinned[m.id] = true;
        return;
      }
      /* 外来卡片：容器 + card.html + card.js */
      var pane = document.createElement('div');
      pane.className = 's2c-pane s2c-ext';
      pane.dataset.member = m.id;
      pane.dataset.card = m.id;
      pane.hidden = true;
      pane.innerHTML = '<div class="s2c-ext-loading">正在装入卡片 ' + m.id + ' …</div>';
      sec.appendChild(pane);
      panes[m.id] = pane;

      if (ui.bar) {
        var tb = document.createElement('button');
        tb.type = 'button';
        tb.className = 's2c-tab' + (m.subclass === 'fan' ? ' v4' : '');
        tb.innerHTML = '<i></i>';
        var s2 = document.createElement('span');
        s2.textContent = m.title;
        tb.appendChild(s2);
        ctrls[m.id] = tb;
        wire(tb, m.id);
        ui.bar.appendChild(tb);
      } else {
        var op2 = document.createElement('option');
        op2.value = m.id;
        op2.textContent = m.title;
        ui.sel.appendChild(op2);
      }

      loadCard(m, pane);
    });

    if (ui.sel) ui.sel.addEventListener('change', function () { pick(ui.sel.value); });

    /* 点卡片里的"应用 / 保存并应用 / 应用并保存 / 保存并重启应用"这类确认按钮，
       就是这张卡在下发参数、当场生效 —— 借此把 active 记成它，徽标随之上移。
       只认带"应用/生效"的按钮；单纯"保存"（脚本编辑器的存盘）不算。
       延后一拍再发，让卡片自己那条下发请求先出去。 */
    var APPLY_RE = /应用|生效/;
    sec.addEventListener('click', function (e) {
      var b = e.target && e.target.closest ? e.target.closest('button') : null;
      if (!b || b.disabled) return;
      if (b.classList.contains('s2c-tab')) return;      /* 标签本身由 pick 处理 */
      if (b.closest('#card-scripts')) return;           /* 脚本窗口没有锁的概念 */
      var t = (b.textContent || '').replace(/\s+/g, '');
      if (!APPLY_RE.test(t)) return;
      setTimeout(commitActive, 0);
    }, true);   /* 捕获阶段：卡片自己 stopPropagation 也拦不住 */

    /* 标签形态补一条提示：同一子类共用一个卡片位（单卡时不提"切换"） */
    if (ui.bar) {
      var note = document.createElement('span');
      note.className = 's2c-note';
      note.textContent = (Object.keys(ctrls).length > 1 ? '单击切换 · ' : '') +
        '「生效中」= 当前在控制硬件 · 右键/长按移除';
      ui.bar.appendChild(note);
    }

    show(group.active);
    hoist();
  }

  /* 纯卡片子类（如风扇）在页面上只留一块挂载锚点，锚点由 index.html 的
     section[data-s2c-anchor] 声明：一张卡都没装就整块隐藏，不留空壳；
     全部卡片被用户删光时自然走这条，风扇转由驱动自己的内置预设跑。 */
  function hideAnchorless(groups) {
    var have = {};
    (groups || []).forEach(function (g) {
      if (g && g.members && g.members.length) have[g.subclass] = true;
    });
    qa('main.grid > section[data-s2c-anchor]').forEach(function (s) {
      var sub = s.getAttribute('data-s2c-anchor');
      if (!have[sub]) s.hidden = true;
      else s.hidden = false;
    });
  }

  /* 这张卡是不是「控制类」：控制类才有标签条与 radio 互锁（同一子类只有一张在控硬件）。
     判据用卡片自己声明的 category（control / display / driver）；老后端不下发该字段时，
     退化为 control 字段（缺省视为会控硬件），保持旧行为。 */
  function isCtrlCard(m) {
    if (!m) return false;
    if (m.control === false) return false;
    if (m.category) return m.category === 'control';
    return true;
  }

  /* 老宿主的 /api/cards 不下发 members[].category / control（category 后端从来没发过，
     control 是 2.0.5 才进后端），而「是不是控制类」决定装配成容器还是直装。
     缺字段时补读一次卡片自己的 card.json —— 它是卡片协议里的公开资源
     （GET /cards/<id>/card.json，见「卡片槽说明」§三）。 */
  function hydrateControl(g, done) {
    var need = g.members.filter(function (m) {
      if (!m || m.builtin || !m.id) return false;
      return typeof m.control === 'undefined' || typeof m.category === 'undefined';
    });
    if (!need.length) { done(); return; }
    var left = need.length;
    need.forEach(function (m) {
      fetch('/cards/' + m.id + '/card.json', { cache: 'no-store' })
        .then(function (r) { return r.ok ? r.json() : null; })
        .then(function (j) {
          if (!j) return;
          if (typeof m.control === 'undefined' && typeof j.control === 'boolean') m.control = j.control;
          if (typeof m.category === 'undefined' && typeof j.category === 'string') m.category = j.category;
        })
        .catch(function () { /* 读不到就按“会控硬件”处理，保持旧行为 */ })
        .then(function () { if (--left === 0) done(); });
    });
  }

  function start() {
    if (typeof window.api !== 'function') return;
    window.api('/api/cards').then(function (r) {
      if (!r || !r.ok) return;
      var groups = (r.data && r.data.groups) || [];
      groups.forEach(function (g) {
        if (!g.members || !g.members.length) return;
        var hasExt = false;
        for (var i = 0; i < g.members.length; i++) {
          if (!g.members[i].builtin) { hasExt = true; break; }
        }
        if (!hasExt) return;      // 只有内置位、一张卡都没装：页面一字不变
        hydrateControl(g, function () {
          try { buildGroup(g); } catch (e) { /* 一张卡装坏不影响其它 */ }
        });
      });
      hideAnchorless(groups);
    }).catch(function () { hideAnchorless([]); /* 旧后端没有 /api/cards：纯卡片锚点按空处理 */ });
  }

  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', start);
  } else {
    setTimeout(start, 0);
  }
})();
