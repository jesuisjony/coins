CREATE TABLE IF NOT EXISTS records (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  service TEXT,
  recv_ms INTEGER,
  method TEXT,
  path TEXT,
  query TEXT,
  headers TEXT,
  cf TEXT,
  body TEXT,
  body_len INTEGER
);
CREATE TABLE IF NOT EXISTS forward_log (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  ts_ms INTEGER,
  record_id INTEGER,
  source TEXT,
  exchange TEXT,
  symbols TEXT,
  event TEXT,
  status INTEGER,
  ms INTEGER,
  resp TEXT
);
CREATE TABLE IF NOT EXISTS forward_dedupe (k TEXT PRIMARY KEY, ts_ms INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS secure_config (k TEXT PRIMARY KEY, iv TEXT NOT NULL, ct TEXT NOT NULL, updated_ms INTEGER);
CREATE TABLE IF NOT EXISTS meta (k TEXT PRIMARY KEY, v TEXT);
