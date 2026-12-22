/* S2 硬件控制台 前端逻辑 */
const $ = (s) => document.querySelector(s);
const state = { conf: null, leds: [] };
const GAUGE_C = 301.6;
const NEST = { cpu: 2 * Math.PI * 86, hdd: 2 * Math.PI * 66, fan: 2 * Math.PI * 46 };  // 同心环嵌套仪表盘各环周长          // r=48 的圆周长
const TREND_N = 90;             // 趋势图采样点数（2s 采样 × 90 = 3 分钟窗口）
const HIST = { cpu: [], hdd: [], fan: [] };
let histSeeded = false;
let interactLock = false;  // 编辑配置时锁住 refreshFull 不覆盖正在改的值
function lockConfig() { interactLock = true; }
function unlockConfig() { interactLock = false; }

function toast(msg, ok) {
  const t = $('#toast');
  t.textContent = msg;
  t.className = 'toast show ' + (ok === false ? 'err' : 'ok');
  setTimeout(() => (t.className = 'toast'), 2600);
}

/* ---------- 运行权限：只在本次页面会话内有效 ----------
   窗口默认关闭（->）。要开窗就在窗口顶部那条提醒里的密码框输这台设备的系统账号密码：
   管理员账号（uid 0 或能 sudo）→ #> root；普通账号 → $> 普通权限。
   到期/空闲由服务端收回，这里只做界面同步。 */
try { localStorage.removeItem('s2token'); } catch (e) { /* 老版本可能存过，进来就清掉 */ }

/* opt.askPwd：只有"用户刚刚点了执行动作"（跑脚本 / 上传 / 删除 / 发布 / 查看脚本）
   才提示去开窗口。页面加载、轮询、卡片拉状态一律静默 —— 打开页面绝不该被输入框拦住。 */
async function api(path, body, opt0) {
  const opt0v = opt0 || {};
  const opt = { headers: {} };
  if (body) {
    opt.method = 'POST';
    opt.headers['Content-Type'] = 'application/json';
    opt.body = JSON.stringify(body);
  }
  const r = await fetch(path, opt);
  let data = {};
  try { data = await r.json(); } catch (e) { data = {}; }
  if (r.status === 401 && data && data.window_closed) {
    await refreshAuthPill();
    if (opt0v.askPwd) {
      /* 不弹浏览器 prompt：凭证统一在脚本窗口顶部那条提醒里的密码框输。
         验过之后自动重发刚才这一次请求（pendingRetry），人不用再点一遍。 */
      pendingRetry = () => api(path, body, { askPwd: false });
      askAuth('窗口关闭：在顶部提醒条的密码框输入这台设备的系统账号密码，回车确认');
      return { ok: false, code: 'need_auth', msg: '等你在顶部密码框输密码开窗' };
    }
    return { ok: false, code: 'window_closed', msg: '脚本窗口未开启' };
  }
  return data;
}

/* ---------------- 窗口权限：-> / $> / #> ---------------- */
/* 三种状态都由服务端算，只活在这次页面会话里：
   none「->」窗口服务关闭（默认态）—— 脚本一律不跑，先输密码开窗
   user「$>」普通权限 —— 输的是普通账号密码，脚本以那个账号的身份跑
   root「#>」root    —— 输的是管理员密码，脚本直接以 root 跑，限时收回 */
let S2PRIV = { mode: 'none', prompt: '->', left: 0, ttl: 0, user: '' };
let pendingRetry = null;

function promptChar(m) { return m === 'root' ? '#>' : (m === 'user' ? '$>' : '->'); }

function idlePlaceholder() {
  if (S2PRIV.mode === 'root') return '管理员权限已开启';
  if (S2PRIV.mode === 'user') return '普通权限；需要更高权限时在上方输管理员密码';
  return '窗口关闭：在上方输入系统密码开窗（这里只用来回答脚本提问）';
}

/* 提示框里的密码输入框：只在"窗口关闭 / 要管理员密码"时露出来，
   root、普通权限已开窗后就收回去（密码不在页面上多待一秒）。 */
function setInlinePw(show, placeholder) {
  const p = $('#s2auth-p');
  if (!p) return;
  p.hidden = !show;
  if (show) {
    p.placeholder = placeholder || '本机系统账号密码，回车确认';
  } else {
    p.value = '';
  }
}

function askAuth(msg, wantRoot) {
  toast(msg || '请输入系统密码', false);
  const ip = $('#s2auth-p');
  if (ip && !ip.hidden) {
    ip.focus();
    ip.placeholder = wantRoot ? '管理员密码，回车确认' : '本机系统账号密码，回车确认';
    return;
  }
  const ti = $('#term-input');
  if (ti) {
    ti.focus();
    ti.placeholder = wantRoot
      ? '这条脚本需要管理员密码'
      : idlePlaceholder();
  }
}

/* 提示符 + root 警告条 + 权限徽标，三处一起画，口径不会分叉。 */
function paintPriv(p, gateUser) {
  if (p) S2PRIV = p;
  const ch = promptChar(S2PRIV.mode);
  const pr = $('#term-prompt');
  if (pr) { pr.textContent = ch; pr.className = 'ti-prompt pr-' + (S2PRIV.mode || 'none'); }
  const w = $('#priv-warn');
  if (w) {
    if (S2PRIV.mode === 'root') {
      const l = Math.max(0, S2PRIV.left || 0);
      const mm = Math.floor(l / 60), ss = l % 60;
      w.className = 'priv-warn on';
      w.innerHTML = '<span class="pw-txt"><b>管理员权限已开启</b>（'
        + (S2PRIV.user || '') + ' · 剩 ' + mm + ':' + (ss < 10 ? '0' : '') + ss + '）。'
        + '接下来运行的脚本会改动系统设置，做完无法撤销。关掉页面或点右侧按钮可以马上收回。</span>'
        + '<button id="priv-off" type="button">退出权限</button>';
    } else { w.className = 'priv-warn'; w.innerHTML = ''; }
  }
  const ti = $('#term-input');
  if (ti && !curJob) ti.placeholder = idlePlaceholder();
}

/* root 态倒计时：本地每秒减，减到 0 再向服务端要一次真状态（收回后提示符会自己变） */
setInterval(function () {
  if (S2PRIV.mode !== 'root') return;
  S2PRIV.left = Math.max(0, (S2PRIV.left || 0) - 1);
  paintPriv();
  if (S2PRIV.left === 0) refreshAuthPill();
}, 1000);

/* ---------------- 脚本窗口权限徽标 ---------------- */
/* 三种状态：
   off  = 窗口服务关闭（->，默认态）—— 指向下方输入栏
   ok   = 普通权限（$>，普通账号密码已验）
   run  = root 权限（#>）/ 或"这条脚本要 root，等输入管理员密码" */
async function refreshAuthPill(extra) {
  const box = $('#s2auth'), t = $('#s2auth-t'), b = $('#s2auth-b');
  if (!box || !t || !b) return;
  if (extra && extra.need_root) {
    box.className = 'run';
    t.innerHTML = '<b>这条脚本需要管理员权限</b> · 请输入<b>管理员密码</b>：'
      + (extra.msg ? '<br>' + extra.msg : '');
    b.hidden = true;
    setInlinePw(true, '管理员密码，回车确认');
    return;
  }
  let st = {};
  try {
    st = await fetch('/api/auth/state').then((r) => r.json());
  } catch (e) { /* 拿不到就按关闭显示 */ }
  const p = (st && st.priv) || { mode: 'none', prompt: '->' };
  if (p.why) toast(p.why, false);
  paintPriv(p, st && st.gate_user);
  if (p.mode === 'root') {
    box.className = 'run';
    t.innerHTML = '<b>管理员权限</b> · <b>' + (p.user || '') + '</b> 已验证；'
      + '脚本以最高权限运行，' + Math.floor((p.left || 0) / 60) + ' 分钟后或空闲自动收回';
    b.textContent = '退出权限';
    b.dataset.act = 'rootoff';
    b.hidden = false;
    setInlinePw(false);
  } else if (p.mode === 'user') {
    box.className = '';
    t.innerHTML = '<b>普通权限</b> · 已用 <b>' + (p.user || '') + '</b> 的密码开窗；'
      + '需要更高权限时，在上面的框里输管理员密码';
    b.textContent = '撤销权限';
    b.dataset.act = 'revoke';
    b.hidden = false;
    setInlinePw(true, '管理员密码，回车确认');
  } else {
    box.className = 'off';
    t.innerHTML = '<b>窗口关闭</b> · 请输入这台设备的系统密码';
    b.hidden = true;
    setInlinePw(true, '系统密码，回车确认');
  }
}

function bindAuthPill() {
  const b = $('#s2auth-b');
  if (!b || b.dataset.bound) return;
  b.dataset.bound = '1';
  b.onclick = async () => {
    const act = b.dataset.act || 'focus';
    if (act === 'rootoff' || act === 'revoke') {
      try { await api('/api/auth/drop', { why: act }); } catch (e) { /* 已收回 */ }
      toast(act === 'rootoff' ? '权限已收回' : '窗口已关闭', true);
      await refreshAuthPill();
      return;
    }
    if (act === 'refresh') { await refreshAuthPill(); return; }
    askAuth('请输入这台设备的系统密码');
  };
  /* 提示框里的密码框：回车确认，成功/失败都清空，不留在页面上 */
  const ip = $('#s2auth-p');
  if (ip && !ip.dataset.bound) {
    ip.dataset.bound = '1';
    ip.addEventListener('keydown', async (e) => {
      if (e.key !== 'Enter') return;
      e.preventDefault();
      const v = ip.value;
      ip.value = '';
      if (!v.trim()) return;
      await authSubmit(v);
    });
  }
  const w = $('#priv-warn');
  if (w && !w.dataset.bound) {
    w.dataset.bound = '1';
    w.addEventListener('click', async (e) => {
      if (e.target && e.target.id === 'priv-off') {
        try { await api('/api/auth/drop', { why: 'button' }); } catch (err) { /* 已收回 */ }
        toast('权限已收回', true);
        await refreshAuthPill();
      }
    });
  }
}

/* ---------------- 敏感输入不留存 ---------------- */
/* 管理员密码只在这个输入框里活到本次回车为止：成功、失败、切走页面都清掉，
   不写 localStorage，也不让浏览器 autocomplete 记住。 */
function scrubPwd() {
  /* 空闲时输入框里只可能是密码，一律清掉；脚本运行中那是应答输入，留着 */
  const ip = document.getElementById('s2auth-p');
  if (ip) ip.value = '';
  if (!curJob) {
    const ti = document.getElementById('term-input');
    if (ti) ti.value = '';
  }
}
window.addEventListener('pagehide', function () {
  scrubPwd();
  /* 关页面就把 root 态收回（服务端还有到期兜底） */
  if (S2PRIV.mode === 'root' && navigator.sendBeacon) {
    try {
      navigator.sendBeacon('/api/auth/drop',
        new Blob([JSON.stringify({ why: 'pagehide' })], { type: 'application/json' }));
    } catch (e) { /* 服务端还有到期兜底 */ }
  }
});
window.addEventListener('beforeunload', scrubPwd);
document.addEventListener('visibilitychange', function () {
  if (document.hidden) scrubPwd();
});

/* 没有"访问口令"这层东西了：窗口的开关完全由最下面那个输入栏决定 ——
   输系统账号密码，管理员账号 → #> root，普通账号 → $> 普通权限。 */

async function hw(op, params, quiet) {
  const r = await api('/api/hw', { op, params }, { askPwd: true });
  if (!quiet) toast(r.msg || (r.ok ? '完成' : '失败'), r.ok);
  return r;
}

