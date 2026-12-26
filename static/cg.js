/* 重心概估（/cg）：上半是純計算（scripts/test_cg.js 直接測），下半是畫面。概估用，未計燃油，非放行用 */
const CG = (() => {
  const REF_ARM = 18.85, MAC_K = 4.1935;   // 25% MAC 的 H-arm（m）、MAC 長度（m）
  /* H-arm（m）＝ 從機鼻量的距離 + 2.540。依 Airbus 公開手冊 A320 Aircraft Characteristics（Jul 01/26）估算：
     貨艙：圖 2-6-0-991-003（FWD 4.95 m、AFT＋BULK 9.8 m）用貨艙門中心 8.16／22.69 m（2-7-0）定位，取幾何中心；
           AFT 的 HOLD 3／4 分界手冊沒寫，假設各佔一半
     客艙：圖 2-4-1-991-003 的 30 排座位，用前後登機門 5.02／29.64 m 定比例，取各區座位平均位置（編號到 31，假設沒有第 13 排）
           186 座手冊沒有圖，假設 C 區往後多一排 */
  const ARM = {
    hold: { h1: 12.3, h3: 23.0, h4: 26.0, h5: 29.4 },
    zone: { 180: [12.0, 19.4, 26.9], 186: [12.0, 19.4, 27.2] },
  };
  const FRONT = [[37230, 18.39], [53000, 17.38], [63000, 19.01], [72000, 18.75]];
  const AFT = 37, MARGIN = 2;
  const DEFAULTS = { dow: 43000, cg: 30, spread: 3, adult: 75, child: 35, infant: 10, mzfw: 62500 };
  const HOLDS = ['h1', 'h3', 'h4', 'h5'];
  const holdMax = seats => ({ h1: 3402, h3: 2426, h4: 2110, h5: seats === 186 ? 500 : 1497 });
  const zoneSeats = seats => [60, 60, seats === 186 ? 66 : 60];

  const empty = x => x == null || String(x).trim() === '';
  /* 空白、非數字、負數都算「沒有資料」，不當成 0 */
  function num(x) {
    if (x == null || String(x).trim() === '') return null;
    const n = Number(String(x).replace(/,/g, ''));
    return Number.isFinite(n) && n >= 0 ? n : null;
  }
  const index  = (kg, arm) => kg * (arm - REF_ARM) / 1000;
  const doi    = (dow, cg) => 50 + dow * MAC_K * (cg - 25) / 100000;
  const mac    = (idx, w) => 25 + 100000 * (idx - 50) / (w * MAC_K);
  const macIdx = (pct, w) => 50 + (pct - 25) * w * MAC_K / 100000;
  function front(w) {
    if (w <= FRONT[0][0]) return FRONT[0][1];
    for (let i = 1; i < FRONT.length; i++) {
      const [w0, p0] = FRONT[i - 1], [w1, p1] = FRONT[i];
      if (w <= w1) return p0 + (p1 - p0) * (w - w0) / (w1 - w0);
    }
    return FRONT[FRONT.length - 1][1];
  }

  /* d = { ac, seats, holds:{h1,h3,h4,h5}, zones:[{a,c,i}×3] }，s = 設定 */
  function calc(d, s) {
    if (d.ac === 'A321') return { level: 'unsupported' };
    const set = {}, missing = [];
    for (const k of Object.keys(DEFAULTS)) {
      set[k] = num(s[k]);
      if (set[k] == null || (set[k] === 0 && ['dow', 'mzfw', 'adult'].includes(k)) || (k === 'cg' && set[k] > 100)) missing.push('設定值');
    }
    const seats = d.seats === 180 || d.seats === 186 ? d.seats : null;
    if (!seats) missing.push('座位數');
    const kg = {}, max = holdMax(seats), over = [];
    HOLDS.forEach(h => {
      kg[h] = num(d.holds[h]);
      if (kg[h] == null) missing.push('HOLD ' + h[1]);
      else if (kg[h] > max[h] && (seats || h !== 'h5')) over.push(h);
    });
    /* 大人有填、小孩或嬰兒留空：當 0 人並在畫面註明；大人沒填就是沒有旅客資料，要補 */
    let zeroed = false;
    const zones = d.zones.map(z => {
      const a = num(z.a), opt = x => { if (a != null && empty(x)) { zeroed = true; return 0; } return num(x); };
      return { a, c: opt(z.c), i: opt(z.i) };
    });
    zones.forEach((z, i) => {
      const lack = [['a', '大人'], ['c', '小孩'], ['i', '嬰兒']].filter(([k]) => z[k] == null).map(x => x[1]);
      if (lack.length) missing.push(`${'ABC'[i]} 區${lack.join('、')}`);
    });
    const overSeat = !seats ? [] : zones.map((z, i) => (z.a || 0) + (z.c || 0) > zoneSeats(seats)[i] ? i : -1).filter(i => i >= 0);
    if (missing.length) return { level: 'missing', missing: [...new Set(missing)], over, overSeat };

    let zfw = set.dow, sum = 0;
    HOLDS.forEach(h => { zfw += kg[h]; sum += index(kg[h], ARM.hold[h]); });
    zones.forEach((z, i) => {
      const w = z.a * set.adult + z.c * set.child + z.i * set.infant;
      zfw += w; sum += index(w, ARM.zone[seats][i]);
    });
    const idx = [-1, 0, 1].map(n => doi(set.dow, set.cg + n * set.spread) + sum);
    const [lo, mid, hi] = idx.map(x => mac(x, zfw));
    const f = front(zfw);
    const level = zfw > set.mzfw || mid < f || mid > AFT ? 'red'
      : lo - f >= MARGIN && AFT - hi >= MARGIN ? 'green' : 'yellow';
    const r = { level, zfw, idx, lo, mid, hi, front: f, aft: AFT, mzfw: set.mzfw, over, overSeat, zeroed,
                side: mid < (f + AFT) / 2 ? '偏前' : '偏後', overMzfw: Math.max(0, zfw - set.mzfw) };
    r.move = level === 'green' || r.overMzfw ? null : suggest(r, kg, max);
    return r;
  }

  /* 建議從哪艙移多少到哪艙：目標是低值、高值都離前後限 2% 以上；不超過來源艙現有重量與目標艙剩餘空間。
     HOLD 5 是散艙，其他艙做得到時不建議移進去；都做不到就給改善最多的 */
  function suggest(r, kg, max) {
    const needAft = r.front + MARGIN - r.lo, needFwd = r.hi - (r.aft - MARGIN);
    if (needAft > 0 && needFwd > 0) return null;   // 範圍太寬，移貨解決不了
    const dir = needAft > 0 ? 1 : -1, need = Math.max(needAft, needFwd);
    const opts = [];
    for (const from of HOLDS) for (const to of HOLDS) {
      const d = (ARM.hold[to] - ARM.hold[from]) * dir;
      if (d <= 0) continue;
      const cap = Math.floor(Math.min(kg[from], max[to] - kg[to]));
      if (cap < 1) continue;
      const pct = d * 100 / (r.zfw * MAC_K);   // 每移 1 kg 改變幾 %
      const want = Math.ceil(need / pct / 10 - 1e-9) * 10;
      const amt = Math.min(want, cap);
      opts.push({ from, to, kg: amt, enough: amt * pct >= need - 1e-9, shift: amt * pct * dir });
    }
    opts.sort((x, y) => (y.enough - x.enough)
      || (x.enough ? (x.to === 'h5') - (y.to === 'h5') || x.kg - y.kg : Math.abs(y.shift) - Math.abs(x.shift)));
    const o = opts[0];
    return o ? { ...o, lo: r.lo + o.shift, hi: r.hi + o.shift } : null;
  }
  return { ARM, FRONT, AFT, DEFAULTS, HOLDS, holdMax, num, index, doi, mac, macIdx, front, calc };
})();
if (typeof module !== 'undefined') module.exports = CG;

