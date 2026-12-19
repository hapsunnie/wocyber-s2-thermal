/* fan-curve 卡片前端：只做界面 + 把锚点递到 run.sh。
   不读 /etc/s2hwctl/fan.conf 以外的配置、不算 PWM、不碰 sysfs —— 这些都不在卡片里。 */
(function () {
  'use strict';
  var ID = 'fan-curve';
  var cs = document.currentScript;
  var m = cs && /id=([\w.-]+)/.exec(cs.src);
  if (m) ID = decodeURIComponent(m[1]);

  var root = document.querySelector('.s2c-ext[data-card="' + ID + '"]') ||
             document.querySelector('[data-card="' + ID + '"]');
  if (!root) return;
  if (root.dataset.mounted === '1') return;
  root.dataset.mounted = '1';

  function q(k) { return root.querySelector('[data-fv5="' + k + '"]'); }
  function qa(k) { return Array.prototype.slice.call(root.querySelectorAll('[data-fv5="' + k + '"]')); }
  function num(v, d) { var n = parseInt(v, 10); return isNaN(n) ? d : n; }

  /* 与内置卡同一组预置：安静 = 42/48/52/55 · 60/65/72/80；性能 = 40/45/50/55 · 60/65/75/80
     native（系统默认）不落锚点：它把 pwm1 交回内核 thermal，本卡只管把意图写进 fan.conf。 */
  var PRESETS = {
    quiet:       { h: [42, 48, 52, 55], hd: [30, 70], c: [60, 65, 72, 80], cd: [30, 70] },
    performance: { h: [40, 45, 50, 55], hd: [50, 85], c: [60, 65, 75, 80], cd: [60, 85] }
  };
  var FIELDS = ['h0', 'h1', 'h2', 'h3', 'hd2', 'hd3', 'c0', 'c1', 'c2', 'c3', 'cd2', 'cd3'];
  var D1 = 30;          /* 起转转速：与驱动 FAN_DUTY_MIN 同口径，T1 处阶跃到它 */
  var LIVE = null;      /* 最近一次 status 回传，供彩条游标取温度与实际转速 */
  var SNAP = null;      /* custom 模式下用户最后编辑的 12 个锚点 */
  var dirty = false;    /* 用户动过控件：轮询期间不回填表单，免得每 5 秒把选择抹掉 */

  function curMode() {
    var r = root.querySelector('input[name="fv5-profile"]:checked');
    return (r && r.value) || 'quiet';
  }

  function snapshot() {
    SNAP = {};
    FIELDS.forEach(function (k) { var el = q(k); if (el) SNAP[k] = el.value; });
  }

  /* 三个来源类字段的翻译表（都是设备侧内部值 → 人话，未知值原样透出）：
       ctrl-src  温控来源   = 风扇转速指令是谁给的（全局，CPU 路和硬盘路都服从它）
       temp-src  取温通道   = 硬盘温度从哪个通道读（只管硬盘；CPU 温度固定走 hwmon）
       hdd-pwr   硬盘状态   = 硬盘电源状态（休眠时温度显示 —，因为压根没读） */
  var TX_CTRL = { 'curve': '应用曲线', 'thermal': '温度过高全速', 'manual': '手动设置', 'kernel': '系统接管', 'service': '原生服务', 'engine': '内嵌引擎', 'none': '未接管', 'external': '外部控制', 'default': '驱动自带', 'hold:default-fail': '保持上次' };
  var TX_TEMP = { 'hwmon': '系统传感器', 'smartctl': '直接读硬盘', 'asleep': '休眠未读', 'none': '读不到' };
  var TX_PWR = { 'active': '运行中', 'idle': '空闲', 'standby': '已休眠', 'sleeping': '已休眠', 'unknown': '未知' };

  function setMeta(key, table, val, muteWhenIdle) {
    var el = q(key);
    if (!el) return;
    var raw = (val === undefined || val === null) ? '' : String(val).trim();
    el.textContent = raw ? (table[raw] || raw) : '—';
    var mute = muteWhenIdle && raw && (raw === 'standby' || raw === 'sleeping' || raw === 'unknown' || raw === 'none');
    el.className = mute ? 'mute' : '';
  }

  function restoreSnapshot() {
    if (!SNAP) return;
    FIELDS.forEach(function (k) {
      var el = q(k);
      if (el && SNAP[k] !== undefined) el.value = SNAP[k];
    });
  }

  function lockInputs(ro) {
    FIELDS.forEach(function (k) {
      var el = q(k);
      if (!el) return;
      el.disabled = ro;
      el.classList.toggle('fv5-ro', ro);
    });
  }

  function fillPreset(md) {
    var p = PRESETS[md];
    if (md === 'custom') {
      restoreSnapshot();
    } else if (p) {
      ['h0', 'h1', 'h2', 'h3'].forEach(function (k, i) { q(k).value = p.h[i]; });
      q('hd2').value = p.hd[0]; q('hd3').value = p.hd[1];
      ['c0', 'c1', 'c2', 'c3'].forEach(function (k, i) { q(k).value = p.c[i]; });
      q('cd2').value = p.cd[0]; q('cd3').value = p.cd[1];
    }
    lockInputs(md !== 'custom');
    renderChart();
  }

  /* 只勾选 radio / 切输入框可编辑态，不拿预置值盖掉输入框 ——
     输入框是"界面画什么"的唯一真源，而它由 params.conf 回填（见 fill） */
  function markRadio(md) {
    md = md || 'quiet';
    root.querySelectorAll('input[name="fv5-profile"]').forEach(function (r) {
      r.checked = (r.value === md);
    });
    lockInputs(md !== 'custom');
    if (md === 'custom' && lastMode !== 'custom') setCurve(true);   /* 切到自定义 → 自动展开 */
    lastMode = md;
  }

  function paintMode(md) {
    md = md || 'quiet';
    markRadio(md);
    fillPreset(md);
    /* 选「系统默认」就把「只有 CPU 温控、没有硬盘温控」这条讲明白，避免以为
       交回系统还管硬盘温度。锚点区不展开是对的：native 不落锚点。 */
    var warn = q('native-warn');
    if (warn) warn.hidden = (md !== 'native');
  }

  /* 锚点区展开开关：入口是一张标签卡；切到「自定义」时自动展开一次，
     之后用户自己收起就保持收起（轮询不会把它顶开）。 */
  var CURVE_OPEN = false;
  var lastMode = null;

  function setCurve(open) {
    CURVE_OPEN = !!open;
    var hd = q('cvhd'), body = q('cvbody'), pill = q('cvpill');
    if (!hd || !body) return;
    body.hidden = !CURVE_OPEN;
    hd.classList.toggle('open', CURVE_OPEN);
    hd.setAttribute('aria-expanded', CURVE_OPEN ? 'true' : 'false');
    if (pill) pill.textContent = CURVE_OPEN ? '收起 ▴' : '展开 ▾';
  }

  /* 底部「说明」：默认折叠，点开看细节；点到别处 / 焦点移走 / Esc 就自动收起，
     平时不占版面。 */
  var NOTE_OPEN = false;

  function setNote(open) {
    NOTE_OPEN = !!open;
    var hd = q('nthd'), body = q('ntbody'), sign = q('ntsign');
    if (!hd || !body) return;
    body.hidden = !NOTE_OPEN;
    hd.classList.toggle('open', NOTE_OPEN);
    hd.setAttribute('aria-expanded', NOTE_OPEN ? 'true' : 'false');
    if (sign) sign.textContent = NOTE_OPEN ? '▾' : '▸';
  }

  /* 「生效中」框：只标后端回显的那一态；且只在「这张卡正在控硬件」时才亮，
     没在控的那张由 cards.js 在面板上标 data-s2live=0，这里就不再自说自话。 */
  function paneLive() {
    var p = root.closest ? root.closest('.s2c-pane') : null;
    if (!p) return true;
    return p.dataset.s2live !== '0';
  }

  function markLive(md) {
    var on = paneLive();
    root.querySelectorAll('input[name="fv5-profile"]').forEach(function (r) {
      var lab = r.closest ? r.closest('label') : r.parentNode;
      if (lab && lab.classList) lab.classList.toggle('live', on && r.value === md);
    });
  }

  /* ── 三段条：绿 T1–T2 / 橙 T2–T3 / 红 T3–T4，宽度按温度区间比例 ──
     文字色不在这里内联：底色是半透明渐变，深色 / 浅色两套主题下所需的字色正相反，
     由 card.html 的 .fv5-seg.g1/.g2/.g3 按 [data-theme] 给（浅色主题用同色相深调，
     对比度过 WCAG AA）。 */
  var SEG = [
    { bg: 'linear-gradient(180deg,rgba(126,240,176,.30),rgba(126,240,176,.08))', cls: 'g1' },
    { bg: 'linear-gradient(180deg,rgba(255,196,107,.30),rgba(255,196,107,.08))', cls: 'g2' },
    { bg: 'linear-gradient(180deg,rgba(255,138,138,.32),rgba(255,138,138,.08))', cls: 'g3' }
  ];

  function values() {
    return {
      hdd: { t1: num(q('h0').value, 42), t2: num(q('h1').value, 48), t3: num(q('h2').value, 52),
             t4: num(q('h3').value, 55), d1: D1, d2: num(q('hd2').value, D1), d3: num(q('hd3').value, 70) },
      cpu: { t1: num(q('c0').value, 60), t2: num(q('c1').value, 65), t3: num(q('c2').value, 72),
             t4: num(q('c3').value, 80), d1: D1, d2: num(q('cd2').value, D1), d3: num(q('cd3').value, 70) }
    };
  }

  /* 与 s2hw-daemon 的 curve_duty 同一套算术（t<T1→0，T1 阶跃到起转 30%，
     三段线性，T4→100），否则界面会算出第二套百分比、与硬件实际下发打架。 */
  function curvePct(c, t) {
    if (t === null) return null;
    if (!(c.t4 > c.t1)) return 100;
    if (t < c.t1) return 0;
    if (t >= c.t4) return 100;
    if (t < c.t2) return c.d1 + (t - c.t1) * (c.d2 - c.d1) / (c.t2 - c.t1);
    if (t < c.t3) return c.d2 + (t - c.t2) * (c.d3 - c.d2) / (c.t3 - c.t2);
    return c.d3 + (t - c.t3) * (100 - c.d3) / (c.t4 - c.t3);
  }

  function numOrNull(v) { var n = parseFloat(v); return isNaN(n) ? null : n; }

  /* 游标状态：横向位置取实际下发百分比；箭头方向按同一公式分别算两路再取高者
     （聚合的 duty_pct 只用于定位，不用来判断"谁在控"，否则永远看不出是哪一路）。
     preview=true 时（用户正在手改锚点、还没下发）位置改用手算的预览值。 */
  function markerState(v, preview) {
    var d = LIVE || {};
    var duty = numOrNull(d.duty_pct);
    /* 系统默认：转速由内核 thermal 给，跟锚点无关 —— 游标只报真实占空比，
       不按曲线算方向，免得把"系统给的速度"错标成 CPU/硬盘触发 */
    if (curMode() === 'native') {
      if (duty === null) return null;
      duty = Math.max(0, Math.min(100, Math.round(duty)));
      return { pct: duty, byCpu: null, off: duty <= 0, sys: true };
    }
    var ct = numOrNull(d.cpu_temp), ht = numOrNull(d.hdd_max_temp);
    var pc = curvePct(v.cpu, ct), ph = curvePct(v.hdd, ht);
    if (preview) {
      if (pc === null && ph === null) return null;
      duty = Math.max(pc === null ? 0 : pc, ph === null ? 0 : ph);
    } else if (duty === null) {
      if (pc === null && ph === null) return null;
      duty = Math.max(pc === null ? 0 : pc, ph === null ? 0 : ph);
    }
    duty = Math.max(0, Math.min(100, Math.round(duty)));
    var byCpu = null;
    if (pc !== null || ph !== null) byCpu = (pc !== null && (ph === null || pc >= ph));
    return { pct: duty, byCpu: byCpu, off: duty <= 0, preview: !!preview };
  }

  function colOf(st) {
    if (!st || st.off || st.byCpu === null) return 'var(--dim)';
    return st.byCpu ? 'var(--cy)' : 'var(--mg)';
  }
  function arrowOf(st) {
    if (!st || st.off || st.byCpu === null) return '·';
    return st.byCpu ? '▲' : '▼';
  }
  function labelOf(st) {
    if (!st) return '无读数';
    if (st.sys) return '系统';
    if (st.preview) return '预览';
    if (st.off) return '停转';
    return st.byCpu === null ? '—' : (st.byCpu ? 'CPU' : '硬盘');
  }
  function tipOf(st) {
    if (!st) return '无温度读数';
    if (st.sys) return '系统默认：转速由系统侧给（有内嵌温控则为引擎的 SoC+HDD 曲线），与锚点无关';
    if (st.off) return '低于 T1，停转';
    if (st.preview) return '手改未下发，按新锚点预览';
    return st.byCpu === null ? '无温度读数' : (st.byCpu ? '触发来自 CPU' : '触发来自硬盘');
  }

  /* 0%/100% 时把标签往内翻，避免贴着卡片边缘被裁掉；指针落点仍严格等于 pct */
  function mkShift(pct) {
    if (pct <= 10) return 'translate(-6px,-50%)';
    if (pct >= 90) return 'translate(calc(-100% + 6px),-50%)';
    return 'translate(-50%,-50%)';
  }

  /* 游标阻尼：真实数值变化时按比例逼近目标（约 0.3 秒收敛，不瞬移）；
     首次出现或节点重建时直接落在当前位置，不从别处滑进来。 */
  var shownPct = null, targetPct = null, curRaf = 0;

  function cursorPaint(pct) {
    var mk = q('cursor');
    if (!mk) return;
    mk.style.left = pct + '%';
    mk.style.transform = mkShift(pct);
    var vv = q('cv');
    if (vv) vv.textContent = Math.round(pct) + '%';
  }

  function cursorStep() {
    curRaf = 0;
    var mk = q('cursor');
    if (!mk || targetPct === null || shownPct === null) return;
    var d = targetPct - shownPct;
    if (Math.abs(d) < 0.2) { shownPct = targetPct; cursorPaint(shownPct); return; }
    shownPct += d * 0.18;
    cursorPaint(shownPct);
    curRaf = window.requestAnimationFrame(cursorStep);
  }

  /* 位置直接写进初始样式：新建节点不会从 0% 滑过来（这层抖动就是"刷新一下游标乱跑"的观感来源） */
  function cursorHtml(st) {
    var col = colOf(st);
    var pct = st ? st.pct : 50;
    if (shownPct !== null && isFinite(shownPct)) pct = shownPct;   /* 重建时从动画当前位置接着画 */
    return '<div class="fv5-cur"><div class="fv5-cur-track"><span class="fv5-cur-rail"></span>' +
      '<span class="fv5-cur-mk' + (st && st.off ? ' off' : '') + '" data-fv5="cursor" style="left:' + pct + '%;transform:' + mkShift(pct) + '">' +
        '<b class="fv5-cur-ar" data-fv5="car" style="color:' + col + '" title="' + tipOf(st) + '">' + arrowOf(st) + '</b>' +
        '<span class="fv5-cur-v" data-fv5="cv" style="color:' + col + '">' + (st ? Math.round(pct) + '%' : '—') + '</span>' +
        '<span class="fv5-cur-t" data-fv5="ct">' + labelOf(st) + '</span>' +
      '</span></div></div>';
  }

  /* 只改样式，不重建 DOM —— 2 秒一轮的实时帧走这条，页面不会闪 */
  function syncCursor() {
    var mk = q('cursor');
    if (!mk) return;
    var st = markerState(values(), dirty);
    if (!st) { mk.style.opacity = '0'; return; }
    var col = colOf(st);
    mk.style.opacity = '';
    mk.classList.toggle('off', !!st.off);
    var ar = q('car'), vv = q('cv'), tt = q('ct');
    if (ar) { ar.textContent = arrowOf(st); ar.style.color = col; ar.title = tipOf(st); }
    if (vv) vv.style.color = col;
    if (tt) { tt.textContent = labelOf(st); tt.title = tipOf(st); }

    var tgt = st.pct;
    if (shownPct === null || !isFinite(shownPct)) {
      shownPct = tgt; targetPct = tgt; cursorPaint(tgt);
    } else if (Math.abs(tgt - shownPct) < 0.2) {
      shownPct = tgt; targetPct = tgt; cursorPaint(tgt);
    } else {
      targetPct = tgt;
      if (!curRaf) curRaf = window.requestAnimationFrame(cursorStep);
    }
  }

  function bar(label, c) {
    var w = [Math.max(c.t2 - c.t1, 1), Math.max(c.t3 - c.t2, 1), Math.max(c.t4 - c.t3, 1)];
    var tot = w[0] + w[1] + w[2];
    function seg(i, temps, speeds) {
      var pct = (w[i] * 100 / tot).toFixed(2);
      return '<div class="fv5-seg ' + SEG[i].cls + '" style="flex:0 0 ' + pct + '%;background:' + SEG[i].bg + '">' +
             '<i>' + temps + '</i>' +
             '<b>' + speeds + '</b></div>';
    }
    return '<div class="fv5-lbl"><span>' + label + '</span>' +
           '<span>低于 ' + c.t1 + '℃ 停转 · 高于 ' + c.t4 + '℃ 全速</span></div>' +
           '<div class="fv5-bar">' +
             seg(0, c.t1 + '–' + c.t2 + '℃', '30→' + c.d2 + '%') +
             seg(1, c.t2 + '–' + c.t3 + '℃', c.d2 + '→' + c.d3 + '%') +
             seg(2, c.t3 + '–' + c.t4 + '℃', c.d3 + '→100%') +
           '</div>';
  }

  /* 条的内容随锚点变化才重建：签名没变就只推游标，
     避免每 5 秒 innerHTML 重画一次彩条与游标（旧版就是这里闪） */
  var chartSig = '';
  function renderChart() {
    var box = q('chart');
    if (!box) return;
    var v = values();
    var sig = [v.cpu.t1, v.cpu.t2, v.cpu.t3, v.cpu.t4, v.cpu.d1, v.cpu.d2, v.cpu.d3,
               v.hdd.t1, v.hdd.t2, v.hdd.t3, v.hdd.t4, v.hdd.d1, v.hdd.d2, v.hdd.d3].join('|');
    if (sig === chartSig && q('cursor')) { syncCursor(); return; }
    chartSig = sig;
    box.innerHTML = bar('处理器', v.cpu) + cursorHtml(markerState(v, dirty)) + bar('硬盘', v.hdd);
  }

  /* [ssd-guard] SSD 温度开关：回显随 status，保存时并入 apply 的 payload。
     它不是独立卡片、不参与「生效中」，跟着本卡一次保存就够。 */
  var ssdTouched = false;
  function syncSsd(d) {
    var el = q('ssd');
    if (!el) return;
    var hint = q('ssdhint');
    if (hint) hint.textContent = (d.ssd_engine === 0 || d.ssd_engine === '0') ? '执行层未打补丁' : '';
    if (ssdTouched) return;
    var v = d.ignore_ssd;
    el.checked = (v === 1 || v === true || v === '1');
  }

  function fill(d) {
    d = d || {};
    syncSsd(d);
    LIVE = d;                                   /* 游标每次轮询都跟着这组实时值走 */
    var duty = numOrNull(d.duty_pct);
    q('duty').innerHTML = (duty === null ? '—' : Math.round(duty) + '<em>%</em>');
    /* 三个字段语义不同，各写各的节点：温控来源（占空比谁给的）/ 取温通道（硬盘温度从哪读）
       / 硬盘电源状态。以前它们挤在同一个 <b data-fv5="src"> 上，才会出现 hwmon⇄external 来回跳。 */
    setMeta('ctrl-src', TX_CTRL, d.source, false);
    setMeta('temp-src', TX_TEMP, d.hdd_source, false);
    setMeta('hdd-pwr', TX_PWR, d.hdd_pwr, true);
    q('cpu').textContent = (d.cpu_temp === undefined || d.cpu_temp === null) ? '—' : d.cpu_temp;
    q('hdd').textContent = (d.hdd_max_temp === undefined || d.hdd_max_temp === null) ? '—' : d.hdd_max_temp;

    if (!dirty) {
      var conf = d.conf || {};
      [['h0', 'HDD_T1'], ['h1', 'HDD_T2'], ['h2', 'HDD_T3'], ['h3', 'HDD_T4']].forEach(function (p) {
        if (conf[p[1]] !== undefined) q(p[0]).value = conf[p[1]];
      });
      [['c0', 'CPU_T1'], ['c1', 'CPU_T2'], ['c2', 'CPU_T3'], ['c3', 'CPU_T4']].forEach(function (p) {
        if (conf[p[1]] !== undefined) q(p[0]).value = conf[p[1]];
      });
      if (conf.HDD_D2 !== undefined) q('hd2').value = conf.HDD_D2;
      if (conf.HDD_D3 !== undefined) q('hd3').value = conf.HDD_D3;
      if (conf.CPU_D2 !== undefined) q('cd2').value = conf.CPU_D2;
      if (conf.CPU_D3 !== undefined) q('cd3').value = conf.CPU_D3;
      /* 回显只勾预置单选，不复填预置值：否则 params.conf 里的实际锚点会被预设盖掉，
         界面画 42/48、硬件跑 33/40 的那种"两套口径"就是这么来的 */
      if (d.mode) markRadio(d.mode);
      renderChart();
    } else {
      syncCursor();                             /* 正在编辑：彩条按手填值，游标照实时转速 */
    }
    if (d.mode) markLive(d.mode);

    var msg = q('msg');
    if (d.note) {
      msg.textContent = d.note;
      msg.classList.add('show');
      msg.classList.toggle('info', d.note_kind === 'info');
      msg.classList.toggle('warn', d.note_kind !== 'info');
    } else {
      msg.textContent = '';
      msg.classList.remove('show', 'warn', 'info');
    }
  }

  /* 轮询加序号：status 偶发慢于 5 秒时，先发的旧响应晚到会把游标拽回旧位置 */
  var seq = 0;
  function refresh() {
    var my = ++seq;
    window.S2Card.run(ID, 'status', {}).then(function (r) {
      if (my !== seq) return;
      if (r && r.ok) fill(r.data || {});
      else if (r && r.msg) window.S2Card.toast(r.msg, false);
    }).catch(function () {});
  }

  /* 待机卡点「保存并应用」：先把它切成生效，再下发 —— 否则会被服务端的互锁拒掉，
     表现成"点了没反应、要再点一次"。cards.js 的 commitActive 也是这个语义，只是延后一拍。 */
  function applyCard() {
    var md = curMode();
    var v = values();
    var p = {
      mode: md,
      IGNORE_SSD_TEMP: (q('ssd') && q('ssd').checked) ? 1 : 0,   /* [ssd-guard] */
      HDD_T1: v.hdd.t1, HDD_T2: v.hdd.t2, HDD_T3: v.hdd.t3, HDD_T4: v.hdd.t4,
      HDD_D2: v.hdd.d2, HDD_D3: v.hdd.d3,
      CPU_T1: v.cpu.t1, CPU_T2: v.cpu.t2, CPU_T3: v.cpu.t3, CPU_T4: v.cpu.t4,
      CPU_D2: v.cpu.d2, CPU_D3: v.cpu.d3
    };
    var go = function () {
      window.S2Card.run(ID, 'apply', p).then(function (r) {
        window.S2Card.toast((r && r.msg) || (r && r.ok ? '已应用' : '应用失败'), !!(r && r.ok));
        if (r && r.ok) dirty = false;
        if (r && r.ok) ssdTouched = false;   /* [ssd-guard] */
        refresh();
      }).catch(function () { window.S2Card.toast('请求失败', false); });
    };
    if (paneLive() || typeof window.S2Card.activate !== 'function') { go(); return; }
    window.S2Card.activate(ID).then(go).catch(go);
  }

  qa('apply').forEach(function (btn) { btn.addEventListener('click', applyCard); });

  /* [ssd-guard] 手动动过就先别回显，免得轮询把没保存的选择抹掉 */
  (function () {
    var el = q('ssd');
    if (el) el.addEventListener('change', function () { ssdTouched = true; });
  })();

  root.querySelectorAll('input[name="fv5-profile"]').forEach(function (r) {
    r.addEventListener('change', function () {
      dirty = true;
      if (curMode() === 'custom' && !SNAP) snapshot();
      paintMode(r.value);
    });
  });

  FIELDS.forEach(function (k) {
    var el = q(k);
    if (!el) return;
    el.addEventListener('input', function () {
      dirty = true;
      if (curMode() === 'custom') { snapshot(); renderChart(); }
    });
  });

  var cvhd = q('cvhd');
  if (cvhd) cvhd.addEventListener('click', function () { setCurve(!CURVE_OPEN); });
  setCurve(false);

  var nthd = q('nthd');
  var noteWrap = q('note');
  if (nthd && noteWrap) {
    nthd.addEventListener('click', function () { setNote(!NOTE_OPEN); });
    /* 离开就收：指针落到块外（捕获阶段，先于 click） */
    document.addEventListener('pointerdown', function (e) {
      if (NOTE_OPEN && !noteWrap.contains(e.target)) setNote(false);
    }, true);
    /* 键盘 Tab 走掉也收；焦点还在块内则留 */
    noteWrap.addEventListener('focusout', function (e) {
      if (!NOTE_OPEN) return;
      var to = e.relatedTarget;
      if (to && noteWrap.contains(to)) return;
      setTimeout(function () {
        if (NOTE_OPEN && !noteWrap.contains(document.activeElement)) setNote(false);
      }, 0);
    });
    document.addEventListener('keydown', function (e) {
      if (e.key === 'Escape' && NOTE_OPEN) setNote(false);
    });
  }
  setNote(false);

  /* 只吃实时数字（转速/两路温度/来源）的快路径：不动锚点输入框、不动模式单选、
     不重建彩条 —— 供主程序每 2 秒的统一时钟调用，和总览面板同帧。 */
  function applyLive(s) {
    if (!s) return;
    var d = {};
    for (var k in LIVE) d[k] = LIVE[k];          /* 保留 conf / mode / exec / note 这些慢变量 */
    if (s.fan_level !== undefined) d.duty_pct = s.fan_level;
    if (s.fan_source !== undefined) d.hdd_source = s.fan_source;   /* 取温通道 */
    if (s.duty_source !== undefined) d.source = s.duty_source;     /* 温控来源 */
    if (s.hdd_pwr !== undefined) d.hdd_pwr = s.hdd_pwr;            /* 硬盘电源状态 */
    if (s.cpu_temp !== undefined) d.cpu_temp = s.cpu_temp;
    if (s.hdd_max_temp !== undefined) d.hdd_max_temp = s.hdd_max_temp;
    if (s.fan_mode !== undefined) d.mode_rt = s.fan_mode;
    LIVE = d;
    var duty = numOrNull(d.duty_pct);
    q('duty').innerHTML = (duty === null ? '—' : Math.round(duty) + '<em>%</em>');
    setMeta('ctrl-src', TX_CTRL, d.source, false);
    setMeta('temp-src', TX_TEMP, d.hdd_source, false);
    setMeta('hdd-pwr', TX_PWR, d.hdd_pwr, true);
    q('cpu').textContent = (d.cpu_temp === undefined || d.cpu_temp === null) ? '—' : d.cpu_temp;
    q('hdd').textContent = (d.hdd_max_temp === undefined || d.hdd_max_temp === null) ? '—' : d.hdd_max_temp;
    syncCursor();
  }

  paintMode('quiet');
  refresh();
  /* 有主程序的统一时钟就跟它走：实时数字每拍（2 秒）对齐，参数每 6 秒复核一次；
     没有（单卡片夹具 / 老版本宿主）就退回自己 5 秒轮询，功能不变。 */
  if (window.S2Live && typeof window.S2Live.add === 'function') {
    window.S2Live.add(applyLive, 0);
    window.S2Live.add(function () { refresh(); }, 6);
  } else {
    setInterval(refresh, 5000);
  }
})();