/* ---------- 环形仪表 ---------- */
function setGauge(boxId, valId, val, max, warn, crit) {
  const box = document.getElementById(boxId);
  const el = document.getElementById(valId);
  if (!el || !box) return;
  el.textContent = (val === 0 || val) ? val : '—';
  box.classList.remove('warn', 'crit');
  const ring = box.querySelector('.g-prog');
  const n = parseFloat(val);
  if (isNaN(n) || n === undefined) {
    if (ring) ring.style.strokeDashoffset = GAUGE_C;
    return;
  }
  const p = Math.max(0, Math.min(1, n / max));
  if (ring) ring.style.strokeDashoffset = (GAUGE_C * (1 - p)).toFixed(1);
  if (crit && n >= crit) box.classList.add('crit');
  else if (warn && n >= warn) box.classList.add('warn');
}

/* ---------- 同心环嵌套仪表盘 ---------- */
function setRing(id, val, max, warn, crit) {
  const el = document.querySelector('.ng-prog.ng-' + id);
  if (!el) return;
  const C = NEST[id];
  const n = parseFloat(val);
  el.style.strokeDasharray = C.toFixed(1);
  el.classList.remove('warn', 'crit');
  if (isNaN(n)) { el.style.strokeDashoffset = C; return; }
  const p = Math.max(0, Math.min(1, n / max));
  el.style.strokeDashoffset = (C * (1 - p)).toFixed(1);
  if (crit && n >= crit) el.classList.add('crit');
  else if (warn && n >= warn) el.classList.add('warn');
}

/* ---------- 温度趋势 ---------- */
function trendY(v) {
  const lo = 20, hi = 100, n = Math.max(lo, Math.min(hi, v));
  return 104 - ((n - lo) / (hi - lo)) * 104;
}
function pushTrend(d) {
  const c = (d.cpu_temp === 0 || d.cpu_temp) ? parseFloat(d.cpu_temp) : NaN;
  const h = (d.hdd_max_temp === 0 || d.hdd_max_temp) ? parseFloat(d.hdd_max_temp) : NaN;
  const f = (d.fan_level === 0 || d.fan_level) ? parseFloat(d.fan_level) : NaN;
  HIST.cpu.push(c); HIST.hdd.push(h); HIST.fan.push(f);
  if (HIST.cpu.length > TREND_N) { HIST.cpu.shift(); HIST.hdd.shift(); HIST.fan.shift(); }
  drawTrend();
}
function drawTrend() {
  ['cpu', 'hdd', 'fan'].forEach((k) => {
    const arr = HIST[k];
    const line = document.getElementById('tl-' + k);
    const dot = document.getElementById('tp-' + k);
    if (!line) return;
    const pts = [];
    let lastIdx = -1;
    for (let i = 0; i < arr.length; i++) {
      const v = arr[i];
      if (v == null || isNaN(v)) continue;
      const x = 320 * (i / (TREND_N - 1));
      pts.push(x.toFixed(1) + ',' + trendY(v).toFixed(1));
      lastIdx = i;
    }
    line.setAttribute('points', pts.join(' '));
    if (!dot) return;
    if (lastIdx < 0) dot.setAttribute('cx', -9);
    else {
      dot.setAttribute('cx', (320 * (lastIdx / (TREND_N - 1))).toFixed(1));
      dot.setAttribute('cy', trendY(arr[lastIdx]).toFixed(1));
    }
  });
}

/* ---------- 状态灯泡 ---------- */
const BULB_PERIOD = 4000;   /* 与真灯「亮 2 秒 / 灭 2 秒」同一节律；也是各盘位灯的对齐基准 */
function setBulb(id, mode) {
  const el = document.getElementById(id);
  if (!el) return;
  const cls = 'bulb ' + (mode || '');
  /* 同类名不再重写，否则每 4 秒刷一次会重启动画，两颗灯各走各的相位 */
  if (el.className === cls) return;
  el.className = cls;
  /* 心跳档：负 delay 把相位钉到绝对时钟上，几颗灯无论先后进入休眠都同步明灭 */
  if (mode === 'gb') el.style.animationDelay = (-(Date.now() % BULB_PERIOD)) + 'ms';
  else el.style.animationDelay = '';
}

/* 硬盘数量：s2hw-daemon 写入的 disks 是每盘温度快照，形如 "sda=33 sdb=41"，
   老版本也可能是纯数字。两种都要能正确得出盘数（原来直接 parseInt 会得到 NaN，
   导致「无硬盘 → 灯全灭」误判）。 */
function diskCount(v) {
  if (typeof v === "string") {
    const m = v.match(/[A-Za-z0-9_]+=-?[0-9]+/g);
    if (m && m.length) return m.length;
    return parseInt(v, 10) || 0;
  }
  return parseInt(v, 10) || 0;
}

/* ---------- 实时数据渲染（仅温度/趋势/服务/灯泡，不碰任何配置表单） ---------- */
function renderLive(d) {
  setRing('cpu', d.cpu_temp, 100, 70, 85);
  setRing('hdd', d.hdd_max_temp, 80, 50, 60);
  setRing('fan', d.fan_level, 100, 70, 90);
  const cpuV = (d.cpu_temp === 0 || d.cpu_temp) ? +d.cpu_temp : null;
  const hddV = (d.hdd_max_temp === 0 || d.hdd_max_temp) ? +d.hdd_max_temp : null;
  const sysT = Math.max(cpuV == null ? -Infinity : cpuV, hddV == null ? -Infinity : hddV);
  $('#ng-temp').textContent = isFinite(sysT) ? sysT : '—';
  $('#ng-cpu-v').textContent = cpuV == null ? '—' : d.cpu_temp;
  $('#ng-hdd-v').textContent = hddV == null ? '—' : d.hdd_max_temp;
  $('#ng-fan-v').textContent = (d.fan_level === 0 || d.fan_level) ? d.fan_level : '—';
  pushTrend(d);

  /* 服务身份 ≠ 脚本窗口权限：硬件层由服务以 root 直控，
     但脚本窗口默认降到 $，要 # 得当场输管理员密码。顶上这个标只报服务身份。 */
  $('#b-uid').textContent = d.root ? '管理员模式' : '普通模式';
  $('#b-uid').className = 'pill' + (d.root ? ' okp' : ' warnp');
  $('#b-uid').title = d.root
    ? '硬件控制以管理员权限运行，能直接控制灯、风扇等硬件'
    : '以普通权限运行，硬件操作经中间件转交';

  updateServices(d.services || {});

  const tag = $('#s-tag');
  const bad = Object.values(d.services || {}).some((v) => v !== 'active' && v !== 'done' && v !== 'unknown' && v !== 'idle');
  tag.textContent = bad ? '服务异常' : '系统正常';
  tag.className = 'hd-tag' + (bad ? ' alert' : '');
  $('#s-updated').textContent = new Date().toTimeString().slice(0, 8);

  /* 电源灯：预览颜色跟守护上报的 led_state 走（green / red / off / restore / blink_red /
     system_indicator），只有旧守护没报状态时才退回按网口链路推断。 */
  const nl = d.net_link || {};
  const nState = $('#p-net-state');
  const povr = ((d.conf || {}).led_override || {}).power || 'auto';
  const pstate = String(d.power_led || '');
  nState.className = 'state';
  if (povr === 'off') {
    nState.classList.add('warn');
    nState.textContent = '已手动关闭，这盏灯现在不亮';
    setBulb('p-bulb', 'grey');
  } else if (povr === 'restore') {
    nState.classList.add('warn');
    nState.textContent = '已交回系统管理' + (nl.up ? '（网线通，系统给绿灯）' : '（网线断，系统给红灯）');
    setBulb('p-bulb', nl.up ? 'g' : 'r');
  } else if (pstate === 'blink_red') {
    nState.classList.add('down');
    nState.textContent = '正在关机，红灯闪';
    setBulb('p-bulb', 'rb');
  } else if (pstate === 'off') {
    nState.classList.add('warn');
    nState.textContent = '这盏灯现在不亮';
    setBulb('p-bulb', 'grey');
  } else if (pstate === 'green') {
    nState.textContent = '网线已连接 → 绿灯';
    setBulb('p-bulb', 'g');
  } else if (pstate === 'red') {
    nState.classList.add('down');
    nState.textContent = '网线断开 → 红灯';
    setBulb('p-bulb', 'r');
  } else if (pstate === 'system_indicator') {
    nState.classList.add('warn');
    nState.textContent = '开机 / 关机指示灯，由系统自己管';
    setBulb('p-bulb', 'o');
  } else if (!nl.deployed) {
    nState.classList.add('warn');
    nState.textContent = '灯暂时不受控制，可在「脚本修复窗口」跑一次「硬件自检」';
    setBulb('p-bulb', 'grey');
  } else if (nl.up) {
    nState.textContent = '网线已连接 → 绿灯';
    setBulb('p-bulb', 'g');
  } else {
    nState.classList.add('down');
    nState.textContent = '网线断开 → 红灯';
    setBulb('p-bulb', 'r');
  }

  /* 硬盘灯：右上角两槽各一颗预览灯，颜色跟守护上报的**真实**状态走，不再按配置值猜。
     work=绿灯交内核 ata（有读写才闪）/ beat=休眠绿心跳 / orange=休眠橙常亮 /
     dark=休眠灯灭 / off=强制全灭 / none=该槽无盘。没有上报（旧守护）时才退回按盘数与覆盖档推断。 */
  const dovr0 = ((d.conf || {}).led_override || {}).sata || 'heartbeat';
  /* auto / breathe 是历史档位名，后端已归一为 heartbeat，这里只做显示兜底 */
  const dovr = (dovr0 === 'breathe' || dovr0 === 'auto') ? 'heartbeat' : dovr0;
  const nDisk = diskCount(d.disks);
  const sataNow = String(d.sata_state || '').trim().split(/\s+/).filter(Boolean);
  /* 示意灯的颜色只跟「实测」走（守护在 auto / restore 档每拍只读 brightness 上报）：
     on=亮→绿 / off=灭→黑 / empty=空槽→黑 / error=掉盘或链路故障→红 / beat=休眠绿心跳 /
     orange=休眠橙。原生档下绿不绿由系统实际灯决定，不再按配置猜（旧版一律灰，跟真实状态对不上）。 */
  const BULB_OF = {
    on: 'g', work: 'g', green: 'g', native: 'g', beat: 'gb',
    off: 'black', dark: 'black', none: 'black', empty: 'black',
    sleeping: 'black', standby: 'black',
    orange: 'y', amber: 'y', yellow: 'y',
    error: 'r', fail: 'r', fault: 'r',
  };
  const slotBulb = (i) => {
    if (dovr === 'off') return 'grey';
    if (sataNow[i]) return BULB_OF[sataNow[i]] || 'grey';
    /* 旧守护没有 sata_state：没盘给黑，有盘按档位保守给色（心跳档给流动的绿心跳） */
    if (nDisk <= 0) return 'black';
    if (dovr === 'heartbeat') return 'gb';
    return dovr === 'orange' ? 'grey' : 'g';
  };
  setBulb('d-bulb1', slotBulb(0));
  setBulb('d-bulb2', slotBulb(1));

  const dState = $('#d-led-state');
  dState.className = 'state';
  const slotText = sataNow.length
    ? sataNow.map((s, i) => '槽' + (i + 1) + ' ' + ({
      on: '绿灯亮', off: '熄灭', empty: '空槽', error: '故障',
      work: '绿灯闪', green: '绿灯闪', beat: '绿灯心跳（休眠）',
      orange: '黄色（休眠）', amber: '黄色（休眠）', yellow: '黄色（休眠）',
      dark: '熄灭（休眠）', none: '空槽', sleeping: '熄灭（休眠）', standby: '熄灭（休眠）',
      native: '原生',
    }[s] || s)).join(' · ')
    : '';
  if (dovr === 'off') {
    dState.classList.add('warn');
    dState.textContent = '已手动关闭，硬盘灯现在不亮';
  } else if (dovr === 'heartbeat') {
    dState.textContent = (nDisk > 0
      ? '休眠时绿灯心跳：睡下的盘亮 2 秒、灭 2 秒缓缓明灭，醒着的照旧绿灯闪；几乎不占资源'
      : '休眠时绿灯心跳：当前没插硬盘') + (slotText ? '　当前：' + slotText : '');
  } else if (dovr === 'orange' || dovr === 'yellow') {
    dState.textContent = (nDisk > 0
      ? '休眠时亮黄色：睡下的盘红绿同亮呈草黄，常量亮度、零 PWM 开销，醒着的照旧绿灯闪'
      : '休眠时亮黄色：当前没插硬盘') + (slotText ? '　当前：' + slotText : '');
  } else if (nDisk > 0) {
    dState.textContent = '检测到硬盘，有读写时绿灯闪'
      + (slotText ? '　当前：' + slotText : '');
  } else {
    dState.textContent = '没插硬盘，灯不亮';
  }

  /* 风扇转速可视化（仅扇叶和当前转速显示，不动配置控件）
     0% → 停转（.still 灰掉）；1–100 → 扇叶一秒转几圈跟百分比线性挂钩。
     每 2 秒都会重推一次：百分比文本、扇叶转速、以及给卡片看的转速来源都在这里对齐。 */
  const curEl = $('#f-cur');
  if (curEl) curEl.textContent = (d.fan_level === 0 || d.fan_level) ? d.fan_level + '%' : '—';
  const blade = $('#fan-blade');
  const lv = parseFloat(d.fan_level);
  if (!blade) { /* noop */ }
  else if (isNaN(lv) || lv <= 0) blade.classList.add('still');
  else {
    blade.classList.remove('still');
    blade.style.animationDuration = (2.6 - (Math.min(lv, 100) / 100) * 2.1).toFixed(2) + 's';
  }
}