/* ── 畫面 ── */
if (typeof document !== 'undefined') (() => {
  const $ = id => document.getElementById(id);
  const IMPORT_KEY = 'cg_import', SEAT_KEY = 'cg_seats', SET_KEY = 'cg_settings_v1';
  const load = (st, k) => { try { return JSON.parse(st.getItem(k)) || null; } catch (e) { return null; } };
  const save = (st, k, v) => { try { st.setItem(k, JSON.stringify(v)); } catch (e) {} };
  const blank = () => ({ ac: 'A320', flight: '', seats: null, holds: {}, zones: [{}, {}, {}], left: 0 });
  /* 帶入的資料由 /loadsheet 的按鈕寫入（12 小時內有效，免得算到昨天的班）；艙重與人數只在 W&B 改，這頁只能選座位數 */
  const KEEP_MS = 12 * 3600 * 1000;
  let d = blank();
  function pull() {
    const imp = load(localStorage, IMPORT_KEY), seat = load(sessionStorage, SEAT_KEY);
    const ok = imp && Date.now() - imp.at < KEEP_MS;
    d = { ...blank(), ...(ok ? imp : {}) };
    if (d.at && seat && seat.at === d.at) d.seats = seat.seats;
    /* LDM 沒讀到座位數：先用 180 座算，再跟伺服器要這班的 LDM 結果 */
    if (d.at && !d.seats) { d.seats = 180; d.guess = true; }
    if (d.guess && d.notion) fetchSeats(d.at, d.notion);
  }
  async function fetchSeats(at, id) {
    try {
      const a = (await (await fetch('/api/loadsheet/parse/' + encodeURIComponent(id))).json()).aircraft || {};
      if (d.at !== at || !d.guess) return;   // 期間換了航班或自己選了座位數
      if (a.type === 'A321') d.ac = 'A321';
      else if (a.seats === 180 || a.seats === 186) { d.seats = a.seats; d.guess = false; }
      else return;
      render();
    } catch (e) { /* 讀不到就維持 180 座並註明 */ }
  }
  let set = { ...CG.DEFAULTS, ...(load(localStorage, SET_KEY) || {}) };
  const f0 = n => Math.round(n).toLocaleString('en-US'), f1 = n => n.toFixed(1);
  const holdName = h => 'HOLD ' + h[1];

  function fill() {
    document.querySelectorAll('[data-set]').forEach(el => { el.value = set[el.dataset.set]; });
    $('cgFlight').textContent = d.at ? ` · 已帶入 ${d.flight || ''} ${new Date(d.at).toLocaleTimeString('en-GB', { hour: '2-digit', minute: '2-digit' })}` : '';
  }

  const show0 = lv => ['green', 'yellow', 'red'].includes(lv);
  function render() {
    const r = CG.calc(d, set), ok = r.zfw != null;
    const max = CG.holdMax(d.seats);
    const box = $('cgResult'), lines = [];
    let level = r.level, title, range = '';
    if (level === 'unsupported') title = 'A321 不支援';
    else if (level === 'missing') { title = '資料不足'; range = d.at ? '請回 W&B 補：' + r.missing.join('、') : '請從 W&B 的 RESULT 按 CG ESTIMATE 進來'; }
    else if (d.left) { level = 'missing'; title = '資料不足'; range = d.left > 0 ? `行李還有 ${d.left} 件未分配艙位，各艙重量不完整` : `各艙行李比總件數多 ${-d.left} 件`; lines.push(['', '請回 W&B 按 COMPUTE 分配完再進來。']); }
    else {
      title = { green: '大概在範圍內', yellow: '靠近邊緣', red: '可能超出' }[level];
      range = `約 ${f1(r.lo)}% 到 ${f1(r.hi)}% MAC，${r.side}`;
      if (r.overMzfw) lines.push(['bad', `ZFW ${f0(r.zfw)} kg 超過 MZFW ${f0(r.overMzfw)} kg，移艙沒有用，要減重。`]);
      else if (level !== 'green') {
        const m = r.move;
        lines.push(['tip', !m ? '各艙之間沒有可移的空間，移艙幫不上忙。'
          : `${m.enough ? '建議' : '最多可'}從 ${holdName(m.from)} 移約 ${f0(m.kg)} kg 到 ${holdName(m.to)}，移後約 ${f1(m.lo)}% 到 ${f1(m.hi)}%${m.enough ? '' : '，仍不夠'}。`]);
      }
    }
    if (show0(level)) {
      if (d.guess) lines.push(['note', '座位數沒讀到，先用 180 座算；186 座請在設定改。']);
      if (r.zeroed) lines.push(['note', '小孩、嬰兒沒填的當 0 人。']);
    }
    (r.over || []).forEach(h => lines.push(['bad', `${holdName(h)} 超過上限 ${f0(max[h])} kg`]));
    (r.overSeat || []).forEach(i => lines.push(['bad', `${'ABC'[i]} 區人數超過座位數，請檢查`]));
    box.className = 'cg-result ' + level;
    $('cgTitle').textContent = title;
    $('cgRange').textContent = range;
    $('cgLines').innerHTML = lines.map(([c, t]) => `<div class="${c}">${t}</div>`).join('');

    document.querySelectorAll('.cg-seat').forEach(b => { const on = +b.dataset.seats === d.seats; b.classList.toggle('active', on); b.setAttribute('aria-pressed', on); });
    $('cgChanged').hidden = !Object.keys(CG.DEFAULTS).some(k => CG.num(set[k]) !== CG.DEFAULTS[k]);
    const show = ok && level !== 'missing';
    $('cgChartCard').hidden = $('cgTable').hidden = !show;
    if (show) {
      const dow = CG.num(set.dow), t1 = kg => f1(kg / 1000);
      $('cgDow').textContent = t1(dow); $('cgDocg').textContent = f1(CG.num(set.cg));
      $('cgPay').textContent = t1(r.zfw - dow);
      $('cgZfw').textContent = t1(r.zfw); $('cgZfcg').textContent = f1(r.mid);
      $('cgZfRow').classList.toggle('out', level === 'red');
      chart(r, dow, CG.num(set.cg));
    }
  }

  /* 版面比照 Flysmart+ Loadsheet 結果頁：橫軸是指數（不標數字），%MAC 每 2% 一條扇形線、刻度在上方；
     重量每 10 T 一條橫線、每 5 T 一個短刻度；包線上緣標 MZFW，白點 DOW、綠點 ZFW（超限變紅變大） */
  function chart(r, dow, docg) {
    const W = 360, H = 400, L = 26, R = 10, T = 24, B = 12;
    const y0 = Math.min(40000, Math.floor(Math.min(dow, r.zfw) / 5000) * 5000), y1 = Math.max(r.mzfw, r.zfw) + 3000;
    const x0 = Math.min(CG.macIdx(11.6, y1), r.idx[0] - 4), x1 = Math.max(CG.macIdx(44.6, y1), r.idx[2] + 4);
    const X = i => L + (i - x0) / (x1 - x0) * (W - L - R), Y = w => H - B - (w - y0) / (y1 - y0) * (H - T - B);
    const xy = (p, w) => [X(CG.macIdx(p, w)), Y(w)], pt = (p, w) => xy(p, w).map(n => n.toFixed(1)).join(',');
    const o = [`<rect x="${L}" y="${T}" width="${W - L - R}" height="${H - T - B}" class="ax"/>`];
    for (let w = Math.ceil(y0 / 5000) * 5000; w <= y1; w += 5000) {
      const big = w % 10000 === 0;
      o.push(`<line x1="${L - 3}" x2="${big ? W - R : L}" y1="${Y(w)}" y2="${Y(w)}" class="ax"/>`);
      if (big) o.push(`<text x="${L - 5}" y="${Y(w) + 4}" text-anchor="end">${w / 1000}</text>`);
    }
    for (let p = 13; p <= 43; p += 2) {
      const [ax, ay] = xy(p, y0), [bx, by] = xy(p, y1);
      o.push(`<line x1="${ax}" y1="${ay}" x2="${bx}" y2="${by}" class="ax"/><text x="${bx}" y="${T - 6}" text-anchor="middle">${p}</text>`);
    }
    const ws = [y0, ...CG.FRONT.map(p => p[0]).filter(w => w > y0 && w < r.mzfw), r.mzfw];
    o.push(`<polyline points="${ws.map(w => pt(CG.front(w), w)).join(' ')} ${pt(CG.AFT, r.mzfw)} ${pt(CG.AFT, y0)}" class="env"/>`);
    const mid = (xy(CG.front(r.mzfw), r.mzfw)[0] + xy(CG.AFT, r.mzfw)[0]) / 2;
    o.push(`<text x="${mid}" y="${Y(r.mzfw) - 5}" text-anchor="middle" class="lbl">MZFW = ${Math.round(r.mzfw)} kg</text>`);
    const [dx, dy] = xy(docg, dow), y = Y(r.zfw), [a, m, b] = r.idx.map(X), out = r.level === 'red';
    o.push(`<circle cx="${dx}" cy="${dy}" r="5" class="dow"/>`);
    o.push(`<g class="zf${out ? ' out' : ''}"><path d="M${a} ${y}H${b}M${a} ${y - 5}V${y + 5}M${b} ${y - 5}V${y + 5}"/><circle cx="${m}" cy="${y}" r="${out ? 6 : 5}"/></g>`);
    $('cgChart').innerHTML = `<svg viewBox="0 0 ${W} ${H}" role="img" aria-label="重心圖：ZFW ${f0(r.zfw)} 公斤，約 ${f1(r.lo)}% 到 ${f1(r.hi)}% MAC">${o.join('')}</svg>`;
  }

  document.addEventListener('input', e => {
    const el = e.target, t = el.dataset;
    if (t.set) { set[t.set] = el.value; save(localStorage, SET_KEY, set); render(); }
  });
  document.querySelectorAll('.cg-seat').forEach(b => b.addEventListener('click', () => { d.seats = +b.dataset.seats; d.guess = false; if (d.at) save(sessionStorage, SEAT_KEY, { at: d.at, seats: d.seats }); render(); }));
  $('cgReset').addEventListener('click', () => { set = { ...CG.DEFAULTS }; try { localStorage.removeItem(SET_KEY); } catch (e) {} fill(); render(); });
  /* 從 /loadsheet 進來的，返回時退回原頁（保留選好的航班） */
  $('cgBack').addEventListener('click', e => {
    let same = false;
    try { const u = new URL(document.referrer); same = u.origin === location.origin && u.pathname === $('cgBack').pathname; } catch (x) {}
    if (same && history.length > 1) { e.preventDefault(); history.back(); }
  });
  pull(); fill(); render();
  /* App 會重複使用已開過的這一頁：發現 W&B 又按了一次就換成新資料 */
  let seen = (load(localStorage, IMPORT_KEY) || {}).at;
  const recheck = () => { const imp = load(localStorage, IMPORT_KEY); if (imp && imp.at !== seen) { seen = imp.at; pull(); fill(); render(); scrollTo(0, 0); } };
  ['storage', 'focus', 'pageshow'].forEach(t => window.addEventListener(t, recheck));
  document.addEventListener('visibilitychange', () => { if (!document.hidden) recheck(); });
  setInterval(() => { if (!document.hidden) recheck(); }, 1000);
})();
