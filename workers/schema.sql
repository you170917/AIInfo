-- AI Daily D1 schema（与详案第五节一致，v1.1 含 detail_zh / highlights_json / item_links.title）

CREATE TABLE IF NOT EXISTS sources (
  id TEXT PRIMARY KEY,
  name TEXT NOT NULL,
  type TEXT NOT NULL,
  origin TEXT NOT NULL DEFAULT 'yaml' CHECK (origin IN ('yaml','admin')),
  config_json TEXT NOT NULL,
  enabled INTEGER NOT NULL DEFAULT 1,
  override_status TEXT,                -- NULL | 'disabled' | 'deleted' | 'enabled'
  health TEXT NOT NULL DEFAULT 'ok',   -- ok | degraded | paused
  consecutive_failures INTEGER NOT NULL DEFAULT 0,
  last_success_at TEXT,
  last_error TEXT,
  last_item_at TEXT,
  config_updated_at TEXT NOT NULL,
  updated_at TEXT NOT NULL,
  updated_by TEXT
);

CREATE TABLE IF NOT EXISTS source_state (
  source_id TEXT PRIMARY KEY,
  etag TEXT,
  last_modified TEXT,
  last_external_id TEXT,
  last_published_at TEXT,
  extra_json TEXT NOT NULL DEFAULT '{}'
);

CREATE TABLE IF NOT EXISTS items (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  event_key TEXT NOT NULL UNIQUE,
  title_zh TEXT NOT NULL,
  summary_zh TEXT NOT NULL,
  detail_zh TEXT NOT NULL DEFAULT '',
  tag TEXT NOT NULL,
  importance INTEGER NOT NULL,
  entities_json TEXT NOT NULL DEFAULT '[]',
  highlights_json TEXT NOT NULL DEFAULT '[]',
  vendor TEXT,
  source_id TEXT NOT NULL,
  source_name TEXT NOT NULL,
  source_type TEXT NOT NULL,
  source_url TEXT NOT NULL,
  source_tier INTEGER NOT NULL,
  published_at TEXT NOT NULL,
  first_seen_at TEXT NOT NULL,
  updated_at TEXT NOT NULL,
  score REAL NOT NULL,
  heat INTEGER NOT NULL DEFAULT 0,
  simhash TEXT,
  metrics_json TEXT NOT NULL DEFAULT '{}',
  images_json TEXT NOT NULL DEFAULT '[]',
  summary_status TEXT NOT NULL DEFAULT 'ok',
  quality_flags_json TEXT NOT NULL DEFAULT '[]',
  raw_title TEXT,
  raw_excerpt TEXT,
  is_ad INTEGER NOT NULL DEFAULT 0,
  ad_payload_json TEXT
);
CREATE INDEX IF NOT EXISTS idx_items_pub ON items(is_ad, published_at DESC, id DESC);
CREATE INDEX IF NOT EXISTS idx_items_tag_pub ON items(tag, published_at DESC, id DESC);
CREATE INDEX IF NOT EXISTS idx_items_first_seen ON items(first_seen_at DESC);

CREATE TABLE IF NOT EXISTS item_links (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  event_key TEXT NOT NULL,
  source_id TEXT NOT NULL,
  source_name TEXT NOT NULL,
  source_url TEXT NOT NULL,
  title TEXT,
  published_at TEXT,
  is_primary INTEGER NOT NULL DEFAULT 0,
  UNIQUE(event_key, source_url)
);

CREATE TABLE IF NOT EXISTS ingest_runs (
  id TEXT PRIMARY KEY,
  started_at TEXT NOT NULL,
  finished_at TEXT,
  status TEXT NOT NULL,
  stats_json TEXT,
  llm_tokens INTEGER DEFAULT 0,
  error TEXT
);

CREATE TABLE IF NOT EXISTS llm_cache (
  cache_key TEXT PRIMARY KEY,
  result_json TEXT NOT NULL,
  created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS source_audit (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  source_id TEXT NOT NULL,
  action TEXT NOT NULL,
  payload_json TEXT,
  actor TEXT,
  created_at TEXT NOT NULL
);
