const AC = {
  /* cargoHolds：貨物可選的艙位（HOLD5 BULK 不放貨） */
  A320: { cargoHolds: ['HOLD1','HOLD3','HOLD4'], holds: [
    { id:'HOLD1', label:'HOLD 1', tag:'FWD',  badge:'',    maxPcs:80, maxKg:3402 },
    { id:'HOLD3', label:'HOLD 3', tag:'AFT',  badge:'aft', maxPcs:80, maxKg:2426 },
    { id:'HOLD4', label:'HOLD 4', tag:'AFT',  badge:'aft', maxPcs:40, maxKg:2110 },
    { id:'HOLD5', label:'HOLD 5', tag:'BULK', badge:'bulk',maxPcs:0,  maxKg:1497, nodist:true },
  ]},
  /* fillOrder：計算建議裝載時的填艙順序（沒設就照 holds 順序）；softPcs：優先只裝到這個件數；HOLD5 不分配，塞小件 */
  A321: { fillOrder: ['HOLD3','HOLD4','HOLD2','HOLD1'], cargoHolds: ['HOLD1','HOLD2','HOLD3','HOLD4'], holds: [
    { id:'HOLD1', label:'HOLD 1', tag:'FWD',  badge:'',    maxPcs:50, maxKg:2202 },
    { id:'HOLD2', label:'HOLD 2', tag:'FWD',  badge:'',    maxPcs:90, softPcs:80, maxKg:3468 },
    { id:'HOLD3', label:'HOLD 3', tag:'AFT',  badge:'aft', maxPcs:90, softPcs:80, maxKg:3587 },
    { id:'HOLD4', label:'HOLD 4', tag:'AFT',  badge:'aft', maxPcs:50, maxKg:2083 },
    { id:'HOLD5', label:'HOLD 5', tag:'BULK', badge:'bulk',maxPcs:0,  maxKg:800,  nodist:true },
  ]}
};

const STORE_KEY   = 'loadsheet_v1';
/* Notion CGO：選航班時記下這班有沒有貨，NIL 時貨物欄顯示 NIL（仍可修改） */
let _cgo = null;   // { flight, status: 'YES' | 'NIL' | '' }
function applyCgo() {
  const badge = document.getElementById('cgoBadge');
  const st = _cgo ? _cgo.status : '';
  badge.hidden = !_cgo;
  if (_cgo) {
    badge.className = 'cgo-badge ' + (st === 'YES' ? 'yes' : 'nil');
    badge.textContent = (st === 'YES' ? 'CGO' : st === 'NIL' ? 'NIL' : 'NO INFO') + ' · ' + _cgo.flight.split('/')[0];
  }
  document.querySelectorAll('.cargo-num').forEach(el => { el.placeholder = st === 'NIL' ? 'NIL' : '0'; });
}
function setCgoFromFlight(flight, raw) {
  const v = String(raw || '').trim().toUpperCase();
  const status = /^(Y|YES)\b/.test(v) ? 'YES' : /^(NIL|NO|N|NONE|0)$/.test(v) ? 'NIL' : '';
  _cgo = { flight, status };
  if (status === 'NIL') renderCargoRows([{}]);
  applyCgo();
  onSpecialChange();
}
const SYNCID_KEY  = 'loadsheet_syncid';
let curAc   = 'A320';
let holdPcs = {};
let _lirHold = {};   // LIR 用：renderResult 每艙的 kg 總重、bags 行李件數、crew、rush、trash、toolbox、cargo
let _syncDebounce = null;
let _pulling = false;   // 拉雲端期間不回推，本機舊資料才不會蓋掉雲端
let _distSig = '';      // 上次分配時的轉機艙位與件數

/* ── 同步碼 ── */
function getSyncId() { return localStorage.getItem(SYNCID_KEY) || ''; }
function setSyncId(id) {
  localStorage.setItem(SYNCID_KEY, id);
  document.getElementById('syncCodeInput').value = id;
}
function genSyncId() {
  return Math.random().toString(36).slice(2,7) + Math.random().toString(36).slice(2,7);
}
function toggleSyncSheet() {
  const s = document.getElementById('syncSheet');
  s.style.display = s.style.display === 'none' ? '' : 'none';
}
function copySyncCode() {
  const code = document.getElementById('syncCodeInput').value.trim();
  if (!code) return;
  navigator.clipboard.writeText(code).then(() => setSyncStatus('Copied'));
}
function onSyncCodeInput() {
  const code = document.getElementById('syncCodeInput').value.trim();
  if (code.length >= 6) {
    setSyncId(code);
    setSyncStatus('Fetching data…');
    pullState();
  }
}
function setSyncStatus(msg) {
  document.getElementById('syncStatus').textContent = msg;
  setTimeout(() => { if (document.getElementById('syncStatus').textContent === msg) document.getElementById('syncStatus').textContent = ''; }, 3000);
}

async function pushState(override) {
  const id = getSyncId();
  if (!id) return;
  const payload = override || JSON.parse(localStorage.getItem(STORE_KEY) || '{}');
  try {
    await fetch(`/api/loadsheet/state/${id}`, { method:'POST', headers:{'Content-Type':'application/json'}, body: JSON.stringify(payload) });
  } catch(e) {}
}

async function pullState() {
  const id = getSyncId();
  if (!id) return;
  _pulling = true;
  try {
    const res = await fetch(`/api/loadsheet/state/${id}`);
    const data = await res.json();
    if (data && data.cleared) {
      /* 另一台按了 CLEAR：這台也清掉，不能把本機舊資料推回去 */
      resetForm();
      localStorage.removeItem(STORE_KEY);
      setSyncStatus('Synced');
    } else if (data && (data.fields || data.holdPcs)) {
      localStorage.setItem(STORE_KEY, JSON.stringify(data));
      loadState();
      setSyncStatus('Synced');
    } else {
      /* 雲端沒資料：把本機資料推上去當起點 */
      if (localStorage.getItem(STORE_KEY)) pushState();
      setSyncStatus('No cloud data yet');
    }
  } catch(e) { setSyncStatus('Sync failed'); }
  _pulling = false;
}

function schedulePush() {
  if (_pulling) return;
  clearTimeout(_syncDebounce);
  _syncDebounce = setTimeout(pushState, 1500);
}

/* ── localStorage ── */
function saveState() {
  const fields = ['crew-hold','crew-pcs','crew-kg','rush-hold','rush-pcs','rush-kg','toolbox-hold','toolbox-pcs','toolbox-kg',
                  'transit-hold','transit-pcs','transit-kg','trash-hold','trash-pcs','trash-kg',
                  'totalPcs','totalKg'];
  const data = { ac: curAc, holdPcs, fields: {}, cargo: readCargoVals(), cgo: _cgo, off: _off };
  fields.forEach(id => { data.fields[id] = document.getElementById(id)?.value || ''; });
  localStorage.setItem(STORE_KEY, JSON.stringify(data));
  schedulePush();
}

function loadState() {
  try {
    const data = JSON.parse(localStorage.getItem(STORE_KEY));
    if (!data) return;
    _acUndo = null;
    if (data.ac && AC[data.ac]) {
      curAc = data.ac;
      document.querySelectorAll('.seg-btn').forEach(b => {
        b.classList.toggle('active', b.dataset.ac === curAc);
      });
    }
    buildHoldOptions();
    if (data.fields) {
      Object.entries(data.fields).forEach(([id, val]) => {
        const el = document.getElementById(id);
        if (el) el.value = val;
      });
    }
    /* 舊版只有一筆貨物，存在 fields 的 cargo-* 欄位：轉成第一筆 */
    const f = data.fields || {};
    const cargo = Array.isArray(data.cargo) && data.cargo.length ? data.cargo
      : [{ hold: f['cargo-hold'] || '', pcs: f['cargo-pcs'] || '', kg: f['cargo-kg'] || '', loaded: f['cargo-loaded'] || '' }];
    /* 舊版存的是「已裝件數」loaded：換成「拉掉件數」off = 件數 − 已裝 */
    cargo.forEach(c => {
      if (c.off === undefined && String(c.loaded ?? '').trim() !== '' && parseFloat(c.pcs) > 0)
        c.off = String(Math.max(0, parseFloat(c.pcs) - (parseFloat(c.loaded) || 0)));
    });
    _cgo = data.cgo || null;
    _off = Array.isArray(data.off) ? data.off : [];
    renderCargoRows(cargo);
    renderOffRows();
    /* 雲端是空的分配（另一台按了 CLEAR）也要蓋掉，不然會留著舊件數 */
    holdPcs = data.holdPcs || {};
    _distSig = transitSig();
    if (Object.keys(holdPcs).length) {
      document.getElementById('resultLabel').textContent = `Suggested distribution · ${curAc}`;
    }
    onBagsInput();
    updateWeightSummary();
    updateCargoLoaded();
  } catch (e) {}
}

if ('serviceWorker' in navigator) navigator.serviceWorker.register('/sw.js');
document.addEventListener('touchmove', e => { if (e.touches.length > 1) e.preventDefault(); }, { passive:false });
let _lt = 0; document.addEventListener('touchend', e => { const n = Date.now(); if (n - _lt < 300) e.preventDefault(); _lt = n; }, { passive:false });

/* 點進數字框時游標放到最後面，方便直接刪改（數字框右對齊，iOS 點下去游標常停在最前面）。
   type="number" 不能設定游標位置，所以數字框都用 type="text" + inputmode 叫出數字鍵盤 */
function caretToEnd(el) { const n = el.value.length; try { el.setSelectionRange(n, n); } catch (e) {} }
let _caretFresh = null;
document.addEventListener('focusin', e => {
  const el = e.target;
  if (!el.matches || !el.matches('input[inputmode]')) return;
  _caretFresh = el;
  setTimeout(() => caretToEnd(el), 0);
});
document.addEventListener('click', e => {
  if (e.target === _caretFresh) { caretToEnd(e.target); _caretFresh = null; }
});
document.addEventListener('focusout', () => { _caretFresh = null; });

/* ── 機型切換 ── */
/* 切換前記下艙位選擇與分配件數；切回原機型時還原（中間有改任何欄位就作廢），誤觸切來切回不用重選艙位 */
let _acUndo = null;
const HOLD_SEL_IDS = () => ['crew-hold','rush-hold','toolbox-hold','transit-hold','trash-hold',
  ...[...Array(_cargoN)].map((_, i) => `cargo${i}-hold`)];
function acSnapshot() {
  const holds = {};
  HOLD_SEL_IDS().forEach(id => { const s = document.getElementById(id); if (s) holds[id] = s.value; });
  return { ac: curAc, holds, holdPcs: { ...holdPcs } };
}
/* 手機版：機型選單收在摘要列 TYPE 裡（大按鈕在 CSS 隱藏），選了等同按上方分段鈕 */
function acMenuToggle(e) {
  e.stopPropagation();
  const m = document.getElementById('acMenu');
  m.hidden ? acMenuOpen() : acMenuClose();
}
function acMenuOpen() {
  const m = document.getElementById('acMenu');
  m.querySelectorAll('button').forEach(b => b.classList.toggle('on', b.dataset.ac === curAc));
  m.hidden = false;
  document.getElementById('sumTypeBtn').setAttribute('aria-expanded', 'true');
}
function acMenuClose() {
  document.getElementById('acMenu').hidden = true;
  document.getElementById('sumTypeBtn').setAttribute('aria-expanded', 'false');
}
function acMenuPick(ac) {
  acMenuClose();
  const btn = document.querySelector(`.seg-btn[data-ac="${ac}"]`);
  if (btn) btn.click();
}
document.addEventListener('click', e => {
  const m = document.getElementById('acMenu');
  if (!m.hidden && !e.target.closest('#acMenu, #sumTypeBtn')) acMenuClose();
});
document.addEventListener('keydown', e => { if (e.key === 'Escape') acMenuClose(); });

document.getElementById('acSwitch').addEventListener('click', e => {
  const btn = e.target.closest('.seg-btn');
  if (!btn || btn.dataset.ac === curAc) return;
  const before = acSnapshot();
  const undo = _acUndo && _acUndo.ac === btn.dataset.ac ? _acUndo : null;
  document.querySelectorAll('.seg-btn').forEach(b => b.classList.remove('active'));
  btn.classList.add('active');
  curAc = btn.dataset.ac;
  buildHoldOptions();
  _acUndo = before;
  if (undo) {
    Object.entries(undo.holds).forEach(([id, val]) => {
      const s = document.getElementById(id);
      if (s && val && [...s.options].some(o => o.value === val)) s.value = val;
    });
    holdPcs = { ...undo.holdPcs };
    _distSig = transitSig();
    if (_ldmParsed && !_ldmParsed.ac) renderLdmParse();
    onSpecialChange();
    renderResult();
    saveState();
    if (_chkActive) { const issues = chkCollect(); chkMark(issues); if (!issues.length) _chkActive = false; }
    return;
  }
  if (_ldmParsed && !_ldmParsed.ac) renderLdmParse();  // LDM 看不出機型時，手動切換後重新檢查艙位
  /* 有填出發行李就照新機型重新分配；沒填也要重畫艙位卡片（A320 4 艙、A321 5 艙），不然會停在上一個機型 */
  if (v('totalPcs')) calcDistribution();
  else renderResult();
  saveState();
  chkHoldsAfterAcChange();
});

function buildHoldOptions() {
  const holds = AC[curAc].holds;
  const cargoIds = [...Array(_cargoN)].map((_, i) => `cargo${i}-hold`);
  ['crew-hold','rush-hold','toolbox-hold','transit-hold','trash-hold', ...cargoIds].forEach(id => {
    const sel = document.getElementById(id);
    if (!sel) return;
    const cur = sel.value;
    const opts = id.startsWith('cargo') && AC[curAc].cargoHolds
      ? holds.filter(h => AC[curAc].cargoHolds.includes(h.id))
      : holds;
    sel.innerHTML = '<option value="">— Hold</option>' +
      opts.map(h => `<option value="${h.id}">${h.label}</option>`).join('');
    if (opts.find(h => h.id === cur)) sel.value = cur;
  });
  /* 卸行李的艙位：新機型沒有的艙清掉 */
  _off.forEach(o => { if (o.hold && !holds.find(h => h.id === o.hold)) o.hold = ''; });
  if (document.getElementById('offList')) renderOffRows();
}

