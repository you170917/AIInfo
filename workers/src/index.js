// AI Daily API Worker（plain ES module，无第三方依赖）
// 公开：/api/news, /api/news/:id, /api/tags, /api/health
// 内部（Bearer INTERNAL_TOKEN）：/api/internal/sources/sync, /api/internal/items/batch,
//   /api/internal/items/recent, /api/internal/runs, /api/internal/source-health, /api/internal/purge-cache
// 管理（Bearer ADMIN_TOKEN）：/api/admin/sources[/:id]
// 定时备份触发：Worker Cron 在每小时 :05/:15/... 检查 GitHub Actions 最近运行，超过 9 分钟未运行则 workflow_dispatch
//   （需 Secrets 配置 GITHUB_DISPATCH_TOKEN，未配置时自动跳过）

const JSON_HEADERS = { "content-type": "application/json; charset=utf-8" };
const SOURCE_TYPES = ["rss", "html", "hn", "github_trending", "huggingface", "x_account"];
const SOURCE_ID_RE = /^[a-z0-9_]+$/;

function json(data, status = 200, extra = {}) {
  return new Response(JSON.stringify(data), { status, headers: { ...JSON_HEADERS, ...extra } });
}

function errorResp(code, message, status = 400) {
  return json({ error: { code, message } }, status);
}

function withCors(resp) {
  const h = new Headers(resp.headers);
  h.set("Access-Control-Allow-Origin", "*");
  h.set("Access-Control-Allow-Methods", "GET,OPTIONS");
  h.set("Access-Control-Allow-Headers", "Content-Type");
  return new Response(resp.body, { status: resp.status, headers: h });
}

function safeJsonParse(text, fallback) {
  try {
    const v = JSON.parse(text);
    return v === null || v === undefined ? fallback : v;
  } catch {
    return fallback;
  }
}

function timingSafeEqual(a, b) {
  if (typeof a !== "string" || typeof b !== "string" || a.length !== b.length) return false;
  let diff = 0;
  for (let i = 0; i < a.length; i++) diff |= a.charCodeAt(i) ^ b.charCodeAt(i);
  return diff === 0;
}

function checkBearer(request, env, name) {
  const expected = env[name];
  if (!expected) return false;
  const header = request.headers.get("Authorization") || "";
  if (!header.startsWith("Bearer ")) return false;
  return timingSafeEqual(header.slice(7).trim(), expected);
}

