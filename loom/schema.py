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
CREATE TABLE IF NOT EXISTS rebuild_plan (
  member INTEGER PRIMARY KEY,
  epoch INTEGER NOT NULL,
  urgent_first INTEGER,
  urgent_count INTEGER,
  rounds INTEGER NOT NULL DEFAULT 0,
  since_cold INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS rebuild_attempts (
  member INTEGER NOT NULL,
  epoch INTEGER NOT NULL,
  stripe INTEGER NOT NULL,
  attempts INTEGER NOT NULL,
  last_outcome TEXT NOT NULL,
  last_round INTEGER NOT NULL,
  kind TEXT NOT NULL,
  detail TEXT,
  PRIMARY KEY(member, epoch, stripe)
);
'''