/* ── 輔助 ── */
function esc(t) { return String(t).replace(/[&<>"]/g, c => ({ '&':'&amp;', '<':'&lt;', '>':'&gt;', '"':'&quot;' }[c])); }
function round1(n) { return Math.round(n * 10) / 10; }
function v(id)     { return parseFloat(document.getElementById(id).value) || 0; }

/* ── 卸行李（Offload）──
   從選的艙扣件數、扣實重；原本分配好的件數不重新分配。
   勾 TRANSIT = 卸的是轉機行李，轉機件數／重量也跟著扣 */
let _off = [];   // [{ hold, pcs, kg, tr }]
function offRows()  { return _off.map(o => ({ hold: o.hold || '', pcs: parseFloat(o.pcs) || 0, kg: parseFloat(o.kg) || 0, tr: !!o.tr })); }
function offSum(f)  { return offRows().filter(f).reduce((a, o) => ({ pcs: a.pcs + o.pcs, kg: round1(a.kg + o.kg) }), { pcs: 0, kg: 0 }); }
function offAll()   { return offSum(o => o.hold); }   // 沒選艙位的不算（紅框提醒選艙）
function offIn(id)  { return offSum(o => o.hold && o.hold === id); }
function offTr()    { return offSum(o => o.tr); }
/* 分配用的行李數＝報到總數（卸行李不重新分配，只從各艙扣） */
function bagPcs() { return v('totalPcs'); }
function bagKg()  { return v('totalKg'); }
function offRowHtml(i) {
  const o = _off[i];
  const opts = AC[curAc].holds.map(h => `<option value="${h.id}"${h.id === o.hold ? ' selected' : ''}>${h.label}</option>`).join('');
  return `<div class="special-item off-item">
    <div class="si-top">
      <div class="si-label"><span class="row-label">OFFLOAD ${_off.length > 1 ? i + 1 : ''}</span></div>
      <button class="off-tr${o.tr ? ' on' : ''}" type="button" onclick="setOff(${i},'tr',${!o.tr})" aria-pressed="${!!o.tr}"${offTrOk(o) ? '' : ' disabled'}>TRANSIT</button>
      <button class="cargo-del" type="button" onclick="removeOff(${i})" aria-label="Remove offload ${i + 1}">✕</button>
      <select class="si-select${!o.hold && (parseFloat(o.pcs) > 0 || parseFloat(o.kg) > 0) ? ' need-hold' : ''}" onchange="setOff(${i},'hold',this.value)"><option value="">— Hold</option>${opts}</select>
    </div>
    <div class="si-nums">
      <div class="si-field"><div class="si-field-label">PCS</div><input class="si-input" type="text" inputmode="numeric" id="off${i}-pcs" placeholder="0" value="${esc(o.pcs || '')}" oninput="setOff(${i},'pcs',this.value)"></div>
      <div class="si-field${parseFloat(o.pcs) > 0 && !(parseFloat(o.kg) > 0) ? ' invalid' : ''}"><div class="si-field-label">KG</div><input class="si-input" type="text" inputmode="decimal" id="off${i}-kg" placeholder="0" value="${esc(o.kg || '')}" oninput="setOff(${i},'kg',this.value)"></div>
    </div>
  </div>`;
}
function renderOffRows() {
  document.getElementById('offList').innerHTML = _off.map((_, i) => offRowHtml(i)).join('');
  const a = offAll();
  document.getElementById('offSum').textContent = a.pcs || a.kg ? `−${a.pcs} PCS / −${a.kg} KG` : '';
}
/* TRANSIT 只有在「有填轉機艙位與件數」且這列艙位是轉機艙（或還沒選艙，按了自動帶轉機艙）才能按 */
function offTrOk(o) {
  const th = document.getElementById('transit-hold').value;
  return !!th && v('transit-pcs') > 0 && (!o.hold || o.hold === th);
}
/* 轉機艙位／件數或這列艙位改了：不符合的取消 TRANSIT、按鈕變灰（不重畫整列，避免打斷數字鍵盤） */
function offTrSync() {
  const btns = document.querySelectorAll('#offList .off-tr');
  _off.forEach((o, i) => {
    const ok = offTrOk(o);
    if (!ok && o.tr) o.tr = false;
    const b = btns[i];
    if (b) { b.disabled = !ok; b.classList.toggle('on', !!o.tr); b.setAttribute('aria-pressed', String(!!o.tr));
      b.setAttribute('onclick', `setOff(${i},'tr',${!o.tr})`); }
  });
}
function addOff()      { _off.push({ hold: '', pcs: '', kg: '' }); renderOffRows(); onSpecialChange(); }
function removeOff(i)  { _off.splice(i, 1); renderOffRows(); onSpecialChange(); }
function setOff(i, k, val) {
  _off[i][k] = val;
  /* 勾轉機：艙位沒選時自動帶轉機艙 */
  if (k === 'tr' && val && !_off[i].hold) _off[i].hold = document.getElementById('transit-hold').value;
  if (k === 'hold' && !offTrOk(_off[i])) _off[i].tr = false;   // 換到沒有轉機行李的艙
  if (k === 'hold' || k === 'tr') renderOffRows();
  else {   // 打字中不重畫整列（會失去游標），只更新 KG 紅框與合計
    const row = document.querySelectorAll('#offList .off-item')[i];
    const o = _off[i];
    if (row) {
      row.querySelectorAll('.si-field')[1].classList.toggle('invalid', parseFloat(o.pcs) > 0 && !(parseFloat(o.kg) > 0));
      row.querySelector('select').classList.toggle('need-hold', !o.hold && (parseFloat(o.pcs) > 0 || parseFloat(o.kg) > 0));
    }
    const a = offAll();
    document.getElementById('offSum').textContent = a.pcs || a.kg ? `−${a.pcs} PCS / −${a.kg} KG` : '';
  }
  onSpecialChange();
}

function avgWeight() {
  const pcs = bagPcs(), kg = bagKg();
  return pcs ? round1(kg / pcs) : null;
}

/* ── 特殊項目讀取 ── */
function getSpecials() {
  return {
    crew:    { hold: document.getElementById('crew-hold').value,    pcs: v('crew-pcs'),    kg: v('crew-kg')    },
    rush:    { hold: document.getElementById('rush-hold').value,    pcs: v('rush-pcs'),    kg: v('rush-kg')    },
    toolbox: { hold: document.getElementById('toolbox-hold').value, pcs: v('toolbox-pcs'), kg: v('toolbox-kg') },
    transit: { hold: document.getElementById('transit-hold').value, pcs: v('transit-pcs'), kg: v('transit-kg') },
    trash:   { hold: document.getElementById('trash-hold').value,   pcs: v('trash-pcs'),   kg: v('trash-kg')   },
    cargo:   cargoItems(),
  };
}

/* ── 貨物：可分批填多種貨，依序編號 Cargo 1、2、3…，每筆各自選艙位、件數、重量 ── */
let _cargoN = 1;
function gv(id) { const el = document.getElementById(id); return el ? el.value : ''; }
function readCargoVals() {
  return [...Array(_cargoN)].map((_, i) => ({
    hold: gv(`cargo${i}-hold`),
    pcs: gv(`cargo${i}-pcs`), kg: gv(`cargo${i}-kg`), off: gv(`cargo${i}-off`),
  }));
}
function cargoRowHtml(i) {
  const num = (key, label, mode, ph, handler) =>
    `<div class="si-field"><div class="si-field-label">${label}</div><input class="si-input${key !== 'off' ? ' cargo-num' : ''}" type="text" inputmode="${mode}" id="cargo${i}-${key}" placeholder="${ph}" oninput="${handler}"></div>`;
  return `<div class="special-item cargo-item">
    <div class="si-top">
      <div class="si-label"><span class="row-label">${_cargoN > 1 ? 'CARGO ' + (i + 1) : 'CARGO'}</span>${i === 0 ? '<span class="cgo-badge" id="cgoBadge" hidden></span>' : ''}</div>
      ${_cargoN > 1 ? `<button class="cargo-del" type="button" onclick="removeCargo(${i})" aria-label="Remove cargo ${i + 1}">✕</button>` : ''}
      <select class="si-select" id="cargo${i}-hold" onchange="onSpecialChange()"><option value="">— Hold</option></select>
    </div>
    <div class="si-nums">
      ${num('pcs', 'PCS', 'numeric', '0', 'onSpecialChange()')}
      ${num('kg', 'KG', 'decimal', '0', 'onSpecialChange()')}
    </div>
    <div class="si-nums cargo-loaded-row">
      ${num('off', 'OFFLOAD PCS', 'numeric', '0', 'onCargoLoaded()')}
    </div>
    <div class="cargo-loaded-hint" id="cargo${i}-hint" hidden></div>
  </div>`;
}
/* 重畫貨物列並填回數值；vals 是 readCargoVals() 格式的陣列 */
function renderCargoRows(vals) {
  _cargoN = Math.max(1, vals.length);
  document.getElementById('cargoList').innerHTML = [...Array(_cargoN)].map((_, i) => cargoRowHtml(i)).join('');
  buildHoldOptions();
  vals.forEach((c, i) => {
    ['pcs','kg','off'].forEach(k => { document.getElementById(`cargo${i}-${k}`).value = c[k] ?? ''; });
    const sel = document.getElementById(`cargo${i}-hold`);
    sel.value = c.hold || '';
    if (sel.value !== (c.hold || '')) sel.value = '';
  });
  applyCgo();
  updateCargoLoaded();
  holdMarks();
}
/* 特殊項目與貨物一定要選艙位：有填件數或重量但沒選 Hold，Hold 即時亮紅框（不等 COMPUTE） */
function holdMarks() {
  const keys = ['crew','rush','toolbox','transit','trash', ...[...Array(_cargoN)].map((_, i) => `cargo${i}`)];
  keys.forEach(k => {
    const sel = document.getElementById(`${k}-hold`);
    if (sel) sel.classList.toggle('need-hold', !sel.value && (v(`${k}-pcs`) > 0 || v(`${k}-kg`) > 0));
  });
}
['input','change'].forEach(t => document.addEventListener(t, holdMarks));
function addCargo() {
  renderCargoRows([...readCargoVals(), {}]);
  saveState();
}
function removeCargo(i) {
  const vals = readCargoVals();
  vals.splice(i, 1);
  renderCargoRows(vals.length ? vals : [{}]);
  onSpecialChange();
}

/* 單筆貨物只裝一部分：已裝／未裝件數與重量（每件重 = 貨物 KG ÷ PCS）。
   輸入的是「拉掉幾件」，已裝 = 件數 − 拉掉。回傳 null = 沒填或 0（全裝）；err = 輸入有誤 */
function cargoLoaded(i) {
  const raw = gv(`cargo${i}-off`).trim();
  const offPcs = parseFloat(raw) || 0;
  if (raw === '' || offPcs === 0) return null;
  const pcs = v(`cargo${i}-pcs`), kg = v(`cargo${i}-kg`);
  if (!pcs || !kg) return { err: 'Enter cargo PCS and KG first' };
  if (offPcs > pcs) return { err: `Offload ${offPcs} PCS exceeds cargo ${pcs} PCS` };
  const offKg = offPcs === pcs ? kg : Math.round(offPcs * kg / pcs);   // 拉掉的重量取整數，已裝 = 總重 − 拉掉
  return { pcs, kg, loaded: round1(pcs - offPcs), loadedKg: round1(kg - offKg), offPcs, offKg };
}
/* 每筆貨物：name 顯示用名稱；kg 是實際裝上機的重量（只裝一部分時為已裝重量），allKg 是填的總重 */
function cargoItems() {
  return [...Array(_cargoN)].map((_, i) => {
    const cl = cargoLoaded(i);
    const partial = !!(cl && !cl.err);
    const allKg = v(`cargo${i}-kg`);
    return {
      i, cl: partial ? cl : null,
      name: _cargoN > 1 ? `Cargo ${i + 1}` : 'Cargo',
      hold: gv(`cargo${i}-hold`), pcs: v(`cargo${i}-pcs`), allKg,
      kg: partial ? cl.loadedKg : allKg,
    };
  });
}
function updateCargoLoaded() {
  for (let i = 0; i < _cargoN; i++) {
    const hint = document.getElementById(`cargo${i}-hint`);
    const c    = cargoLoaded(i);
    hint.classList.remove('err');
    hint.hidden = !c;
    if (!c) continue;
    if (c.err) { hint.classList.add('err'); hint.textContent = c.err; continue; }
    hint.innerHTML = `<span class="cl-on">LOADED <b>${c.loaded}</b> PCS · <b>${c.loadedKg}</b> KG</span>`
                   + `<span class="cl-off">OFFLOAD <b>${c.offPcs}</b> PCS · <b>${c.offKg}</b> KG</span>`
                   + `<span class="cl-avg">${c.kg} ÷ ${c.pcs} = ${round1(c.kg / c.pcs)} KG/PCS</span>`;
  }
}
function onCargoLoaded() {
  updateCargoLoaded();
  updateWeightSummary();
  renderResult();
  saveState();
}

/* ── 總重合計 ── */
function updateWeightSummary() {
  const sp     = getSpecials();
  const off    = offAll();
  const bagsKg = round1(Math.max(0, v('totalKg') - off.kg));   // 扣掉卸下的行李
  /* 貨物只裝一部分時，總重改算已裝的重量 */
  const cargoKg = sp.cargo.reduce((sum, c) => sum + c.kg, 0);
  const extraKg = sp.crew.kg + sp.rush.kg + sp.toolbox.kg + sp.trash.kg + cargoKg; // 轉機不加（已含在出發行李）
  const total   = round1(bagsKg + extraKg);
  const hasAny  = bagsKg > 0 || extraKg > 0;

  if (!hasAny) { document.getElementById('weightSummary').style.display = 'none'; return; }

  document.getElementById('ws-bags').textContent  = bagsKg ? bagsKg + ' KG' : '—';
  document.getElementById('ws-off-row').style.display = off.pcs || off.kg ? '' : 'none';
  document.getElementById('ws-off-label').textContent = `Offload ${off.pcs} PCS (already deducted)`;
  document.getElementById('ws-off').textContent = `−${off.kg} KG`;
  document.getElementById('ws-total').textContent = total + ' KG';

  const showRow = (rowId, valId, kg) => {
    const show = kg > 0;
    document.getElementById(rowId).style.display = show ? '' : 'none';
    if (show) document.getElementById(valId).textContent = kg + ' KG';
  };
  showRow('ws-crew-row',    'ws-crew',    sp.crew.kg);
  showRow('ws-rush-row',    'ws-rush',    sp.rush.kg);
  showRow('ws-toolbox-row', 'ws-toolbox', sp.toolbox.kg);
  showRow('ws-trash-row',   'ws-trash',   sp.trash.kg);
  /* 每筆貨物一列；只裝一部分時另列一列刪除線的未裝重量 */
  document.getElementById('ws-cargo-rows').innerHTML = sp.cargo.filter(c => c.allKg > 0).map(c =>
    `<div class="ws-row cargo"><span class="ws-label">${esc(c.name)}${c.cl ? ` loaded ${c.cl.loaded} / ${c.cl.pcs} PCS` : c.pcs > 0 ? ` ${c.pcs} PCS` : ''}</span><span class="ws-val">${c.kg} KG</span></div>`
    + (c.cl && c.cl.offPcs > 0 ? `<div class="ws-row cargo-off"><span class="ws-label">${esc(c.name)} offload ${c.cl.offPcs} PCS</span><span class="ws-val">${c.cl.offKg} KG</span></div>` : '')
  ).join('');
  document.getElementById('weightSummary').style.display = '';
}

function onBagsInput() {
  const avg = avgWeight();
  document.getElementById('avgHint').innerHTML = avg != null
    ? `Avg per piece: <b>${avg} KG</b> (incl. transit)` : 'Enter total pieces and weight';
  updateWeightSummary();
  renderResult();
  saveState();
}

/* 有貨的艙（任一筆貨物有填件數或重量）：不分配行李 */
function cargoBlockedHolds() {
  return [...new Set(cargoItems().filter(c => c.hold && (c.pcs > 0 || c.allKg > 0)).map(c => c.hold))].sort();
}

/* 只有轉機艙位／件數、有貨的艙會改變分配；其他特殊項目只影響重量，不重算才保留手動改過的件數 */
function transitSig() {
  return document.getElementById('transit-hold').value + '|' + v('transit-pcs') + '|' + cargoBlockedHolds().join(',');
}

function onSpecialChange() {
  offTrSync();   // 轉機艙位／件數改了，TRANSIT 按鈕跟著更新
  if (Object.keys(holdPcs).length && transitSig() !== _distSig) calcDistribution();
  holdMarks();   // LDM 一鍵套用是程式填值、不會觸發 input 事件
  updateWeightSummary();
  updateCargoLoaded();
  renderResult();
  saveState();
}

/* ── 計算分配 ── */
function calcDistribution() {
  const totalPcs = bagPcs();
  if (!totalPcs) return;

  const sp      = getSpecials();
  const holds   = AC[curAc].holds;
  holdPcs       = {};
  _distSig      = transitSig();

  // 1. 轉機行李先固定放好（位置不動）
  if (sp.transit.hold && sp.transit.pcs > 0) {
    holdPcs[sp.transit.hold] = sp.transit.pcs;
  }

  // 2. 剩下的出發行李依優先順序填（不含 nodist，排除已被轉機固定的件數）
  // 轉機件數已含在 totalPcs 內，只有在艙位+件數都填好時才從 remaining 扣除
  const transitFixed = sp.transit.hold && sp.transit.pcs > 0 ? sp.transit.pcs : 0;
  let remaining = Math.max(0, totalPcs - transitFixed);  // 轉機比總件數多時不能分配負數，差額由 banner 顯示
  const fillOrder = AC[curAc].fillOrder;
  const cargoHolds = cargoBlockedHolds();
  const fillHolds = (fillOrder
    ? fillOrder.map(id => holds.find(h => h.id === id))
    : holds.filter(h => !h.nodist)
  ).filter(h => !cargoHolds.includes(h.id));   // 有貨的艙不裝行李
  /* 第一輪先裝到建議件數（softPcs，沒設就是上限），全部艙都裝滿還有剩，第二輪才補到上限 maxPcs */
  const passes = [h => h.softPcs ?? h.maxPcs, h => h.maxPcs];
  for (const cap of passes) {
    if (remaining <= 0 && cap !== passes[0]) break;
    for (const h of fillHolds) {
      const alreadyFilled = holdPcs[h.id] || 0;
      const available     = cap(h) - alreadyFilled;
      if (available <= 0) continue;
      const fill = Math.min(remaining, available);
      holdPcs[h.id] = alreadyFilled + fill;
      remaining -= fill;
      if (remaining <= 0) break;
    }
  }

  document.getElementById('resultLabel').textContent = `Suggested distribution · ${curAc}`;
  renderResult();
  saveState();
}

/* ── 渲染結果 ── */
function renderResult() {
  const avg      = avgWeight() || 0;
  const totalPcs = bagPcs();
  const assigned = Object.values(holdPcs).reduce((a, b) => a + b, 0);
  const remain   = totalPcs - assigned;
  const sp       = getSpecials();   // 貨物 kg 已是實際裝上機的重量（只裝一部分時為已裝重量）

  /* banner */
  const banner = document.getElementById('remainBanner');
  const val    = document.getElementById('remainVal');
  /* 還沒填出發行李總件數：不算剩餘件數（避免空白時顯示綠色 0 ✓、清掉總件數後顯示負數） */
  const st = !totalPcs ? '' : remain === 0 ? ' ok' : ' warn';
  val.textContent  = !totalPcs ? '—' : remain === 0 ? '0 PCS ✓' : remain > 0 ? `+${remain} PCS` : `${remain} PCS`;
  banner.className = 'remain-banner' + st;
  val.className    = 'remain-val'    + st;

  const list = document.getElementById('holdList');
  list.innerHTML = '';
  _lirHold = {};

  /* 件數全部分配完時，件數最少的有行李艙（非 nodist）用總重減法算，吸收四捨五入誤差；
     還有未分配件數時一律件數 × 平均重，避免把沒分配的重量算進最後一艙 */
  const totalKg     = bagKg();
  /* 轉機行李單獨放一艙（該艙件數剛好等於轉機件數，沒混一般行李）：那艙行李重量用轉機實重，
     其他艙改用扣掉轉機後的出發行李平均重；有混到一般行李就照原本平均重算 */
  const tHold        = sp.transit.hold;
  const transitAlone = !!(tHold && sp.transit.pcs > 0 && sp.transit.kg > 0 && (holdPcs[tHold] || 0) === sp.transit.pcs);
  const restPcs      = totalPcs - sp.transit.pcs;
  const bagAvg       = transitAlone && restPcs > 0 && avg ? round1((totalKg - sp.transit.kg) / restPcs) : avg;
  const activeHolds = AC[curAc].holds.filter(h => !h.nodist && (holdPcs[h.id] || 0) > 0 && !(transitAlone && h.id === tHold));
  /* 件數多的艙先用件數 × 平均重，最後剩下件數最少的那艙用減法（同件數取艙位順序較後的） */
  const lastHold    = remain === 0 && activeHolds.length
    ? activeHolds.reduce((min, h) => holdPcs[h.id] <= holdPcs[min.id] ? h : min)
    : null;
  let   usedKg      = 0;   // 前面各艙已算出的重量加總

  /* 先算非最後一艙的重量，記錄加總 */
  const holdKg = {};
  AC[curAc].holds.forEach(h => {
    const pcs = holdPcs[h.id] || 0;
    if (!pcs) { holdKg[h.id] = 0; return; }
    if (lastHold && h.id === lastHold.id) return; // 最後一艙稍後算
    if (transitAlone && h.id === tHold) { holdKg[h.id] = sp.transit.kg; usedKg += sp.transit.kg; return; }
    const kg = bagAvg ? Math.round(pcs * bagAvg) : 0;
    holdKg[h.id] = kg;
    usedKg += kg;
  });
  /* 最後一艙 = 總重 − 前面加總 */
  if (lastHold) holdKg[lastHold.id] = avg ? Math.max(0, totalKg - usedKg) : 0;

  AC[curAc].holds.forEach((h, i) => {
    const pcs     = holdPcs[h.id] || 0;          // 卸之前裝的件數
    const off     = offIn(h.id);                  // 從這艙卸下的
    const netPcs  = Math.max(0, pcs - off.pcs);
    const kg      = holdKg[h.id] ?? 0;
    const netKg   = Math.max(0, round1(kg - off.kg));
    /* 該艙特殊項目（轉機已含在行李件數內，不另外加） */
    const holdCargo = sp.cargo.filter(c => c.hold === h.id);
    const spItems = [
      { label:'Crew',    s: sp.crew    },
      { label:'Rush',    s: sp.rush    },
      { label:'Toolbox', s: sp.toolbox },
      { label:'Garbage', s: sp.trash   },
      ...holdCargo.map(c => ({ label: c.name, s: c, cargo: true })),
    ].filter(x => x.s.hold === h.id && x.s.kg > 0);
    const spKg    = round1(spItems.reduce((sum, x) => sum + x.s.kg, 0));
    const holdTotal = round1(netKg + spKg);
    const hasTransit = sp.transit.hold === h.id && sp.transit.pcs > 0;
    _lirHold[h.id] = {
      kg: holdTotal, bags: netPcs,
      crew: sp.crew.hold === h.id ? sp.crew.pcs : 0,
      rush: sp.rush.hold === h.id && (sp.rush.pcs > 0 || sp.rush.kg > 0) ? sp.rush.pcs : null,   // null = 這艙沒有 Rush bag
      trash: sp.trash.hold === h.id && (sp.trash.pcs > 0 || sp.trash.kg > 0) ? sp.trash.pcs : null,   // null = 這艙沒有垃圾
      toolbox: sp.toolbox.hold === h.id && (sp.toolbox.pcs > 0 || sp.toolbox.kg > 0),
      cargo: holdCargo.reduce((n, c) => n + (c.cl ? c.cl.loaded : c.pcs), 0),
    };

    /* 特殊項目 tags */
    const tagItems = [
      sp.crew.hold    === h.id && (sp.crew.pcs    > 0 || sp.crew.kg    > 0) ? `<span class="extra-tag">Crew ${sp.crew.pcs||'—'} pcs / ${sp.crew.kg||'—'} KG</span>` : '',
      sp.rush.hold    === h.id && (sp.rush.pcs    > 0 || sp.rush.kg    > 0) ? `<span class="extra-tag">Rush ${sp.rush.pcs||'—'} pcs / ${sp.rush.kg||'—'} KG</span>` : '',
      sp.toolbox.hold === h.id && (sp.toolbox.pcs > 0 || sp.toolbox.kg > 0) ? `<span class="extra-tag">Toolbox ${sp.toolbox.pcs||'—'} pcs / ${sp.toolbox.kg||'—'} KG</span>` : '',
      off.pcs || off.kg ? `<span class="extra-tag off">Offload −${off.pcs} pcs / −${off.kg} KG${off.pcs > pcs ? ' · more than loaded' : ''}</span>` : '',
      hasTransit ? (() => { const t = offTr(); const tp = Math.max(0, sp.transit.pcs - t.pcs), tk = Math.max(0, round1(sp.transit.kg - t.kg));
        return `<span class="extra-tag transit">Transit ${tp} pcs${sp.transit.kg ? ' / '+tk+' KG' : ''} (fixed)${t.pcs ? ` · offload −${t.pcs}` : ''}</span>`; })() : '',
      sp.trash.hold === h.id ? `<span class="extra-tag">Garbage${sp.trash.pcs > 0 ? ' '+sp.trash.pcs+' pcs' : ''}${sp.trash.kg ? ' / '+sp.trash.kg+' KG' : ''}</span>` : '',
      ...holdCargo.filter(c => c.allKg > 0).map(c => `<span class="extra-tag cargo">${esc(c.name)} ${c.cl ? `loaded ${c.cl.loaded} / ${c.cl.pcs} PCS · ${c.cl.loadedKg} KG` : `${c.pcs > 0 ? c.pcs + ' PCS · ' : ''}${c.allKg} KG`}</span>`),
    ].filter(Boolean).join('');

    /* 超過艙位件數／重量上限不標紅，照常顯示（上限只用在自動分配） */
    const inputCls = h.badge === 'aft' || h.badge === 'bulk' ? 'aft' : '';
    const barCls   = h.badge === 'aft' || h.badge === 'bulk' ? 'bar-aft' : 'bar-fwd';

    const card = document.createElement('div');
    card.className = 'hold-card' + (hasTransit ? ' fixed-transit' : '');
    card.style.animationDelay = (i * 0.05) + 's';
    card.innerHTML = `
      <div class="hold-top">
        <div class="hold-badge ${h.badge}">${h.label}</div>
        <div class="hold-tag">${h.tag}</div>
        <div class="hold-max"></div>
      </div>
      <div class="hold-body">
        <div class="hold-input-wrap">
          <div class="hold-input-label">PCS</div>
          <input class="hold-input ${inputCls}" type="text" inputmode="numeric"
            value="${netPcs || ''}" placeholder="0" data-hold="${h.id}"
            onchange="onHoldInput(this)">
        </div>
        ${(()=>{
          const hasBags = pcs && avg;
          if (!hasBags && !spKg) return '<div class="hold-calc"></div>';
          /* 總式：行李 + 各特殊項目 */
          const terms = [hasBags ? netKg : null, ...spItems.map(x => x.s.kg)].filter(t => t != null);
          const sumLine = terms.length > 1 ? `<div class="hold-calc-sub">= ${terms.join(' + ')}</div>` : '';
          /* 明細：行李怎麼算、每項特殊項目各多少 */
          const bagLine = hasBags
            ? (transitAlone && h.id === tHold
                ? `Transit actual ${kg}`
                : lastHold && h.id === lastHold.id
                  ? `Bags ${totalKg}−${usedKg} = ${kg}`
                  : `Bags ${pcs}×${bagAvg} = ${kg}`)
            : '';
          const spLines = spItems.map(x => x.cargo ? `<span class="cargo-line">${esc(x.label)} ${x.s.cl ? `loaded ${x.s.cl.loaded} PCS = ${x.s.kg}` : x.s.pcs > 0 ? `${x.s.pcs} PCS = ${x.s.kg}` : x.s.kg}</span>` : `${x.label} ${x.s.kg}`);
          const offLine = hasBags && (off.pcs || off.kg) ? `<span class="off-line">Offload −${off.pcs} pcs −${off.kg} = ${netKg}</span>` : '';
          const detail = [bagLine, offLine, ...spLines].filter(Boolean).join('<br>');
          return `<div class="hold-calc">
            <div class="hold-calc-kg">${holdTotal} KG</div>
            ${sumLine}
            <div class="hold-calc-special">${detail}</div>
          </div>`;
        })()}
      </div>
      ${tagItems ? `<div class="hold-extras">${tagItems}</div>` : ''}
    `;
    list.appendChild(card);
  });
}

function onHoldInput(el) {
  const holdId = el.dataset.hold;
  holdPcs[holdId] = (parseFloat(el.value) || 0) + offIn(holdId).pcs;   // 畫面是卸完的件數，內部存卸之前的
  const h = AC[curAc].holds.find(x => x.id === holdId);
  el.className = 'hold-input ' + (h && (h.badge === 'aft' || h.badge === 'bulk') ? 'aft' : '');
  renderResult();
  saveState();
}

/* ── 清除（雙確認）── */
let _clearPending = false, _clearTimer = null;
function clearAll() {
  if (!_clearPending) {
    _clearPending = true;
    const btn = document.getElementById('clearBtn');
    btn.textContent = 'Confirm?';
    btn.style.background = 'rgba(255,59,48,0.15)';
    btn.style.color = '#ff3b30';
    _clearTimer = setTimeout(() => {
      _clearPending = false;
      btn.textContent = 'CLEAR';
      btn.style.background = '';
      btn.style.color = '';
    }, 3000);
    return;
  }
  clearTimeout(_clearTimer);
  _clearPending = false;
  resetForm();
  localStorage.removeItem(STORE_KEY);
  /* 雲端也清空，留下標記讓其他裝置知道要跟著清，避免重新整理又被拉回舊資料 */
  clearTimeout(_syncDebounce);
  pushState({ cleared: true });

  const btn = document.getElementById('clearBtn');
  btn.textContent = 'CLEAR';
  btn.style.background = '';
  btn.style.color = '';
}

function resetForm() {
  /* 清除所有欄位 */
  ['crew-hold','crew-pcs','crew-kg','rush-hold','rush-pcs','rush-kg','toolbox-hold','toolbox-pcs','toolbox-kg',
   'transit-hold','transit-pcs','transit-kg','trash-hold','trash-pcs','trash-kg',
   'totalPcs','totalKg'].forEach(id => {
    const el = document.getElementById(id);
    if (el) el.value = '';
  });
  holdPcs = {};
  _acUndo = null;
  _cgo = null;
  _off = [];
  renderOffRows();
  renderCargoRows([{}]);
  document.getElementById('avgHint').textContent = 'Enter total pieces and weight';
  document.getElementById('weightSummary').style.display = 'none';
  clearTimeout(_syncDebounce);
  renderResult();
  _chkActive = false;
  chkClearMarks();
}

/* ── 圖片 Modal ── */
let _slCount = 0, _slY = 0;
/* 逐一設定/清除屬性：瀏覽器會把 cssText 改寫成 "position: fixed;" 這種格式，用 regex 清會比對不到 */
const _SL_PROPS = ['position','top','left','right','width'];
function lockScroll()   { if(_slCount++>0)return; _slY=window.scrollY; Object.assign(document.body.style,{position:'fixed',top:`-${_slY}px`,left:'0',right:'0',width:'100%'}); }
function unlockScroll() { if(_slCount<=0)return; if(--_slCount>0)return; _SL_PROPS.forEach(p => document.body.style.removeProperty(p)); window.scrollTo(0,_slY); }
function openImgModal(url, title) {
  lockScroll();
  document.getElementById('imgModalImg').src = url;
  document.getElementById('imgModalTitle').textContent = title || '';
  document.getElementById('imgModalOverlay').classList.add('open');
  zoomReset();  // 要在 open 之後：display:none 時外框量不到大小
}
function closeImgModal() {
  document.getElementById('imgModalOverlay').classList.remove('open');
  unlockScroll();
}

/* ── 圖片縮放拖曳：雙指／滾輪縮放、放大後拖曳、點兩下放大或還原 ──
   手勢掛在外框不掛在圖片上，手指離開圖片範圍也不會斷；座標以外框中心為原點 */
const ZOOM_MAX = 6, ZOOM_TAP = 2.5, ZOOM_TAP_MS = 300, ZOOM_TAP_MOVE = 10;
const _zoomBox = document.getElementById('imgModalBody');
const _zoomImg = document.getElementById('imgModalImg');
const _zoomPts = new Map();
let _zoom = { s:1, x:0, y:0 }, _zoomPinch = null, _zoomMoved = 0, _zoomLastTap = 0;

function zoomApply() {
  const b = _zoomBox.getBoundingClientRect();
  const nw = _zoomImg.naturalWidth || b.width, nh = _zoomImg.naturalHeight || b.height;
  const fit = Math.min(b.width / nw, b.height / nh);  // object-fit:contain 實際顯示大小
  const limX = Math.max(0, (nw * fit * _zoom.s - b.width) / 2);
  const limY = Math.max(0, (nh * fit * _zoom.s - b.height) / 2);
  _zoom.x = Math.min(limX, Math.max(-limX, _zoom.x));
  _zoom.y = Math.min(limY, Math.max(-limY, _zoom.y));
  _zoomImg.style.transform = `translate(${_zoom.x}px, ${_zoom.y}px) scale(${_zoom.s})`;
  _zoomBox.classList.toggle('zoomed', _zoom.s > 1);
}
function zoomReset() { _zoom = { s:1, x:0, y:0 }; _zoomPts.clear(); _zoomPinch = null; _zoomLastTap = 0; zoomApply(); }
/* 以螢幕座標 (cx, cy) 為中心縮放，手指下的內容留在原位 */
function zoomTo(s, cx, cy) {
  const b = _zoomBox.getBoundingClientRect();
  const px = cx - b.left - b.width / 2, py = cy - b.top - b.height / 2;
  s = Math.min(ZOOM_MAX, Math.max(1, s));
  const k = s / _zoom.s;
  _zoom.x = px - (px - _zoom.x) * k;
  _zoom.y = py - (py - _zoom.y) * k;
  _zoom.s = s;
  zoomApply();
}
function zoomPinchState() {
  const [a, b] = [..._zoomPts.values()];
  return { d:Math.hypot(a.x - b.x, a.y - b.y) || 1, x:(a.x + b.x) / 2, y:(a.y + b.y) / 2 };
}
_zoomBox.addEventListener('pointerdown', e => {
  _zoomBox.setPointerCapture(e.pointerId);
  _zoomPts.set(e.pointerId, { x:e.clientX, y:e.clientY });
  _zoomMoved = 0;
  if (_zoomPts.size === 2) _zoomPinch = zoomPinchState();
});
_zoomBox.addEventListener('pointermove', e => {
  const p = _zoomPts.get(e.pointerId);
  if (!p) return;
  const dx = e.clientX - p.x, dy = e.clientY - p.y;
  p.x = e.clientX; p.y = e.clientY;
  _zoomMoved += Math.hypot(dx, dy);
  if (_zoomPts.size >= 2 && _zoomPinch) {
    const n = zoomPinchState();
    _zoom.x += n.x - _zoomPinch.x;
    _zoom.y += n.y - _zoomPinch.y;
    zoomTo(_zoom.s * n.d / _zoomPinch.d, n.x, n.y);
    _zoomPinch = n;
  } else if (_zoomPts.size === 1 && _zoom.s > 1) {
    _zoom.x += dx; _zoom.y += dy;
    zoomApply();
  }
});
function zoomPointerEnd(e) {
  if (!_zoomPts.delete(e.pointerId)) return;
  if (_zoomPts.size < 2) _zoomPinch = null;
  if (e.type !== 'pointerup' || _zoomPts.size || _zoomMoved > ZOOM_TAP_MOVE) return;
  const now = Date.now();
  if (now - _zoomLastTap < ZOOM_TAP_MS) {
    zoomTo(_zoom.s > 1 ? 1 : ZOOM_TAP, e.clientX, e.clientY);
    _zoomLastTap = 0;
  } else _zoomLastTap = now;
}
_zoomBox.addEventListener('pointerup', zoomPointerEnd);
_zoomBox.addEventListener('pointercancel', zoomPointerEnd);
_zoomBox.addEventListener('wheel', e => {
  e.preventDefault();
  zoomTo(_zoom.s * Math.exp(-e.deltaY * 0.002), e.clientX, e.clientY);
}, { passive:false });
_zoomImg.addEventListener('load', zoomApply);

/* ── 落地 LDM ── */
let _ldmDate = '';  // 空字串 = 今天
let _ldmDetailSeq = 0;      // 快速切換航班時，丟掉舊的附件回應
let _ldmActiveId = '';      // 背景刷新清單後，把選中的航班標回去
let _ldmLoadedAt = 0;
let _ldmLoadedDate = '';
const LDM_REFRESH_MS = 5 * 60 * 1000;

/* 日期一律用台灣時間（跟後端 _asiaair_today 一致），不用 toISOString 的 UTC 日期 */
function ldmShiftDate(dateStr, days) {
  const [y, m, d] = dateStr.split('-').map(Number);
  return new Date(Date.UTC(y, m - 1, d + days)).toISOString().slice(0, 10);
}
function ldmDateStr(offset = 0) {
  const today = new Date().toLocaleDateString('sv-SE', { timeZone: 'Asia/Taipei' });
  return ldmShiftDate(today, offset);
}
function ldmOffsetFromToday() {
  if (!_ldmDate) return 0;
  const today = ldmDateStr(0);
  const diff  = (new Date(_ldmDate) - new Date(today)) / 86400000;
  return Math.round(diff);
}
/* 2026-10-23 → 23OCT2026（航空常用格式） */
function ldmFormatDate(dateStr) {
  const [y, m, d] = dateStr.split('-');
  return d + ['JAN','FEB','MAR','APR','MAY','JUN','JUL','AUG','SEP','OCT','NOV','DEC'][+m - 1] + y;
}
function updateLdmDateLabel() {
  const offset = ldmOffsetFromToday();
  document.getElementById('ldmDateLabel').textContent = ldmFormatDate(_ldmDate || ldmDateStr(0));
  document.getElementById('ldmNextBtn').disabled = offset >= 1;
}
function ldmPrevDay() {
  _ldmDate  = ldmShiftDate(_ldmDate || ldmDateStr(0), -1);
  closeLdm();
  loadLdmFlights();
}
function ldmNextDay() {
  const next = ldmShiftDate(_ldmDate || ldmDateStr(0), 1);
  if (next > ldmDateStr(1)) return;   // 最多看到明天
  _ldmDate = next;
  closeLdm();
  loadLdmFlights();
}

async function loadLdmFlights(silent) {
  updateLdmDateLabel();
  if (!silent) document.getElementById('ldmFlightList').innerHTML = '<div class="ldm-loading"><i class="bi bi-arrow-clockwise ldm-spin"></i> Loading flights…</div>';
  _ldmLoadedAt = Date.now();
  _ldmLoadedDate = ldmDateStr(0);
  try {
    const url  = _ldmDate ? `/api/loadsheet/flights?date=${_ldmDate}` : '/api/loadsheet/flights';
    const res  = await fetch(url);
    const data = await res.json();
    if (!res.ok) throw new Error(data.error || 'Failed to load flights');
    const newDate = data.date || ldmDateStr(0);
    /* 換日期：同班號不同天，上一個日期的 FR24 狀態不能沿用（FR24 抓失敗時會一直掛著別天的落地時間） */
    if (newDate !== _ldmFlightsDate) { _ldmEta = {}; _ldmEtaAt = 0; }
    _ldmFlights = data.flights || [];
    _ldmFlightsDate = newDate;
    renderLdmFlights(_ldmFlights);
    loadLdmEta();
  } catch(e) {
    /* 背景刷新失敗就留著原本的清單；抓不到不能顯示成「沒有航班」 */
    if (!silent) document.getElementById('ldmFlightList').innerHTML = '<div class="ldm-no-flights">Failed to load flights — Notion may be down. Reopen to retry.</div>';
  }
}

/* 主畫面 App 從背景切回來不會重載：跨日或放久了就刷新清單 */
document.addEventListener('visibilitychange', () => {
  if (document.hidden) return;
  if (ldmDateStr(0) !== _ldmLoadedDate || Date.now() - _ldmLoadedAt > LDM_REFRESH_MS) loadLdmFlights(true);
});

function renderLdmFlights(flights) {
  const el = document.getElementById('ldmFlightList');
  if (!flights.length) {
    el.innerHTML = '<div class="ldm-no-flights">No arrivals for this date</div>';
    return;
  }
  el.innerHTML = flights.map(f => {
    const prefix = f.flight.slice(0,2).toLowerCase();
    const codeCls = ['fd','ak','z2'].includes(prefix) ? prefix : '';
    const sub = [f.origin ? f.origin+'→TPE' : '', f.sta ? 'ARR '+f.sta : '', f.reg ? escHtml(f.reg) : ''].filter(Boolean).join(' · ');
    return `<div class="ldm-flight-item${f.notion_id === _ldmActiveId ? ' active' : ''}" data-notion="${f.notion_id}" data-flight="${f.flight}" data-cgo="${f.cgo || ''}" onclick="selectLdmFlight(this)">
      <div class="ldm-fl-code ${codeCls}">${f.flight.slice(0,2)}</div>
      <div class="ldm-fl-info">
        <div class="ldm-fl-no">${f.flight}</div>
        <div class="ldm-fl-sub">${sub || '—'}</div>
      </div>
      <div class="ldm-fl-eta" data-eta-for="${escHtml(f.flight)}">${ldmEtaHtml(f)}</div>
      <i class="bi bi-chevron-right" style="color:var(--sub);font-size:0.8rem"></i>
    </div>`;
  }).join('');
  el.querySelectorAll('.ldm-fl-eta').forEach(ldmMarkLanded);
}

/* ── 抵達倒數：FR24 每 2 分鐘抓一次（頁面開著才抓），倒數每 30 秒重畫；只顯示 FR24 真的讀到的資料 ── */
let _ldmFlights = [];
let _ldmFlightsDate = '';
let _ldmEta = {};          // flight -> FR24 結果（null = FR24 找不到這班）
let _ldmEtaSeq = 0;
let _ldmEtaAt = 0;
const LDM_ETA_MS = 2 * 60 * 1000;

async function loadLdmEta(force) {
  if (!_ldmFlights.length) return;
  const seq = ++_ldmEtaSeq;
  const fl  = _ldmFlights.map(f => f.flight + '|' + (f.sta || '')).join(',');
  try {
    const res  = await fetch(`/api/loadsheet/eta?date=${_ldmFlightsDate}&fl=${encodeURIComponent(fl)}${force ? '&force=1' : ''}`);
    const data = await res.json();
    if (seq !== _ldmEtaSeq || !res.ok) return;
    _ldmEta = data.flights || {};
    _ldmEtaAt = Date.now();
  } catch (e) { /* 留著上一次的結果；從沒讀到的班不顯示 */ }
  if (seq === _ldmEtaSeq) ldmRefreshEta();
}
/* 手動刷新：重抓 FR24（略過快取），按鈕轉圈到抓完；航班清單還沒載入就整個重載 */
let _ldmRefreshing = false;
async function ldmRefreshClick() {
  if (_ldmRefreshing) return;
  _ldmRefreshing = true;
  const btn = document.getElementById('ldmRefreshBtn');
  btn.classList.add('spinning');
  try {
    if (_ldmFlights.length) await loadLdmEta(true); else await loadLdmFlights();
  } finally {
    _ldmRefreshing = false;
    btn.classList.remove('spinning');
  }
}
function ldmMarkLanded(el) {
  el.closest('.ldm-flight-item').classList.toggle('landed', !!el.querySelector('.ldm-eta-label.landed, .ldm-eta-label.cnl'));
}
function ldmRefreshEta() {
  document.querySelectorAll('.ldm-fl-eta[data-eta-for]').forEach(el => {
    const f = _ldmFlights.find(x => x.flight === el.dataset.etaFor);
    if (f) el.innerHTML = ldmEtaHtml(f);
    ldmMarkLanded(el);
  });
}
setInterval(() => {
  if (document.hidden || !_ldmFlights.length) return;
  if (Date.now() - _ldmEtaAt > LDM_ETA_MS) loadLdmEta(); else ldmRefreshEta();
}, 30 * 1000);
document.addEventListener('visibilitychange', () => {
  if (!document.hidden && _ldmFlights.length && Date.now() - _ldmEtaAt > LDM_ETA_MS) loadLdmEta();
});

function ldmHm(ts) {
  return new Date(ts * 1000).toLocaleTimeString('en-GB', { timeZone:'Asia/Taipei', hour:'2-digit', minute:'2-digit', hour12:false });
}
function ldmDur(sec) {
  const m = Math.max(0, Math.round(sec / 60));
  return m < 60 ? m + 'm' : Math.floor(m / 60) + 'h ' + String(m % 60).padStart(2, '0') + 'm';
}
/* 延誤：預計／實際抵達比表定（STA）晚 1 分鐘以上，標籤改 DELAY、紅色 */
const LDM_DELAY_SEC = 60;
const LDM_CNL_SEC = 6 * 3600;   // 超過表定起飛 6 小時沒起飛視為取消
function ldmEtaHtml(f) {
  const now = Date.now() / 1000;
  const e = _ldmEta[f.flight];
  const late = (t, sta) => t && sta && t - sta >= LDM_DELAY_SEC ? t - sta : 0;
  const plus = sec => '+' + ldmDur(sec);
  const box = (cls, label, time, sub) =>
    `<span class="ldm-eta-label ${cls}">${label}</span><span class="ldm-eta-time ${cls}">${time}</span>` +
    (sub ? `<span class="ldm-eta-sub">${sub}</span>` : '');
  /* 取消：FR24 標記取消，或過了表定（預計）起飛 6 小時還沒有起飛紀錄 */
  const depT = e && (e.etd || e.std);
  if (e && (e.state === 'canceled' || (e.state === 'scheduled' && depT && now - depT > LDM_CNL_SEC))) {
    return box('cnl', 'CNL', `<s>${ldmHm(e.sta || depT)}</s>`, e.state === 'canceled' ? 'Cancelled' : 'No departure');
  }
  if (e && e.state === 'landed') {
    const ago = now - e.ata, d = late(e.ata, e.sta);
    const agoTxt = ago >= 0 && ago < 3 * 3600 ? ldmDur(ago) + ' ago' : '';
    /* 已落地一律標 LANDED（整列變暗），延誤只在下方用紅字註明，跟還沒落地的紅色 DELAY 分開 */
    return box('landed', '<i class="bi bi-check-circle-fill"></i> LANDED', ldmHm(e.ata),
      d ? `<span class="ldm-eta-late">${plus(d)} late</span>` : agoTxt);
  }
  if (e && e.state === 'airborne') {
    /* FR24 沒給 ETA：用實際起飛 + 表定航程（STA − STD）推算，起飛晚多少就晚到多少 */
    let t = e.eta || (e.atd && e.std && e.sta ? e.atd + (e.sta - e.std) : e.sta);
    const sub = t > now ? 'in ' + ldmDur(t - now) : 'Arriving';
    /* 過了 ETA 還沒落地：最快也要現在才到，延誤跟著時間往上加 */
    const d = late(Math.max(t, now), e.sta);
    if (d) return box('delay', 'DELAY', ldmHm(t), plus(d) + ' · ' + sub);
    return box('air', 'ETA', ldmHm(t), sub);
  }
  if (e && e.state === 'scheduled') {
    const dep = e.etd || e.std;
    const sub = !dep ? '' : dep > now ? 'Dep in ' + ldmDur(dep - now) : 'Not departed';
    /* 還沒起飛：起飛延後多少，抵達就往後推多少；過了表定起飛還沒飛，就以現在當起飛時間估 */
    const depLag = e.std ? Math.max((e.etd || e.std) - e.std, now - e.std, 0) : 0;
    const t = e.eta || (e.sta ? e.sta + depLag : 0), d = late(t, e.sta);
    if (d) return box('delay', 'DELAY', ldmHm(t), plus(d) + (sub ? ' · ' + sub : ''));
    return box('sched', 'STA', ldmHm(e.eta || e.sta), sub);
  }
  /* FR24 沒讀到這班就不顯示（不用 Notion ETA 代替） */
  return '';
}

async function selectLdmFlight(el) {
  document.querySelectorAll('.ldm-flight-item').forEach(x => x.classList.remove('active'));
  el.classList.add('active');
  const notionId = el.dataset.notion;
  const flight   = el.dataset.flight;
  const seq      = ++_ldmDetailSeq;
  _ldmActiveId   = notionId;
  setCgoFromFlight(flight, el.dataset.cgo);

  const content = document.getElementById('ldmContent');
  const items   = document.getElementById('ldmItems');
  content.style.display = '';
  items.innerHTML = '<div class="ldm-loading"><i class="bi bi-arrow-clockwise ldm-spin"></i> Loading Notion data…</div>';
  loadLdmParse(notionId, flight);

  try {
    const res  = await fetch(`/api/asia-airlines/detail/${notionId}`);
    const data = await res.json();
    if (seq !== _ldmDetailSeq) return;
    if (!res.ok) throw new Error(data.error || 'Failed to load');
    const list = data.items || [];
    if (!list.length) {
      items.innerHTML = '<div class="ldm-no-flights">No content on the Notion page for this flight</div>';
      return;
    }
    // PDF 附件放最上面並直接攤開，其他檔案、圖片、文字照原本順序接在後面
    const isPdf = it => it.type === 'file' && (it.pdf || /\.pdf(\?|$)/i.test(it.title || '') || /\.pdf(\?|$)/i.test(it.url || ''));
    const cleanName = t => (t || '').replace(/\uFFFD+/g, '').trim() || 'PDF'; // Notion 上有些檔名本身就帶亂碼字元
    const pdfs  = list.filter(isPdf).map(it => ({ ...it, title: cleanName(it.title) }));
    const rest  = list.filter(it => !isPdf(it));
    items.innerHTML = pdfs.map((it, i) => `
      <div class="ldm-pdf" data-pdf="${i}">
        <div class="ldm-pdf-head"><i class="bi bi-file-earmark-pdf"></i><span>${escHtml(it.title || 'PDF')}</span>
          <a class="ldm-pdf-open" href="${it.url}" target="_blank" rel="noopener">OPEN</a></div>
        <div class="ldm-pdf-pages"><div class="ldm-loading"><i class="bi bi-arrow-clockwise ldm-spin"></i> Opening PDF…</div></div>
      </div>`).join('') + rest.map(it => {
      if (it.type === 'image') {
        return `<img class="ldm-img" src="${it.url}" alt="${flight} LDM" onclick="openImgModal('${it.url}','${flight} LDM')">`;
      }
      if (it.type === 'file') {
        return `<a class="ldm-file" href="${it.url}" target="_blank" rel="noopener"><i class="bi bi-file-earmark-arrow-down"></i> ${escHtml(it.title || 'File')}</a>`;
      }
      if (it.type === 'text' && it.text) {
        return `<div class="ldm-text-block">${it.text.replace(/</g,'&lt;')}</div>`;
      }
      return '';
    }).join('');
    pdfs.forEach((it, i) => renderLdmPdf(items.querySelector(`[data-pdf="${i}"] .ldm-pdf-pages`), it, flight, seq));
  } catch(e) {
    if (seq !== _ldmDetailSeq) return;
    items.innerHTML = '<div class="ldm-no-flights">Failed to load, please try again later</div>';
  }
}

/* ── PDF 附件直接攤開：PDF.js 逐頁畫成圖，點頁面用原本的放大檢視（雙指縮放／拖曳） ── */
const PDFJS_VER = '4.10.38';
let _pdfjs = null;
function loadPdfJs() {
  if (!_pdfjs) {
    _pdfjs = import(`https://cdn.jsdelivr.net/npm/pdfjs-dist@${PDFJS_VER}/build/pdf.min.mjs`).then(lib => {
      lib.GlobalWorkerOptions.workerSrc = `https://cdn.jsdelivr.net/npm/pdfjs-dist@${PDFJS_VER}/build/pdf.worker.min.mjs`;
      return lib;
    }).catch(e => { _pdfjs = null; throw e; });
  }
  return _pdfjs;
}
const PDF_MAX_PAGES = 12;
async function renderLdmPdf(box, it, flight, seq) {
  if (!box) return;
  try {
    const lib = await loadPdfJs();
    const doc = await lib.getDocument({ url: it.url }).promise;
    if (seq !== _ldmDetailSeq) return;
    box.innerHTML = '';
    const n = Math.min(doc.numPages, PDF_MAX_PAGES);
    for (let p = 1; p <= n; p++) {
      const page = await doc.getPage(p);
      if (seq !== _ldmDetailSeq) return;
      const base  = page.getViewport({ scale: 1 });
      const scale = Math.min(4, 1600 / base.width); // 約 1600px 寬：放大檢視到 6 倍細字仍清楚
      const vp    = page.getViewport({ scale });
      const canvas = document.createElement('canvas');
      canvas.className = 'ldm-pdf-page';
      canvas.width = Math.floor(vp.width); canvas.height = Math.floor(vp.height);
      await page.render({ canvasContext: canvas.getContext('2d'), viewport: vp }).promise;
      const title = `${flight} · ${it.title || 'PDF'}${n > 1 ? ` (${p}/${doc.numPages})` : ''}`;
      canvas.onclick = () => openImgModal(canvas.toDataURL('image/jpeg', 0.92), title);
      box.appendChild(canvas);
    }
    if (doc.numPages > n) {
      box.insertAdjacentHTML('beforeend', `<div class="ldm-no-flights">Showing first ${n} of ${doc.numPages} pages — tap OPEN for the full PDF</div>`);
    }
  } catch (e) {
    if (seq !== _ldmDetailSeq) return;
    box.innerHTML = `<div class="ldm-no-flights">Couldn't open the PDF here — tap OPEN to view it</div>`;
  }
}

/* ── LDM 自動辨識：先顯示結果與原文給人核對，按「套用」才寫進特殊項目 ── */
const LDM_ITEMS = [
  { key:'crew',    label:'Crew bag' },
  { key:'rush',    label:'Rush bag' },
  { key:'toolbox', label:'Toolbox'  },
  { key:'transit', label:'Transit bag' },
  { key:'trash',   label:'Garbage'  },
];
let _ldmParsed = null;   // { data, ac, flight }，ac 由 LDM 機號／座位數判斷，判斷不出來是空字串
let _ldmParseSeq = 0;    // 快速切換航班時，丟掉舊的回應

function escHtml(s) { return String(s).replace(/&/g,'&amp;').replace(/</g,'&lt;').replace(/>/g,'&gt;'); }

async function loadLdmParse(notionId, flight) {
  const box = document.getElementById('ldmParse');
  const seq = ++_ldmParseSeq;
  _ldmParsed = null;
  box.innerHTML = '<div class="ldm-loading"><i class="bi bi-arrow-clockwise ldm-spin"></i> AI reading onward load (~10 s)…</div>';
  try {
    const res  = await fetch(`/api/loadsheet/parse/${notionId}`);
    const data = await res.json();
    if (seq !== _ldmParseSeq) return;
    if (!res.ok) throw new Error(data.error || 'Recognition failed');
    _ldmParsed = { data, ac: (data.aircraft && AC[data.aircraft.type]) ? data.aircraft.type : '', flight };
    renderLdmParse();
  } catch (e) {
    if (seq !== _ldmParseSeq) return;
    box.innerHTML = `<div class="ldm-parse-empty">Auto-recognition failed: ${escHtml(e.message)}. Check the images below and fill in manually.</div>`;
  }
}

function renderLdmParse() {
  const box = document.getElementById('ldmParse');
  const { data, ac: ldmAc, flight } = _ldmParsed;
  const ac = ldmAc || curAc;   // LDM 看不出機型時，以目前選的機型檢查艙位
  const acft = data.aircraft || {};
  const found = LDM_ITEMS.filter(it => data[it.key]);
  // 186 座是 A320neo、180 座是 A320，艙位設定相同，只差顯示
  const acNote = ldmAc
    ? `${ldmAc === 'A320' && acft.seats === 186 ? 'A320neo' : ldmAc}${acft.reg ? ' · ' + escHtml(acft.reg) : ''}${acft.seats ? ' · Y' + acft.seats : ''}`
    : '<span class="warn">Type unknown</span>';
  const head = `<div class="ldm-parse-head">
      <span class="ldm-parse-title">AI LDM · ${escHtml(flight)}</span>
      <span class="ldm-parse-note">${acNote}${data.onward ? ' · onward ' + escHtml(data.onward) : ''}</span>
    </div>` + (data.ldm_found && !ldmAc
      ? `<div class="ldm-parse-empty">Aircraft type not found in the LDM — select A320 / A321 above manually (holds checked against ${curAc}).</div>`
      : '');

  const cargo = cargoParseHtml(data.cargo);
  if (!data.ldm_found) {
    box.innerHTML = head + '<div class="ldm-parse-empty">No LDM found in the attachments — it may not be uploaded yet. Check the images below.</div>' + cargo;
    return;
  }
  if (!found.length) {
    /* 沒有續程項目也要能一鍵清掉上一班留下的特殊項目 */
    box.innerHTML = head + '<div class="ldm-parse-empty">No onward load in the LDM (TPE may be the final stop).</div>' +
      `<button class="ldm-apply-btn" id="ldmApplyBtn" onclick="applyLdmParse()">Clear Crew / Rush / Toolbox / Transit / Garbage${ldmAc ? ' (switch to ' + ldmAc + ')' : ''}</button>` + cargo;
    return;
  }
  const validHolds = AC[ac] ? AC[ac].holds.map(h => h.id) : [];
  const rows = found.map(it => {
    const d = data[it.key];
    const holdOk  = d.hold && validHolds.includes(d.hold);
    const holdTxt = !d.hold ? '<span class="warn">Hold not stated</span>'
                  : holdOk  ? d.hold.replace('HOLD', 'HOLD ')
                  : `<span class="warn">${d.hold} (not on ${ac})</span>`;
    const nums = [d.pcs != null ? d.pcs + ' pcs' : 'pcs n/a', d.kg != null ? d.kg + ' KG' : 'kg n/a'].join(' / ');
    return `<div class="ldm-parse-row">
      <div class="ldm-parse-main"><span>${it.label}</span><span>${holdTxt} · ${nums}</span></div>
      ${d.quote ? `<div class="ldm-parse-quote">Source: ${escHtml(d.quote)}</div>` : ''}
    </div>`;
  }).join('');
  box.innerHTML = head + rows +
    `<button class="ldm-apply-btn" id="ldmApplyBtn" onclick="applyLdmParse()">Apply to Special Load (${ldmAc ? 'switch to ' + ldmAc + ', ' : ''}replaces current items)</button>` + cargo;
}

/* ── 出口貨單：AI 讀 Notion 附件裡的 CARGO MANIFEST，一鍵填進 Cargo 1、2、3…（貨單沒有艙位，艙位自己選） ── */
function cargoParseLines(c) {
  if (!c || c.nil) return [];
  if (c.lines.length) return c.lines;
  return c.total ? [{ awb: '', pcs: c.total.pcs, kg: c.total.kg, desc: 'TOTAL', dest: '' }] : [];
}
function cargoSum(lines) {
  const r1 = n => Math.round(n * 10) / 10;
  return { pcs: r1(lines.reduce((n, l) => n + (l.pcs || 0), 0)), kg: r1(lines.reduce((n, l) => n + (l.kg || 0), 0)) };
}
function cargoParseHtml(c) {
  const title = '<div class="ldm-parse-head ldm-cargo-head"><span class="ldm-parse-title">AI CARGO MANIFEST</span></div>';
  if (!c) return title + '<div class="ldm-parse-empty">No outbound cargo manifest found in the attachments.</div>';
  if (c.nil) return title + '<div class="ldm-parse-empty">Manifest says NIL.</div>' +
    (c.quote ? `<div class="ldm-parse-quote">Source: ${escHtml(c.quote)}</div>` : '') +
    `<button class="ldm-apply-btn" id="cargoFillBtn" onclick="applyCargoParse('nil')">Clear Cargo (NIL)</button>`;
  const lines = cargoParseLines(c), sum = cargoSum(lines);
  const nums = l => [l.pcs != null ? l.pcs + ' pcs' : 'pcs n/a', l.kg != null ? l.kg + ' KG' : 'kg n/a'].join(' / ');
  const rows = lines.map((l, i) => `<div class="ldm-parse-row">
      <div class="ldm-parse-main"><span>${i + 1}. ${escHtml(l.awb || l.desc || 'Cargo')}${l.dest ? ' → ' + escHtml(l.dest) : ''}</span><span>${nums(l)}</span></div>
      ${l.awb && l.desc ? `<div class="ldm-parse-sub">${escHtml(l.desc)}</div>` : ''}
    </div>`).join('');
  // 逐筆加總跟貨單總計對不上時提醒（AI 可能漏抄一行）
  const t = c.total;
  const mismatch = t && c.lines.length && ((t.pcs != null && t.pcs !== sum.pcs) || (t.kg != null && Math.abs(t.kg - sum.kg) > 0.5));
  const totalRow = `<div class="ldm-parse-row ldm-cargo-total"><div class="ldm-parse-main"><span>TOTAL</span><span>${sum.pcs} pcs / ${sum.kg} KG</span></div>
      ${mismatch ? `<div class="ldm-parse-sub warn">Manifest total says ${t.pcs ?? '?'} pcs / ${t.kg ?? '?'} KG — please check</div>` : ''}</div>`;
  return title + rows + totalRow +
    (c.quote ? `<div class="ldm-parse-quote">Source: ${escHtml(c.quote)}</div>` : '') +
    `<div class="ldm-cargo-btns">
      <button class="ldm-apply-btn" id="cargoFillBtn" onclick="applyCargoParse('each')">Fill Cargo (${lines.length} ${lines.length > 1 ? 'entries' : 'entry'})</button>
      ${lines.length > 1 ? `<button class="ldm-apply-btn ldm-apply-alt" onclick="applyCargoParse('total')">Fill as 1 total</button>` : ''}
    </div>`;
}
function applyCargoParse(mode) {
  if (!_ldmParsed || !_ldmParsed.data.cargo) return;
  const lines = cargoParseLines(_ldmParsed.data.cargo);
  const vals = mode === 'nil' ? [{}]
    : mode === 'total' ? [(s => ({ hold: '', pcs: s.pcs || '', kg: s.kg || '', off: '' }))(cargoSum(lines))]
    : lines.map(l => ({ hold: '', pcs: l.pcs ?? '', kg: l.kg ?? '', off: '' }));
  renderCargoRows(vals);
  onSpecialChange();
  // 按過可以再按（例如手動改亂了想重填）；文字提示 2.5 秒後還原
  const btn = document.getElementById('cargoFillBtn');
  if (!btn) return;
  btn.dataset.label = btn.dataset.label || btn.textContent;
  btn.textContent = mode === 'nil' ? 'Cleared — check Cargo below' : 'Filled — select a hold for each cargo below';
  clearTimeout(btn._t);
  btn._t = setTimeout(() => { btn.textContent = btn.dataset.label; }, 2500);
}

function applyLdmParse() {
  if (!_ldmParsed) return;
  const { data, ac } = _ldmParsed;
  const acChanged = AC[ac] && ac !== curAc;
  _acUndo = null;
  if (acChanged) {
    curAc = ac;
    document.querySelectorAll('.seg-btn').forEach(b => b.classList.toggle('active', b.dataset.ac === curAc));
    buildHoldOptions();
  }
  LDM_ITEMS.forEach(({ key }) => {
    const d = data[key];
    const holdOk = d && d.hold && AC[curAc].holds.some(h => h.id === d.hold);
    document.getElementById(`${key}-hold`).value = holdOk ? d.hold : '';
    document.getElementById(`${key}-pcs`).value  = d && d.pcs != null ? d.pcs : '';
    document.getElementById(`${key}-kg`).value   = d && d.kg  != null ? d.kg  : '';
  });
  onSpecialChange();
  /* 換機型後舊的分配含有新機型沒有的艙位（例如 A321 HOLD2），要跟手動切換一樣重算 */
  if (acChanged) { calcDistribution(); chkHoldsAfterAcChange(); }
  const btn = document.getElementById('ldmApplyBtn');
  if (btn) btn.textContent = 'Applied — please check Special Load below';
}

function closeLdm() {
  _ldmParseSeq++;
  _ldmDetailSeq++;
  _ldmActiveId = '';
  _ldmParsed = null;
  document.getElementById('ldmContent').style.display = 'none';
  document.querySelectorAll('.ldm-flight-item').forEach(x => x.classList.remove('active'));
}

/* ── 數字鍵盤彈窗：點數字框不叫出系統鍵盤，改跳 FlySmart 樣式的鍵盤。
   每按一鍵就照打字的方式觸發 input 事件；下方各艙件數（onchange）在 Done/Next/關閉時才觸發 change，
   跟原本「打完離開才更新」一樣，不改任何計算函式 ── */
const _kp = { key: null, fresh: false, orig: '' };
function kpFieldOf(target) {
  if (!target || !target.closest) return null;
  const input = target.closest('input[inputmode]');
  if (input) return input;
  const wrap = target.closest('.si-field, .field');
  return wrap ? wrap.querySelector('input[inputmode]') : null;
}
/* 數字鍵盤靠 id 找欄位（艙位件數用 data-hold），新增的數字框一定要有 id */
function kpKeyOf(el) { return el.id ? '#' + el.id : `.hold-input[data-hold="${el.dataset.hold}"]`; }
function kpTarget() { return _kp.key ? document.querySelector(_kp.key) : null; }
function kpAnchor(el) { return el.closest('.si-field, .field') || el; }
function kpFields() { return [...document.querySelectorAll('input[inputmode]')].filter(el => el.offsetParent !== null); }
function kpTitleOf(el) {
  if (el.classList.contains('hold-input')) return el.closest('.hold-card').querySelector('.hold-badge').textContent + ' · PCS';
  const unit = (el.closest('.si-field, .field').querySelector('.si-field-label, label') || {}).textContent || '';
  const item = el.closest('.special-item');
  const name = item ? item.querySelector('.row-label').textContent : el.closest('.card').querySelector('.card-title').firstChild.textContent.trim();
  return name + ' · ' + unit;
}
function kpUnitOf(el) {
  if (el.classList.contains('hold-input')) return 'PCS';
  return (el.closest('.si-field, .field').querySelector('.si-field-label, label') || {}).textContent || '';
}

function kpOpen(el) {
  if (!el) return;
  const key = kpKeyOf(el);
  if (_kp.key === key) return;
  if (_kp.key) kpCommit();
  _kp.key = key; _kp.fresh = true; _kp.orig = el.value;
  el.readOnly = true; el.blur();
  kpAnchor(el).classList.add('kp-active');
  el.classList.add('kp-active');
  document.getElementById('kpTitle').textContent = kpTitleOf(el);
  document.getElementById('kpUnit').textContent = kpUnitOf(el);
  document.getElementById('kpOverlay').classList.add('open');
  document.getElementById('kp').classList.add('open');
  kpRender();
  /* 下方空間不夠就先把欄位捲到上面一點 */
  const kpH = document.getElementById('kp').offsetHeight;
  const headerB = document.querySelector('.header').getBoundingClientRect().bottom;
  const r = kpAnchor(el).getBoundingClientRect();
  if (window.innerHeight - r.bottom < kpH + 24) window.scrollBy(0, r.top - headerB - 12);
  kpPlace();
}
function kpPlace() {
  const el = kpTarget();
  if (!el) return;
  const kp = document.getElementById('kp'), arrow = document.getElementById('kpArrow');
  const r = kpAnchor(el).getBoundingClientRect();
  const w = kp.offsetWidth, h = kp.offsetHeight, vw = window.innerWidth, vh = window.innerHeight;
  const headerB = document.querySelector('.header').getBoundingClientRect().bottom;
  const below = vh - r.bottom, above = r.top - headerB;
  const up = below >= h + 14 || below >= above;
  let top = up ? r.bottom + 11 : r.top - 11 - h;
  top = Math.max(headerB + 4, Math.min(top, vh - h - 4));
  let left = r.left + r.width / 2 - w / 2;
  left = Math.max(8, Math.min(left, vw - w - 8));
  kp.style.top = top + 'px';
  kp.style.left = left + 'px';
  kp.classList.toggle('up', up);
  kp.classList.toggle('down', !up);
  arrow.style.left = Math.max(12, Math.min(r.left + r.width / 2 - left - 9, w - 30)) + 'px';
}
function kpRender() {
  const el = kpTarget();
  if (!el) return;
  const v = document.getElementById('kpValue');
  v.textContent = el.value || '0';
  v.classList.toggle('empty', !el.value);
}
function kpPress(k) {
  const el = kpTarget();
  if (!el) return;
  if (k === 'done') { kpClose(); return; }
  if (k === 'next') { kpNext(); return; }
  /* 還原鍵：回到打開鍵盤前的值（也就是上一次按 Done 確定的數字），接著打數字會重新取代 */
  if (k === 'restore') {
    el.value = _kp.orig;
    _kp.fresh = true;
    el.dispatchEvent(new Event('input', { bubbles: true }));
    kpRender();
    return;
  }
  let v = el.value;
  if (/^[0-9]$/.test(k)) {
    if (_kp.fresh || v === '0') v = '';
    if (v.replace('.', '').length >= 6) return;
    v += k;
  } else if (k === '.') {
    if (el.getAttribute('inputmode') !== 'decimal') return;
    if (_kp.fresh) v = '';
    if (v.includes('.')) return;
    v = (v || '0') + '.';
  } else if (k === 'del') {
    v = v.slice(0, -1);
  } else if (k === 'clear') {
    v = '';
  }
  _kp.fresh = false;
  el.value = v;
  el.dispatchEvent(new Event('input', { bubbles: true }));
  kpRender();
}
function kpCommit() {
  const el = kpTarget();
  if (!el) return;
  kpAnchor(el).classList.remove('kp-active');
  el.classList.remove('kp-active');
  const changed = el.value !== _kp.orig;
  _kp.key = null;
  if (changed) el.dispatchEvent(new Event('change', { bubbles: true }));
}
function kpClose() {
  kpCommit();
  document.getElementById('kp').classList.remove('open');
  document.getElementById('kpOverlay').classList.remove('open');
}
function kpNext() {
  const el = kpTarget();
  const list = kpFields();
  const nxt = list[list.indexOf(el) + 1];
  const nextKey = nxt ? kpKeyOf(nxt) : null;
  kpCommit();   // 各艙件數 commit 會重畫卡片，所以先記下一格的選擇器再重新找
  if (nextKey && document.querySelector(nextKey)) kpOpen(document.querySelector(nextKey));
  else kpClose();
}

/* 按下就觸發（pointerdown），不等 click：頁面防雙擊放大的 touchend 會吃掉 0.3 秒內的第二次 click，連按會掉字 */
/* 防穿透：按鍵在按下時就動作（Done 會關掉鍵盤、Next 會移位），手指放開後瀏覽器補發的 click
   會落到原本被鍵盤蓋住的按鈕（曾誤觸 COMPUTE）。iOS 在 touchend 取消補發；另外按完 0.35 秒內
   鍵盤以外的 click 一律攔掉。這個攔截要比下面「點數字框開鍵盤」的監聽先註冊才擋得到 */
let _kpPressing = false, _kpGuardUntil = 0;
document.addEventListener('click', e => {
  if (Date.now() < _kpGuardUntil && !(e.target.closest && e.target.closest('#kp'))) {
    e.preventDefault();
    e.stopImmediatePropagation();
  }
}, true);
document.getElementById('kp').addEventListener('touchend', e => {
  if (e.target.closest('[data-k]')) e.preventDefault();
}, { passive: false });
document.getElementById('kp').addEventListener('pointerdown', e => {
  const b = e.target.closest('[data-k]');
  if (!b || b.disabled) return;
  e.preventDefault();
  _kpPressing = true;
  b.classList.add('pressed');
  kpPress(b.dataset.k);
});
const kpRelease = () => {
  if (_kpPressing) { _kpPressing = false; _kpGuardUntil = Date.now() + 350; }
  document.querySelectorAll('.kp-key.pressed, .kp-clear.pressed').forEach(b => b.classList.remove('pressed'));
};
document.addEventListener('pointerup', kpRelease);
document.addEventListener('pointercancel', kpRelease);
document.getElementById('kpOverlay').addEventListener('click', e => {
  /* 點彈窗外：完成目前這格；如果點到的是另一個數字框就直接換過去 */
  const ov = e.currentTarget;
  ov.style.display = 'none';
  const under = kpFieldOf(document.elementFromPoint(e.clientX, e.clientY));
  ov.style.display = '';
  const underKey = under ? kpKeyOf(under) : null;
  if (underKey && underKey !== _kp.key) { kpCommit(); kpOpen(document.querySelector(underKey)); }
  else kpClose();
});
document.addEventListener('pointerdown', e => {
  const el = kpFieldOf(e.target);
  if (el) el.readOnly = true;   // 不讓系統鍵盤跳出來
}, true);
document.addEventListener('click', e => {
  const el = kpFieldOf(e.target);
  if (!el) return;
  e.preventDefault();
  kpOpen(el);
}, true);
document.addEventListener('keydown', e => {
  if (!_kp.key) return;
  const map = { Backspace: 'del', Delete: 'clear', Enter: 'done', Escape: 'done', Tab: 'next', '.': '.' };
  const k = /^[0-9]$/.test(e.key) ? e.key : map[e.key];
  if (!k) return;
  e.preventDefault();
  kpPress(k);
});
document.addEventListener('scroll', () => { if (_kp.key) kpPlace(); }, { passive: true, capture: true });
window.addEventListener('resize', () => { if (_kp.key) kpPlace(); });

/* ── COMPUTE 前檢查：沒填好的項目跳警示框、欄位標紅字；不改 calcDistribution 本身 ── */
const CHK_ITEMS = [
  { key:'crew',    name:'CREW BAG',    need:'kg'  },
  { key:'rush',    name:'RUSH BAG',    need:'kg'  },
  { key:'toolbox', name:'TOOLBOX',     need:'kg'  },
  { key:'transit', name:'TRANSIT BAG', need:'pcs' },
  { key:'trash',   name:'GARBAGE',     need:'kg'  },
];
let _chkActive = false;   // 按過 COMPUTE 且有錯之後，改資料就即時更新紅字
function chkCollect() {
  const issues = [];
  CHK_ITEMS.forEach(({ key, name, need }) => {
    const hold = document.getElementById(key + '-hold').value;
    const pcs = v(key + '-pcs'), kg = v(key + '-kg');
    if ((pcs > 0 || kg > 0) && !hold) issues.push({ key, name, msg:'Select a hold', target: key + '-hold' });
    else if (hold && need === 'kg' && !(kg > 0)) issues.push({ key, name, msg:'Enter KG', target: key + '-kg' });
    else if (hold && need === 'pcs' && !(pcs > 0)) issues.push({ key, name, msg:'Enter PCS', target: key + '-pcs' });
  });
  cargoItems().forEach(c => {
    const name = 'CARGO' + (_cargoN > 1 ? ' ' + (c.i + 1) : '');
    if ((c.pcs > 0 || c.allKg > 0) && !c.hold) issues.push({ key:'cargo' + c.i, name, msg:'Select a hold', target:`cargo${c.i}-hold` });
    else if (c.hold && !(c.allKg > 0)) issues.push({ key:'cargo' + c.i, name, msg:'Enter KG', target:`cargo${c.i}-kg` });
  });
  if (!(v('totalPcs') > 0)) issues.push({ key:'bags', name:'DEPARTURE BAGS', msg:'Enter total PCS', target:'totalPcs' });
  if (!(v('totalKg')  > 0)) issues.push({ key:'bags', name:'DEPARTURE BAGS', msg:'Enter total KG',  target:'totalKg' });
  return issues;
}
/* 換機型時新機型沒有的艙位會被清掉，重量卻還在總重裡：直接標紅提醒重選 */
function chkHoldsAfterAcChange() {
  const issues = chkCollect();
  if (!issues.some(it => it.msg === 'Select a hold')) return;
  _chkActive = true;
  chkMark(issues);
}
function chkClearMarks() {
  document.querySelectorAll('.si-error').forEach(e => e.remove());
  document.querySelectorAll('.invalid').forEach(e => e.classList.remove('invalid'));
}
function chkMark(issues) {
  chkClearMarks();
  issues.forEach(it => {
    const el = document.getElementById(it.target);
    (el.closest('.si-field, .field') || el).classList.add('invalid');
    const box = it.key === 'bags' ? el.closest('.card') : el.closest('.special-item');
    let msg = box.querySelector(':scope > .si-error');
    if (!msg) { msg = document.createElement('div'); msg.className = 'si-error'; box.appendChild(msg); }
    msg.textContent = msg.textContent ? msg.textContent + ' · ' + it.msg : it.msg;
  });
}
function onComputeClick() {
  const issues = chkCollect();
  if (!issues.length) { _chkActive = false; chkClearMarks(); calcDistribution(); return; }
  _chkActive = true;
  chkMark(issues);
  document.getElementById('chkList').innerHTML = issues.map(it => `<li><b>${it.name}</b>${it.msg}</li>`).join('');
  document.getElementById('chkOverlay').classList.add('open');
}
function chkFix() {
  document.getElementById('chkOverlay').classList.remove('open');
  const first = document.querySelector('.invalid');
  if (first) first.scrollIntoView({ behavior:'smooth', block:'center' });
}
function chkComputeAnyway() {
  document.getElementById('chkOverlay').classList.remove('open');
  calcDistribution();
}
['input','change'].forEach(t => document.addEventListener(t, () => {
  if (!_chkActive) return;
  const issues = chkCollect();
  chkMark(issues);
  if (!issues.length) _chkActive = false;
}));

/* 初始化 */
renderCargoRows([{}]);
renderResult();
loadLdmFlights();
const _initSyncId = getSyncId() || genSyncId();
setSyncId(_initSyncId);
/* 先顯示本機資料，雲端有資料再覆蓋；雲端沒有或連不上就維持本機 */
_pulling = true;
loadState();
pullState();

/* ── 手機版（<768px）頂部分頁＋摘要列：只切換顯示，不碰任何計算 ── */
const LS_MQ = matchMedia('(max-width:767px)');
const LS_TABS = ['ldm', 'load', 'bags', 'result'];
function lsTab(t, keepScroll) {
  if (!LS_TABS.includes(t)) return;
  document.documentElement.dataset.lstab = t;
  document.querySelectorAll('.ls-tabs button').forEach(b => {
    b.classList.toggle('on', b.dataset.tab === t);
    if (b.dataset.tab === t) b.classList.remove('dot');
  });
  try { sessionStorage.setItem('ls_tab', t); } catch (e) {}
  if (!keepScroll && LS_MQ.matches) window.scrollTo(0, 0);
}
function lsGo(t) { if (LS_MQ.matches) lsTab(t); }
function lsDot(t, on) {
  const b = document.querySelector(`.ls-tabs button[data-tab="${t}"]`);
  if (b) b.classList.toggle('dot', !!on && document.documentElement.dataset.lstab !== t);
}
function lsTabOf(el) { const w = el && el.closest('.ls-cols [data-tab]'); return w ? w.dataset.tab : ''; }
function lsSetSum(id, text, cls) { const b = document.getElementById(id); b.textContent = text; b.className = cls || ''; }
function lsUpdateSum() {
  const act = document.querySelector('#ldmFlightList .ldm-flight-item.active');
  lsSetSum('sumFlight', act ? act.dataset.flight : '—', act ? '' : 'nil');
  lirSyncBtn();
  lsSetSum('sumType', curAc);
  const pcs = v('totalPcs') ? Math.max(0, v('totalPcs') - offAll().pcs) : 0;
  lsSetSum('sumBags', pcs ? String(pcs) : '—', pcs ? '' : 'nil');
  const rv = document.getElementById('remainVal').textContent.trim();
  const ok = /✓/.test(rv);
  lsSetSum('sumRemain', rv === '—' || !rv ? '—' : ok ? '0 ✓' : rv.replace(/\s*PCS/, ''), rv === '—' || !rv ? 'nil' : ok ? 'ok' : 'warn');
}
/* 選完航班：列表收成一行（複製選中那列，FR24 狀態更新時跟著同步） */
function lsSyncPicked() {
  const card = document.getElementById('ldmCard');
  const act = document.querySelector('#ldmFlightList .ldm-flight-item.active');
  if (!act) { card.classList.remove('picked'); return; }
  document.getElementById('ldmPicked').innerHTML =
    `<div class="${act.className}">${act.innerHTML}</div><span class="ldm-picked-hint">TAP TO CHANGE FLIGHT</span>`;
}
function ldmUnpick() { document.getElementById('ldmCard').classList.remove('picked'); }
new MutationObserver(() => {
  if (document.getElementById('ldmCard').classList.contains('picked')) lsSyncPicked();
  lsUpdateSum();
}).observe(document.getElementById('ldmFlightList'), { childList: true, subtree: true, characterData: true, attributes: true, attributeFilter: ['class'] });

/* 掛到既有流程（包一層，原函式不動） */
(function () {
  const wrap = (name, after, before) => {
    const orig = window[name];
    window[name] = function () {
      if (before) before.apply(this, arguments);
      const r = orig.apply(this, arguments);
      if (r && typeof r.then === 'function') return r.then(x => { after && after.apply(this, arguments); return x; });
      after && after.apply(this, arguments);
      return r;
    };
  };
  wrap('selectLdmFlight', () => {}, () => {
    // 先收起列表（選中狀態在原函式第一行就設好）
    setTimeout(() => { document.getElementById('ldmCard').classList.add('picked'); lsSyncPicked(); lsUpdateSum(); }, 0);
  });
  wrap('closeLdm', () => { ldmUnpick(); lsUpdateSum(); });
  wrap('renderResult', lsUpdateSum);
  wrap('onBagsInput', lsUpdateSum);
  wrap('applyLdmParse', () => { lsUpdateSum(); lsGo('load'); });
  wrap('applyCargoParse', () => lsGo('load'));
  // AI 結果出來：LOAD 分頁亮紅點提醒可以套用
  wrap('renderLdmParse', () => {
    const d = _ldmParsed && _ldmParsed.data;
    if (d && (LDM_ITEMS.some(it => d[it.key]) || (d.cargo && !d.cargo.nil))) lsDot('load', true);
  });
  // 按 COMPUTE 算完才跳 RESULT（有錯時跳出檢查框，不跳）
  wrap('onComputeClick', () => { if (!document.getElementById('chkOverlay').classList.contains('open')) lsGo('result'); });
  wrap('chkComputeAnyway', () => lsGo('result'));
  // 檢查框：有錯的分頁亮紅點；按 FIX 先切到第一個錯誤所在的分頁再捲過去
  wrap('chkMark', () => {
    const tabs = new Set([...document.querySelectorAll('.invalid')].map(lsTabOf));
    ['load', 'bags'].forEach(t => lsDot(t, tabs.has(t)));
  });
  wrap('chkFix', null, () => { const first = document.querySelector('.invalid'); if (first) lsGo(lsTabOf(first)); });
})();
document.querySelectorAll('.seg-btn').forEach(b => b.addEventListener('click', () => setTimeout(lsUpdateSum, 0)));

/* 摘要列固定在標題列下方：標題高度含瀏海安全區，量實際高度 */
function lsHeaderH() {
  const h = document.querySelector('.header');
  if (h) document.documentElement.style.setProperty('--hdr-h', h.offsetHeight + 'px');
}
// 同步碼面板展開時標題會變高，用 ResizeObserver 跟著調整
if (window.ResizeObserver && document.querySelector('.header')) new ResizeObserver(lsHeaderH).observe(document.querySelector('.header'));
window.addEventListener('resize', lsHeaderH);
lsHeaderH();
(function () {
  let t = 'ldm';
  try { t = sessionStorage.getItem('ls_tab') || 'ldm'; } catch (e) {}
  lsTab(t, true);
  lsUpdateSum();
})();

/* ── LIR（FD 航班）：用 RESULT 與 LDM 的資料填好 Loading Instruction/Report，讓人照抄到紙本 ── */
let _lirFit  = true;     // true = 縮到螢幕寬；false = 原尺寸可捲動
const LIR_OV_KEY = 'loadsheet_lir_ov';
function lirActive() {
  const act = document.querySelector('#ldmFlightList .ldm-flight-item.active');
  return act ? act.dataset.flight : '';
}
function lirIsFd(fl) { return /^FD/i.test(fl || ''); }
function lirIsAk(fl) { return /^AK/i.test(fl || ''); }
function lirIsZ2(fl) { return /^Z2/i.test(fl || ''); }
function lirSyncBtn() {
  const b = document.getElementById('lirBtn');
  const fl = lirActive();
  if (b) b.hidden = !(lirIsFd(fl) || lirIsAk(fl) || lirIsZ2(fl));
}
/* Load planner 名字（AK LIR）：輸入一次存在本機 */
const LIR_LP_KEY = 'loadsheet_lir_lp';
function lirLp() { try { return localStorage.getItem(LIR_LP_KEY) || ''; } catch (e) { return ''; } }
function lirSetLp(val) { try { localStorage.setItem(LIR_LP_KEY, val.trim().toUpperCase()); } catch (e) {} lirRender(); }
/* 出發班號取 Notion 標題斜線後的號碼（FD230/230 → FD230、Z2128/129 → Z2129，沒有斜線才用來的班號 +1）；
   目的地用機場航班資料比對出的下一站（FD230 DMK-TPE-OKA → OKA），抓不到才退回 LDM 下一站／來的那一站；改過的照存（以來的班號＋日期為鍵） */
function lirOvKey() { return (_ldmDate || ldmDateStr(0)) + ':' + lirActive(); }
function lirOvAll() { try { return JSON.parse(localStorage.getItem(LIR_OV_KEY) || '{}') || {}; } catch (e) { return {}; } }
function lirOv() { return lirOvAll()[lirOvKey()] || {}; }
function lirSetOv(k, val) {
  const all = lirOvAll(), key = lirOvKey();
  all[key] = { ...(all[key] || {}), [k]: val.trim().toUpperCase() };
  const keys = Object.keys(all); if (keys.length > 40) delete all[keys[0]];
  try { localStorage.setItem(LIR_OV_KEY, JSON.stringify(all)); } catch (e) {}
  lirRender();
}
function lirDefaults() {
  const fl = lirActive();
  const m  = fl.match(/^([A-Z0-9]{2})(\d+)(?:\/(\d+))?$/i);
  const f  = _ldmFlights.find(x => x.flight === fl) || {};
  const flight = m ? m[1].toUpperCase() + (m[3] || (lirIsAk(fl) ? m[2] : +m[2] + 1)) : '';
  const onward = ((lirParsed() || {}).onward || '').toUpperCase();
  const dest = (f.destination || onward || (lirIsAk(fl) ? '' : f.origin) || '').toUpperCase();
  return { flight, dest };
}
function lirDate() {
  const [y, m, d] = (_ldmDate || ldmDateStr(0)).split('-');
  return d + ['JAN','FEB','MAR','APR','MAY','JUN','JUL','AUG','SEP','OCT','NOV','DEC'][+m - 1] + y.slice(2);
}
function lirParsed() { return _ldmParsed && _ldmParsed.flight === lirActive() ? _ldmParsed.data : null; }
function lirReg() {
  const a = (lirParsed() || {}).aircraft || {};
  const r = (a.reg || '').toUpperCase();
  const m = r.match(/^(HS|9M|RP)([A-Z0-9]{3})$/);
  return m ? m[1] + '-' + m[2] : r;
}

function lirData() {
  const sp = getSpecials(), off = offAll();
  const bagsPcs = v('totalPcs') ? Math.max(0, v('totalPcs') - off.pcs) : 0;
  const bagsKg  = v('totalKg') ? Math.max(0, round1(v('totalKg') - off.kg)) : 0;
  const cg = sp.cargo.filter(c => c.allKg > 0 || c.pcs > 0);
  const cargoPcs = cg.reduce((n, c) => n + (c.cl ? c.cl.loaded : c.pcs), 0);
  const cargoKg  = round1(cg.reduce((n, c) => n + c.kg, 0));
  const H = id => id.replace('HOLD', '@H');
  const si = [
    ['CREW BAG', sp.crew], ['RUSH BAG', sp.rush], ['GARBAGE', sp.trash], ['TOOLBOX', sp.toolbox],
  ].filter(([, s]) => s.pcs > 0 || s.kg > 0)
   .map(([n, s]) => `${n} ${s.pcs ? s.pcs + 'P' : ''}${s.pcs && s.kg ? ' / ' : ''}${s.kg ? s.kg + 'KG' : ''}${s.hold ? ' ' + H(s.hold) : ''}`);
  const ov = lirOv(), df = lirDefaults();
  return {
    airline: lirIsAk(lirActive()) ? 'AK' : lirIsZ2(lirActive()) ? 'Z2' : 'FD', lp: lirLp(),
    seats: (((lirParsed() || {}).aircraft) || {}).seats || null,
    pax: lirPaxCalc(lirPax()),
    date: lirDate(), ac: curAc, reg: lirReg(),
    flight: ov.flight ?? df.flight, dest: ov.dest ?? df.dest,
    bags: [bagsPcs, bagsKg], cargo: [cargoPcs, cargoKg], si,
    arrival: (lirParsed() || {}).arrival || null,
    holds: _lirHold,
  };
}

/* 出發艙位代碼：B 行李（含轉機）、D 組員行李、Rush、C 貨物、Garbage、Toolbox */
function lirCodes(h) {
  return [
    h.bags ? `B×${h.bags}` : '', h.crew ? `D×${h.crew}` : '', h.rush != null ? `Rush${h.rush ? '×' + h.rush : ''}` : '', h.cargo ? `C×${h.cargo}` : '',
    h.trash != null ? `Garbage${h.trash ? '×' + h.trash : ''}` : '', h.toolbox ? 'Toolbox' : '',
  ].filter(Boolean).join(' ');
}
/* 劃掉整格的斜線（左下到右上），跟紙本手劃的一樣 */
const LIR_XLINE = '<svg class="x-line" viewBox="0 0 100 100" preserveAspectRatio="none"><line x1="0" y1="100" x2="100" y2="0" stroke="#1a56db" stroke-width="3" vector-effect="non-scaling-stroke"/></svg>';
function lirHtml(d) {
  const V  = (t, c = '') => t === '' || t == null ? '' : `<div class="val ${c}">${esc(String(t))}</div>`;
  const Ck = on => `<span class="box">${on ? '<b>✓</b>' : ''}</span>`;
  const slot3 = r => `<div class="slots s3"><span>${r ? V(r.a) : ''}</span><i>/</i><span>${r ? V(r.c) : ''}</span><i>/</i><span>${r ? V(r.i) : ''}</span><b>Adult</b><b></b><b>Child</b><b></b><b>Infant</b></div>`;
  const px = d.pax;
  const slot2 = ([p, k]) => `<div class="slots s2"><span>${p ? V(p) : ''}</span><i>/</i><span>${k ? V(k) : ''}</span><b>PCS</b><b></b><b>WEIGHT KG.</b></div>`;
  const cell = (lbl, inner) => `<div class="cell"><span class="lbl">${lbl}</span>${inner}</div>`;
  const a320 = d.ac === 'A320';
  const cols = ['HOLD5', 'HOLD4', 'HOLD3', 'HOLD2', 'HOLD1'];
  const hasHold = id => AC[d.ac].holds.some(h => h.id === id);
  const sum = round1(cols.reduce((n, id) => n + ((d.holds[id] || {}).kg || 0), 0));
  const codes = lirCodes;
  const row = (label, cellOf, tot) => `<tr><td class="rowh">${label}</td>${cols.map((id, i) => {
      const na = !hasHold(id);
      return `<td class="c${i === 0 ? ' first' : ''}${i === 4 ? ' last' : ''}${na ? ' na-x' : ''}">${id === 'HOLD2' ? '<span class="a321">FOR A321 ONLY</span>' : ''}${na ? LIR_XLINE : cellOf(id)}${label.includes('DEPARTURE') && ['HOLD5','HOLD4','HOLD1'].includes(id) ? '<span class="door">DOOR</span>' : ''}</td>`;
    }).join('')}<td class="tot">${tot}</td></tr>`;
  const arr = d.arrival;
  const hn = id => 'h' + id.slice(4);
  const notifRows = ['Spillable Battery on WCHC', 'Non Spillable Wet Battery or battery which comply with Special Provision A123 or A199',
    'Non-removable Lithium Battery on WCHC', 'Removed Lithium Battery from WCHC', 'Barometer'];
  const notoc = '<span class="chk"><span class="box"></span>Refer to NOTOC</span><span class="chk"><span class="box"></span>N/A</span>';
  return `
  <table class="hdr"><tr>
    <td class="logo"><img src="/static/img/lir/thai-airasia.png" alt="Thai AirAsia"></td>
    <td class="title">LOADING INSTRUCTION/REPORT (LIR)</td>
    <td class="formno"><div><span>FORM NO.</span><span>TAA/RGE/F/003</span></div><div><span>REV.</span><span>04 / 15MAR23</span></div></td>
  </tr></table>
  <div class="body">
    <div>
      <table class="info">
        <tr><td colspan="3" style="width:50%">${cell('DATE:', V(d.date))}</td>
            <td colspan="3"><span class="lbl">A/C TYPE:</span><span class="chk">${Ck(a320)}A320-200</span><span class="chk">${Ck(!a320)}A321-200</span></td></tr>
        <tr><td colspan="3">${cell('FLIGHT NO.:', V(d.flight, 'me'))}</td><td colspan="3">${cell('A/C REG.:', V(d.reg))}</td></tr>
        <tr><td colspan="2">${cell('ORIGIN STN:', V('TPE'))}</td><td colspan="2">${cell('DESTINATION:', V(d.dest, 'me'))}</td><td colspan="2">${cell('TOB', slot3(px && px.t))}</td></tr>
        <tr><td colspan="2">${cell('PAX ZONE OA:', slot3(px && px.z[0]))}</td><td colspan="2">${cell('PAX ZONE OB:', slot3(px && px.z[1]))}</td><td colspan="2">${cell('PAX ZONE OC:', slot3(px && px.z[2]))}</td></tr>
        <tr><td colspan="3">${cell('TOTAL LUGGAGE:', slot2(d.bags))}</td><td colspan="3"${d.cargo[0] || d.cargo[1] ? '' : ' class="lir-x"'}>${cell('TOTAL CARGO:', slot2(d.cargo))}${d.cargo[0] || d.cargo[1] ? '' : LIR_XLINE}</td></tr>
      </table>
      <table class="si"><tr><td><span class="lbl">SPECIAL INSTRUCTION (SI):</span>${d.si.map(t => V(t)).join('')}</td></tr></table>
      <table class="notif">
        <tr><th colspan="2" class="grey" style="font-size:11px">SPECIAL NOTIFICATION:</th></tr>
        <tr><th class="dark">Special Loading</th><th class="dark">Loaded Location</th></tr>
        <tr><td>Dangerous Goods Cargo</td><td class="loc">${notoc}</td></tr>
        <tr><td>Special Cargo</td><td class="loc">${notoc}</td></tr>
        ${notifRows.map(t => `<tr><td>${t}</td><td class="loc"></td></tr>`).join('')}
        <tr><td colspan="2" class="code"><b>INFORMATIONS CODE:</b><div class="g"><span>B - BAGGAGE</span><span>C - CARGO</span><span>D - CREW BAGGAGE</span><span>M - MAIL</span></div></td></tr>
      </table>
    </div>
    <div>
      <table class="lim">
        <tr><td rowspan="2" class="blank"></td><th class="dark">BULK</th><th class="dark" colspan="2">AFT CARGO</th><th class="dark" colspan="2">FWD CARGO</th><th class="dark big" rowspan="2" style="width:115px">TOTAL</th></tr>
        <tr><th class="dark">COMPARTMENT 5</th><th class="dark">COMPARTMENT 4</th><th class="dark">COMPARTMENT 3</th><th class="dark">COMPARTMENT 2</th><th class="dark">COMPARTMENT 1</th></tr>
        <tr><td class="ac">A320 - 214/216 CEO<br>(180 SEAT)</td><td class="grey">MAX: 1,497 KG</td><td class="grey" rowspan="2">MAX: 2,110 KG</td><td class="grey" rowspan="2">MAX: 2,426 KG</td><td class="grey na" rowspan="2">NOT APPLICABLE<br>FOR A320</td><td class="grey" rowspan="2">MAX: 3,402 KG</td><td class="grey">9,435 KG</td></tr>
        <tr><td class="ac">A320 - 251 NEO<br>A320 - 216 CEO<br>(186 SEAT)</td><td class="grey">MAX: 500 KG</td><td class="grey">8,438 KG</td></tr>
        <tr><td class="ac">A321 NEO<br>(236 SEAT)</td><td class="grey">MAX: 800 KG</td><td class="grey">MAX: 2,083 KG</td><td class="grey">MAX: 3,587 KG</td><td class="grey">MAX: 3,468 KG</td><td class="grey">MAX: 2,202 KG</td><td class="grey">12,140 KG</td></tr>
      </table>
      <table class="load">
        <tr><td rowspan="2" class="blank"></td><th class="dark">BULK</th><th class="dark" colspan="2">AFT CARGO</th><th class="dark" colspan="2">FWD CARGO</th><th class="dark" rowspan="2" style="font-size:12px;width:115px">TOTAL</th></tr>
        <tr><th class="dark cmp">COMPARTMENT 5</th><th class="dark cmp">COMPARTMENT 4</th><th class="dark cmp">COMPARTMENT 3</th><th class="dark cmp">COMPARTMENT 2</th><th class="dark cmp">COMPARTMENT 1</th></tr>
        ${row('ARRIVAL LOAD', id => arr ? V(arr[hn(id)] ?? '', 'big') : '', arr ? V(arr.total ?? '', 'big') : '')}
        ${row('LOADING<br>INSTRUCTION', id => V((d.holds[id] || {}).kg || '—', 'big'), sum ? V(sum, 'big') : '')}
        ${row('DEPARTURE<br>LOAD REPORT', id => { const h = d.holds[id] || {}; return V(h.kg || 0, 'big') + V(codes(h), 'code2'); }, sum ? V(sum, 'big') : '')}
      </table>
      <div class="foot">
        <div><div class="fh">PREPARED BY:</div>
          <div class="fb"><p>Name and Signature of Load Planner / Load Sheet Agent</p>
            <div class="sigrow" style="margin-top:26px">Signature:<span class="line"></span></div>
            <div class="sigrow">Name:<span class="line"></span>Local Time:<span class="line" style="max-width:60px"></span></div></div>
          <div class="remark"><b>REMARK:</b><br>- Please tick ( / ) at specific place.<br>- The empty box, shall be indicated with a dash (-) or N/A<br>- Shall be conducted cargo hold security check prior to loading</div></div>
        <div><div class="fh">CARGO HOLD SECURITY CHECK:</div>
          <div class="fb"><p>AIRCRAFT SECURITY CHECKED HAS BEEN CONDUCTED IN THE CARGO HOLD AND ADJACENT AREA. CONFIRMED THAT THERE IS NO SUSPICIOUS OR PROHIBITED ARTICLES PRESENTED. IN CASE WHERE ANY OF THE SUSPICIOUS OR PROHIBITED ARTICLES ARE OBSERVED, THE EXACT LOCATION OF THE SUSPICIOUS OR PROHIBITED ARTICLES SHALL BE IMMEDIATELY NOTIFY TO THE PILOT IN COMMAND / SECURITY STAFF.</p>
            <div class="under" style="margin-top:auto">Signature of person responsible for loading</div></div></div>
        <div><div class="fh">FINALIZED BY:</div>
          <div class="fb"><p>THIS AIRCRAFT BEEN LOADED IN ACCORDANCE WITH THESE INSTRUCTION INCLUDING THE DEVIATIONS SHOWN ON THE REPORT.<br>THE LOAD HAS BEEN SECURED IN ACCORDANCE WITH COMPANY REGULATIONS.</p>
            <p style="margin-top:10px">Name and Signature of loading supervisor or person responsible for loading:</p>
            <div class="two"><div class="under">Name</div><div class="under">Signature</div></div>
            <div class="sigrow" style="margin-top:22px">Accepted by:<span class="line"></span></div>
            <div style="text-align:right;font-size:8.5px;margin-top:2px">Signature of PIC</div></div></div>
      </div>
    </div>
  </div>`;
}

/* AK 紙本上的 A321 機身圖（機尾在左、機頭在右，5／4／3 後貨艙、2／1 前貨艙） */
const LIR_AK_PLANE = '<svg viewBox="0 0 907 168" aria-hidden="true"> <path d="M17 51 C 30 44, 45 40, 60 37 C 95 31, 130 28, 160 27 L 752 26 C 790 27, 822 33, 842 40 C 860 47, 873 56, 877 66 C 878 72, 868 80, 852 86 C 820 95, 790 98, 752 99 L 202 103 C 160 102, 120 96, 90 86 C 60 76, 35 66, 17 58 C 12 56, 12 53, 17 51 Z" fill="#fff" stroke="#111" stroke-width="1.4"/> <path d="M20 55 L 124 60 L 84 49" fill="none" stroke="#111" stroke-width="1.2"/> <rect x="164" y="41" width="18" height="32" fill="#fff" stroke="#111" stroke-width="1.2"/> <rect x="349" y="46" width="16" height="27" fill="#fff" stroke="#111" stroke-width="1.2"/> <rect x="495" y="49" width="12" height="17" fill="#fff" stroke="#111" stroke-width="1.2"/> <rect x="512" y="49" width="12" height="17" fill="#fff" stroke="#111" stroke-width="1.2"/> <rect x="770" y="36" width="18" height="32" fill="#fff" stroke="#111" stroke-width="1.2"/> <path d="M812 52 L 836 50 C 842 50, 845 53, 842 56 L 816 57 C 811 57, 810 53, 812 52 Z" fill="#fff" stroke="#111" stroke-width="1.1"/> <rect x="197" y="81" width="32" height="20" fill="#ef4a24"/> <rect x="232" y="84" width="14" height="16" fill="#fff" stroke="#111" stroke-width="1.1"/> <rect x="248" y="81" width="44" height="20" fill="#ef4a24"/> <rect x="292" y="78" width="33" height="26" fill="#fff" stroke="#111" stroke-width="1.1" stroke-dasharray="3 2"/> <rect x="325" y="81" width="85" height="20" fill="#ef4a24"/> <rect x="580" y="70" width="84" height="24" fill="#ef4a24"/> <rect x="664" y="70" width="38" height="24" fill="#ef4a24"/> <line x1="664" y1="70" x2="664" y2="94" stroke="#7a2a16" stroke-width="1"/> <rect x="702" y="65" width="43" height="31" fill="#fff" stroke="#111" stroke-width="1.1" stroke-dasharray="3 2"/> <g stroke="#111" stroke-width="1.6"> <line x1="198" y1="118" x2="198" y2="150"/><line x1="259" y1="118" x2="259" y2="150"/><line x1="327" y1="118" x2="327" y2="150"/><line x1="412" y1="118" x2="412" y2="150"/> <line x1="585" y1="116" x2="585" y2="148"/><line x1="669" y1="116" x2="669" y2="148"/><line x1="749" y1="116" x2="749" y2="148"/> </g> <g font-family="Arial, sans-serif" font-weight="700" font-size="22" text-anchor="middle" fill="#111"> <text x="228" y="143">5</text><text x="293" y="143">4</text><text x="369" y="143">3</text> <text x="627" y="141">2</text><text x="709" y="141">1</text> </g> </svg>';
/* AK（A321 LIR，MAA/GOP/F/001 Rev.01）：同一份資料換 AirAsia 版型 */
function lirHtmlAk(d) {
  const V = (t, c = '') => t === '' || t == null ? '' : `<div class="val ${c}">${esc(String(t))}</div>`;
  const cols = ['HOLD5', 'HOLD4', 'HOLD3', 'HOLD2', 'HOLD1'];
  const hasHold = id => AC[d.ac].holds.some(h => h.id === id);
  const sum = round1(cols.reduce((n, id) => n + ((d.holds[id] || {}).kg || 0), 0));
  const arr = d.arrival, hn = id => 'h' + id.slice(4);
  const row = (label, cellOf, tot) => `<tr><td class="k-rh">${label}</td>${cols.map(id => `<td class="k-c">${hasHold(id) ? cellOf(id) : ''}</td>`).join('')}<td class="k-c">${tot}</td></tr>`;
  const head = '<tr><td class="k-rh k-none"></td><th>Cargo Compartment 5</th><th>Cargo Compartment 4</th><th>Cargo Compartment 3</th><th>Cargo Compartment 2</th><th>Cargo Compartment 1</th>';
  const F = (lbl, v, cls = '') => `<span class="lbl">${lbl}</span>${v}`;
  const px = d.pax;
  return `
  <div class="k-internal">INTERNAL</div>
  <table class="k-hdr"><tr>
    <td class="k-logo"><img src="/static/img/lir/airasia.png" alt="AirAsia"></td>
    <td class="k-title">A321 Loading Instruction Report (LIR)</td>
    <td class="k-rec"><div><b>Rec. No.:</b></div><div><b>Page:</b><span style="margin-left:40px">1 of 1</span></div></td>
  </tr></table>
  <div class="k-body">
    <div>
      <table class="k-info">
        <tr><td colspan="3" style="width:50%">${F('DATE:', V(d.date))}</td><td colspan="3">${F('STATION:', V('TPE'))}</td></tr>
        <tr><td colspan="3">${F('FLIGHT:', V(d.flight, 'me'))}</td><td colspan="3">${F('DESTINATION:', V(d.dest, 'me'))}</td></tr>
        <tr><td colspan="2">${F('A/C REG:', V(d.reg))}</td><td colspan="4">${F('LOAD PLANNER NAME:', V(d.lp, 'me'))}</td></tr>
        <tr><td colspan="2">${F('A/C REG.:', V(d.reg))}</td><td colspan="4">${F('PIC NAME:', '')}</td></tr>
        <tr class="k-pax"><td colspan="2">${F('ADULT:', V(px ? px.t.a : ''))}</td><td colspan="2">${F('CHILD:', V(px ? px.t.c : ''))}</td><td colspan="2">${F('INFANT:', V(px ? px.t.i : ''))}</td></tr>
        <tr class="k-tob"><td colspan="2" style="width:30%">${F('TOB:', V(px ? px.tp : ''))}</td>
          <td><span class="lbl">PAX ZONE OA<span class="k-max">(MAX: 102 PAX)</span></span>${V(px ? px.zp[0] : '')}</td>
          <td colspan="2"><span class="lbl">PAX ZONE OB<span class="k-max">(MAX: 65 PAX)</span></span>${V(px ? px.zp[1] : '')}</td>
          <td><span class="lbl">PAX ZONE OC<span class="k-max">(MAX: 69 PAX)</span></span>${V(px ? px.zp[2] : '')}</td></tr>
        <tr class="k-tot"><td colspan="2"${d.cargo[0] || d.cargo[1] ? '' : ' class="lir-x"'}>${F('TOTAL CARGO<br>(WEIGHT KG):', d.cargo[0] || d.cargo[1] ? V([d.cargo[0] ? d.cargo[0] + 'P' : '', d.cargo[1] ? d.cargo[1] + 'KG' : ''].filter(Boolean).join(' / ')) : '')}${d.cargo[0] || d.cargo[1] ? '' : LIR_XLINE}</td>
          <td colspan="3">${F('TOTAL LUGGAGE<br>(PCS/WEIGHT KG):', d.bags[0] ? V(`${d.bags[0]}P / ${d.bags[1]}KG`) : '')}</td>
          <td>${F('TOTAL WEIGHT:', sum ? V(sum) : '')}</td></tr>
      </table>
      <table class="k-si"><tr><td><span class="lbl">SPECIAL INSTRUCTION (SI):</span>${d.si.map(t => V(t)).join('')}</td></tr></table>
      <div class="k-notes">* Please tick (√) at specific place<br>* If empty box, please indicate with a dash (-)</div>
      <div class="k-ver">Sep 2019</div>
    </div>
    <div>
      <div class="k-plane">${LIR_AK_PLANE}</div>
      <table class="k-spec">
        ${head}<th>TOTAL</th></tr>
        <tr><td class="k-rh">VOL (m³)</td><td>5.92 m³</td><td>8.47 m³</td><td>14.56 m³</td><td>13.95 m³</td><td>8.86 m³</td><td>51.76 m³</td></tr>
        <tr><td class="k-rh">SIZE (m)</td><td>3.24 (L) x 1.24 (H) x 2.63 (W)</td><td colspan="2">8.15 (L) x 1.24 (H) x 2.63 (W)</td><td colspan="2">8.15 (L) x 1.24 (H) x 2.63 (W)</td><td>-</td></tr>
        <tr><td class="k-rh">DOOR (m)</td><td>.86 m x .94 m</td><td colspan="2">1.23 m x 1.82 m</td><td colspan="2">1.23 m x 1.82 m</td><td>-</td></tr>
        <tr class="k-mx"><td class="k-rh">A321neo (kg)</td><td>MAX: 800 kg</td><td>MAX: 2,083 kg</td><td>MAX: 3,587 kg</td><td>MAX: 3,468 kg</td><td>MAX: 2,202 kg</td><td>12,140 kg</td></tr>
      </table>
      <table class="k-load">
        ${head}<th class="k-tw">TOTAL WEIGHT</th></tr>
        ${row('ARRIVAL LOAD', id => arr ? V(arr[hn(id)] ?? '', 'big') : '', arr ? V(arr.total ?? '', 'big') : '')}
        ${row('LOADING<br>INSTRUCTIONS', id => V((d.holds[id] || {}).kg || 0, 'big'), sum ? V(sum, 'big') : '')}
        ${row('DEPARTURE<br>LOAD', id => { const h = d.holds[id] || {}; return V(h.kg || 0, 'big') + V(lirCodes(h), 'code2'); }, sum ? V(sum, 'big') : '')}
      </table>
      <div class="k-bottom">
        <div class="k-sig"><div class="k-bh">SIGNATURE</div>
          <p>THIS AIRCRAFT BEEN LOADED IN ACCORDANCE WITH THESE INSTRUCTION INCLUDING THE DEVIATIONS SHOWN ON THE REPORT. THE LOAD HAS BEEN SECURED IN ACCORDANCE WITH COMPANY REGULATIONS.</p>
          <div class="k-two"><div>Load Planner Signature<div class="k-dots"></div>Time:</div><div>PIC Signature<div class="k-dots"></div>Time:</div></div></div>
        <div><div class="k-bh">INFORMATION CODES</div>
          <div class="k-codes">B - Baggage<br>C - Cargo<br>D - Crew Baggage<br>E - Equipment<br>F - F/C Baggage<br>J - Priority Bags<br>M - Mail<br>S - Sort</div></div>
      </div>
      <div class="k-foot"><span class="k-pilot">PILOT</span><span>MAA/GOP/F/001 Rev.01</span></div>
    </div>
  </div>`;
}

/* Z2（Philippines AirAsia A320 Loading Instruction and Break-up Form，PAA/GOP/F-007 Rev. 01）：只有出發各艙，沒有 ARRIVAL／LOADING INSTRUCTION 列 */
function lirHtmlZ2(d) {
  const V = (t, c = '') => t === '' || t == null ? '' : `<div class="val ${c}">${esc(String(t))}</div>`;
  const T = on => on ? '<span class="z-tick">✓</span>' : '';
  const s180 = d.seats === 180, s186 = d.seats === 186;
  const H = id => d.holds[id] || {};
  const kg = id => H(id).kg || 0;
  const reg = (d.reg || '').replace(/^RP-?C?-?/, '');
  const fno = (d.flight || '').replace(/^Z2\s*/i, '');
  const px = d.pax;
  const hold = (id, n, door) => `<td><span class="z-hn">HOLD ${n}</span>${V(kg(id), 'big')}${V(lirCodes(H(id)), 'code2')}${door ? `<span class="z-door">${door}</span>` : ''}</td>`;
  return `
  <div class="z-head"><div class="z-brand">PHILIPPINES<img src="/static/img/lir/airasia.png" alt="AirAsia"></div><h1>LOADING INSTRUCTION AND BREAK-UP FORM AIRBUS A320</h1></div>
  <table class="z-top"><tr>
    <td style="width:20%"><span class="lbl">STATION</span>${V('TPE')}</td>
    <td class="z-pfx" style="width:20%"><span class="lbl">A/C REG.</span><span class="z-pre">RP-C</span>${V(reg)}</td>
    <td class="z-pfx" style="width:19%"><span class="lbl">FLIGHT NO.</span><span class="z-pre">Z2</span>${V(fno, 'me')}</td>
    <td style="width:22%"><span class="lbl">DESTINATION</span>${V(d.dest, 'me')}</td>
    <td><span class="lbl">DATE</span>${V(d.date)}</td>
  </tr></table>
  <div class="z-zone"><b>PASSENGER ZONING</b>
    <span class="z-opt"><span class="z-box">${T(s180)}</span><span class="z-t">180 Passenger</span></span>
    <span class="z-opt" style="margin-left:120px"><span class="z-box">${T(s186)}</span><span class="z-t">186 Passenger</span></span></div>
  <table class="z-pax">
    <tr><th class="z-none"></th><th>ZONE A <span>(Rows 1-10)</span></th><th>ZONE B <span>(Rows 11-21)</span></th>
      <th><div class="z-zc">ZONE C <small>Rows 22-31 (180Y) <span class="z-sbox">${T(s180)}</span><br>Rows 22-32 (186Y) <span class="z-sbox">${T(s186)}</span></small></div></th>
      <th>TOTAL</th><th rowspan="5" class="z-tp">TOTAL PASSENGER${px ? V(px.tp) : ''}</th></tr>
    ${[['ADULT', 'a'], ['CHILD', 'c'], ['INFANT', 'i']].map(([r, k]) => `<tr><td class="z-rh">${r}</td>${[0, 1, 2].map(i => `<td>${px ? V(px.z[i][k]) : ''}</td>`).join('')}<td>${px ? V(px.t[k]) : ''}</td></tr>`).join('')}
    <tr><td class="z-rh">TOTAL</td>${[0, 1, 2].map(i => `<td>${px ? V(px.zp[i]) : ''}</td>`).join('')}<td class="z-dk"></td></tr>
  </table>
  <div class="z-deph">DEPARTURE LOADING</div>
  <div class="z-dep">
    <div>
      <table class="z-holds"><tr>${hold('HOLD5', 5)}${hold('HOLD4', 4, 'AFT DOOR SIDE')}${hold('HOLD3', 3)}${hold('HOLD1', 1, 'FWD DOOR SIDE')}</tr></table>
      <table class="z-tot"><tr>${[5, 4, 3, 1].map(n => `<td>TOTAL HOLD ${n}:${V(kg('HOLD' + n))}</td>`).join('')}</tr></table>
      <table class="z-mx">
        <tr><td class="z-ck"><span class="z-sbox">${T(s180)}</span></td><td>MAX 1497 KGS (180Y)</td><td rowspan="2" style="width:25%">MAX 2110 KGS</td><td rowspan="2" style="width:25%">MAX 2426 KGS</td><td rowspan="2" style="width:25%">MAX 3402 KGS</td></tr>
        <tr><td class="z-ck"><span class="z-sbox">${T(s186)}</span></td><td>MAX 500 KGS (186Y)</td></tr>
      </table>
    </div>
    <div class="z-arrow"><svg viewBox="0 0 64 420" preserveAspectRatio="none" aria-hidden="true"><polygon points="2,90 30,90 30,0 62,210 30,420 30,330 2,330" fill="#7d7d7d" stroke="#111" stroke-width="1"/><g font-family="Arial" font-weight="700" font-size="26" fill="#111" text-anchor="middle"><text x="24" y="170">F</text><text x="24" y="215">W</text><text x="24" y="260">D</text></g></svg></div>
  </div>
  <div class="z-bottom">
    <div class="z-si"><b>SPECIAL INSTRUCTIONS</b>${d.si.map(t => V(t)).join('')}</div>
    <div class="z-acc"><div>This aircraft has been loaded in accordance with these instructions including the deviations.<br>Bulk load and lashing equipment have been secured in accordance with company regulations.</div>
      <div class="z-nm">Name and Signature:<i></i></div><div class="z-rl">Ramp Team Leader or Loading Supervisor</div></div>
    <div class="z-pic"><div>Flight crew agreed and accepted the final loading instruction of this flight.</div><div class="z-pnm">Pilot Name and Signature</div></div>
  </div>
  <div class="z-rem"><span>IMPORTANT REMINDER:&nbsp; TICK THE 186 PASSENGERS AND 500KGS MAX LOAD IN HOLD 5 WHEN THE AIRCRAFT CONFIGURATION IS 186 PAX</span><span class="z-no">PAA/GOP/F-007 Rev. 01</span></div>
  <div class="z-pages"><span>Page 1: Pilot in Command (White)</span><span>Page 2: Ramp Team Leader (Blue)</span><span>Page 3: Guest Service (Pink)</span></div>`;
}
function lirRender() {
  const d = lirData();
  const sheet = document.getElementById('lirSheet');
  sheet.className = 'lir-sheet' + (d.airline === 'AK' ? ' ak' : d.airline === 'Z2' ? ' z2' : '');
  sheet.innerHTML = d.airline === 'AK' ? lirHtmlAk(d) : d.airline === 'Z2' ? lirHtmlZ2(d) : lirHtml(d);
  const lp = document.getElementById('lirLp');
  lp.closest('.lir-f').hidden = d.airline !== 'AK';
  if (document.activeElement !== lp) lp.value = d.lp;
  const fl = document.getElementById('lirFlight'), ds = document.getElementById('lirDest');
  if (document.activeElement !== fl) fl.value = d.flight;
  if (document.activeElement !== ds) ds.value = d.dest;
  const p = lirParsed();
  /* 表上重量會少算的情況：行李沒分配完；Z2 只飛 A320，選成 A321 就是機型選錯 */
  const assigned = Object.values(holdPcs).reduce((a, b) => a + b, 0);
  const left = v('totalPcs') ? v('totalPcs') - assigned : 0;
  const warn = [
    left > 0 ? `${left} PCS not assigned to any hold — holds below do not add up to TOTAL LUGGAGE` : left < 0 ? `Holds have ${-left} PCS more than TOTAL LUGGAGE — check the numbers` : '',
    d.airline === 'Z2' && d.ac !== 'A320' ? 'Z2 flies A320 only — switch TYPE to A320' : '',
  ].filter(Boolean).join(' · ');
  const note = document.getElementById('lirNote');
  note.classList.toggle('warn', !!warn);
  note.textContent = warn || (d.airline === 'Z2'   // Z2 表沒有 ARRIVAL LOAD
    ? (!p ? 'LDM not read yet — A/C REG and 180 / 186 left blank' : !d.seats ? 'Seat count not found in the LDM — tick 180 / 186 by hand' : '')
    : !p ? 'LDM not read yet — ARRIVAL LOAD and A/C REG left blank'
    : !p.arrival ? 'ARRIVAL LOAD not found in the LDM — fill it by hand' : 'ARRIVAL LOAD from LDM: ' + (p.arrival.quote || '').replace(/\n/g, ' · '));
  lirScale();
}
function lirScale() {
  const wrap = document.getElementById('lirWrap'), sh = document.getElementById('lirSheet'), box = document.getElementById('lirBox');
  if (!wrap || !sh) return;
  /* FIT：電腦整張塞進畫面（寬高取小的）；手機（直拿或橫拿，畫面矮）只看寬度，往下捲 */
  const sw = (wrap.clientWidth - 16) / sh.offsetWidth, shh = (wrap.clientHeight - 8) / sh.offsetHeight;
  const s = _lirFit ? Math.min(1, sw, wrap.clientHeight >= 500 && wrap.clientWidth >= 600 ? shh : sw) : 1;
  sh.style.transform = `scale(${s})`;
  box.style.width  = sh.offsetWidth * s + 'px';
  box.style.height = sh.offsetHeight * s + 'px';
  document.getElementById('lirZoom').textContent = _lirFit ? '100%' : 'FIT';
}
function lirToggleZoom() { _lirFit = !_lirFit; lirScale(); }
/* LIR 存成高畫質 PNG（表單原寬 ×3，約 3000px）：AA STAFF App 走原生分享通道，手機瀏覽器叫出分享選單（LINE、存到照片…），
   不支援分享就直接下載，都不行（其他 App 內建瀏覽器）就打開預覽長按存圖。html2canvas 用到才從 CDN 載 */
let _h2c = null;
function lirLoadH2c() {
  if (window.html2canvas) return Promise.resolve(window.html2canvas);
  if (!_h2c) _h2c = new Promise((ok, bad) => {
    const sc = document.createElement('script');
    sc.src = 'https://cdn.jsdelivr.net/npm/html2canvas@1.4.1/dist/html2canvas.min.js';
    sc.onload = () => ok(window.html2canvas);
    sc.onerror = () => { _h2c = null; bad(new Error('Could not load the image tool — check the connection')); };
    document.head.appendChild(sc);
  });
  return _h2c;
}
async function lirShare() {
  const btn = document.getElementById('lirShareBtn'), label = btn.innerHTML;
  btn.disabled = true; btn.innerHTML = '<i class="bi bi-hourglass-split"></i> SAVING…';
  try {
    const h2c = await lirLoadH2c();
    const sh = document.getElementById('lirSheet');
    await Promise.all([...sh.querySelectorAll('img')].map(im => im.complete ? 0 : new Promise(r => { im.onload = im.onerror = r; })));
    const canvas = await h2c(sh, {
      scale: 3, backgroundColor: '#ffffff', useCORS: true, logging: false,
      width: sh.offsetWidth, height: sh.offsetHeight, windowWidth: sh.offsetWidth + 40,
      onclone: doc => { const c = doc.getElementById('lirSheet'); c.style.transform = 'none'; },
    });
    const blob = await new Promise(r => canvas.toBlob(r, 'image/png'));
    if (!blob) throw new Error('Image too large for this device');
    const d = lirData();
    const name = `LIR_${(d.flight || lirActive().split('/')[0] || 'FLIGHT').replace(/[^A-Z0-9]/gi, '')}_${lirDate()}.png`;
    /* AA STAFF App：WKWebView 沒有網頁分享／下載，把圖交給 App 叫出原生分享選單 */
    const aa = window.webkit && window.webkit.messageHandlers && window.webkit.messageHandlers.aaShare;
    if (aa) {
      const b64 = await new Promise((ok, bad) => { const fr = new FileReader(); fr.onload = () => ok(String(fr.result).split(',')[1]); fr.onerror = bad; fr.readAsDataURL(blob); });
      aa.postMessage({ name, data: b64 });
      return;
    }
    const file = new File([blob], name, { type: 'image/png' });
    if (navigator.canShare && navigator.canShare({ files: [file] })) {
      try { await navigator.share({ files: [file], title: name.replace('.png', '') }); }
      catch (e) { if (e.name !== 'AbortError') throw e; }
      return;
    }
    const url = URL.createObjectURL(blob);
    const ua = navigator.userAgent;
    const inApp = /iPhone|iPad|iPod/.test(ua) && !/Safari\//.test(ua);   // 其他 iOS App 內建 WebView（沒有 aaShare 通道）不能下載
    if (inApp) { openImgModal(url, 'Long-press the image to save'); return; }
    const a = document.createElement('a');
    a.href = url; a.download = name; document.body.appendChild(a); a.click(); a.remove();
    setTimeout(() => URL.revokeObjectURL(url), 60000);
  } catch (e) {
    alertLir(e.message || 'Could not save the LIR');
  } finally {
    btn.disabled = false; btn.innerHTML = label;
  }
}
function alertLir(msg) {
  const n = document.getElementById('lirNote');
  n.classList.add('warn'); n.textContent = 'SHARE failed: ' + msg;
}
function openLir() {
  if (!Object.keys(_lirHold).length && v('totalPcs')) renderResult();
  document.getElementById('lirOverlay').classList.add('open');
  lockScroll();
  lirRender();
}
function closeLir() {
  document.getElementById('lirOverlay').classList.remove('open');
  unlockScroll();
}
window.addEventListener('resize', () => { if (document.getElementById('lirOverlay')?.classList.contains('open')) lirScale(); });

/* ── LIR 旅客人數：拍 GoNow Flight Summary（或從相簿選）由 AI 讀各分區人數與行李總數；讀不到就自己填 ── */
const LIR_PAX_KEY = 'loadsheet_lir_pax';
let _paxScan = null;   // 這次照片讀到的原始結果（核對班號用）
function lirPaxAll() { try { return JSON.parse(localStorage.getItem(LIR_PAX_KEY) || '{}') || {}; } catch (e) { return {}; } }
function lirPax() { return lirPaxAll()[lirOvKey()] || null; }   // { z:[{a,c,i}×3] }，a = Male + Female
function lirPaxSave(p) {
  const all = lirPaxAll(), key = lirOvKey();
  if (p) all[key] = p; else delete all[key];
  const keys = Object.keys(all); if (keys.length > 40) delete all[keys[0]];
  try { localStorage.setItem(LIR_PAX_KEY, JSON.stringify(all)); } catch (e) {}
}
/* 分區與合計：沒填的格子是 null（表上留白） */
function lirPaxCalc(p) {
  if (!p || !p.z) return null;
  const n = x => (x === '' || x == null ? null : +x);
  const z = p.z.map(r => ({ a: n(r.a), c: n(r.c), i: n(r.i) }));
  const sum = k => z.some(r => r[k] != null) ? z.reduce((s, r) => s + (r[k] || 0), 0) : null;
  const t = { a: sum('a'), c: sum('c'), i: sum('i') };
  const pi = r => r.a == null && r.c == null && r.i == null ? '' : `${(r.a || 0) + (r.c || 0)}+${r.i || 0}`;   // 人數+嬰兒
  return { z, t, zp: z.map(pi), tp: pi(t) };
}

function lirPaxOpen() {
  _paxScan = null;
  const p = lirPax();
  const g = (i, k) => p && p.z && p.z[i] && p.z[i][k] != null ? p.z[i][k] : '';
  document.querySelectorAll('#paxGrid input[data-z]').forEach(el => { el.value = g(+el.dataset.z, el.dataset.k); });
  /* BAGS 先帶出發行李已填的總件數／總重量；讀 GoNow 照片時會被照片的數字蓋掉 */
  document.getElementById('paxBagPcs').value = (document.getElementById('totalPcs').value || '').trim();
  document.getElementById('paxBagKg').value = (document.getElementById('totalKg').value || '').trim();
  lirPaxStatus('', '');
  lirPaxTotals();
  document.getElementById('paxPanel').classList.add('open');
}
function lirPaxClose() { document.getElementById('paxPanel').classList.remove('open'); }
function lirPaxStatus(msg, cls) { const el = document.getElementById('paxStatus'); el.textContent = msg; el.className = 'pax-status ' + (cls || ''); }
function lirPaxRead() {
  const z = [0, 1, 2].map(i => {
    const v = k => { const el = document.querySelector(`#paxGrid input[data-z="${i}"][data-k="${k}"]`); const t = el.value.trim(); return t === '' ? null : Math.max(0, parseInt(t, 10) || 0); };
    return { a: v('a'), c: v('c'), i: v('i') };
  });
  return z.every(r => r.a == null && r.c == null && r.i == null) ? null : { z };
}
function lirPaxTotals() {
  const c = lirPaxCalc(lirPaxRead());
  ['a', 'c', 'i'].forEach(k => { document.getElementById('paxT' + k).textContent = c && c.t[k] != null ? c.t[k] : '—'; });
  document.getElementById('paxTp').textContent = c ? c.tp : '—';
}
/* 照片縮到長邊 1600px 的 JPEG 再上傳（Vercel 上限 4.5 MB） */
function lirPaxShrink(file) {
  return new Promise((ok, bad) => {
    const url = URL.createObjectURL(file), img = new Image();
    img.onload = () => {
      const s = Math.min(1, 1600 / Math.max(img.naturalWidth, img.naturalHeight));
      const cv = document.createElement('canvas');
      cv.width = Math.round(img.naturalWidth * s); cv.height = Math.round(img.naturalHeight * s);
      cv.getContext('2d').drawImage(img, 0, 0, cv.width, cv.height);
      URL.revokeObjectURL(url);
      ok(cv.toDataURL('image/jpeg', 0.85).split(',')[1]);
    };
    img.onerror = () => { URL.revokeObjectURL(url); bad(new Error('Could not open this photo')); };
    img.src = url;
  });
}
async function lirPaxFile(input) {
  const file = input.files && input.files[0];
  input.value = '';
  if (!file) return;
  lirPaxStatus('Reading GoNow photo (~10 s)…', 'busy');
  try {
    const image = await lirPaxShrink(file);
    const res = await fetch('/api/loadsheet/pax', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ image, mime: 'image/jpeg' }) });
    const data = await res.json();
    if (!res.ok) throw new Error(data.error || 'Recognition failed');
    if (!data.found) { lirPaxStatus('Not a GoNow Flight Summary — try another photo or type the numbers below', 'warn'); return; }
    _paxScan = data;
    const set = (i, k, val) => { const el = document.querySelector(`#paxGrid input[data-z="${i}"][data-k="${k}"]`); el.value = val == null ? '' : val; };
    [0, 1, 2].forEach(i => {
      const z = data.zones[i] || {};
      const adult = z.male == null && z.female == null ? null : (z.male || 0) + (z.female || 0);
      set(i, 'a', adult); set(i, 'c', z.child); set(i, 'i', z.infant);
    });
    /* 照片讀到的行李數字蓋掉原本帶入的出發行李；照片上讀不到就保留原本的 */
    const bg = data.bags || {};
    if (bg.pcs != null) document.getElementById('paxBagPcs').value = bg.pcs;
    if (bg.kg != null) document.getElementById('paxBagKg').value = bg.kg;
    lirPaxTotals();
    /* 核對：照片班號 vs LIR 的班號；照片 Total 列 vs 分區加總 */
    const want = lirData().flight, got = data.flight;
    const c = lirPaxCalc(lirPaxRead()), t = data.total || {};
    const sumOk = !c || t.male == null || t.female == null || ((t.male + t.female) === c.t.a && (t.child == null || t.child === c.t.c) && (t.infant == null || t.infant === c.t.i));
    const miss = data.zones.length < 3 || [0, 1, 2].some(i => ['a', 'c', 'i'].some(k => document.querySelector(`#paxGrid input[data-z="${i}"][data-k="${k}"]`).value === ''));
    if (got && want && got !== want.replace(/\s/g, '')) lirPaxStatus(`Photo is ${got}, this LIR is ${want} — check it is the right flight`, 'warn');
    else if (!sumOk) lirPaxStatus('Zone numbers do not add up to the GoNow Total row — check them', 'warn');
    else if (miss) lirPaxStatus('Some boxes could not be read — fill them in', 'warn');
    else lirPaxStatus(`Read ${got || 'photo'} · check the numbers, then APPLY`, 'ok');
  } catch (e) {
    lirPaxStatus(`Could not read the photo (${e.message}) — type the numbers below`, 'warn');
  }
}
function lirPaxApply() {
  lirPaxSave(lirPaxRead());
  /* 行李總數：有填才寫進 BAGS，數字跟原本不同就重新分配 */
  const pcs = document.getElementById('paxBagPcs').value.trim(), kg = document.getElementById('paxBagKg').value.trim();
  if (pcs !== '' && kg !== '' && (+pcs !== v('totalPcs') || +kg !== v('totalKg'))) {
    document.getElementById('totalPcs').value = +pcs;
    document.getElementById('totalKg').value = +kg;
    onBagsInput();
    calcDistribution();
    lsUpdateSum();
  }
  lirPaxClose();
  lirRender();
}
function lirPaxClear() {
  document.querySelectorAll('#paxGrid input').forEach(el => { el.value = ''; });
  _paxScan = null;
  lirPaxStatus('', '');
  lirPaxTotals();
}