/* ---------- 配置表单渲染（仅页面加载和手动操作后调用，定时刷新不碰） ---------- */
/* 「原生」标记上色：某项等于系统原生默认 → 保持原色；被用户改过 → 橙。
   上色对象 = 该项自己的控件 + 它上面那行标题（label 文字），这样不看下拉内容
   也能一眼看出「这张卡的设置被改过」。判据由后端 collect_status().native 给出，
   前端不自己猜（前后端判定必须同一套）。 */
function paintNative(n) {
  if (!n) return;
  const mark = (el, isNative) => {
    if (!el) return;
    el.classList.toggle('is-custom', !isNative);
    /* 控件上面那行标题：select / checkbox 的父 label */
    const lab = el.closest ? el.closest('label') : null;
    if (lab) lab.classList.toggle('is-custom', !isNative);
  };
  mark($('#p-ovr'), n.power_led);
  mark($('#d-ovr'), n.sata_led);
  mark($('#b-enable'), n.beep);
}

function renderConfig(d) {
  /* 电源灯覆盖：默认值 = restore（系统原生原色），老配置照原样回填 */
  $('#p-ovr').value = (d.conf.led_override || {}).power || 'restore';
  /* 硬盘灯覆盖：默认值 = heartbeat（休眠绿心跳，亮 2 s 灭 2 s、几乎不占资源）；
     老配置里的 auto / breathe 由后端归一到 heartbeat，这里再兜一次底。 */
  let sataOvr = (d.conf.led_override || {}).sata || 'heartbeat';
  if (sataOvr === 'breathe' || sataOvr === 'auto') sataOvr = 'heartbeat';
  $('#d-ovr').value = sataOvr;

  /* 风扇：温控表单已拆成独立卡片（fan-curve），这里不再回填任何风扇控件 */

  /* 蜂鸣器 */
  const bp = d.conf.beep || {};
  $('#b-ms').value = bp.beep_ms || 280;
  $('#b-ms-v').textContent = bp.beep_ms || 280;
  $('#b-enable').checked = String(bp.BEEP_PROMPT === undefined
    ? (bp.BEEP_BOOT === undefined ? 1 : bp.BEEP_BOOT)
    : bp.BEEP_PROMPT) !== '0';
  /* 固定声光特效：缺省 1（读不到就当固定） */
  $('#b-persist').checked = Number((d.conf.glow || {}).persist) !== 0;
  /* 原生 / 改过的标识（灯光两项 + 提示音开关） */
  paintNative(d.native);

  /* 定时开关机 */
  const sc = d.conf.power_schedule || {};
  $('#sch-enable').checked = sc.enabled === '1';
  $('#sch-shutdown').value = sc.shutdown_time || '';
  $('#sch-boot').value = sc.boot_time || '';
  const schHint = $('#sch-hint');
  schHint.textContent = sc.rtc_wake
    ? '到点自动关机；定时开机也支持（这台机器能从关机里自己醒来）。'
    : '到点自动关机；这台机器不支持定时自己开机，开机还得按电源键。';

  /* 端口 */
  if (d.port) $('#port-v').value = d.port;
}

/* 服务 / 状态的中文名：界面是给人看的，不把 systemd 的英文名和 active/inactive 直接摆出来。
   没在表里的仍显示原名（自建或新加的服务不会因此消失）。 */
const SVC_NAME = {
  's2hw-daemon': '硬件守护',
  's2hw-agent': '硬件代理',
  's2-power-schedule': '定时开关机',
  's2-power-shutdown': '定时关机',
  's2-power-boot': '定时开机',
  'usb-uas-fix': 'USB 兼容',
  'usb-uas-reload': 'USB 热插拔监听',
  'led-indicator': '指示灯',
  's2hw-led': '指示灯',
  'beep': '蜂鸣提示'
};
const SVC_STATE = {
  active: '运行中', done: '已执行', idle: '未启用',
  inactive: '未运行', activating: '启动中', deactivating: '停止中',
  failed: '已失败', dead: '已停止', reloading: '重载中'
};
function svcName(k) {
  const bare = String(k).replace(/\.(service|timer|socket)$/i, '');
  return SVC_NAME[bare] || SVC_NAME[k] || k;
}
function svcState(v) {
  return SVC_STATE[String(v).trim()] || v;
}

/* 一个列表：内置服务与自定义模块混排，行结构统一（左名称 / 右状态）。
   排序键 rank：0 异常、1 正常、2 未启用；同 rank 按创建顺序，保持稳定。 */
