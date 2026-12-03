// 只負責定時打交通助理的檢查 API；比對與推播都在 Vercel 那邊做
const CHECK_URL = 'https://transportationtool.vercel.app/api/push/check';

async function runCheck(env) {
  const r = await fetch(`${CHECK_URL}?token=${encodeURIComponent(env.PUSH_CRON_TOKEN)}`);
  const text = await r.text();
  console.log(r.status, text.slice(0, 300));
  return new Response(text, { status: r.status, headers: { 'content-type': 'application/json' } });
}

export default {
  async scheduled(event, env, ctx) {
    ctx.waitUntil(runCheck(env));
  },
  // 瀏覽器打開 Worker 網址不做任何事，避免被拿來狂打 Notion
  async fetch() {
    return new Response('aa-push-cron', { status: 200 });
  },
};
