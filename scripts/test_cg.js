// 重心概估計算測試：node scripts/test_cg.js
const assert = require('assert');
const CG = require('../static/cg.js');
const near = (a, b, t, m) => assert(Math.abs(a - b) <= t, `${m}: ${a} ≠ ${b}`);
const S = CG.DEFAULTS;
const zones = (a, b, c) => [a, b, c].map(x => ({ a: x, c: 0, i: 0 }));
const mk = o => ({ ac: 'A320', seats: 180, holds: { h1: 1000, h3: 1000, h4: 500, h5: 0 }, zones: zones(50, 50, 50), ...o });
const run = (o, s) => CG.calc(mk(o), { ...S, ...s });
const tests = {
  '60,000 kg 前限約 18.5%': () => near(CG.front(60000), 18.5, 0.05, 'front'),
  '空機重心 3% → 60,000 kg ZFW 重心 2.15%': () => near(CG.mac(CG.doi(43000, 33), 60000) - CG.mac(CG.doi(43000, 30), 60000), 2.15, 0.001, 'shift'),
  '%MAC 與指數互換一致': () => near(CG.mac(CG.macIdx(31.2, 58000), 58000), 31.2, 1e-9, 'inv'),
  '前艙移到後艙，重心往後': () => assert(run({ holds: { h1: 500, h3: 1000, h4: 1000, h5: 0 } }).mid > run({}).mid),
  '186 座 HOLD 5 501 kg 超限，180 座不用': () => {
    const h = x => ({ h1: 0, h3: 0, h4: 0, h5: x });
    assert.deepStrictEqual(run({ seats: 186, holds: h(501) }).over, ['h5']);
    assert.deepStrictEqual(run({ seats: 186, holds: h(500) }).over, []);
    assert.deepStrictEqual(run({ seats: 180, holds: h(501) }).over, []);
    assert.deepStrictEqual(run({ seats: 180, holds: h(1498) }).over, ['h5']);
  },
  '空白、亂填、負數是資料不足（小孩／嬰兒留空當 0 並標記）': () => {
    for (const bad of ['', null, undefined, ' ', 'abc', '-5', NaN, '.']) {
      for (const h of CG.HOLDS('A320')) assert.strictEqual(run({ holds: { ...mk({}).holds, [h]: bad } }).level, 'missing');
      for (const i of [0, 1, 2]) for (const k of ['a', 'c', 'i']) { const z = zones(50, 50, 50); z[i][k] = bad;
        const blankKid = k !== 'a' && (bad == null || String(bad).trim() === '');
        const res = run({ zones: z }); assert.strictEqual(res.level === 'missing', !blankKid); if (blankKid) assert(res.zeroed && res.mid === run({}).mid); }
      for (const k of Object.keys(S)) assert.strictEqual(run({}, { [k]: bad }).level, 'missing');
    }
    assert.strictEqual(run({ seats: null }).level, 'missing');
    assert.strictEqual(CG.calc({ ac: 'A320', holds: {}, zones: [{}, {}, {}] }, S).level, 'missing');
  },
  '未知機型不支援': () => assert.strictEqual(run({ ac: 'B738' }).level, 'unsupported'),
  'A321 對照教學配平表：每格刻度的指數': () => {
    /* 表上量到的間距（pt）÷ 每指數 3.8445 pt；cargo 1～4 每格 500 kg、cargo 5 每格 250 kg */
    const t = CG.TYPES.A321, dx = { h1: [-22.0, 500], h2: [-14.51, 500], h3: [11.3, 500], h4: [19.35, 500], h5: [12.38, 250] };
    for (const [h, [pt, kg]] of Object.entries(dx)) near(kg * (t.hold[h] - t.ref) / 1000, pt / 3.8445, 0.05, h);
  },
  'A321 對照教學配平表：ZFW 範圍框': () => {
    for (const [w, f, a] of [[47500, 34.7, 72.4], [55000, 30.6, 77.7], [62500, 26.6, 83.0], [67000, 31.0, 86.2], [68500, 32.3, 87.3], [73000, 34.7, 90.5]]) {
      near(CG.macIdx(CG.front(w, 'A321'), w), f, 0.7, w + ' 前限'); near(CG.macIdx(CG.aft(w, 'A321'), w), a, 0.4, w + ' 後限'); }
  },
  'A321 缺 HOLD 2 要補、超限與人數檢查': () => {
    const d = o => ({ ac: 'A321', seats: 236, holds: { h1: 0, h2: 1000, h3: 1000, h4: 0, h5: 0 }, zones: zones(80, 50, 50), ...o });
    const go = o => CG.calc(d(o), CG.TYPES.A321.defaults);
    assert(['green', 'yellow'].includes(go({}).level));
    const { h2, ...no2 } = d({}).holds; assert.deepStrictEqual(go({ holds: no2 }).missing, ['HOLD 2']);
    assert.deepStrictEqual(go({ holds: { h1: 2203, h2: 3468, h3: 3588, h4: 2083, h5: 801 } }).over, ['h1', 'h3', 'h5']);
    assert.deepStrictEqual(go({ zones: zones(103, 65, 70) }).overSeat, [0, 2]);
  },
  'ZFW 超過 MZFW 變紅，選 65,300 就不紅': () => {
    const o = { holds: { h1: 2500, h3: 2000, h4: 1500, h5: 200 }, zones: zones(60, 60, 60) };   // 62,700 kg
    assert.strictEqual(run(o).level, 'red'); assert.strictEqual(run(o, { mzfw: '65300' }).overMzfw, 0);
  },
  '掃描所有組合：無 NaN、燈號符合定義、建議不超上限且往安全方向': () => {
    const seen = {}; let n = 0, enough = 0;
    for (const seats of [180, 186]) for (const cg of [20, 25, 30, 35, 40])
      for (const h1 of [0, 1700, 3402]) for (const h3 of [0, 1200, 2426]) for (const h4 of [0, 1000, 2110]) for (const h5 of [0, 400])
        for (const z of [[0, 0, 0], [60, 0, 0], [0, 0, 60], [40, 40, 40], [60, 60, 60]]) {
          const d = mk({ seats, holds: { h1, h3, h4, h5 }, zones: zones(...z) }), r = CG.calc(d, { ...S, cg });
          [r.zfw, r.lo, r.mid, r.hi, r.front, ...r.idx].forEach(x => assert(Number.isFinite(x)));
          const inside = r.mid >= r.front && r.mid <= 37 && r.zfw <= S.mzfw, wide = r.lo - r.front >= 2 && 37 - r.hi >= 2;
          assert.strictEqual(r.level, !inside ? 'red' : wide ? 'green' : 'yellow');
          seen[r.level] = 1 + (seen[r.level] || 0); n++;
          if (r.level === 'green') assert.strictEqual(r.move, null);
          if (r.move) {
            const m = r.move, h = { ...d.holds };
            assert(m.kg > 0 && m.kg <= h[m.from]);
            h[m.from] -= m.kg; h[m.to] += m.kg;
            assert(h[m.to] <= CG.holdMax(seats)[m.to], '超過目標艙上限');
            const a = CG.calc({ ...d, holds: h }, { ...S, cg });
            near(a.lo, m.lo, 1e-6, '移後低值'); near(a.hi, m.hi, 1e-6, '移後高值');
            if (m.enough) { enough++; assert.strictEqual(a.level, 'green', JSON.stringify([d, m, a])); }
          }
        }
    assert(seen.green && seen.yellow && seen.red && enough);
    console.log('   ', n, '組', seen, '建議後變綠', enough);
  },
  'A321 掃描所有組合：無 NaN、燈號符合定義、建議不超上限且移後變安全': () => {
    const t = CG.TYPES.A321, max = t.max(), seen = {}; let n = 0, enough = 0;
    for (const cg of [18, 22, 25, 28, 34]) for (const h1 of [0, 2202]) for (const h2 of [0, 1700, 3468]) for (const h3 of [0, 1800, 3587])
      for (const h4 of [0, 2083]) for (const h5 of [0, 400]) for (const z of [[0, 0, 0], [102, 0, 0], [0, 0, 69], [60, 40, 40], [102, 65, 69]]) {
        const d = { ac: 'A321', seats: 236, holds: { h1, h2, h3, h4, h5 }, zones: zones(...z) }, s = { ...t.defaults, cg }, r = CG.calc(d, s);
        [r.zfw, r.lo, r.mid, r.hi, r.front, r.aft, ...r.idx].forEach(x => assert(Number.isFinite(x)));
        const inside = r.mid >= r.front && r.mid <= r.aft && r.zfw <= s.mzfw, wide = r.lo - r.front >= 2 && r.aft - r.hi >= 2;
        assert.strictEqual(r.level, !inside ? 'red' : wide ? 'green' : 'yellow');
        seen[r.level] = 1 + (seen[r.level] || 0); n++;
        if (r.move) {
          const m = r.move, h = { ...d.holds }; assert(m.kg > 0 && m.kg <= h[m.from]); h[m.from] -= m.kg; h[m.to] += m.kg;
          assert(h[m.to] <= max[m.to]); const a = CG.calc({ ...d, holds: h }, s); near(a.lo, m.lo, 1e-6, '移後低值');
          if (m.enough) { enough++; assert.strictEqual(a.level, 'green'); }
        }
      }
    assert(seen.green && seen.yellow && seen.red && enough); console.log('   ', n, '組', seen, '建議後變綠', enough);
  },
};
let bad = 0;
for (const [k, f] of Object.entries(tests)) { try { f(); console.log('ok  ', k); } catch (e) { bad++; console.log('FAIL', k, '\n    ', e.message); } }
process.exit(bad ? 1 : 0);
