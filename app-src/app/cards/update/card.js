/* 「在线更新」卡片前端 —— 只用主面板的主题变量与原生控件，不另立配色。
   状态只有四个词：检查中 / 有更新 / 无更新 / 检查失败。
   动作全部走卡片 op；启用/停用只管「每日检查」这个驻留服务，不承担升级语义。
   后端的版本视图、缓存与派发在 server/s2update_card.py。 */
(function () {
  'use strict';
  var ID = 'update';
  var cs = document.currentScript;
  var m = cs && /id=([\w.-]+)/.exec(cs.src || '');
  if (m) ID = decodeURIComponent(m[1]);

  var root = document.querySelector('.s2c-ext[data-card="' + ID + '"]') ||
             document.querySelector('[data-card="' + ID + '"]');
  if (!root) return;
  if (root.dataset.mounted === '1') return;
  root.dataset.mounted = '1';

  var NAMES = { app: 'S2 硬件管家', system: '基础包（含 DTB）', heal: '自愈包' };
  var poll = 0, busy = false, D = null, lastPct = 0, t0 = 0, tick = 0;

  function q(k) { return root.querySelector('[data-upd="' + k + '"]'); }

  function esc(s) {
    return String(s == null ? '' : s).replace(/&/g, '&amp;').replace(/</g, '&lt;')
      .replace(/>/g, '&gt;').replace(/"/g, '&quot;');
  }

  function sizeText(n) {
    n = Number(n || 0);
    if (!n) return '';
    return n < 1048576 ? (n / 1024).toFixed(0) + ' KB' : (n / 1048576).toFixed(1) + ' MB';
  }

  function run(op, params) {
    return fetch('/api/cards/run', {
      method: 'POST', credentials: 'same-origin',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ id: ID, op: op, params: params || {} })
    }).then(function (r) { return r.json(); });
  }

  /* ---------------- 渲染 ---------------- */
  function pill(tag, cls) {
    return '<span class="pill ' + cls + '">' + tag + '</span>';
  }

  /* 本卡不设标签徽标：它不是 radio（不控制硬件、不存在"生效中"），
     开启/停止的状态由卡片内的「自动检查已启用 / 未启用」说明，标签上再挂一枚
     徽标属于画蛇添足，而且宿主老版本拿不到 control 字段时会被误判成「生效中」。 */

  function renderGrid(d) {
    var grid = q('grid');
    if (!grid) return;
    grid.innerHTML = '';
    var checking = !!d.checking && !d.check_ok;

    ['app', 'system', 'heal'].forEach(function (k) {
      var r = (d.remote || {})[k] || {};
      var cur = ((d.current || {})[k]) || '';
      var latest = r.latest || '';
      var avail = !!r.available;
      var tag, cls, btn, en;

      if (checking) { tag = pill('检查中', 'quiet'); btn = '检查中'; en = false; }
      /* 还没查过（刚装好 / 刚停用又想看看）：既不是失败也不是无更新，别谎报「检查失败」 */
      else if (!d.check_ok && !d.check_msg) { tag = pill('未检查', 'quiet'); btn = '检查'; en = true; }
      else if (!d.check_ok) { tag = pill('检查失败', 'errp'); btn = '重试'; en = true; }
      else if (avail) {
        /* 机器上根本没装过（或早期只有 dtb / 无自愈）时是「安装」，不是「更新」 */
        tag = pill(cur ? '有更新' : '可安装', cur ? 'warnp' : 'quiet');
        btn = cur ? '更新' : '安装';
        en = true;
      }
      else if (r.too_old) { tag = pill('有更新', 'warnp'); btn = '需完整包'; en = false; }
      else if (!latest) { tag = pill('源上无包', 'quiet'); btn = '已是最新'; en = false; }
      else { tag = pill('无更新', 'okp'); btn = '已是最新'; en = false; }

      var note = r.note || '';
      if (k === 'heal' && (d.current || {}).heal_mode &&
          (d.current || {}).heal_mode !== 'none') {
        note = note || ('当前档位 ' + String(d.current.heal_mode).toUpperCase());
      }
      /* 未安装时的说明：明确告诉用户这次是「从零装」以及会落到哪一档 */
      if (!cur && avail) {
        if (k === 'system') note = note || '未安装 · 将安装全功能基础包（含 DTB 与温控）';
        if (k === 'heal') {
          note = note || ('未安装 · 将安装到 '
            + String((r.mode || 'b')).toUpperCase() + ' 档');
        }
      }

      var el = document.createElement('div');
      el.className = 'upd-item' + (avail ? ' hot' : '');
      el.innerHTML =
        '<div class="upd-hd"><b>' + esc(NAMES[k]) + '</b>' + tag + '</div>' +
        '<div class="upd-v"><em>当前</em><b>' + (cur ? 'v' + esc(cur) : '未安装') + '</b></div>' +
        '<div class="upd-v"><em>最新</em><b>' + (latest ? 'v' + esc(latest)
          : (checking ? '…' : '—')) + '</b>' +
          (r.size ? '<span>' + sizeText(r.size) + '</span>' : '') + '</div>' +
        (note ? '<p class="upd-note">' + esc(note) + '</p>' : '') +
        '<button type="button" data-target="' + k + '"' +
          ' data-act="' + (checking ? '' : (!d.check_ok ? 'check' : 'update')) + '"' +
          (en && !busy && !d.running ? '' : ' disabled') + '>' + btn + '</button>';
      grid.appendChild(el);
    });

    grid.querySelectorAll('button[data-target]').forEach(function (b) {
      b.onclick = function () {
        if (b.dataset.act === 'check') { doCheck(); return; }
        var t = b.dataset.target;
        var inst = !(((D || {}).current || {})[t]);
        if (!confirm('确认' + (inst ? '安装' : '更新') + '「' + NAMES[t] + '」到最新版本？\n\n' +
                     '硬件管家会短暂重启（3~5 秒），基础包与自愈包的安装过程请勿断电。')) return;
        act('update', { target: t });
      };
    });
  }

  function paint(noPoll) {
    var d = D;
    if (!d) return;
    var on = !!d.enabled;

    var st = q('state');
    if (st) {
      st.className = 'pill ' + (on ? 'okp' : 'quiet');
      st.textContent = on ? '自动检查已启用' : '自动检查未启用';
    }

    var nx = q('next');
    if (nx) {
      if (on) {
        var bits = [];
        bits.push(d.timer && d.timer.next ? '下次 ' + d.timer.next : '每日一次');
        if (d.checked) bits.push('上次检查 ' + d.checked);
        /* 应用中心版本与功能版本分开写：前者由升级成功后盖章，卸载重装旧 fpk 会回退 */
        var hub = d.hub_version || '—';
        var fun = (d.current && d.current.app) || '—';
        bits.push('应用中心 v' + hub + ' · 功能 v' + fun);
        nx.textContent = '· ' + bits.join(' · ');
      } else {
        nx.textContent = '· 不驻留、不联网检查';
      }
    }

    /* 显隐一律走 style.display：宿主主题里有 button{display:...} 的作者样式，
       它的优先级高于浏览器默认的 [hidden]{display:none}，用 el.hidden 藏不住
       （症状就是"已启用"时「启用自动检查」和「停用」一起露在界面上）。 */
    function show(el, on) {
      if (!el) return;
      el.style.display = on ? '' : 'none';
      el.hidden = !on;
    }

    var eb = q('enable'), db = q('disable'), cb = q('check'), grid = q('grid');
    show(eb, !on);
    if (eb) eb.disabled = busy;
    show(db, on);
    if (db) db.disabled = busy;
    /* 「立即检查」是手动一次性的，不驻留、不联网常开，所以停用后也要留着；
       以前它跟「停用」一起藏起来，还顺手把三块状态栏也折叠，结果手动检查没入口。 */
    show(cb, true);
    if (cb) cb.disabled = busy || !!d.checking;

    /* 三块状态栏任何时候都显示：停用只意味着不再每日自动查，版本与结果照旧可见 */
    show(grid, true);
    renderGrid(d);

    var foot = q('foot');
    if (!on) {
      if (foot) {
        foot.className = 'hint';
        if (d.checking && !d.check_ok) {
          foot.innerHTML = '<b>检查中</b>　正在联网检查更新源…';
        } else if (!d.check_ok && d.check_msg) {
          foot.className = 'hint bad';
          foot.innerHTML = '<b>检查失败</b>　' + esc(d.check_msg) +
            '<br>自动检查已停用 · 可点「立即检查」再试一次';
        } else if (d.check_msg) {
          foot.innerHTML = '<b>未发现新版本</b>　' + esc(d.check_msg) +
            '　·　自动检查已停用（随时可「立即检查」）';
        } else {
          foot.innerHTML = '<b>说明</b>　自动检查已停用：不驻留、不每日联网。' +
            '点「立即检查」可手动查一次，三块版本照常显示。';
        }
      }
      if (d.checking) schedulePoll();
      return;
    }

    var job = d.job || {}, running = !!d.running;
    var restarting = running && (job.state === 'restarting');
    var bw = q('barwrap'), bar = q('bar');
    /* 进度只认最大值：更新期间应用会重启自己，这几十秒状态接口取不到 response，
       pct 会掉回缺省 0，页面就看着像"卡在 0%"。 */
    var pct = Number(job.pct || 0);
    if (running) { if (pct > lastPct) lastPct = pct; else pct = lastPct; }
    else { lastPct = 0; }
    /* 本机实际耗时：下载+覆盖约 3 秒跑完 0→67%，紧接着应用重启会断线 20~40 秒。
       断线期间页面拿不到新 pct，条就会冻在很小的值上（看着像"卡 0%"）。
       这里按时间做一条兜底曲线，封顶 64%（低于 restarting 的 67.2%），
       真实 pct 更高时永远以真实值为准。 */
    if (running && t0) {
      var est = Math.min(64, 64 * (1 - Math.exp(-(Date.now() - t0) / 12000)));
      if (est > pct) pct = est;
    }
    if (!running) { t0 = 0; stopTick(); }
    if (bw) { bw.style.display = running ? '' : 'none'; bw.hidden = !running; }
    if (bar && running) bar.style.width = Math.max(2, pct) + '%';

    if (foot) {
      foot.className = 'hint';
      var html = '';
      /* 包签名（应用中心不会显示签名者）：证书指纹 + 包内校验表结果，随进度一起露出来 */
      var ps = job.pkg_sign || {};
      var pkgTail = '';
      if (ps.cert_fp) {
        pkgTail = '　·　包签名 ' + esc(ps.cert_fp) +
          (ps.checks ? '（包内校验 ' + esc(ps.checks) + (ps.checks_ok ? ' 通过）' : ' 有不符）') : '');
      }
      /* 清单层验签：完成态是常驻界面，也要看得见，不能只在"没消息"那个分支露一次 */
      var tr = d.trust || {};
      var keyTail = tr.key_fp
        ? '<br><b>' + (d.signed ? '清单已验签' : '清单未签名') + '</b>　' +
          esc(tr.alg || 'ed25519') + ' 公钥 ' + esc(tr.key_fp)
        : '';
      if (restarting) {
        html = '<b>正在更新</b>　' + esc(job.msg || '正在重启应用，页面会短暂断开') +
          '（' + Math.round(pct) + '%）' + pkgTail + keyTail;
      } else if (running) {
        html = '<b>正在更新</b>　' + esc(job.msg || job.state || '') +
          '（' + Math.round(pct) + '%）' + pkgTail + keyTail;
      } else if (job.state === 'failed') {
        foot.className = 'hint bad';
        html = '<b>上次更新失败</b>　' + esc(job.msg || '') +
          '<br>日志：var/update/apply.log';
      } else if (job.state === 'done') {
        html = '<b>上次更新完成</b>　v' + esc(job.from || '?') + ' → v' +
          esc(job.version || '?') +
          (job.ts ? '　' + new Date(Number(job.ts) * 1000).toLocaleString() : '') + pkgTail + keyTail;
      } else if (d.checking && !d.check_ok) {
        html = '<b>检查中</b>　正在联网检查更新源…';
      } else if (!d.check_ok && d.check_msg) {
        foot.className = 'hint bad';
        html = '<b>检查失败</b>　' + esc(d.check_msg);
      } else if (d.check_msg) {
        /* 网络通、源上暂时没东西：这是「未发现新版本」，不是故障 */
        html = '<b>未发现新版本</b>　' + esc(d.check_msg) +
          (d.source ? '　·　源 ' + esc(String(d.source).replace(/^https?:\/\//, '').split('/')[0]) : '');
      } else {
        html = '<b>' + (d.signed ? '清单已验签' : '清单未签名（只允许应用层）') + '</b>' +
          (tr.key_fp ? '　' + esc(tr.alg || 'ed25519') + ' 公钥 ' + esc(tr.key_fp) : '') +
          (d.source ? '　源 ' + esc(String(d.source).replace(/^https?:\/\//, '').split('/')[0]) : '');
      }
      foot.innerHTML = html;
    }

    /* noPoll：由本地推进定时器触发的重绘，不能顺手把轮询重排掉，否则轮询永远发不出去 */
    if (!noPoll && (running || d.checking)) schedulePoll();
  }

  /* 断线期间（应用重启，状态接口 20~40 秒无响应）也要让条继续走：
     独立计时器按 time 估算值重绘，恢复后拿到真实 done 就停。 */
  function startTick() {
    if (tick) return;
    tick = setInterval(function () {
      if (!t0 || !D || !D.running) return;
      paint(true);
    }, 400);
  }

  function stopTick() {
    if (tick) { clearInterval(tick); tick = 0; }
  }

  function setBusy(b) {
    busy = b;
    Array.prototype.forEach.call(root.querySelectorAll('button'), function (el) {
      if (b) { el.dataset.dis = '1'; el.disabled = true; }
      else if (el.dataset.dis === '1') { el.dataset.dis = ''; el.disabled = false; }
    });
    if (!b) paint();
  }

  function schedulePoll() {
    clearTimeout(poll);
    poll = setTimeout(function () {
      run('status').then(function (r) {
        if (r && r.ok) { D = r.data; paint(); }
        else schedulePoll();
      }).catch(function () { schedulePoll(); });
    }, 1200);
  }

  function act(op, params) {
    if (busy) return;
    setBusy(true);
    run(op, params).then(function (r) {
      if (r && r.data) D = r.data;
      /* 点完更新立刻切到"正在更新"：不等下一次轮询，否则 3 秒的窗口很容易一次都抓不到 */
      if (op === 'update' && r && r.ok) {
        if (!D) D = {};
        t0 = Date.now(); lastPct = 0;
        D.running = true;
        D.job = { state: 'starting', msg: '准备更新', pct: 0 };
        startTick();
      }
      setBusy(false);
      if (r && r.ok && op === 'update') schedulePoll();
      if (!r || !r.ok) {
        var foot = q('foot');
        if (foot) { foot.className = 'hint bad'; foot.innerHTML = '<b>操作失败</b>　' + esc((r && r.msg) || ''); }
      }
    }).catch(function (e) {
      setBusy(false);
      var foot = q('foot');
      if (foot) { foot.className = 'hint bad'; foot.innerHTML = '<b>请求失败</b>　' + esc(e); }
    });
  }

  function doCheck() {
    if (busy) return;
    setBusy(true);
    var foot = q('foot');
    if (foot) { foot.className = 'hint'; foot.innerHTML = '<b>检查中</b>　正在联网检查更新源…'; }
    run('check').then(function (r) {
      if (r && r.data) D = r.data;
      setBusy(false);
    }).catch(function () { setBusy(false); });
  }

  q('enable').onclick = function () { act('enable'); };
  q('disable').onclick = function () {
    if (!confirm('停用自动检查？\n\n只是不再每日联网检查，已安装的版本与更新能力都不受影响。')) return;
    act('disable');
  };
  q('check').onclick = doCheck;

  run('status').then(function (r) {
    if (r && r.ok) { D = r.data; paint(); }
  }).catch(function () {    var foot = q('foot');
    if (foot) { foot.className = 'hint bad'; foot.innerHTML = '<b>状态读取失败</b>　卡片后端未就绪'; }
  });
})();