function encodeCursor(publishedAt, id) {
  const raw = JSON.stringify([publishedAt, id]);
  const b64 = btoa(unescape(encodeURIComponent(raw)));
  return b64.replace(/\+/g, "-").replace(/\//g, "_").replace(/=+$/g, "");
}

function decodeCursor(cursor) {
  if (!cursor) return null;
  try {
    let t = String(cursor).replace(/-/g, "+").replace(/_/g, "/");
    t += "=".repeat((4 - (t.length % 4)) % 4);
    const arr = JSON.parse(decodeURIComponent(escape(atob(t))));
    if (Array.isArray(arr) && arr.length === 2) return { published_at: String(arr[0]), id: Number(arr[1]) };
  } catch {
    return null;
  }
  return null;
}

function toBeijingIso(value) {
  if (value === null || value === undefined || value === "") return value;
  const d = value instanceof Date ? value : new Date(value);
  if (Number.isNaN(d.getTime())) return String(value);
  const b = new Date(d.getTime() + 8 * 3600 * 1000);
  const p = (n) => String(n).padStart(2, "0");
  return `${b.getUTCFullYear()}-${p(b.getUTCMonth() + 1)}-${p(b.getUTCDate())}T${p(b.getUTCHours())}:${p(b.getUTCMinutes())}:${p(b.getUTCSeconds())}+08:00`;
}

function domainOf(url) {
  try {
    return new URL(url).hostname.replace(/^www\./, "");
  } catch {
    return "";
  }
}

async function cachedJson(request, ctx, data, maxAge = 60) {
  const cache = typeof caches !== "undefined" ? caches.default : null;
  const resp = withCors(json(data, 200, { "Cache-Control": `public, max-age=${maxAge}` }));
  if (cache && request.method === "GET") {
    try {
      ctx.waitUntil(cache.put(request, resp.clone()));
    } catch {
      /* ignore cache errors */
    }
  }
  return resp;
}

async function readCache(request, ctx) {
  const cache = typeof caches !== "undefined" ? caches.default : null;
  if (!cache || request.method !== "GET") return null;
  try {
    const hit = await cache.match(request);
    if (!hit) return null;
    return withCors(hit);
  } catch {
    return null;
  }
}

// ------------------------------------------------------------------ public API

async function handleNewsList(request, env, ctx, url) {
  if (request.method !== "GET") return errorResp("METHOD_NOT_ALLOWED", "GET only", 405);
  const cacheKey = new Request(url.toString(), { method: "GET" });
  const hit = await readCache(cacheKey, ctx);
  if (hit) return hit;

  const limit = Math.min(50, Math.max(1, parseInt(url.searchParams.get("limit") || "20", 10) || 20));
  const tag = url.searchParams.get("tag") || "";
  const vendor = url.searchParams.get("vendor") || "";
  const since = url.searchParams.get("since") || "";
  const cursor = decodeCursor(url.searchParams.get("cursor") || "");

  const where = [];
  const binds = [];
  if (tag) {
    where.push("tag = ?");
    binds.push(tag);
  }
  if (vendor) {
    where.push("vendor = ?");
    binds.push(vendor);
  }
  if (since) {
    where.push("datetime(published_at) >= datetime(?)");
    binds.push(toBeijingIso(since));
  }
  if (cursor) {
    where.push("(datetime(published_at) < datetime(?) OR (datetime(published_at) = datetime(?) AND id < ?))");
    binds.push(cursor.published_at, cursor.published_at, cursor.id);
  }
  const whereSql = where.length ? `WHERE ${where.join(" AND ")}` : "";

  const sql = `
    SELECT id, event_key, title_zh, summary_zh, tag, importance, vendor, source_id, source_name, source_type, source_url,
           published_at, score, is_ad, ad_payload_json,
           (SELECT COUNT(*) FROM item_links il WHERE il.event_key = items.event_key) AS related_links
    FROM items
    ${whereSql}
    ORDER BY datetime(published_at) DESC, id DESC
    LIMIT ?`;
  binds.push(limit + 1);
  const res = await env.DB.prepare(sql).bind(...binds).all();
  const rows = res.results || [];
  const hasMore = rows.length > limit;
  const page = rows.slice(0, limit);

  // 卡片展示所有报道来源链接：主来源在前，其余关联来源按发布时间倒序
  const linksByEvent = new Map();
  const eventKeys = page.map((r) => r.event_key).filter(Boolean);
  if (eventKeys.length) {
    const placeholders = eventKeys.map(() => "?").join(",");
    const linksRes = await env.DB.prepare(
      `SELECT event_key, source_id, source_name, source_url, title, published_at
       FROM item_links
       WHERE event_key IN (${placeholders})
       ORDER BY (published_at IS NULL), datetime(published_at) DESC, id ASC`
    )
      .bind(...eventKeys)
      .all();
    for (const l of linksRes.results || []) {
      if (!l.event_key || !l.source_url) continue;
      if (!linksByEvent.has(l.event_key)) linksByEvent.set(l.event_key, []);
      linksByEvent.get(l.event_key).push({
        id: l.source_id || "",
        name: l.source_name || "",
        url: l.source_url,
      });
    }
  }

  const items = page.map((r) => {
    const links = [];
    const seen = new Set();
    const addLink = (l) => {
      const url = l && typeof l === "object" ? l.url : "";
      if (!url || seen.has(url)) return;
      seen.add(url);
      links.push({ id: (l && l.id) || "", name: (l && l.name) || "", url });
    };
    addLink({ id: r.source_id, name: r.source_name, url: r.source_url });
    for (const l of linksByEvent.get(r.event_key) || []) addLink(l);
    return {
      id: String(r.id),
      title: r.title_zh,
      summary: r.summary_zh,
      tag: r.tag,
      importance: r.importance,
      vendor: r.vendor,
      source: { id: r.source_id, name: r.source_name, url: r.source_url },
      links,
      related_count: links.length,
      published_at: toBeijingIso(r.published_at),
      is_ad: !!r.is_ad,
      ad: r.is_ad ? safeJsonParse(r.ad_payload_json, null) : undefined,
    };
  });
  const last = page[page.length - 1];
  const nextCursor = hasMore && last ? encodeCursor(toBeijingIso(last.published_at), last.id) : null;
  return cachedJson(cacheKey, ctx, { items, next_cursor: nextCursor, has_more: hasMore });
}

async function handleNewsDetail(request, env, ctx, url, idParam) {
  if (request.method !== "GET") return errorResp("METHOD_NOT_ALLOWED", "GET only", 405);
  const cacheKey = new Request(url.toString(), { method: "GET" });
  const hit = await readCache(cacheKey, ctx);
  if (hit) return hit;

  let row = null;
  if (/^\d+$/.test(idParam)) {
    row = await env.DB.prepare("SELECT * FROM items WHERE id = ?").bind(Number(idParam)).first();
  } else {
    row = await env.DB.prepare("SELECT * FROM items WHERE event_key = ?").bind(idParam).first();
  }
  if (!row) return errorResp("NOT_FOUND", "话题不存在或已下线", 404);

  const linksRes = await env.DB.prepare(
    "SELECT * FROM item_links WHERE event_key = ? ORDER BY (published_at IS NULL), datetime(published_at) DESC"
  ).bind(row.event_key).all();
  const links = linksRes.results || [];

  const timeline = [
    {
      time: toBeijingIso(row.published_at),
      title: row.raw_title || row.title_zh,
      source_name: row.source_name,
      url: row.source_url,
      is_primary: true,
    },
    ...links.map((l) => ({
      time: toBeijingIso(l.published_at),
      title: l.title || l.source_name,
      source_name: l.source_name,
      url: l.source_url,
      is_primary: false,
    })),
  ].sort((a, b) => String(b.time || "").localeCompare(String(a.time || "")));

  const data = {
    id: String(row.id),
    title: row.title_zh,
    summary: row.summary_zh,
    detail: row.detail_zh || row.summary_zh,
    highlights: safeJsonParse(row.highlights_json, []),
    images: safeJsonParse(row.images_json, []),
    tag: row.tag,
    importance: row.importance,
    vendor: row.vendor,
    published_at: toBeijingIso(row.published_at),
    source: {
      title: row.raw_title || row.title_zh,
      domain: domainOf(row.source_url),
      url: row.source_url,
    },
    related_count: timeline.length,
    timeline,
    is_ad: !!row.is_ad,
  };
  return cachedJson(cacheKey, ctx, data);
}

async function handleTags(request, env, ctx, url) {
  if (request.method !== "GET") return errorResp("METHOD_NOT_ALLOWED", "GET only", 405);
  const cacheKey = new Request(url.toString(), { method: "GET" });
  const hit = await readCache(cacheKey, ctx);
  if (hit) return hit;
  const res = await env.DB.prepare(
    "SELECT tag, COUNT(*) AS count FROM items WHERE is_ad = 0 GROUP BY tag ORDER BY count DESC, tag ASC"
  ).all();
  const tags = (res.results || []).map((r) => ({ key: r.tag, count: Number(r.count) }));
  return cachedJson(cacheKey, ctx, { tags });
}

// ------------------------------------------------------------------ internal API

async function handleSourcesSync(request, env) {
  if (request.method !== "POST") return errorResp("METHOD_NOT_ALLOWED", "POST only", 405);
  const body = await request.json().catch(() => null);
  const sources = body && Array.isArray(body.sources) ? body.sources : null;
  if (!sources) return errorResp("BAD_REQUEST", "body.sources[] is required");

  const now = new Date().toISOString();
  const existing = await env.DB.prepare("SELECT id FROM sources WHERE origin = 'yaml'").all();
  const existingIds = new Set((existing.results || []).map((r) => r.id));
  const incomingIds = new Set(sources.map((s) => s && s.id).filter(Boolean));

  const stmts = [];
  for (const s of sources) {
    if (!s || !s.id) continue;
    const configJson = JSON.stringify(s);
    const enabled = s.enabled === false ? 0 : 1;
    stmts.push(
      env.DB.prepare(
        `INSERT INTO sources (id, name, type, origin, config_json, enabled, health, consecutive_failures, config_updated_at, updated_at, updated_by)
         VALUES (?, ?, ?, 'yaml', ?, ?, 'ok', 0, ?, ?, 'yaml-sync')
         ON CONFLICT(id) DO UPDATE SET
           name = excluded.name, type = excluded.type, config_json = excluded.config_json,
           enabled = excluded.enabled, config_updated_at = excluded.config_updated_at,
           updated_at = excluded.updated_at, updated_by = 'yaml-sync'`
      ).bind(s.id, s.name || s.id, s.type || "", configJson, enabled, now, now)
    );
  }
  for (const id of existingIds) {
    if (!incomingIds.has(id)) {
      stmts.push(
        env.DB.prepare(
          "UPDATE sources SET override_status = 'deleted', updated_at = ?, updated_by = 'yaml-sync' WHERE id = ? AND origin = 'yaml'"
        ).bind(now, id)
      );
    }
  }
  if (stmts.length) await env.DB.batch(stmts);

  const allSources = await env.DB.prepare("SELECT * FROM sources ORDER BY id").all();
  const states = await env.DB.prepare("SELECT * FROM source_state").all();
  const stateMap = {};
  for (const st of states.results || []) {
    stateMap[st.source_id] = {
      etag: st.etag,
      last_modified: st.last_modified,
      last_external_id: st.last_external_id,
      last_published_at: st.last_published_at,
      extra: safeJsonParse(st.extra_json, {}),
    };
  }
  return json({
    sources: (allSources.results || []).map((r) => ({
      id: r.id,
      config: safeJsonParse(r.config_json, {}),
      origin: r.origin,
      base_enabled: !!r.enabled,
      override_status: r.override_status,
      health: r.health,
      consecutive_failures: r.consecutive_failures,
      last_success_at: r.last_success_at,
      last_error: r.last_error,
      last_item_at: r.last_item_at,
    })),
    states: stateMap,
  });
}

async function handleSourcesList(request, env) {
  if (request.method !== "GET") return errorResp("METHOD_NOT_ALLOWED", "GET only", 405);
  const all = await env.DB.prepare("SELECT * FROM sources ORDER BY id").all();
  return json({
    sources: (all.results || []).map((r) => ({
      id: r.id,
      config: safeJsonParse(r.config_json, {}),
      origin: r.origin,
      base_enabled: !!r.enabled,
      override_status: r.override_status,
      health: r.health,
      consecutive_failures: r.consecutive_failures,
      last_success_at: r.last_success_at,
      last_error: r.last_error,
      last_item_at: r.last_item_at,
    })),
  });
}

async function handleItemsBatch(request, env) {
  if (request.method !== "POST") return errorResp("METHOD_NOT_ALLOWED", "POST only", 405);
  const body = await request.json().catch(() => null);
  const items = body && Array.isArray(body.items) ? body.items : null;
  if (!items) return errorResp("BAD_REQUEST", "body.items[] is required");

  const now = new Date().toISOString();
  const nowBeijing = toBeijingIso(now);
  const stmts = [];
  for (const it of items) {
    const eventKey = String(it.event_key || "");
    if (!eventKey) continue;
    const publishedAt = it.published_at ? toBeijingIso(it.published_at) : nowBeijing;
    stmts.push(
      env.DB.prepare(
        `INSERT INTO items (
          event_key, title_zh, summary_zh, detail_zh, tag, importance, entities_json, highlights_json, vendor,
          source_id, source_name, source_type, source_url, source_tier, published_at, first_seen_at, updated_at,
          score, heat, simhash, metrics_json, images_json, summary_status, quality_flags_json, raw_title, raw_excerpt, is_ad, ad_payload_json
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(event_key) DO UPDATE SET
          title_zh = excluded.title_zh, summary_zh = excluded.summary_zh, detail_zh = excluded.detail_zh,
          tag = excluded.tag, importance = excluded.importance, entities_json = excluded.entities_json,
          highlights_json = excluded.highlights_json, vendor = excluded.vendor,
          source_id = excluded.source_id, source_name = excluded.source_name, source_type = excluded.source_type,
          source_url = excluded.source_url, source_tier = excluded.source_tier, published_at = excluded.published_at,
          updated_at = excluded.updated_at, score = excluded.score, heat = excluded.heat, simhash = excluded.simhash,
          metrics_json = excluded.metrics_json,
          images_json = CASE WHEN excluded.images_json != '[]' THEN excluded.images_json ELSE items.images_json END,
          summary_status = excluded.summary_status,
          quality_flags_json = excluded.quality_flags_json, raw_title = excluded.raw_title, raw_excerpt = excluded.raw_excerpt`
      ).bind(
        eventKey,
        it.title_zh || "",
        it.summary_zh || "",
        it.detail_zh || "",
        it.tag || "其他",
        Number(it.importance || 3),
        JSON.stringify(it.entities || []),
        JSON.stringify(it.highlights || []),
        it.vendor || null,
        it.source_id || "",
        it.source_name || "",
        it.source_type || "",
        it.source_url || "",
        Number(it.source_tier || 2),
        publishedAt,
        it.first_seen_at || now,
        it.updated_at || now,
        Number(it.score || 0),
        Number(it.heat || 0),
        it.simhash || null,
        JSON.stringify(it.metrics || {}),
        JSON.stringify(Array.isArray(it.images) ? it.images : []),
        it.summary_status || "ok",
        JSON.stringify(it.quality_flags || []),
        it.raw_title || null,
        it.raw_excerpt || null,
        it.is_ad ? 1 : 0,
        it.is_ad && it.ad ? JSON.stringify(it.ad) : null
      )
    );
    for (const l of it.links || []) {
      if (!l || !l.source_url) continue;
      stmts.push(
        env.DB.prepare(
          `INSERT OR IGNORE INTO item_links (event_key, source_id, source_name, source_url, title, published_at, is_primary)
           VALUES (?, ?, ?, ?, ?, ?, ?)`
        ).bind(
          eventKey,
          l.source_id || "",
          l.source_name || "",
          l.source_url,
          l.title || null,
          l.published_at ? toBeijingIso(l.published_at) : null,
          l.is_primary ? 1 : 0
        )
      );
    }
  }
  if (stmts.length) {
    // D1 batch 上限约 100 条语句，分块执行
    for (let i = 0; i < stmts.length; i += 80) {
      await env.DB.batch(stmts.slice(i, i + 80));
    }
  }
  return json({ upserted: items.length });
}

async function handleRecentItems(request, env, url) {
  if (request.method !== "GET") return errorResp("METHOD_NOT_ALLOWED", "GET only", 405);
  const hours = Math.min(24 * 14, Math.max(1, parseInt(url.searchParams.get("hours") || "72", 10) || 72));
  const limit = Math.min(1000, Math.max(1, parseInt(url.searchParams.get("limit") || "600", 10) || 600));
  const since = toBeijingIso(new Date(Date.now() - hours * 3600 * 1000));
  const res = await env.DB.prepare(
    `SELECT event_key, source_id, source_url, raw_title, title_zh, simhash, published_at
     FROM items WHERE is_ad = 0 AND datetime(published_at) >= datetime(?) ORDER BY datetime(published_at) DESC LIMIT ?`
  )
    .bind(since, limit)
    .all();
  const linksRes = await env.DB.prepare(
    `SELECT il.event_key, il.source_url FROM item_links il
     JOIN items i ON i.event_key = il.event_key
     WHERE i.is_ad = 0 AND datetime(i.published_at) >= datetime(?) LIMIT 2000`
  )
    .bind(since)
    .all();
  const linkMap = {};
  for (const l of linksRes.results || []) {
    if (!l.event_key || !l.source_url) continue;
    if (!linkMap[l.event_key]) linkMap[l.event_key] = [];
    linkMap[l.event_key].push(l.source_url);
  }
  const items = (res.results || []).map((r) => ({
    event_key: r.event_key,
    source_id: r.source_id,
    source_url: r.source_url,
    raw_title: r.raw_title,
    title_zh: r.title_zh,
    simhash: r.simhash,
    published_at: r.published_at,
    link_urls: linkMap[r.event_key] || [],
  }));
  return json({ items, count: items.length });
}

async function handleRuns(request, env) {
  if (request.method !== "POST") return errorResp("METHOD_NOT_ALLOWED", "POST only", 405);
  const body = await request.json().catch(() => null);
  if (!body || !body.id) return errorResp("BAD_REQUEST", "body.id is required");
  await env.DB.prepare(
    `INSERT INTO ingest_runs (id, started_at, finished_at, status, stats_json, llm_tokens, error)
     VALUES (?, ?, ?, ?, ?, ?, ?)
     ON CONFLICT(id) DO UPDATE SET finished_at = excluded.finished_at, status = excluded.status,
       stats_json = excluded.stats_json, llm_tokens = excluded.llm_tokens, error = excluded.error`
  )
    .bind(
      body.id,
      body.started_at || new Date().toISOString(),
      body.finished_at || null,
      body.status || "success",
      typeof body.stats_json === "string" ? body.stats_json : JSON.stringify(body.stats || {}),
      Number(body.llm_tokens || 0),
      body.error || null
    )
    .run();
  return json({ ok: true });
}

async function handleSourceHealth(request, env) {
  if (request.method !== "POST") return errorResp("METHOD_NOT_ALLOWED", "POST only", 405);
  const body = await request.json().catch(() => null);
  const updates = body && Array.isArray(body.updates) ? body.updates : null;
  if (!updates) return errorResp("BAD_REQUEST", "body.updates[] is required");
  const now = new Date().toISOString();
  const stmts = [];
  for (const u of updates) {
    if (!u || !u.source_id) continue;
    stmts.push(
      env.DB.prepare(
        `UPDATE sources SET health = ?, consecutive_failures = ?, last_success_at = COALESCE(?, last_success_at),
           last_error = ?, last_item_at = COALESCE(?, last_item_at), updated_at = ?
         WHERE id = ?`
      ).bind(
        u.health || "ok",
        Number(u.consecutive_failures || 0),
        u.last_success_at || null,
        u.last_error || null,
        u.last_item_at || null,
        now,
        u.source_id
      )
    );
    const st = u.state || {};
    stmts.push(
      env.DB.prepare(
        `INSERT INTO source_state (source_id, etag, last_modified, last_external_id, last_published_at, extra_json)
         VALUES (?, ?, ?, ?, ?, ?)
         ON CONFLICT(source_id) DO UPDATE SET etag = excluded.etag, last_modified = excluded.last_modified,
           last_external_id = excluded.last_external_id, last_published_at = excluded.last_published_at,
           extra_json = excluded.extra_json`
      ).bind(
        u.source_id,
        st.etag || null,
        st.last_modified || null,
        st.last_external_id || null,
        st.last_published_at || null,
        JSON.stringify(st.extra || {})
      )
    );
  }
  if (stmts.length) await env.DB.batch(stmts);
  return json({ ok: true, updated: updates.length });
}

async function handlePurgeCache(request) {
  if (request.method !== "POST") return errorResp("METHOD_NOT_ALLOWED", "POST only", 405);
  return json({ ok: true, note: "cache TTL 60s; no explicit purge" });
}

// ------------------------------------------------------------------ admin API

function validateSourceConfig(cfg) {
  const errors = [];
  if (!cfg || typeof cfg !== "object") return ["config must be an object"];
  if (typeof cfg.id !== "string" || !SOURCE_ID_RE.test(cfg.id)) errors.push("id must match ^[a-z0-9_]+$");
  if (typeof cfg.name !== "string" || !cfg.name.trim()) errors.push("name is required");
  if (!SOURCE_TYPES.includes(cfg.type)) errors.push(`type must be one of ${SOURCE_TYPES.join(", ")}`);
  const tier = cfg.tier === undefined ? 2 : cfg.tier;
  if (![0, 1, 2, 3].includes(tier)) errors.push("tier must be 0-3");
  if (["rss", "html"].includes(cfg.type) && !cfg.url) errors.push(`type=${cfg.type} requires url`);
  if (cfg.type === "x_account" && !cfg.handle) errors.push("type=x_account requires handle");
  if (cfg.type === "huggingface" && !(cfg.options && cfg.options.endpoint)) errors.push("type=huggingface requires options.endpoint");
  if (cfg.url && !/^https?:\/\//.test(String(cfg.url))) errors.push("url must start with http:// or https://");
  if (cfg.fetch_interval_min !== undefined && (typeof cfg.fetch_interval_min !== "number" || cfg.fetch_interval_min < 5)) {
    errors.push("fetch_interval_min must be >= 5");
  }
  if (cfg.max_items_per_run !== undefined && (typeof cfg.max_items_per_run !== "number" || cfg.max_items_per_run < 1 || cfg.max_items_per_run > 100)) {
    errors.push("max_items_per_run must be 1-100");
  }
  return errors;
}

async function audit(env, sourceId, action, payload, actor) {
  await env.DB.prepare(
    "INSERT INTO source_audit (source_id, action, payload_json, actor, created_at) VALUES (?, ?, ?, ?, ?)"
  )
    .bind(sourceId, action, JSON.stringify(payload || {}), actor, new Date().toISOString())
    .run();
}

async function handleAdminSources(request, env, url, sourceId) {
  const actor = "admin-token";
  const method = request.method;

  if (!sourceId) {
    if (method === "GET") {
      const all = await env.DB.prepare("SELECT * FROM sources ORDER BY id").all();
      return json({
        sources: (all.results || []).map((r) => ({
          id: r.id,
          config: safeJsonParse(r.config_json, {}),
          origin: r.origin,
          enabled: !!r.enabled,
          override_status: r.override_status,
          health: r.health,
          last_success_at: r.last_success_at,
          last_item_at: r.last_item_at,
          last_error: r.last_error,
        })),
      });
    }
    if (method === "POST") {
      const body = await request.json().catch(() => null);
      const cfg = body && body.config ? { ...body.config, id: body.id || body.config.id } : body;
      if (body && body.id && cfg && !cfg.id) cfg.id = body.id;
      const errors = validateSourceConfig(cfg);
      if (errors.length) return errorResp("VALIDATION_ERROR", errors.join("; "), 422);
      const now = new Date().toISOString();
      const exists = await env.DB.prepare("SELECT id FROM sources WHERE id = ?").bind(cfg.id).first();
      if (exists) return errorResp("CONFLICT", `source id already exists: ${cfg.id}`, 409);
      const enabled = cfg.enabled === false ? 0 : 1;
      await env.DB.prepare(
        `INSERT INTO sources (id, name, type, origin, config_json, enabled, health, consecutive_failures, config_updated_at, updated_at, updated_by)
         VALUES (?, ?, ?, 'admin', ?, ?, 'ok', 0, ?, ?, ?)`
      )
        .bind(cfg.id, cfg.name, cfg.type, JSON.stringify(cfg), enabled, now, now, actor)
        .run();
      await audit(env, cfg.id, "add", cfg, actor);
      return json({ ok: true, source: { id: cfg.id, config: cfg, origin: "admin", override_status: null } }, 201);
    }
    return errorResp("METHOD_NOT_ALLOWED", "GET/POST only", 405);
  }

  const row = await env.DB.prepare("SELECT * FROM sources WHERE id = ?").bind(sourceId).first();
  if (!row) return errorResp("NOT_FOUND", "source not found", 404);

  if (method === "PATCH") {
    const body = await request.json().catch(() => null);
    if (!body || typeof body !== "object") return errorResp("BAD_REQUEST", "JSON body required");
    const cfg = safeJsonParse(row.config_json, {});
    const patch = body.config && typeof body.config === "object" ? body.config : body;
    for (const k of ["name", "type", "url", "handle", "vendor", "tier", "enabled", "fetch_interval_min", "max_items_per_run", "timeout_sec", "parser", "options", "filter", "tag_hint"]) {
      if (patch[k] !== undefined) cfg[k] = patch[k];
    }
    cfg.id = sourceId;
    const errors = validateSourceConfig(cfg);
    if (errors.length) return errorResp("VALIDATION_ERROR", errors.join("; "), 422);
    let override = row.override_status;
    if (typeof body.enabled === "boolean") {
      override = body.enabled ? (cfg.enabled === false ? "enabled" : null) : "disabled";
    }
    const now = new Date().toISOString();
    const enabled = cfg.enabled === false ? 0 : 1;
    await env.DB.prepare(
      `UPDATE sources SET name = ?, type = ?, config_json = ?, enabled = ?, override_status = ?,
         config_updated_at = ?, updated_at = ?, updated_by = ? WHERE id = ?`
    )
      .bind(cfg.name, cfg.type, JSON.stringify(cfg), enabled, override, now, now, actor, sourceId)
      .run();
    await audit(env, sourceId, "patch", body, actor);
    return json({ ok: true, id: sourceId, override_status: override, config: cfg });
  }

  if (method === "DELETE") {
    const hard = url.searchParams.get("hard") === "1";
    const now = new Date().toISOString();
    if (hard && row.origin === "admin") {
      await env.DB.prepare("DELETE FROM sources WHERE id = ?").bind(sourceId).run();
    } else {
      if (hard) return errorResp("BAD_REQUEST", "hard delete only allowed for origin=admin sources", 400);
      await env.DB.prepare("UPDATE sources SET override_status = 'deleted', updated_at = ?, updated_by = ? WHERE id = ?")
        .bind(now, actor, sourceId)
        .run();
    }
    await audit(env, sourceId, "delete", { hard }, actor);
    return json({ ok: true, id: sourceId, deleted: true, hard });
  }
  return errorResp("METHOD_NOT_ALLOWED", "PATCH/DELETE only", 405);
}

// ------------------------------------------------------------------ cron fallback

async function handleScheduled(env) {
  const token = env.GITHUB_DISPATCH_TOKEN;
  if (!token) return; // 未配置外部触发 Token 时静默跳过，仅依赖 GitHub 自带 cron
  const repo = env.GITHUB_REPO || "you170917/AIInfo";
  const workflow = env.GITHUB_WORKFLOW || "pipeline.yml";
  const headers = {
    Authorization: `Bearer ${token}`,
    Accept: "application/vnd.github+json",
    "User-Agent": "ai-daily-worker-cron",
    "X-GitHub-Api-Version": "2022-11-28",
  };
  try {
    // 过去 9 分钟内已有运行记录则不重复触发（Worker cron 与 GitHub cron 错开 5 分钟）
    const runsResp = await fetch(
      `https://api.github.com/repos/${repo}/actions/workflows/${workflow}/runs?per_page=10`,
      { headers }
    );
    if (runsResp.ok) {
      const data = await runsResp.json();
      const now = Date.now();
      const recent = (data.workflow_runs || []).some((r) => {
        const created = Date.parse(r.created_at || "");
        return Number.isFinite(created) && now - created < 9 * 60 * 1000;
      });
      if (recent) return;
    } else if (runsResp.status === 401 || runsResp.status === 403) {
      return;
    }
    await fetch(
      `https://api.github.com/repos/${repo}/actions/workflows/${workflow}/dispatches`,
      {
        method: "POST",
        headers: { ...headers, "content-type": "application/json" },
        body: JSON.stringify({ ref: env.GITHUB_REF || "main" }),
      }
    );
  } catch {
    /* 备份触发失败不影响公开 API */
  }
}

// ------------------------------------------------------------------ router

export default {
  async scheduled(controller, env, ctx) {
    ctx.waitUntil(handleScheduled(env));
  },

  async fetch(request, env, ctx) {
    const url = new URL(request.url);
    const path = url.pathname.replace(/\/+$/, "") || "/";

    if (request.method === "OPTIONS") {
      return new Response(null, {
        status: 204,
        headers: {
          "Access-Control-Allow-Origin": "*",
          "Access-Control-Allow-Methods": "GET,OPTIONS",
          "Access-Control-Allow-Headers": "Content-Type",
          "Access-Control-Max-Age": "86400",
        },
      });
    }

    try {
      if (path === "/" || path === "/api/health") {
        return json({ ok: true, service: "ai-daily-api", time: new Date().toISOString() });
      }
      if (path === "/api/news") return await handleNewsList(request, env, ctx, url);
      if (path.startsWith("/api/news/")) {
        const id = decodeURIComponent(path.slice("/api/news/".length));
        return await handleNewsDetail(request, env, ctx, url, id);
      }
      if (path === "/api/tags") return await handleTags(request, env, ctx, url);

      if (path.startsWith("/api/internal/")) {
        if (!checkBearer(request, env, "INTERNAL_TOKEN")) {
          return errorResp("UNAUTHORIZED", "invalid or missing internal token", 401);
        }
        if (path === "/api/internal/sources/sync") return await handleSourcesSync(request, env);
        if (path === "/api/internal/sources") return await handleSourcesList(request, env);
        if (path === "/api/internal/items/batch") return await handleItemsBatch(request, env);
        if (path === "/api/internal/items/recent") return await handleRecentItems(request, env, url);
        if (path === "/api/internal/runs") return await handleRuns(request, env);
        if (path === "/api/internal/source-health") return await handleSourceHealth(request, env);
        if (path === "/api/internal/purge-cache") return await handlePurgeCache(request, env);
        return errorResp("NOT_FOUND", "unknown internal endpoint", 404);
      }

      if (path.startsWith("/api/admin/")) {
        if (!checkBearer(request, env, "ADMIN_TOKEN")) {
          return errorResp("UNAUTHORIZED", "invalid or missing admin token", 401);
        }
        if (path === "/api/admin/sources") return await handleAdminSources(request, env, url, null);
        if (path.startsWith("/api/admin/sources/")) {
          const id = decodeURIComponent(path.slice("/api/admin/sources/".length));
          if (id.endsWith("/test")) {
            return errorResp("NOT_IMPLEMENTED", "请使用 CLI: python -m pipeline sources test <id>", 501);
          }
          return await handleAdminSources(request, env, url, id);
        }
        return errorResp("NOT_FOUND", "unknown admin endpoint", 404);
      }

      return errorResp("NOT_FOUND", "not found", 404);
    } catch (err) {
      return errorResp("INTERNAL_ERROR", err && err.message ? err.message : String(err), 500);
    }
  },
};
