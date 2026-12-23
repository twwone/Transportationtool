// 只負責定時打交通助理的檢查 API；比對與推播都在 Vercel 那邊做
// 依班表只在上班時段打（省 Vercel Active CPU 免費額度），班表判斷全在 Worker 端，不吃 Vercel
const CHECK_URL = 'https://transportationtool.vercel.app/api/push/check';
// 班表原始資料（T 班別對照、MONTHS 每月代碼）放在 schedule.html，從 GitHub 讀免得打 Vercel
const SCHED_HTML = 'https://raw.githubusercontent.com/twwone/Transportationtool/main/templates/schedule.html';
// 班表頁手動調整（換班）存在 Supabase，跟 schedule.html 同一組公開金鑰與同步碼
const SUPA_URL = 'https://bqapzqdfgnoghtgdakdw.supabase.co';
const SUPA_KEY = 'sb_publishable_5Gw7rYaKnI3_fzcNpLbmwA_h0CgB7Fv';
const SYNC_KEY = 'schedule_default_v1';
const BEFORE_MIN = 30;  // 上班前 30 分鐘開始推
const AFTER_MIN = 15;   // 下班後 15 分鐘停

async function loadSchedule() {
  const html = await (await fetch(SCHED_HTML, { cf: { cacheTtl: 600 } })).text();
  const t = html.match(/const T = (\{.*?\});/);
  const m = html.match(/const MONTHS = (\{[\s\S]*?\n\});/);
  if (!t || !m) throw new Error('schedule.html 格式變了');
  const months = JSON.parse(m[1].replace(/'/g, '"').replace(/,\s*\}/, '}'));
  let overrides = {};
  try {
    const r = await fetch(`${SUPA_URL}/rest/v1/user_configs?sync_key=eq.${SYNC_KEY}&select=config`,
      { headers: { apikey: SUPA_KEY, Authorization: `Bearer ${SUPA_KEY}` } });
    const rows = await r.json();
    overrides = rows[0]?.config?.overrides || {};
  } catch {}
  return { T: JSON.parse(t[1]), months, overrides };
}

// 某天（台灣日期）的班別代碼，邏輯同 schedule.html 的 getCode
function codeOf(s, y, m, d) {
  const ov = s.overrides[`sched_overrides_${y}_${m}`];
  if (ov && ov[d] !== undefined) return ov[d];
  const codes = s.months[`${y}-${m}`];
  return codes ? codes[d - 1] : null;
}

// 回傳這天的上班區間（台灣時間的分鐘數，跨夜的下班 > 1440）；休假回 null，查不到時間回 'unknown'
function shiftOf(s, code) {
  if (!code || ['@', 'E', 'SL', 'PL'].includes(code)) return null;
  const t = s.T['B' + code.slice(1)];
  if (!t) return 'unknown';
  const mins = hm => { const [h, mi] = hm.split(':').map(Number); return h * 60 + mi; };
  const start = mins(t[0]);
  let end = mins(t[1]);
  if (end <= start) end += 1440;
  return [start, end];
}

async function onDuty(now) {
  const s = await loadSchedule();
  const tw = new Date(now + 8 * 3600e3);  // 用 UTC 欄位讀出台灣時間
  const nowMin = tw.getUTCHours() * 60 + tw.getUTCMinutes();
  // 今天的班，以及昨天跨夜還沒下班的班
  for (const [offset, base] of [[0, 0], [-1, -1440]]) {
    const d = new Date(tw.getTime() + offset * 86400e3);
    const sh = shiftOf(s, codeOf(s, d.getUTCFullYear(), d.getUTCMonth() + 1, d.getUTCDate()));
    if (sh === 'unknown') { if (offset === 0) return true; continue; }  // 不認得的代碼：今天的就當上班照推
    if (sh && nowMin >= sh[0] + base - BEFORE_MIN && nowMin <= sh[1] + base + AFTER_MIN) return true;
  }
  return false;
}

async function runCheck(env) {
  const r = await fetch(`${CHECK_URL}?token=${encodeURIComponent(env.PUSH_CRON_TOKEN)}`);
  const text = await r.text();
  console.log(r.status, text.slice(0, 300));
  return new Response(text, { status: r.status, headers: { 'content-type': 'application/json' } });
}

export default {
  async scheduled(event, env, ctx) {
    ctx.waitUntil((async () => {
      let duty = true;  // 班表讀失敗就照推，寧可多推不要漏推
      try { duty = await onDuty(event.scheduledTime); } catch (e) { console.log('班表讀取失敗，照常檢查', e.message); }
      if (duty) return runCheck(env);
      console.log('不在班，略過');
    })());
  },
  // 瀏覽器打開 Worker 網址不做任何事，避免被拿來狂打 Notion
  async fetch() {
    return new Response('aa-push-cron', { status: 200 });
  },
};
