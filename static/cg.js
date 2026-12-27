/* 重心概估（/cg）：上半是純計算（scripts/test_cg.js 直接測），下半是畫面。概估用，未計燃油，非放行用 */
const CG = (() => {
  const MAC_K = 4.1935, MARGIN = 2;   // MAC 長度（m），A320、A321 相同（EASA／UK CAA 型號認證文件）
  /* 每個機型一組。ref＝25% MAC 的 H-arm（m）；H-arm＝從機鼻量的距離 + 2.540；front、aft＝[重量, %MAC]，中間內插、兩端沿用 */
  const TYPES = {
    /* A320：依 Airbus 公開手冊 A320 Aircraft Characteristics（Jul 01/26）估算
       貨艙：圖 2-6-0-991-003（FWD 4.95 m、AFT＋BULK 9.8 m）用貨艙門中心 8.16／22.69 m（2-7-0）定位，取幾何中心；
             AFT 的 HOLD 3／4 分界手冊沒寫，假設各佔一半
       客艙：圖 2-4-1-991-003 的 30 排座位，用前後登機門 5.02／29.64 m 定比例，取各區座位平均位置（編號到 31，假設沒有第 13 排）
             186 座手冊沒有圖，假設 C 區往後多一排 */
    A320: {
      ref: 18.85, seats: [180, 186], base: 40000,
      hold: { h1: 12.3, h3: 23.0, h4: 26.0, h5: 29.4 },
      max: seats => ({ h1: 3402, h3: 2426, h4: 2110, h5: seats === 186 ? 500 : 1497 }),
      zone: seats => seats === 186 ? [12.0, 19.4, 27.2] : [12.0, 19.4, 26.9],
      zoneSeats: seats => [60, 60, seats === 186 ? 66 : 60],
      front: [[37230, 18.39], [53000, 17.38], [63000, 19.01], [72000, 18.75]], aft: [[0, 37]],
      defaults: { dow: 43000, cg: 30, spread: 3, adult: 75, child: 35, infant: 10, mzfw: 62500 },
      mzfw: [[62500, '62,500 kg'], [65300, '65,300 kg (A320neo)']],
    },
    /* A321：依公開的教學用 A321 Load and Trim Sheet（archive.org loadsheet-loadmessage-a320，238 座，標示 TRAINING USE ONLY）量測
       ref 與公式：表上印的 I = (H-arm - 23.1171) × W / 1000 + 50；貨艙：各艙指數刻度間距反推
       客艙：表上每排座位位置換算，改依 236 座的分區 102／65／69 人取平均
       範圍：表上 ZFW 實線框，70～72 t 前限往前凹的一小段不採用（取較嚴的直線）；73.3 t 以上表上沒有，沿用最後的 %
       艙重上限依 LIR；MZFW 依 Airbus A321 Aircraft Characteristics 的 A321neo 重量表 */
    A321: {
      ref: 23.1171, seats: [236], base: 45000,
      hold: { h1: 11.7, h2: 15.6, h3: 29.0, h4: 33.2, h5: 36.0 },
      max: () => ({ h1: 2202, h2: 3468, h3: 3587, h4: 2083, h5: 800 }),
      zone: () => [14.9, 25.4, 34.3],
      zoneSeats: () => [102, 65, 69],
      front: [[47000, 17.4], [55000, 16.6], [62600, 16.1], [67000, 18.2], [69500, 19.0], [72300, 19.7], [73300, 20.1]],
      aft: [[47000, 36.2], [55000, 37.0], [64000, 37.7], [73300, 38.2]],
      defaults: { dow: 50000, cg: 25, spread: 3, adult: 75, child: 35, infant: 10, mzfw: 73300 },
      mzfw: [[73300, '73,300 kg'], [75600, '75,600 kg']],
    },
  };
  const T = ac => TYPES[ac] || TYPES.A320;
  const HOLDS = ac => Object.keys(T(ac).hold);

  const empty = x => x == null || String(x).trim() === '';
  /* 空白、非數字、負數都算「沒有資料」，不當成 0 */
  function num(x) {
    if (x == null || String(x).trim() === '') return null;
    const n = Number(String(x).replace(/,/g, ''));
    return Number.isFinite(n) && n >= 0 ? n : null;
  }
  const index  = (kg, arm, ref) => kg * (arm - ref) / 1000;
  const doi    = (dow, cg) => 50 + dow * MAC_K * (cg - 25) / 100000;
  const mac    = (idx, w) => 25 + 100000 * (idx - 50) / (w * MAC_K);
  const macIdx = (pct, w) => 50 + (pct - 25) * w * MAC_K / 100000;
  function at(pts, w) {
    if (w <= pts[0][0]) return pts[0][1];
    for (let i = 1; i < pts.length; i++) {
      const [w0, p0] = pts[i - 1], [w1, p1] = pts[i];
      if (w <= w1) return p0 + (p1 - p0) * (w - w0) / (w1 - w0);
    }
    return pts[pts.length - 1][1];
  }
  const front = (w, ac) => at(T(ac).front, w), aft = (w, ac) => at(T(ac).aft, w);

  /* d = { ac, seats, holds:{h1,h3,h4,h5}（A321 多 h2）, zones:[{a,c,i}×3] }，s = 設定 */
  function calc(d, s) {
    const t = TYPES[d.ac];
    if (!t) return { level: 'unsupported' };
    const holds = HOLDS(d.ac), set = {}, missing = [];
    for (const k of Object.keys(t.defaults)) {
      set[k] = num(s[k]);
      if (set[k] == null || (set[k] === 0 && ['dow', 'mzfw', 'adult'].includes(k)) || (k === 'cg' && set[k] > 100)) missing.push('SETTINGS value');
    }
    const seats = t.seats.includes(d.seats) ? d.seats : null;
    if (!seats) missing.push('Seat count');
    const kg = {}, max = t.max(seats), over = [];
    holds.forEach(h => {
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
      const lack = [['a', 'Adult'], ['c', 'Child'], ['i', 'Infant']].filter(([k]) => z[k] == null).map(x => x[1]);
      if (lack.length) missing.push(`Zone ${'ABC'[i]} ${lack.join(' / ')}`);
    });
    const overSeat = !seats ? [] : zones.map((z, i) => (z.a || 0) + (z.c || 0) > t.zoneSeats(seats)[i] ? i : -1).filter(i => i >= 0);
    if (missing.length) return { level: 'missing', missing: [...new Set(missing)], over, overSeat };

    let zfw = set.dow, sum = 0;
    holds.forEach(h => { zfw += kg[h]; sum += index(kg[h], t.hold[h], t.ref); });
    zones.forEach((z, i) => {
      const w = z.a * set.adult + z.c * set.child + z.i * set.infant;
      zfw += w; sum += index(w, t.zone(seats)[i], t.ref);
    });
    const idx = [-1, 0, 1].map(n => doi(set.dow, set.cg + n * set.spread) + sum);
    const [lo, mid, hi] = idx.map(x => mac(x, zfw));
    const f = front(zfw, d.ac), back = aft(zfw, d.ac);
    const level = zfw > set.mzfw || mid < f || mid > back ? 'red'
      : lo - f >= MARGIN && back - hi >= MARGIN ? 'green' : 'yellow';
    const r = { level, zfw, idx, lo, mid, hi, front: f, aft: back, mzfw: set.mzfw, over, overSeat, zeroed,
                side: mid < (f + back) / 2 ? 'forward side' : 'aft side', overMzfw: Math.max(0, zfw - set.mzfw) };
    r.move = level === 'green' || r.overMzfw ? null : suggest(r, kg, max, t.hold);
    return r;
  }

  /* 建議從哪艙移多少到哪艙：目標是低值、高值都離前後限 2% 以上；不超過來源艙現有重量與目標艙剩餘空間。
     HOLD 5 是散艙，其他艙做得到時不建議移進去；都做不到就給改善最多的 */
  function suggest(r, kg, max, arm) {
    const needAft = r.front + MARGIN - r.lo, needFwd = r.hi - (r.aft - MARGIN);
    if (needAft > 0 && needFwd > 0) return null;   // 範圍太寬，移貨解決不了
    const dir = needAft > 0 ? 1 : -1, need = Math.max(needAft, needFwd);
    const opts = [];
    for (const from of Object.keys(arm)) for (const to of Object.keys(arm)) {
      const d = (arm[to] - arm[from]) * dir;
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
  return { TYPES, HOLDS, DEFAULTS: TYPES.A320.defaults, holdMax: (seats, ac) => T(ac).max(seats), num, doi, mac, macIdx, front, aft, calc };
})();
if (typeof module !== 'undefined') module.exports = CG;

/* ── 畫面 ── */
if (typeof document !== 'undefined') (() => {
  const $ = id => document.getElementById(id);
  const IMPORT_KEY = 'cg_import', SEAT_KEY = 'cg_seats', SET_KEYS = { A320: 'cg_settings_v1', A321: 'cg_settings_a321_v1' };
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
    if (d.ac === 'A321') d.seats = 236;   // A321 只有一種座位數
    /* LDM 沒讀到座位數：先用 180 座算，再跟伺服器要這班的 LDM 結果 */
    if (d.at && !d.seats) { d.seats = 180; d.guess = true; }
    if (d.guess && d.notion) fetchSeats(d.at, d.notion);
  }
  async function fetchSeats(at, id) {
    try {
      const a = (await (await fetch('/api/loadsheet/parse/' + encodeURIComponent(id))).json()).aircraft || {};
      if (d.at !== at || !d.guess) return;   // 期間換了航班或自己選了座位數
      if (a.type === 'A321') { d.ac = 'A321'; d.seats = 236; d.guess = false; fill(); }
      else if (a.seats === 180 || a.seats === 186) { d.seats = a.seats; d.guess = false; }
      else return;
      render();
    } catch (e) { /* 讀不到就維持 180 座並註明 */ }
  }
  /* 設定依機型分開記 */
  let set = {};
  const defaults = () => CG.TYPES[d.ac].defaults;
  const f0 = n => Math.round(n).toLocaleString('en-US'), f1 = n => n.toFixed(1);
  const holdName = h => 'HOLD ' + h[1];

  function fill() {
    if (!CG.TYPES[d.ac]) d.ac = 'A320';
    const t = CG.TYPES[d.ac];
    set = { ...t.defaults, ...(load(localStorage, SET_KEYS[d.ac]) || {}) };
    $('cgType').textContent = d.ac;
    $('set-mzfw').innerHTML = t.mzfw.map(([v, n]) => `<option value="${v}">${n}</option>`).join('');
    $('cgSeats').hidden = t.seats.length < 2;
    document.querySelectorAll('[data-hint]').forEach(el => { el.hidden = el.dataset.hint !== d.ac; });
    document.querySelectorAll('[data-set]').forEach(el => { el.value = set[el.dataset.set]; });
    $('cgFlight').textContent = d.at ? ` · Imported ${d.flight || ''} ${new Date(d.at).toLocaleTimeString('en-GB', { hour: '2-digit', minute: '2-digit' })}` : '';
  }

  const show0 = lv => ['green', 'yellow', 'red'].includes(lv);
  function render() {
    const r = CG.calc(d, set), ok = r.zfw != null;
    const max = CG.holdMax(d.seats, d.ac);
    const box = $('cgResult'), lines = [];
    let level = r.level, title, range = '';
    if (level === 'missing') { title = 'INCOMPLETE DATA'; range = d.at ? 'Fill in on W&B: ' + r.missing.join(', ') : 'Open this page from W&B: RESULT, then CG ESTIMATE'; }
    else if (d.left) { level = 'missing'; title = 'INCOMPLETE DATA'; range = d.left > 0 ? `${d.left} pcs not assigned to a hold, hold weights incomplete` : `Holds have ${-d.left} pcs more than the total`; lines.push(['', 'Go back to W&B, press COMPUTE, then reopen.']); }
    else {
      title = { green: 'LIKELY WITHIN LIMITS', yellow: 'CLOSE TO LIMIT', red: 'MAY EXCEED LIMITS' }[level];
      range = `Approx. ${f1(r.lo)}% to ${f1(r.hi)}% MAC, ${r.side}`;
      if (r.overMzfw) lines.push(['bad', `ZFW ${f0(r.zfw)} kg exceeds MZFW by ${f0(r.overMzfw)} kg. Moving bags will not help, reduce weight.`]);
      else if (level !== 'green') {
        const m = r.move;
        lines.push(['tip', !m ? 'No useful move between holds.'
          : `${m.enough ? 'Suggest moving' : 'Best single move:'} approx. ${f0(m.kg)} kg from ${holdName(m.from)} to ${holdName(m.to)}. Result approx. ${f1(m.lo)}% to ${f1(m.hi)}%${m.enough ? '' : ', still not enough'}.`]);
      }
    }
    if (show0(level)) {
      if (d.guess) lines.push(['note', 'Seat count not found, using 180. Change to 186 in SETTINGS if needed.']);
      if (r.zeroed) lines.push(['note', 'Blank child / infant counted as 0.']);
    }
    (r.over || []).forEach(h => lines.push(['bad', `${holdName(h)} exceeds limit ${f0(max[h])} kg`]));
    (r.overSeat || []).forEach(i => lines.push(['bad', `Zone ${'ABC'[i]} has more passengers than seats, please check`]));
    box.className = 'cg-result ' + level;
    $('cgTitle').textContent = title;
    $('cgRange').textContent = range;
    $('cgLines').innerHTML = lines.map(([c, t]) => `<div class="${c}">${t}</div>`).join('');

    document.querySelectorAll('.cg-seat').forEach(b => { const on = +b.dataset.seats === d.seats; b.classList.toggle('active', on); b.setAttribute('aria-pressed', on); });
    $('cgChanged').hidden = !Object.keys(defaults()).some(k => CG.num(set[k]) !== defaults()[k]);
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
    const lim = CG.TYPES[d.ac], F = w => CG.front(w, d.ac), A = w => CG.aft(w, d.ac);
    const y0 = Math.min(lim.base, Math.floor(Math.min(dow, r.zfw) / 5000) * 5000), y1 = Math.max(r.mzfw, r.zfw) + 3000;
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
    const side = (pts, f) => [y0, ...pts.map(p => p[0]).filter(w => w > y0 && w < r.mzfw), r.mzfw].map(w => pt(f(w), w));
    o.push(`<polyline points="${side(lim.front, F).join(' ')} ${side(lim.aft, A).reverse().join(' ')}" class="env"/>`);
    const mid = (xy(F(r.mzfw), r.mzfw)[0] + xy(A(r.mzfw), r.mzfw)[0]) / 2;
    o.push(`<text x="${mid}" y="${Y(r.mzfw) - 5}" text-anchor="middle" class="lbl">MZFW = ${Math.round(r.mzfw)} kg</text>`);
    const [dx, dy] = xy(docg, dow), y = Y(r.zfw), [a, m, b] = r.idx.map(X), out = r.level === 'red';
    o.push(`<circle cx="${dx}" cy="${dy}" r="5" class="dow"/>`);
    o.push(`<g class="zf${out ? ' out' : ''}"><path d="M${a} ${y}H${b}M${a} ${y - 5}V${y + 5}M${b} ${y - 5}V${y + 5}"/><circle cx="${m}" cy="${y}" r="${out ? 6 : 5}"/></g>`);
    $('cgChart').innerHTML = `<svg viewBox="0 0 ${W} ${H}" role="img" aria-label="CG envelope: ZFW ${f0(r.zfw)} kg, approx. ${f1(r.lo)}% to ${f1(r.hi)}% MAC">${o.join('')}</svg>`;
  }

  document.addEventListener('input', e => {
    const el = e.target, t = el.dataset;
    if (t.set) { set[t.set] = el.value; save(localStorage, SET_KEYS[d.ac], set); render(); }
  });
  document.querySelectorAll('.cg-seat').forEach(b => b.addEventListener('click', () => { d.seats = +b.dataset.seats; d.guess = false; if (d.at) save(sessionStorage, SEAT_KEY, { at: d.at, seats: d.seats }); render(); }));
  $('cgReset').addEventListener('click', () => { try { localStorage.removeItem(SET_KEYS[d.ac]); } catch (e) {} fill(); render(); });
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