let svcSeq = 0;
function svcRow(kind, key) {
  const box = $('#s-services');
  const full = kind + ':' + key;
  let s = box.querySelector('span[data-key="' + full.replace(/"/g, '\\"') + '"]');
  if (!s) {
    s = document.createElement('span');
    s.dataset.key = full;
    s.dataset.seq = String(++svcSeq);
    const nm = document.createElement('b'); nm.className = 'nm';
    const st = document.createElement('i'); st.className = 'st';
    s.appendChild(nm); s.appendChild(st);
    box.appendChild(s);
  }
  return s;
}

function sortSvcRows() {
  const box = $('#s-services');
  if (!box) return;
  const rows = Array.from(box.querySelectorAll('span[data-key]'));
  rows.sort((a, b) => (Number(a.dataset.rank) || 0) - (Number(b.dataset.rank) || 0)
                   || (Number(a.dataset.seq) || 0) - (Number(b.dataset.seq) || 0));
  rows.forEach((r) => box.appendChild(r));
}

/* 摘要里的项数把服务与模块合在一起算，避免「有红行但摘要说一切正常」 */
let svcStat = { bad: 0, ok: 0 };
let modStat = { bad: 0, ok: 0 };
function applySvcSum() {
  const badN = svcStat.bad + modStat.bad;
  paintSvcSum(badN, svcStat.ok + modStat.ok);
  S2Collapse.expandOnBad(badN);
}

function updateServices(services) {
  const box = $('#s-services');
  const seen = new Set();
  let okN = 0, badN = 0;
  Object.entries(services).forEach(([k, v]) => {
    seen.add('svc:' + k);
    const s = svcRow('svc', k);
    let cls = '', label = '', rank = 1;
    if (v === 'active') { cls = 'on'; label = '运行中'; okN += 1; }
    else if (v === 'done') { cls = 'on'; label = '已执行'; okN += 1; }
    else if (v === 'idle') { cls = 'idle'; label = '未启用'; rank = 2; }
    else if (v === 'unknown') { s.style.display = 'none'; return; }
    else { cls = 'off'; label = svcState(v); rank = 0; badN += 1; }
    s.className = cls;
    s.style.display = '';
    s.dataset.rank = String(rank);
    s.querySelector('.nm').textContent = svcName(k);
    s.querySelector('.st').textContent = label;
  });
  box.querySelectorAll('span[data-key^="svc:"]').forEach((s) => {
    if (!seen.has(s.dataset.key)) s.remove();
  });
  sortSvcRows();
  svcStat = { bad: badN, ok: okN };
  applySvcSum();
}

function renderScripts(list) {
  const box = $('#scripts');
  const existing = {};
  box.querySelectorAll('button').forEach((b) => {
    if (b.dataset.key) existing[b.dataset.key] = b;
  });
  const seen = new Set();
  list.forEach((s) => {
    /* 待安装的卡片 / 模块和普通脚本同名也可能撞，键里带类型前缀把它们分开 */
    const isCard = s.kind === 'card';
    const isMod = s.kind === 'module' || s.kind === 'patchmod';
    const key = (isCard ? 'card:' : isMod ? 'mod:' : 'script:') + s.name;
    seen.add(key);
    let b = existing[key];
    if (!b) {
      b = document.createElement('button');
      box.appendChild(b);
    }
    b.dataset.key = key;
    b.dataset.name = s.name;
    b.className = '';
    if (isCard) {
      b.className = 'pend';
      b.textContent = '📦 ' + (s.title || s.name) + '（待安装）'
                      + (s.version ? ' v' + s.version : '');
      b.title = '已从卡片位移除的卡片模块：左键装回，右键可丢弃'
                + (s.version ? ' · 版本 ' + s.version : '');
      b.onclick = () => installCard(s);
      b.oncontextmenu = (e) => { e.preventDefault(); showPendingMenu(e, s); };
    } else if (isMod) {
      /* 待安装区里的模块：.run 安装包（kind=module）/ 被删掉的补丁模块整体（kind=patchmod）
         左键装回，右键可丢弃。装回一个安装包只是把它放回清单，不会偷偷执行。 */
      b.className = 'pend';
      b.textContent = '📦 ' + (s.title || s.name) + '（待安装）'
                      + (s.version ? ' v' + s.version : '');
      b.title = (s.kind === 'patchmod'
        ? '已从「自定义」模块区移除的模块（整体搬来此处）：左键装回并重新启用，右键可丢弃'
        : '从清单移入待安装区的模块安装包：左键放回清单，右键可丢弃')
        + (s.version ? ' · 版本 ' + s.version : '');
      b.onclick = () => restoreModule(s);
      b.oncontextmenu = (e) => { e.preventDefault(); showPendingMenu(e, s); };
    } else {
      const icon = s.builtin ? '⚙ ' : /\.run$/i.test(s.name) ? '🧩 ' : '📄 ';
      b.textContent = icon + s.name + (s.newer ? ' ⬆' : '');
      b.className = s.builtin ? 'bi' : (s.newer ? 'up' : '');
      const vtxt = (s.pkg_ver || s.local_ver || s.installed_ver)
        ? ' · 已装 v' + (s.installed_ver || '—') + ' / 清单 v' + (s.local_ver || '—')
          + ' / 随包 v' + (s.pkg_ver || '—')
          + (s.newer ? '（有新版，左键运行即升级）' : '')
        : '';
      b.title = (s.builtin
        ? '内置一键脚本：不可删除，左键执行 · 右键查看'
        : /\.run$/i.test(s.name)
          ? '模块安装包（未安装）：左键安装 · 右键可查看 / 删除'
          : '外置脚本：左键执行 · 右键可查看 / 编辑 / 删除') + vtxt;
      b.onclick = () => runScript(s.name);
      b.oncontextmenu = (e) => { e.preventDefault(); showScriptMenu(e, s); };
    }
  });
  Object.keys(existing).forEach((key) => {
    if (!seen.has(key)) existing[key].remove();
  });
}

/* 待安装区里的卡片：左键装回卡片位，右键可丢弃（真正删掉本体） */
async function installCard(s) {
  const r = await api('/api/cards/install', { id: s.name }, { askPwd: true });
  if (!r || !r.ok) return toast((r && r.msg) || '安装失败', false);
  toast(r.msg || '已安装', true);
  setTimeout(() => location.reload(), 600);
}

async function discardCard(s) {
  if (!confirm('丢弃「' + (s.title || s.name) + '」？\n这份会永久删掉，要装回只能重新导入安装包。')) return;
  const r = await api('/api/cards/discard', { id: s.name }, { askPwd: true });
  toast((r && r.msg) || '丢弃完成', !!(r && r.ok));
  if (r && r.ok) {
    if (r.scripts) renderScripts(r.scripts);
    location.reload();
  }
}

/* 待安装区里的模块（.run 安装包 / 被删掉的补丁模块整体）：左键装回 */
async function restoreModule(s) {
  const r = await api('/api/modules/restore', { name: s.name, kind: s.kind }, { askPwd: true });
  toast((r && r.msg) || '装回完成', !!(r && r.ok));
  if (r && r.ok) {
    if (r.scripts) renderScripts(r.scripts);
    refreshFull();
  }
}

async function discardPendingModule(s) {
  if (!confirm('丢弃「' + (s.title || s.name) + '」？\n这份会永久删掉，要装回只能重新导入安装包。')) return;
  const r = await api('/api/modules/discard', { name: s.name, kind: s.kind }, { askPwd: true });
  toast((r && r.msg) || '丢弃完成', !!(r && r.ok));
  if (r && r.ok && r.scripts) renderScripts(r.scripts);
}

function showPendingMenu(e, s) {
  ctxMenu.innerHTML = '';
  const isMod = s.kind === 'module' || s.kind === 'patchmod';
  const ins = document.createElement('button');
  ins.textContent = isMod
    ? (s.kind === 'patchmod' ? '📦 搬回模块区并启用' : '📦 放回清单')
    : '📦 安装到卡片位';
  ins.onclick = () => { hideMenu(); isMod ? restoreModule(s) : installCard(s); };
  ctxMenu.appendChild(ins);
  const del = document.createElement('button');
  del.textContent = '🗑 丢弃（删除本体）';
  del.className = 'danger';
  del.onclick = () => { hideMenu(); isMod ? discardPendingModule(s) : discardCard(s); };
  ctxMenu.appendChild(del);
  const vis = document.createElement('div');
  vis.className = 'ctx-info';
  vis.textContent = (isMod
    ? (s.kind === 'patchmod' ? '待安装模块 · ' : '待安装安装包 · ') + (s.title || s.name)
    : '待安装卡片 · ' + s.name) + (s.version ? ' · v' + s.version : '');
  ctxMenu.appendChild(vis);
  ctxMenu.style.display = 'block';
  const r = ctxMenu.getBoundingClientRect();
  ctxMenu.style.left = Math.max(4, Math.min(e.clientX, window.innerWidth - r.width - 8)) + 'px';
  ctxMenu.style.top = Math.max(4, Math.min(e.clientY, window.innerHeight - r.height - 8)) + 'px';
}

/* ---------- 回收站（已装区）：装完自动从清单收走的安装包 / 模块整体 ---------- */
let trashItems = [];

async function loadTrash() {
  try {
    const r = await api('/api/installed/list', {});
    if (r && r.ok) renderTrash(r.items || []);
  } catch (e) { /* 回收站读不到不影响主面板 */ }
}

function renderTrash(items) {
  trashItems = items || [];
  const n = $('#trash-n');
  if (n) n.textContent = trashItems.length;
  const hd = $('#trash-hd');
  if (hd) {
    hd.classList.toggle('empty', !trashItems.length);
    hd.title = trashItems.length
      ? '回收站（' + trashItems.length + ' 项）：装完自动从清单收走的安装包与模块整体，可还原、可删除'
      : '回收站是空的';
  }
  const list = $('#trash-list');
  if (!list) return;
  list.innerHTML = '';
  if (!trashItems.length) {
    const p = document.createElement('p');
    p.className = 'hint';
    p.textContent = '回收站是空的。装完的安装包会自动收进来，可随时还原或删除。';
    list.appendChild(p);
    return;
  }
  trashItems.forEach((t) => {
    const b = document.createElement('button');
    b.className = 'trash-item';
    b.textContent = (t.kind === 'patchmod' ? '🧩 ' : '📦 ') + (t.title || t.name)
                    + (t.version ? ' v' + t.version : '');
    b.title = (t.kind === 'patchmod' ? '模块整体（已从模块区收走）' : '安装包（装完已从清单收走）')
              + '：左键还原 · 右键可还原 / 删除';
    b.onclick = () => restoreTrash(t);
    b.oncontextmenu = (e) => { e.preventDefault(); showTrashMenu(e, t); };
    list.appendChild(b);
  });
}

async function restoreTrash(t) {
  const r = await api('/api/installed/restore', { name: t.name }, { askPwd: true });
  toast((r && r.msg) || '还原完成', !!(r && r.ok));
  if (r && r.ok) {
    if (r.items) renderTrash(r.items);
    if (r.scripts) renderScripts(r.scripts);
    refreshFull();
  }
}

async function discardTrash(t) {
  if (!confirm('彻底删除「' + (t.title || t.name) + '」？\n回收站里这份会永久删掉；已经装好的不受影响。')) return;
  const r = await api('/api/installed/discard', { name: t.name }, { askPwd: true });
  toast((r && r.msg) || '删除完成', !!(r && r.ok));
  if (r && r.ok) {
    if (r.items) renderTrash(r.items);
    if (r.scripts) renderScripts(r.scripts);
  }
}

async function trashAll(kind) {
  const label = kind === 'restore' ? '全部还原' : '全部清空';
  if (!trashItems.length) return toast('回收站是空的', false);
  const warn = kind === 'restore'
    ? '把回收站里 ' + trashItems.length + ' 项全部还原？\n会回到清单里，需要时自己再运行。'
    : '清空回收站？里面 ' + trashItems.length + ' 项会被永久删掉，找不回来。已经装好的不受影响。';
  if (!confirm(warn)) return;
  if (kind !== 'restore' && !confirm('再确认一次：真的把这 ' + trashItems.length + ' 项删掉？')) return;
  const r = await api('/api/installed/' + kind + '_all', {}, { askPwd: true });
  toast((r && r.msg) || (label + '完成'), !!(r && r.ok));
  if (r && r.items) renderTrash(r.items);
  if (r && r.scripts) renderScripts(r.scripts);
  if (r && r.ok) refreshFull();
}

function showTrashMenu(e, t) {
  ctxMenu.innerHTML = '';
  const back = document.createElement('button');
  back.textContent = t.kind === 'patchmod' ? '↩ 还原并重新启用' : '↩ 还原到清单';
  back.onclick = () => { hideMenu(); restoreTrash(t); };
  ctxMenu.appendChild(back);
  const del = document.createElement('button');
  del.textContent = '🗑 彻底删除';
  del.className = 'danger';
  del.onclick = () => { hideMenu(); discardTrash(t); };
  ctxMenu.appendChild(del);
  const vis = document.createElement('div');
  vis.className = 'ctx-info';
  vis.textContent = (t.kind === 'patchmod' ? '回收站 · 模块整体 · ' : '回收站 · 安装包 · ')
                    + (t.title || t.name) + (t.version ? ' · v' + t.version : '');
  ctxMenu.appendChild(vis);
  ctxMenu.style.display = 'block';
  const r = ctxMenu.getBoundingClientRect();
  ctxMenu.style.left = Math.max(4, Math.min(e.clientX, window.innerWidth - r.width - 8)) + 'px';
  ctxMenu.style.top = Math.max(4, Math.min(e.clientY, window.innerHeight - r.height - 8)) + 'px';
}

function bindTrash() {
  const hd = $('#trash-hd');
  const body = $('#trash-body');
  if (!hd || !body) return;
  hd.onclick = () => {
    const open = body.hidden;
    body.hidden = !open;
    hd.setAttribute('aria-expanded', open ? 'true' : 'false');
    hd.classList.toggle('open', open);
    if (open) loadTrash();
  };
  const ra = $('#trash-rest-all');
  if (ra) ra.onclick = () => trashAll('restore');
  const da = $('#trash-del-all');
  if (da) da.onclick = () => trashAll('discard');
}

/* ---------- 脚本右键菜单（编辑 / 删除） ---------- */
const ctxMenu = document.createElement('div');
ctxMenu.id = 'ctxmenu';
ctxMenu.className = 'ctxmenu';
document.body.appendChild(ctxMenu);

function showScriptMenu(e, s) {
  ctxMenu.innerHTML = '';
  const isRun = /\.run$/i.test(s.name);
  if (s.builtin) {                                // 内置一键脚本：只读查看
    const vw = document.createElement('button');
    vw.textContent = '👁 查看';
    vw.onclick = () => { hideMenu(); editScript(s, true); };
    ctxMenu.appendChild(vw);
  } else {
    if (!isRun) {                                 // .run 是自解压包，不能当文本编辑
      const ed = document.createElement('button');
      ed.textContent = '✎ 编辑';
      ed.onclick = () => { hideMenu(); editScript(s, false); };
      ctxMenu.appendChild(ed);
    }
    const del = document.createElement('button');
    del.textContent = '🗑 删除';
    del.className = 'danger';
    del.onclick = () => { hideMenu(); delScript(s); };
    ctxMenu.appendChild(del);
  }
  const vis = document.createElement('div');
  vis.className = 'ctx-info';
  vis.textContent = (s.builtin ? '内置脚本（只读）' : isRun ? '安装包' : '脚本') + ' · ' + s.name;
  ctxMenu.appendChild(vis);
  ctxMenu.style.display = 'block';
  const r = ctxMenu.getBoundingClientRect();
  ctxMenu.style.left = Math.max(4, Math.min(e.clientX, window.innerWidth - r.width - 8)) + 'px';
  ctxMenu.style.top = Math.max(4, Math.min(e.clientY, window.innerHeight - r.height - 8)) + 'px';
}
function hideMenu() {
  ctxMenu.style.display = 'none';
}
document.addEventListener('click', (e) => {
  if (!ctxMenu.contains(e.target)) hideMenu();
});
document.addEventListener('contextmenu', (e) => {
  if (!e.target.closest('#scripts button') && !e.target.closest('.trash-list .trash-item')) hideMenu();
});
window.addEventListener('blur', hideMenu);

/* ---------- 脚本编辑弹窗 ---------- */
function closeEdit() {
  $('#edit').classList.remove('open');
}
async function editScript(s, readonly) {
  const r = await api('/api/script/get?name=' + encodeURIComponent(s.name), null, { askPwd: true });
  if (!r.ok) return toast(r.msg, false);
  const ro = readonly || r.builtin;
  $('#edit-name').textContent = r.name + (ro ? '（内置 · 只读）' : '');
  $('#edit-size').textContent = r.size + ' B';
  $('#edit-name').dataset.name = r.name;
  $('#edit-ta').value = r.content;
  $('#edit-ta').readOnly = ro;
  $('#edit-save').style.display = ro ? 'none' : '';
  $('#edit .hint').textContent = ro
    ? '内置一键脚本为只读，不可修改；如需改动请编辑后另存为新脚本再上传。'
    : '保存后覆盖写入原文件，立即生效。';
  $('#edit').classList.add('open');
  $('#edit-ta').focus();
}
async function delScript(s) {
  const isRun = /\.run$/i.test(s.name);
  const warn = isRun
    ? '删除「' + s.name + '」？\n这份文件会被永久删掉，不进回收站；已经装好的不受影响。要重装就重新拖一次。'
    : '确认删除「' + s.name + '」？\n删了就找不回来。';
  if (!confirm(warn)) return;
  const r = await api('/api/script/delete', { name: s.name }, { askPwd: true });
  toast(r.msg || '删除完成', r.ok);
  if (r.ok && r.scripts) renderScripts(r.scripts);
}

/* ---------- 补丁模块渲染（数据驱动，注册即出现） ---------- */
function patchServiceLabel(v) {
  if (v === 'active') return '运行中';
  if (v === 'done') return '已执行';
  if (v === 'unknown') return '未安装';
  return v || '-';
}
let _lastPatchesKey = null;
function renderPatches(list, warnings) {
  const card = $('#card-patches');
  const box = $('#patches');
  if (!card || !box) return;
  const hasContent = (list && list.length) || (warnings && warnings.length);
  card.style.display = hasContent ? '' : 'none';
  if (!hasContent) { box.innerHTML = ''; _lastPatchesKey = null; return; }
  // 数据未变则跳过重建，这是避免每 10s 页面跳动的关键
  const key = JSON.stringify(list) + '|' + JSON.stringify(warnings);
  if (key === _lastPatchesKey) return;
  _lastPatchesKey = key;
  box.innerHTML = '';
  if (warnings && warnings.length) {
    const w = document.createElement('div');
    w.className = 'pc-warn';
    w.textContent = '补丁模块提示：' + warnings.join('；');
    box.appendChild(w);
  }
  if (!list || !list.length) {
    box.innerHTML += '<div class="pc-empty">还没有补丁。把安装包拖到下面的脚本窗口装上，这里就会出现。</div>';
    return;
  }
  list.forEach((p) => {
    const card = document.createElement('div');
    card.className = 'patch-card' + (p.enabled ? '' : ' off');
    const svc = Object.entries(p.services || {}).map(([k, v]) => svcName(k) + ' ' + patchServiceLabel(v)).join('　') || '没有常驻服务';
    const txt = (p.status && p.status.text) ? p.status.text : (p.status && p.status.deployed ? '已部署' : '未部署');
    card.innerHTML =
      '<div class="pc-hd"><span class="pc-code">' + p.code + '</span>' +
      '<b class="pc-title">' + p.title + '</b>' +
      '<span class="pc-state ' + (p.enabled ? 'on' : 'off') + '">' + (p.enabled ? '已启用' : '未启用') + '</span></div>' +
      '<details class="pc-detail"><summary>详情</summary>' +
      '<p class="pc-desc">' + p.desc + '</p>' +
      '<pre class="pc-text">' + txt + '</pre>' +
      '</details>' +
      '<div class="pc-ops">' +
      '<button data-id="' + p.id + '" data-act="apply"' + (p.enabled ? ' disabled' : '') + '>启用</button>' +
      '<button data-id="' + p.id + '" data-act="remove"' + (p.enabled ? '' : ' disabled') + '>停用</button>' +
      '<button data-id="' + p.id + '" data-title="' + p.title + '" data-act="remove_module" class="danger">移除</button>' +
      '<span class="pc-svc">服务：' + svc + '</span>' +
      '</div>';
    box.appendChild(card);
  });
  box.querySelectorAll('button[data-act]').forEach((b) => {
    if (b.disabled) return;
    b.onclick = async () => {
      if (b.dataset.act === 'remove_module' &&
          !confirm('确认移除「' + (b.dataset.title || b.dataset.id) + '」？\n'
                   + '会先把系统恢复成装之前的样子，安装包移到待安装区（不删除），随时可以装回。\n'
                   + '要彻底删掉，到下面的脚本窗口清单里右键「丢弃」。')) return;
      await hw('patch', { id: b.dataset.id, action: b.dataset.act });
      refreshFull();
    };
  });
}

/* 自定义模块行：与内置服务同一个列表（#s-services），同一套行结构，一起排序。
   列所有已启用的补丁模块：
     - 带系统服务的（USB兼容/setmac守卫）：按 service 状态显示 运行中/已完成/异常
     - 纯 udev/脚本型（SATA兼容）：没 services，显示「已部署」
   未启用的模块灰点显示「未启用」；纯卡片类补丁（无 SCRIPT）不混进来。 */
function updateModuleRows(patches) {
  const box = $('#s-services');
  if (!box) return;
  const seen = new Set();
  let okN = 0, badN = 0;
  (patches || []).forEach((p) => {
    const id = p.id || p.title;
    seen.add('mod:' + id);
    const s = svcRow('mod', id);
    const svcs = p.services || {};
    const names = Object.keys(svcs);
    let cls = '', text = '', rank = 1;
    if (!p.enabled) {
      cls = 'idle'; text = '未启用'; rank = 2;
    } else if (!names.length) {
      // 无随启服务的模块（如 SATA 兼容：udev 规则型），已部署即绿
      cls = 'on'; text = '已部署'; okN += 1;
    } else {
      const badKinds = names.filter((k) => svcs[k] !== 'active' && svcs[k] !== 'done' && svcs[k] !== 'unknown');
      if (badKinds.length) {
        cls = 'off'; rank = 0; badN += 1;
        text = badKinds.map((k) => svcName(k) + '：' + svcState(svcs[k])).join('　');
      } else {
        cls = 'on'; okN += 1;
        text = names.some((k) => svcs[k] === 'active') ? '运行中' : '已完成';
      }
    }
    s.className = cls;
    s.dataset.rank = String(rank);
    s.querySelector('.nm').textContent = p.title || svcName(id);
    s.querySelector('.st').textContent = text;
  });
  box.querySelectorAll('span[data-key^="mod:"]').forEach((s) => {
    if (!seen.has(s.dataset.key)) s.remove();
  });
  sortSvcRows();
  modStat = { bad: badN, ok: okN };
  applySvcSum();
}

/* ---------- ANSI 流式渲染（跨 chunk 保留颜色状态；先转义防注入） ----------
 * 与一次性 ansi2html 的区别：pty 输出会被拆成多次 chunk，一次 SGR 转义序列
 * 可能正好落在 chunk 边界上（如 "\x1b[3" + "1m"），必须用 _ansiPending 缓存。 */
function escHtml(s) {
  return String(s).replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;').replace(/"/g, '&quot;');
}
const ANSI_FG = {30:'#5c6370',31:'#e06c75',32:'#98c379',33:'#e5c07b',34:'#61afef',35:'#c678dd',36:'#56b6c2',37:'#d0d0d0',
            90:'#7f848e',91:'#ff5c5c',92:'#7ee787',93:'#ffab70',94:'#79c0ff',95:'#d2a8ff',96:'#56d4dd',97:'#ffffff'};
const ANSI_BG = {40:'#3b4048',41:'#7f1d1d',42:'#1f4d2a',43:'#6d4d1a',44:'#1e3a5f',45:'#5a2e5a',46:'#1f4d4d',47:'#4d4d4d',
            100:'#3b4048',101:'#7f1d1d',102:'#1f4d2a',103:'#6d4d1a',104:'#1e3a5f',105:'#5a2e5a',106:'#1f4d4d',107:'#4d4d4d'};
let _ansiFg = null, _ansiBg = null, _ansiBold = false, _ansiSpanOpen = false, _ansiPending = '';

function ansiReset() {
  _ansiFg = _ansiBg = null; _ansiBold = false; _ansiSpanOpen = false; _ansiPending = '';
}

/* 处理一段来自 pty 的文本，返回可追加到 logbox innerHTML 的 HTML 片段 */
function ansiAppend(text) {
  text = _ansiPending + String(text);
  _ansiPending = '';
  /* pty 输出的 \r\n 归一化为 \n，孤立 \r 去掉（CSS pre-wrap 会把 \r 渲染成奇怪符号） */
  text = text.replace(/\r\n/g, '\n').replace(/\r/g, '');
  let out = '', i = 0;
  const n = text.length;
  const close = () => { if (_ansiSpanOpen) { out += '</span>'; _ansiSpanOpen = false; } };
  const open = () => {
    if (_ansiSpanOpen) return;
    const st = [];
    if (_ansiBold) st.push('font-weight:bold');
    if (_ansiFg) st.push('color:' + _ansiFg);
    if (_ansiBg) st.push('background:' + _ansiBg);
    if (st.length) { out += '<span style="' + st.join(';') + '">'; _ansiSpanOpen = true; }
  };
  while (i < n) {
    if (text[i] === '\x1b' && text[i+1] === '[') {
      /* CSI 序列：参数 0-9 ; : = > ? !，终止字节 @-~（包含 m A B C ...） */
      let j = i + 2;
      while (j < n && !(text[j] >= '@' && text[j] <= '~')) j++;
      if (j >= n) { _ansiPending = text.substring(i); break; }
      if (text[j] === 'm') {
        const codes = text.substring(i+2, j).replace(/[^\d;]/g, '').split(';').filter(Boolean).map(Number);
        if (codes.includes(0)) { close(); _ansiFg = _ansiBg = null; _ansiBold = false; }
        if (codes.includes(1)) _ansiBold = true;
        if (codes.includes(22)) _ansiBold = false;
        for (const c of codes) {
          if (ANSI_FG[c] !== undefined) _ansiFg = ANSI_FG[c];
          if (ANSI_BG[c] !== undefined) _ansiBg = ANSI_BG[c];
          if (c === 39) _ansiFg = null;
          if (c === 49) _ansiBg = null;
        }
      }
      /* 其他 CSI（光标移动 \x1b[K \x1b[1A、隐藏光标 \x1b[?25l 等）整段丢弃 */
      i = j + 1;
    } else if (text[i] === '\x1b' && text[i+1] === ']') {
      /* OSC 序列 \x1b]...BEL 或 \x1b]...\x1b\\，整段丢弃（bash 极少用） */
      let j = i + 2;
      while (j < n && text[j] !== '\x07' && !(text[j] === '\x1b' && text[j+1] === '\\')) j++;
      if (j >= n) { _ansiPending = text.substring(i); break; }
      i = (text[j] === '\x07') ? j + 1 : j + 2;
    } else {
      let j = i;
      while (j < n && text[j] !== '\x1b') j++;
      const chunk = escHtml(text.substring(i, j));
      if (_ansiFg || _ansiBg || _ansiBold) open(); else close();
      out += chunk;
      i = j;
    }
  }
  return out;
}

/* 追加一段 pty 文本到日志框，并防止 innerHTML 无限膨胀 */
function appendLog(text) {
  const log = $('#log');
  log.innerHTML += ansiAppend(text);
  /* 超过 200KB 文本时砍掉前半段，避免长脚本把 DOM 撑爆 */
  if (log.innerHTML.length > 200000) {
    log.innerHTML = log.innerHTML.slice(-100000);
  }
}

/* ---------- 脚本执行（pty 交互会话） ---------- */
let pollTimer = null;
let curJob = null;     // 当前运行中的 job id，写入输入时用

function termSetRunning(on, name) {
  const ti = $('#term-input');
  const tk = $('#term-kill');
  if (tk) tk.disabled = !on;
  if (!ti) return;
  ti.disabled = false;              /* 输入栏永不禁用：空闲时它是凭证入口 */
  ti.value = '';
  ti.placeholder = on
    ? ('脚本运行中：输入应答（回车发送）')
    : idlePlaceholder();
  if (on) ti.focus();
}

/* ---------- 未知脚本动手前确认 ----------
   自家安装包（含卡片/模块/升级包）和只读脚本不问；只有外面拿来的脚本会改系统或
   夹带二进制东西时，才把清单摆出来，让用户亲手敲 yes。服务端同样会拦，前端绕不过去。 */
function openRunConfirm(name, risk) {
  const box = $('#run-confirm');
  if (!box) return false;              /* 没这个框就不把人卡死，交给服务端判 */
  const lv = (risk && risk.level) || 1;
  const items = (risk && risk.items) || [];
  $('#rc-title').textContent = '「' + name + '」会改动系统';
  const tag = $('#rc-lv');
  tag.textContent = lv >= 2 ? '危险' : '会改系统';
  tag.className = 'rc-lv' + (lv >= 2 ? ' danger' : '');
  const ul = $('#rc-list');
  ul.innerHTML = '';
  const src = items.length ? items : ['会写入或删改系统文件'];
  src.forEach((t) => {
    const li = document.createElement('li');
    li.textContent = t;
    ul.appendChild(li);
  });
  const inp = $('#rc-input');
  inp.value = '';
  box.hidden = false;
  inp.focus();
  const go = $('#rc-go');
  go.onclick = () => {
    if (inp.value.trim().toLowerCase() !== 'yes') {
      toast('要输入 yes 才能继续', false);
      inp.focus();
      return;
    }
    box.hidden = true;
    runScript(name, true);
  };
  inp.onkeydown = (e) => {
    if (e.key === 'Enter') { e.preventDefault(); go.click(); }
  };
  $('#rc-cancel').onclick = () => {
    box.hidden = true;
    toast('已取消，没有运行', true);
  };
  return true;
}

async function runScript(name, confirmed) {
  /* 先看这个脚本会动什么：自家安装包、只读脚本直接跑；
     未知脚本有写操作/二进制，先亮清单要用户敲 yes（confirmed 才是敲过的）。 */
  if (!confirmed) {
    let risk = null;
    try { risk = await api('/api/script/analyze', { name }); } catch (e) { risk = null; }
    if (risk && risk.ok && risk.need_yes && openRunConfirm(name, risk)) return;
  }
  /* 要不要 root 由服务端按脚本内容判，不再看包头的 root=1 声明。
     判定要 root 而本窗口还不是 root → 执行前拦下，让窗口先要管理员密码。 */
  const r = await api('/api/script/start', { name, confirm: confirmed ? 'yes' : '' });
  if (!r.ok) {
    if (r.code === 'need_confirm' && openRunConfirm(name, r.risk)) return;
    if (r.code === 'need_root') {
      /* 先把这条脚本挂成"待重试"，密码验过之后自动接着跑，不用再点一次执行 */
      pendingRetry = () => runScript(name, confirmed);
      refreshAuthPill({ need_root: r });
      toast(r.msg, false);
      askAuth(r.msg, true);
      return;
    }
    if (r.code === 'need_auth') return;          /* 已经在等输入密码开窗口 */
    return toast(r.msg || '启动失败', false);
  }
  if (r.priv) paintPriv(r.priv);
  if (r.gate && r.gate.mode === 'builtin') {
    toast('内置脚本，不用输密码，直接运行', true);
    appendLog('// 内置脚本，直接以最高权限运行\r\n');
  } else if (r.gate && r.gate.mode === 'privroot') {
    toast('已用管理员密码，脚本按最高权限运行', true);
  } else if (r.gate && r.gate.mode === 'user') {
    toast('普通权限运行；需要更高权限时再输管理员密码', false);
  }
  refreshAuthPill();
  curJob = r.job;
  ansiReset();
  $('#log').innerHTML = '';
  appendLog('// 正在运行 ' + name + '\r\n');
  termSetRunning(true, name);
  clearInterval(pollTimer);
  pollTimer = setInterval(async () => {
    let p;
    try {
      p = await fetch('/api/script/poll?job=' + r.job).then((x) => x.json());
    } catch (e) { return; }
    if (p.data) {
      appendLog(p.data);
      if (p.data.indexOf('[已通过]') >= 0) {
        toast('管理员密码正确，已按最高权限运行', true);
        refreshAuthPill();
      } else if (p.data.indexOf('[已拒绝]') >= 0) {
        toast('管理员密码不正确，脚本没有执行', false);
        refreshAuthPill();
      }
    }
    $('#log').scrollTop = $('#log').scrollHeight;
    if (p.done) {
      clearInterval(pollTimer);
      curJob = null;
      appendLog('\r\n// 运行结束\r\n');
      termSetRunning(false);
      toast(p.rc === 0 ? '脚本运行结束' : '脚本出错，看看上面的输出', p.rc === 0);
      refreshFull();
    }
  }, 300);
}

/* 输入框两种身份：
   ① 有脚本在跑 → 注入 stdin（应答 read / y-n）
   ② 空闲 → 凭证入口：输这台设备的系统账号密码，开窗（$>）或直接提权（#>） */
async function termSendLine() {
  const ti = $('#term-input');
  if (!ti) return;
  const v = ti.value;
  if (!v.trim()) return;
  ti.value = '';
  if (curJob) {
    try { await api('/api/script/write', { job: curJob, data: v + '\n' }); } catch (e) { /* 会话已结束 */ }
    return;
  }
  await authSubmit(v);
}

async function authSubmit(v, adminUser) {
  const r0 = await api('/api/auth/input', { data: v, admin_user: adminUser || '' });
  const r = r0;
  if (!r.ok) {
    toast(r.msg || '密码不对，请输入这台设备的系统密码', false);
    return;
  }
  await refreshAuthPill();
  if (r.mode === 'root') {
    toast(r.warn || '已开窗，管理员权限', true);
    appendLog('// 已开窗，管理员权限\r\n');
    reportPrivToCards(r.mode);
  } else {
    toast(r.msg || '已开窗，普通权限', true);
    appendLog('// 已开窗，普通权限\r\n');
    reportPrivToCards(r.mode);
  }
  const fn = pendingRetry;   /* 刚才被 401 拦下的那次操作，验过之后自动接着做 */
  pendingRetry = null;
  if (fn) fn();
}

/* 让挂载的卡片也知道本窗口当前权限（卡片要按这个决定按钮亮不亮） */
function reportPrivToCards(mode) {
  try {
    window.dispatchEvent(new CustomEvent('s2priv', { detail: { mode: mode } }));
  } catch (e) { /* 老浏览器没有 CustomEvent 也无所谓 */ }
}

/* ---------- 卡片跟光 ---------- */
function initGlow() {
  /* 手机 / 弱机：跟光是纯装饰（每次 pointermove 都要写两个自定义属性、触发卡片重绘），
     一律不挂；html.lite 由 index.html 头部按宿主判定加类 */
  if (document.documentElement.classList.contains('lite')) return;
  document.querySelectorAll('.card').forEach((c) => {
    c.addEventListener('pointermove', (e) => {
      const r = c.getBoundingClientRect();
      c.style.setProperty('--mx', (((e.clientX - r.left) / r.width) * 100).toFixed(1) + '%');
      c.style.setProperty('--my', (((e.clientY - r.top) / r.height) * 100).toFixed(1) + '%');
    });
  });
}

/* ---------- 背景粒子星座 ---------- */
function initBg() {
  /* 背景粒子星座是整块重绘的画布，移动端最容易拖出掉帧和黑框 —— 弱机直接不启动 */
  if (document.documentElement.classList.contains('lite')) return;
  const cv = document.getElementById('bgfx');
  if (!cv || !cv.getContext) return;
  const ctx = cv.getContext('2d');
  if (!ctx) return;
  let w = 0, h = 0, dpr = 1, pts = [];
  const reduce = window.matchMedia && window.matchMedia('(prefers-reduced-motion: reduce)').matches;

  function size() {
    dpr = Math.min(window.devicePixelRatio || 1, 2);
    w = cv.width = Math.floor(window.innerWidth * dpr);
    h = cv.height = Math.floor(window.innerHeight * dpr);
    cv.style.width = window.innerWidth + 'px';
    cv.style.height = window.innerHeight + 'px';
    const n = Math.min(58, Math.max(22, Math.round((window.innerWidth * window.innerHeight) / 28000)));
    pts = [];
    for (let i = 0; i < n; i++) {
      pts.push({
        x: Math.random() * w, y: Math.random() * h,
        vx: (Math.random() - 0.5) * 0.22 * dpr, vy: (Math.random() - 0.5) * 0.22 * dpr,
        r: (Math.random() * 1.2 + 0.6) * dpr,
      });
    }
  }
  function draw() {
    ctx.clearRect(0, 0, w, h);
    const lim = 132 * dpr, lim2 = lim * lim;
    for (let i = 0; i < pts.length; i++) {
      const p = pts[i];
      if (!reduce) {
        p.x += p.vx; p.y += p.vy;
        if (p.x < 0 || p.x > w) p.vx *= -1;
        if (p.y < 0 || p.y > h) p.vy *= -1;
      }
      for (let j = i + 1; j < pts.length; j++) {
        const q = pts[j], dx = p.x - q.x, dy = p.y - q.y, d2 = dx * dx + dy * dy;
        if (d2 < lim2) {
          const a = (1 - d2 / lim2) * 0.17;
          ctx.strokeStyle = 'rgba(96,196,255,' + a.toFixed(3) + ')';
          ctx.lineWidth = 1 * dpr;
          ctx.beginPath(); ctx.moveTo(p.x, p.y); ctx.lineTo(q.x, q.y); ctx.stroke();
        }
      }
      ctx.fillStyle = 'rgba(150,225,255,.5)';
      ctx.beginPath(); ctx.arc(p.x, p.y, p.r, 0, 6.2832); ctx.fill();
    }
  }
  size();
  window.addEventListener('resize', () => { size(); if (reduce) draw(); });
  if (reduce) { draw(); return; }
  (function loop() { draw(); requestAnimationFrame(loop); })();
}


/* ---------- 事件 ---------- */
function bind() {
  /* ── 蜂鸣器：操作上锁，按钮解锁 ── */
  $('#b-ms').oninput = (e) => { lockConfig(); $('#b-ms-v').textContent = e.target.value; };
  $('#b-ms').onchange = lockConfig;
  $('#b-test').onclick = async () => {
    unlockConfig();
    await hw('beep_test', { ms: +$('#b-ms').value });
    refreshFull();
  };
  $('#b-save').onclick = async () => {
    unlockConfig();
    await hw('set_beep', {
      ms: +$('#b-ms').value,
      enable: $('#b-enable').checked ? 1 : 0,
    });
    refreshFull();
  };
  /* 固定声光特效：即时生效，不跟「保存为默认」绑在一起 */
  $('#b-persist').onchange = async () => {
    unlockConfig();
    await hw('set_glow_persist', { enable: $('#b-persist').checked ? 1 : 0 });
    refreshFull();
  };

  /* ── 灯光覆盖：select 操作上锁，应用按钮解锁 ── */
  $('#p-ovr').onchange = lockConfig;
  $('#d-ovr').onchange = lockConfig;
  $('#p-ovr-apply').onclick = async () => {
    unlockConfig();
    await hw('set_led_override', { power: $('#p-ovr').value });
    refreshFull();
  };
  $('#d-ovr-apply').onclick = async () => {
    unlockConfig();
    await hw('set_led_override', { sata: $('#d-ovr').value });
    refreshFull();
  };

  /* ── 总览快捷操作：一键推荐 / 全部恢复系统 ── */
  const ovHint = (txt) => {
    const h = $('#ovw-acts-hint');
    if (h) h.textContent = txt;
  };
  $('#ovw-recommend').onclick = async () => {
    unlockConfig();
    const r = await hw('recommend');
    if (r && r.ok) ovHint('已应用推荐：安静曲线 + 盘位休眠橙 + 提示音关');
    refreshFull();
  };
  $('#ovw-restore').onclick = async () => {
    unlockConfig();
    const r = await hw('restore_all');
    if (r && r.ok) ovHint('已全部恢复系统原生：风扇 / 灯 / 提示音，硬件已交还');
    refreshFull();
  };

  /* ── 定时开关机：操作上锁，应用按钮解锁 ── */
  $('#sch-enable').onchange = lockConfig;
  $('#sch-shutdown').onchange = lockConfig;
  $('#sch-boot').onchange = lockConfig;
  $('#sch-apply').onclick = async () => {
    unlockConfig();
    await hw('set_power_schedule', {
      enabled: $('#sch-enable').checked ? 1 : 0,
      shutdown_time: $('#sch-shutdown').value,
      boot_time: $('#sch-boot').value,
    });
    refreshFull();
  };

  /* ── 端口：操作上锁，保存按钮解锁 ── */
  $('#port-v').oninput = lockConfig;
  $('#port-v').onchange = lockConfig;
  $('#port-save').onclick = async () => {
    unlockConfig();
    const p = +$('#port-v').value;
    if (!p || p < 1 || p > 65535) return toast('端口不合法', false);
    const r = await api('/api/restart', { port: p }, { askPwd: true });
    toast(r.msg || '正在重启', r.ok);
    setTimeout(() => { location.href = location.protocol + '//' + location.hostname + ':' + p + '/'; }, 6000);
  };

  // 拖放上传
  const drop = $('#drop');
  ['dragenter', 'dragover'].forEach((ev) => drop.addEventListener(ev, (e) => {
    e.preventDefault(); drop.classList.add('over');
  }));
  ['dragleave', 'drop'].forEach((ev) => drop.addEventListener(ev, (e) => {
    e.preventDefault(); drop.classList.remove('over');
  }));
  drop.addEventListener('drop', (e) => {
    const f = e.dataTransfer.files[0];
    if (f) upload(f);
  });
  $('#file').onchange = (e) => { if (e.target.files[0]) upload(e.target.files[0]); };

  // 脚本编辑弹窗
  document.querySelectorAll('#edit .cancel').forEach((b) => (b.onclick = closeEdit));
  $('#edit-save').onclick = async () => {
    const name = $('#edit-name').dataset.name;
    const content = $('#edit-ta').value;
    if (!name) return closeEdit();
    const r = await api('/api/script/save', { name, content }, { askPwd: true });
    toast(r.msg || '已保存', r.ok);
    if (r.ok) { closeEdit(); refreshFull(); }
  };
  $('#edit').addEventListener('click', (e) => { if (e.target === $('#edit')) closeEdit(); });
  document.addEventListener('keydown', (e) => { if (e.key === 'Escape') { hideMenu(); closeEdit(); } });

  /* ── 终端输入行：回车发送；Ctrl+C 中断脚本 ── */
  const ti = $('#term-input');
  if (ti) {
    ti.addEventListener('keydown', async (e) => {
      if (e.key === 'Enter') { e.preventDefault(); termSendLine(); }
      else if (e.ctrlKey && (e.key === 'c' || e.key === 'C')) {
        e.preventDefault();
        if (curJob) {
          try { await api('/api/script/write', { job: curJob, data: '\x03' }); } catch (err) {}
        }
      }
    });
  }
  const tk = $('#term-kill');
  if (tk) tk.onclick = async () => {
    if (!curJob) return;
    if (!confirm('强制结束当前脚本？')) return;
    try { await api('/api/script/kill', { job: curJob }); } catch (err) {}
  };

  /* ── 窗口权限：提示符 + 徽标 + root 警告条 ── */
  bindAuthPill();
  paintPriv();
  refreshAuthPill();
  /* ── 回收站：装完自动收走的安装包在这里还原或删除 ── */
  bindTrash();
  loadTrash();
}

async function upload(file, force) {
  // .run 含二进制负载，必须原样上传（不能用 file.text()，会损坏）
  const r = await fetch('/api/script/upload?name=' + encodeURIComponent(file.name)
                        + (force ? '&force=1' : ''), {
    method: 'POST',
    headers: {},
    body: file,
  }).then((x) => x.json()).catch(() => ({ ok: false, msg: '上传失败' }));
  // 拖入时服务端先比版本：不是更新的版本就先问一句，用户认了才带 force=1 重传
  if (!r.ok && r.code === 'ver_not_newer') {
    if (!confirm(r.msg)) { toast('已取消，没有覆盖现有那份', false); return; }
    return upload(file, true);
  }
  toast(r.msg || '上传完成', r.ok);
  if (r.ok && r.scripts) renderScripts(r.scripts);
}

async function refresh() {
  try {
    const r = await api('/api/sensor');
    if (r.data) {
      renderLive(r.data);
      syncUptime(r.data);            /* 每拍校一次开机时长：设备重启后 uptime 会突然变小 */
      S2Live.emit(r.data);           /* 统一时钟：所有申请过跟随的卡片都在这一拍刷新 */
    } else toast(r.msg || '读取状态失败', false);
  } catch (e) {
    /* 别再像以前那样静默吞掉：渲染异常会让半个面板停在旧帧，日志必须留痕 */
    if (window.console) console.warn('[refresh]', e);
    if (location.protocol === 'file:' && !window.__demoRendered) {
      window.__demoRendered = true;
      renderLive(DEMO_DATA);
    }
  }
}

/* 全量刷新：仅页面加载和手动刷新按钮使用，不走定时器。
   用户正在操作配置控件时跳过 config 渲染，防止覆盖正在编辑的值。 */
async function refreshFull() {
  try {
    const r = await api('/api/state');
    if (r.data) {
      renderLive(r.data);
      syncUptime(r.data);
      S2Live.emit(r.data);
      if (!interactLock) renderConfig(r.data);
      renderScripts(r.data.scripts || []);
      renderPatches(r.data.patches || [], r.data.patch_warnings || []);
      updateModuleRows(r.data.patches || []);
    } else toast(r.msg || '读取状态失败', false);
  } catch (e) {
    if (window.console) console.warn('[refreshFull]', e);
    if (location.protocol === 'file:' && !window.__demoRendered) {
      window.__demoRendered = true;
      renderLive(DEMO_DATA);
      renderConfig(DEMO_DATA);
      renderScripts(DEMO_DATA.scripts || []);
      renderPatches(DEMO_DATA.patches || [], []);
      updateModuleRows(DEMO_DATA.patches || []);
    }
  }
}

/* ---------- 统一刷新时钟（S2Live） ----------
   主程序每 2 秒取一次 /api/sensor，取到后 renderLive 并广播这一帧。
   卡片要跟主面板同帧刷新，就在 card.js 里写：
       window.S2Live.add(function (data, api) { ... }, 2);   // data = 这一帧的实时载荷
   第二个参数是"每几秒调一次"，内部按主循环间隔（2 秒）对齐取整，
   所以 2 / 4 / 6 / 8 秒都落在同一拍上，不会出现"同框不同步"。
   传 0 或省略 = 每一拍都调。主程序不提供这个对象时（例如单独跑卡片夹具），
   卡片自己退回 setInterval 即可。 */
const S2Live = (function () {
  const STEP = 2000;                 /* 主循环间隔：改动这里等于改动全站实时节奏 */
  const subs = [];
  let count = 0;
  const api = {
    step: STEP,
    ts: 0,
    count: 0,
    last: null,
    /* 申请跟随。返回退订函数。一进门先按现有最后一帧回填一次，卡片不必等下一拍。 */
    add(fn, every) {
      if (typeof fn !== 'function') return function () {};
      const sec = (every === 0 || every === undefined) ? 0 : Number(every) || STEP / 1000;
      const period = sec <= 0 ? 0 : Math.max(STEP, Math.round((sec * 1000) / STEP) * STEP);
      const sub = { fn: fn, period: period, acc: 0 };
      subs.push(sub);
      if (api.last) { try { fn(api.last, api); } catch (e) { if (window.console) console.warn('[S2Live]', e); } }
      return function () {
        const i = subs.indexOf(sub);
        if (i >= 0) subs.splice(i, 1);
      };
    },
    emit(data) {
      count += 1;
      api.count = count;
      api.last = data || null;
      api.ts = Date.now();
      const wake = subs.slice();
      for (let i = 0; i < wake.length; i++) {
        const s = wake[i];
        s.acc += 1;
        if (s.period && s.acc * STEP < s.period) continue;
        s.acc = 0;
        try { s.fn(api.last, api); } catch (e) { if (window.console) console.warn('[S2Live]', e); }
      }
      try { document.dispatchEvent(new CustomEvent('s2live', { detail: { data: api.last, ts: api.ts } })); } catch (e) { /* 老浏览器忽略 */ }
    },
  };
  window.S2Live = api;
  return api;
})();

/* 本地预览演示数据（仅 file:// 协议下使用） */
const DEMO_DATA = {
  cpu_temp: 56, hdd_max_temp: 43, fan_level: 45, fan_mode: 'auto', disks: 'sda=43',
  root: true, port: 18899, hostname: 'fnOS-S2',
  services: {
    's2hw-daemon': 'active', 's2-power-schedule': 'inactive',
  },
  net_link: { deployed: true, up: true, iface: 'eth0' },
  conf: {
    led_override: { power: 'auto', sata: 'auto' },
    fan: { TEMP_PROFILE: 'quiet',
           HDD_T1: 45, HDD_T2: 50, HDD_T3: 55, HDD_T4: 60, HDD_D2: 30, HDD_D3: 70,
           CPU_T1: 60, CPU_T2: 65, CPU_T3: 72, CPU_T4: 80, CPU_D2: 30, CPU_D3: 70 },
    beep: { beep_ms: 280, BEEP_PROMPT: 1 },
    power_schedule: { enabled: '0', shutdown_time: '', boot_time: '', rtc_wake: 1 },
  },
  scripts: [
    { name: '00-硬件自检.sh', builtin: true },
    { name: '10-收集诊断信息.sh', builtin: true },
  ],
  patches: [
    {
      id: 'usb_compat', title: 'USB 兼容', code: 'USB',
      desc: '禁用 USB 大容量存储的 UAS 协议（回退 BOT），修复 USB 外置硬盘盒掉盘与启动慢。',
      enabled: true, services: { 'usb-uas-fix': 'done', 'usb-uas-reload': 'active' },
      status: { deployed: true, text: 'quirks 全局回退 BOT\n静态固化已写入 /etc/modprobe.d/s2-uas-static.conf' },
    },
    {
      id: 'sata_compat', title: 'SATA 兼容', code: 'SATA',
      desc: '禁用 SATA 链路电源管理节能（ALPM → max_performance），修复 SATA 磁盘掉盘。',
      enabled: false, services: {},
      status: { deployed: false, text: '未部署' },
    },
  ],
};

/* ---------- 开机已运行时间（原来的“当前时间”） ----------
   服务端每帧带 /proc/uptime 的秒数；本地每秒自己往上推，
   不必额外发请求。uptime 突然比上次小 = 设备重启了，直接以新值为准。 */
const S2UP = { base: null, at: 0 };

function fmtUptime(sec) {
  sec = Math.max(0, Math.floor(sec));
  if (sec < 60) return sec + '秒';
  if (sec < 3600) return Math.floor(sec / 60) + '分' + String(sec % 60).padStart(2, '0') + '秒';
  if (sec < 86400) {
    return Math.floor(sec / 3600) + '小时' + String(Math.floor((sec % 3600) / 60)).padStart(2, '0') + '分';
  }
  return Math.floor(sec / 86400) + '天' +
    String(Math.floor((sec % 86400) / 3600)).padStart(2, '0') + ':' +
    String(Math.floor((sec % 3600) / 60)).padStart(2, '0');
}

function paintUptime() {
  const el = $('#b-uptime');
  if (!el) return;
  if (S2UP.base == null) { el.textContent = '已运行 —'; return; }
  const sec = S2UP.base + (Date.now() - S2UP.at) / 1000;
  el.textContent = '已运行 ' + fmtUptime(sec);
  el.title = '开机已运行 ' + fmtUptime(sec) + '（' + Math.floor(sec) + ' 秒）';
}

/* 用服务端这一帧的 uptime 校正本地基准；没有该字段（旧服务端/夹具）就不动 */
function syncUptime(d) {
  const v = parseFloat(String((d && d.uptime) == null ? '' : (d && d.uptime)));
  if (!isFinite(v) || v <= 0) return;
  const shown = S2UP.base == null ? null : S2UP.base + (Date.now() - S2UP.at) / 1000;
  /* 想后退超过 5 秒只能是重启，其余情况按“服务端更准”直接对齐 */
  if (shown != null && v < shown - 5) S2UP.at = Date.now();
  S2UP.base = v;
  if (shown == null || v < shown - 5 || Math.abs(v - shown) > 30) S2UP.at = Date.now();
  paintUptime();
}

function startUptime() {
  paintUptime();
  setInterval(paintUptime, 1000);
}

/* ---------- 主题三态按钮：跟随系统 → 日间 → 夜间 → 跟随 ---------- */
function initThemeBtn() {
  const btn = $('#btn-theme');
  const txt = $('#btn-theme-t');
  if (!btn || !txt || !window.S2Theme) return;
  const LABEL = { auto: '跟随', light: '日间', dark: '夜间' };
  const NEXT = { auto: 'light', light: 'dark', dark: 'auto' };
  const paint = () => {
    const m = S2Theme.get() || 'auto';
    txt.textContent = LABEL[m] || '跟随';
    btn.title = '主题：跟随系统 → 日间 → 夜间（点击切换，当前「' + (LABEL[m] || '跟随') + '」）';
    btn.setAttribute('aria-label', '主题 ' + (LABEL[m] || '跟随'));
    btn.classList.toggle('on', m !== 'auto');
  };
  btn.addEventListener('click', () => {
    const m = NEXT[S2Theme.get()] || 'light';
    S2Theme.set(m);
    paint();
    toast('主题已切换为「' + LABEL[m] + '」' + (m === 'auto' ? '，跟随系统深浅色' : ''), true);
  });
  paint();
}

/* ---------- 总览大卡片：双击收起 / 展开温度圆环 ----------
   手机上三层同心环很占高度，收起后趋势图和下面的卡片能一屏看到。
   口径：双击卡片（触屏双击也算）切换；收起后卡片里不常驻任何说明，
   提示只在「点了卡片」或「焦点落进卡片」时飘出来几秒再自己消隐；
   状态存 localStorage，重进页面还是上次那个样子。 */
const OVW_RING_KEY = 's2ovwRing';
let ovwRingOn = true;
let ovwRingLock = 0;   // 触屏双击已经切过一次时，压住随后补发的 dblclick
let ovwTipTimer = 0;

/* 双击提示：飘一下就走，不占版面 */
function showOvwTip(msg) {
  const t = $('#ovw-tip');
  if (!t) return;
  t.textContent = msg || (ovwRingOn ? '双击卡片可以收起圆环' : '圆环已收起 · 双击卡片展开');
  t.classList.add('show');
  if (ovwTipTimer) clearTimeout(ovwTipTimer);
  ovwTipTimer = setTimeout(() => { t.classList.remove('show'); ovwTipTimer = 0; }, 2600);
}

function paintOvwRing(on) {
  ovwRingOn = !!on;
  const card = $('#card-status');
  if (card) card.classList.toggle('ring-off', !ovwRingOn);
  try { localStorage.setItem(OVW_RING_KEY, ovwRingOn ? '1' : '0'); } catch (e) { /* 隐私模式下存不了就只影响下次进来 */ }
}

function toggleOvwRing() {
  const now = Date.now();
  if (now < ovwRingLock) return;   // 同一次双击的第二条通路，忽略
  ovwRingLock = now + 420;
  paintOvwRing(!ovwRingOn);
  try {
    const sel = window.getSelection && window.getSelection();
    if (sel && sel.removeAllRanges) sel.removeAllRanges();   // 双击会顺手选中标题文字，擦掉
  } catch (e) { /* 老环境没有 getSelection，忽略 */ }
  showOvwTip(ovwRingOn ? '圆环已展开 · 双击卡片收起' : '圆环已收起 · 双击卡片展开');
}

function initOvwRing() {
  const card = $('#card-status');
  if (!card) return;
  let saved = null;
  try { saved = localStorage.getItem(OVW_RING_KEY); } catch (e) { saved = null; }
  paintOvwRing(saved === '0' ? false : true);

  /* 卡片里真能点的控件不该被双击吞掉，其余地方（含圆环本体）都算切换区 */
  const isCtrl = (t) => !!(t && t.closest && t.closest('input,select,textarea,button,a,label,[contenteditable]'));

  card.addEventListener('dblclick', (e) => {
    if (isCtrl(e.target)) return;
    toggleOvwRing();
  });

  /* 点一下卡片 / 焦点落进卡片：把双击提示飘出来（双击本身也走这里，但上面已经提示过就不重复） */
  card.addEventListener('click', () => {
    if (Date.now() < ovwRingLock) return;
    showOvwTip();
  });
  card.addEventListener('focusin', () => showOvwTip());

  /* 触屏：部分运行环境不派发 dblclick，这里自己认 320ms 内的第二下，
     并要求两次都是「短按不拖动」，避免滚动时误触。 */
  let lastTap = 0, lastX = 0, lastY = 0;
  let downX = 0, downY = 0, downT = 0, moved = false;
  card.addEventListener('pointerdown', (e) => {
    if (e.pointerType !== 'touch') return;
    downX = e.clientX; downY = e.clientY; downT = Date.now(); moved = false;
  });
  card.addEventListener('pointermove', (e) => {
    if (e.pointerType !== 'touch') return;
    if (Math.abs(e.clientX - downX) > 12 || Math.abs(e.clientY - downY) > 12) moved = true;
  });
  card.addEventListener('pointerup', (e) => {
    if (e.pointerType !== 'touch') return;
    if (moved || Date.now() - downT > 260 || isCtrl(e.target)) { lastTap = 0; return; }
    const now = Date.now();
    if (now - lastTap < 320 && Math.abs(e.clientX - lastX) < 36 && Math.abs(e.clientY - lastY) < 36) {
      lastTap = 0;
      toggleOvwRing();
    } else {
      lastTap = now; lastX = e.clientX; lastY = e.clientY;
    }
  });
}

/* ---------- 卡片折叠：整页一起收 / 一起展（只在窄屏） ----------
   断点 1180px，与 style.css 一致。
   宽屏：所有卡片 + SERVICE MATRIX 永远展开 —— 没有 ▸/▾ 箭头、标题栏不是手型、
         点了没反应（折叠交互在宽屏整个屏蔽）。
   窄屏：只有一个全局状态，点任意卡片标题栏或 SERVICE MATRIX 标题，全部一起收起 /
         全部一起展开；不再支持单张卡片各自收起（分层看着像"有的展有的收"）。
         状态只存一个布尔，默认收起。 */
const S2Collapse = (function () {
  const MQ = window.matchMedia('(max-width: 1180px)');
  const KEY = 'S2_CARDS_COLLAPSED';
  let collapsed = true;
  try {
    const v = localStorage.getItem(KEY);
    if (v === '1' || v === '0') collapsed = (v === '1');
    localStorage.removeItem('S2_CARD_COLLAPSED');   // 旧版按卡记的偏好，已废弃
  } catch (e) {}
  let svcBad = -1;

  function paint() {
    const narrow = MQ.matches;
    document.querySelectorAll('.card:not(#card-status)').forEach((c) => {
      c.classList.toggle('collapsed', narrow && collapsed);
    });
    const pane = $('#svc-pane'), ar = $('#svc-ar'), hd = $('#svc-hd');
    const open = !narrow || !collapsed;             // 宽屏恒展开
    if (pane) pane.classList.toggle('collapsed', !open);
    if (ar) ar.textContent = open ? '▾' : '▸';
    if (hd) hd.setAttribute('aria-expanded', open ? 'true' : 'false');
  }

  function setAll(v, remember) {
    if (!MQ.matches) { paint(); return; }           // 宽屏：屏蔽折叠
    collapsed = !!v;
    if (remember) { try { localStorage.setItem(KEY, collapsed ? '1' : '0'); } catch (e) {} }
    paint();
  }

  function bind() {
    document.querySelectorAll('.card:not(#card-status) .card-hd').forEach((hd) => {
      hd.addEventListener('click', () => {
        if (!MQ.matches) return;                    // 宽屏禁用
        setAll(!collapsed, true);
      });
    });
    const shd = $('#svc-hd');
    if (shd) {
      shd.addEventListener('click', () => {
        if (!MQ.matches) return;
        setAll(!collapsed, true);
      });
      shd.addEventListener('keydown', (e) => {
        if (e.key === 'Enter' || e.key === ' ') {
          e.preventDefault();
          if (MQ.matches) setAll(!collapsed, true);
        }
      });
    }
    if (MQ.addEventListener) MQ.addEventListener('change', paint);
    else if (MQ.addListener) MQ.addListener(paint);   // 老 Safari
    paint();
  }

  return {
    bind,
    paint,
    /* 出现异常项时整页展开一次（只在窄屏且当前收起；异常项数没变就不打扰） */
    expandOnBad(badN) {
      const changed = badN !== svcBad;
      svcBad = badN;
      if (badN && changed && MQ.matches && collapsed) setAll(false, false);
    }
  };
})();

function paintSvcSum(badN, okN) {
  const el = $('#svc-sum');
  if (!el) return;
  el.textContent = badN ? badN + ' 项异常' : '所有服务运行正常';
  el.classList.toggle('bad', !!badN);
  el.title = badN ? badN + ' 项异常' : okN + ' 项服务运行正常';
}

bind();
initGlow();
initBg();
initThemeBtn();
initOvwRing();
S2Collapse.bind();
refreshFull();
startUptime();
setInterval(refresh, 2000);
