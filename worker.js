// ATLAS BOT - D1 query endpoint ONLY.
// Used by storage.py (dual storage) from the single Render service.
// No Telegram proxy, no webhook forwarding, no exam serving.
//   POST /d1/query   Header: X-D1-Token: {D1_TOKEN}
//   Body: {"sql": "...", "params": [...]}

export default {
  async fetch(request, env, ctx) {
    const url = new URL(request.url);
    if (request.method === 'POST' && url.pathname === '/d1/query') {
      const token = request.headers.get('X-D1-Token') || '';
      if (!env.D1_TOKEN || token !== env.D1_TOKEN) {
        return new Response('Unauthorized', { status: 401 });
      }
      try {
        const { sql, params } = await request.json();
        const stmt = env.DB.prepare(sql);
        const bound = (params && params.length) ? stmt.bind(...params) : stmt;
        const result = await bound.all();
        return new Response(JSON.stringify({
          ok: true,
          results: result.results || [],
          meta: result.meta || {}
        }), { headers: { 'Content-Type': 'application/json' } });
      } catch (e) {
        return new Response(JSON.stringify({ ok: false, error: String(e) }), {
          status: 500, headers: { 'Content-Type': 'application/json' }
        });
      }
    }
    return new Response('Not Found', { status: 404 });
  },
};
