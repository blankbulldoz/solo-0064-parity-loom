SCHEMA = '''
CREATE TABLE IF NOT EXISTS header (
  id INTEGER PRIMARY KEY CHECK(id = 1),
  version INTEGER NOT NULL,
  member_count INTEGER NOT NULL,
  stripe_count INTEGER NOT NULL,
  block_bytes INTEGER NOT NULL,
  revision INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS members (
  slot INTEGER PRIMARY KEY,
  epoch INTEGER NOT NULL,
  state TEXT NOT NULL CHECK(state IN ('online', 'offline', 'rebuilding'))
);
CREATE TABLE IF NOT EXISTS stripes (
  stripe INTEGER PRIMARY KEY,
  token TEXT NOT NULL,
  revision INTEGER NOT NULL,
  digests TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS generations (
  stripe INTEGER NOT NULL,
  token TEXT NOT NULL,
  PRIMARY KEY(stripe, token)
);
CREATE TABLE IF NOT EXISTS receipts (
  seq INTEGER PRIMARY KEY,
  revision INTEGER NOT NULL,
  kind TEXT NOT NULL,
  detail TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS reports (
  id INTEGER PRIMARY KEY,
  revision INTEGER NOT NULL,
  evidence TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS sweeps (
  id INTEGER PRIMARY KEY,
  first INTEGER NOT NULL,
  count INTEGER NOT NULL,
  batch_limit INTEGER NOT NULL,
  created_revision INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS sweep_marks (
  sweep INTEGER NOT NULL,
  stripe INTEGER NOT NULL,
  batch INTEGER NOT NULL,
  report INTEGER NOT NULL,
  PRIMARY KEY (sweep, stripe)
);
'''
