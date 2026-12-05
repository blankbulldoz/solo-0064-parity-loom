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
'''

HANDOFF_SCHEMA = '''
CREATE TABLE IF NOT EXISTS handoff_jobs (
  id INTEGER PRIMARY KEY CHECK(id = 1),
  state TEXT NOT NULL CHECK(state IN ('copying', 'cutover')),
  target_members INTEGER NOT NULL,
  target_stripes INTEGER NOT NULL,
  block_bytes INTEGER NOT NULL,
  blocked TEXT
);
CREATE TABLE IF NOT EXISTS handoff_members (
  job INTEGER NOT NULL,
  slot INTEGER NOT NULL,
  epoch INTEGER NOT NULL,
  PRIMARY KEY(job, slot)
);
CREATE TABLE IF NOT EXISTS handoff_stripes (
  job INTEGER NOT NULL,
  stripe INTEGER NOT NULL,
  token TEXT NOT NULL,
  digests TEXT NOT NULL,
  PRIMARY KEY(job, stripe)
);
CREATE TABLE IF NOT EXISTS handoff_lbas (
  job INTEGER NOT NULL,
  lba INTEGER NOT NULL,
  copied INTEGER NOT NULL,
  dirty INTEGER NOT NULL,
  PRIMARY KEY(job, lba)
);
'''
