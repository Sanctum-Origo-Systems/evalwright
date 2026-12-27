-- Migration 0001: the SQL of the Schema subsections in SPEC.md, in order, then the version row.
-- tests/store/test_schema.py fails if the two differ.

CREATE TABLE schema_version (version INTEGER NOT NULL) STRICT;

CREATE TABLE identities (
  id INTEGER PRIMARY KEY,
  kind TEXT NOT NULL CHECK (kind IN ('user','personal_agent','worker','worker_bridge')),
  owner TEXT NOT NULL,
  task_id INTEGER REFERENCES tasks(id),        -- workers only
  attempt_id INTEGER REFERENCES attempts(id),
  token_hash TEXT,                             -- sha256 of a worker token; kept after revoke
  public_key TEXT,                             -- user only: 'ed25519:<base64>'
  key_id TEXT,
  created_at INTEGER NOT NULL,
  revoked_at INTEGER
) STRICT;
CREATE UNIQUE INDEX identities_token ON identities(token_hash) WHERE token_hash IS NOT NULL;

CREATE TABLE tasks (
  id INTEGER PRIMARY KEY,
  owner TEXT NOT NULL,
  class TEXT NOT NULL,                         -- 'research' | 'mr_review'
  template TEXT NOT NULL,                      -- 'research' | 'plan' | 'mr'
  source TEXT,                                 -- URL, or NULL for a question
  source_key TEXT,
  spec_path TEXT NOT NULL,
  spec_sha256 TEXT NOT NULL,
  label TEXT NOT NULL CHECK (label IN ('public','work_confidential','private')),
  state TEXT NOT NULL CHECK (state IN
    ('queued','preflight','running','waiting_gate','done','failed','cancelled','graded')),
  eval_run_id INTEGER REFERENCES eval_runs(id),  -- fixture tasks only
  not_before INTEGER NOT NULL DEFAULT 0,
  attempts INTEGER NOT NULL DEFAULT 0,
  pinned INTEGER NOT NULL DEFAULT 0,
  fail_code TEXT,
  fail_reason TEXT,                            -- one line, redacted
  created_at INTEGER NOT NULL,
  finished_at INTEGER,
  purged_at INTEGER
) STRICT;
CREATE INDEX tasks_runnable ON tasks(state, not_before, id);
CREATE INDEX tasks_retention ON tasks(state, pinned, finished_at);

CREATE TABLE labels (
  id INTEGER PRIMARY KEY,
  task_id INTEGER NOT NULL REFERENCES tasks(id),
  from_label TEXT,
  to_label TEXT NOT NULL,
  reason TEXT NOT NULL CHECK (reason IN ('derived','raised','lowered_signed','voided')),
  rule TEXT,                                   -- rule id, 'proof:public' or 'unknown'
  approval_id INTEGER REFERENCES approvals(id),
  at INTEGER NOT NULL,
  CHECK (reason <> 'lowered_signed' OR approval_id IS NOT NULL)
) STRICT;
CREATE INDEX labels_task ON labels(task_id, id);

CREATE TABLE attempts (
  id INTEGER PRIMARY KEY,
  uid TEXT NOT NULL UNIQUE,                    -- ULID; names the evidence folder; never repeats
  task_id INTEGER NOT NULL REFERENCES tasks(id),
  n INTEGER NOT NULL,                          -- 1..4
  endpoint TEXT NOT NULL,
  harness TEXT NOT NULL,
  harness_version TEXT NOT NULL,
  model TEXT,
  state TEXT NOT NULL CHECK (state IN
    ('running','ok','error','worker_lost','killed','cancelled')),
  error_code TEXT,
  started_at INTEGER NOT NULL,
  ended_at INTEGER,
  duration_ms INTEGER,
  num_turns INTEGER,
  input_tokens INTEGER,
  output_tokens INTEGER,
  cost_usd REAL,
  terminal_reason TEXT CHECK (terminal_reason IN
    ('ok','error','timeout','cancelled','worker_lost','lease_lost')),
  evidence_dir TEXT NOT NULL,
  -- Later, for hosted workers. NULL on MVP rows means local_cli.
  worker_kind TEXT CHECK (worker_kind IN
    ('local_cli','hosted_cli','vendor_cloud','sdk_worker','local_model')),
  credential_mode TEXT CHECK (credential_mode IN
    ('subscription_login','cloud_profile','subscription_token','vendor_signin','api_key','none')),
  quota_pool TEXT,
  quota_used REAL,                             -- share of the pool's weekly quota, 0..1
  UNIQUE (task_id, n)
) STRICT;
CREATE UNIQUE INDEX attempts_one_live ON attempts(task_id) WHERE state = 'running';

CREATE TABLE attempt_results (
  attempt_id INTEGER PRIMARY KEY REFERENCES attempts(id),
  idempotency_key TEXT NOT NULL,
  request_sha256 TEXT NOT NULL,                -- canonical finish params without `auth`
  result_json TEXT NOT NULL,                   -- {state, gate_id?, terminal_reason}
  at INTEGER NOT NULL,
  UNIQUE (attempt_id, idempotency_key)
) STRICT;

CREATE TABLE evidence_files (
  attempt_id INTEGER NOT NULL REFERENCES attempts(id),
  path TEXT NOT NULL,                          -- relative to the evidence folder
  sha256 TEXT NOT NULL,
  bytes INTEGER NOT NULL,
  PRIMARY KEY (attempt_id, path)
) STRICT;

CREATE TABLE quota_ledger (                     -- later: quota or money spent per attempt
  id INTEGER PRIMARY KEY,
  attempt_id INTEGER NOT NULL REFERENCES attempts(id),
  pool TEXT NOT NULL,
  week TEXT NOT NULL,                          -- ISO week, e.g. '2027-W03'
  quota_used REAL,
  cost_usd REAL,
  at INTEGER NOT NULL
) STRICT;
CREATE INDEX quota_ledger_week ON quota_ledger(pool, week);

CREATE TABLE leases (
  attempt_id INTEGER PRIMARY KEY REFERENCES attempts(id),
  task_id INTEGER NOT NULL UNIQUE REFERENCES tasks(id),
  source_key TEXT,
  holder_pid INTEGER NOT NULL,                 -- the runner
  holder_started_at INTEGER NOT NULL,          -- its process start time: a reused PID won't match
  harness_pgid INTEGER,                        -- the harness process group, sent right after spawn
  harness_started_at INTEGER,                  -- its leader's start time
  harness_gone_at INTEGER,                     -- first seen gone; never signalled after
  stop_started_at INTEGER,                     -- set when expiry starts stopping the attempt
  expires_at INTEGER NOT NULL,
  heartbeat_at INTEGER NOT NULL
) STRICT;
CREATE UNIQUE INDEX leases_lock ON leases(source_key) WHERE source_key IS NOT NULL;
CREATE INDEX leases_expiry ON leases(expires_at);

CREATE TABLE gates (
  id INTEGER PRIMARY KEY,
  task_id INTEGER NOT NULL REFERENCES tasks(id),
  attempt_id INTEGER NOT NULL REFERENCES attempts(id),
  kind TEXT NOT NULL DEFAULT 'final_review',
  status TEXT NOT NULL CHECK (status IN ('open','decided','tampered','closed')),
  opened_at INTEGER NOT NULL,
  decided_at INTEGER,
  approval_id INTEGER REFERENCES approvals(id)
) STRICT;
CREATE UNIQUE INDEX gates_one_open ON gates(task_id) WHERE status = 'open';

CREATE TABLE approvals (
  id INTEGER PRIMARY KEY,
  kind TEXT NOT NULL CHECK (kind IN
    ('gate_decision','label_change','label_at_add','baseline_update')),
  key_id TEXT NOT NULL,
  payload TEXT NOT NULL,                       -- canonical JSON, exactly as signed
  signature TEXT NOT NULL,                     -- base64
  nonce TEXT NOT NULL UNIQUE,
  decision TEXT CHECK (decision IN ('accepted','edited','rejected')),
  note_sha256 TEXT,
  at INTEGER NOT NULL
) STRICT;

CREATE TABLE artifacts (
  id INTEGER PRIMARY KEY,
  task_id INTEGER NOT NULL REFERENCES tasks(id),
  path TEXT NOT NULL,                          -- relative to the task folder
  bytes INTEGER NOT NULL,
  sha256 TEXT NOT NULL,
  UNIQUE (task_id, path)
) STRICT;

CREATE TABLE scores (
  id INTEGER PRIMARY KEY,
  task_id INTEGER NOT NULL REFERENCES tasks(id),
  attempt_id INTEGER REFERENCES attempts(id),
  name TEXT NOT NULL,                          -- e.g. 'anchors_dropped', 'gate_decision'
  value_num REAL,
  value_text TEXT,
  source TEXT NOT NULL CHECK (source IN ('check','user')),
  at INTEGER NOT NULL
) STRICT;
CREATE INDEX scores_task ON scores(task_id);

CREATE TABLE selftests (
  id INTEGER PRIMARY KEY,
  endpoint TEXT NOT NULL,
  harness_version TEXT NOT NULL,
  policy_hash TEXT NOT NULL,
  auth_path TEXT NOT NULL CHECK (auth_path IN ('subscription_login','cloud_profile')),
  passed INTEGER NOT NULL,
  report_sha256 TEXT NOT NULL,
  cost_usd REAL,
  at INTEGER NOT NULL
) STRICT;
CREATE INDEX selftests_lookup ON selftests(endpoint, harness_version, policy_hash, auth_path, at);

CREATE TABLE audit (
  seq INTEGER PRIMARY KEY,                     -- gapless, assigned by the daemon
  at INTEGER NOT NULL,
  task_id INTEGER,
  actor TEXT NOT NULL,                         -- 'user', 'user:signed', 'worker:7', 'core', 'sweep'
  action TEXT NOT NULL,
  meta TEXT NOT NULL,                          -- canonical JSON, metadata only, redacted
  prev_hash TEXT NOT NULL,                     -- '0'*64 for seq 1
  hash TEXT NOT NULL                           -- sha256(prev_hash || canonical row without hash)
) STRICT;
CREATE INDEX audit_task ON audit(task_id, seq);
CREATE TRIGGER audit_no_update BEFORE UPDATE ON audit
  BEGIN SELECT RAISE(ABORT, 'audit is append-only'); END;
CREATE TRIGGER audit_no_delete BEFORE DELETE ON audit
  BEGIN SELECT RAISE(ABORT, 'audit is append-only'); END;

CREATE TABLE eval_runs (
  id INTEGER PRIMARY KEY,
  mode TEXT NOT NULL CHECK (mode IN ('live','replay')),
  reason TEXT,
  suite TEXT NOT NULL,                         -- 'mvp-v1'
  k INTEGER NOT NULL,
  endpoint TEXT NOT NULL,
  worker_kind TEXT NOT NULL DEFAULT 'local_cli',
  harness_version TEXT NOT NULL,
  model TEXT,
  commit_sha TEXT,                             -- a live pass counts only for this SHA
  baseline_sha256 TEXT,
  passed INTEGER,
  report_path TEXT,
  started_at INTEGER NOT NULL,
  ended_at INTEGER
) STRICT;

CREATE TABLE grader_results (
  id INTEGER PRIMARY KEY,
  eval_run_id INTEGER REFERENCES eval_runs(id), -- NULL on a real task
  task_id INTEGER NOT NULL REFERENCES tasks(id),
  attempt_id INTEGER NOT NULL REFERENCES attempts(id),
  fixture TEXT,
  grader TEXT NOT NULL,
  grader_version INTEGER NOT NULL,
  passed INTEGER NOT NULL,
  value_num REAL,
  detail TEXT,                                 -- one line, metadata only, redacted
  at INTEGER NOT NULL,
  UNIQUE (attempt_id, grader)
) STRICT;
CREATE INDEX grader_results_run ON grader_results(eval_run_id, fixture, grader);

CREATE TABLE trajectory_summaries (
  attempt_id INTEGER PRIMARY KEY REFERENCES attempts(id),
  schema INTEGER NOT NULL,
  source TEXT NOT NULL CHECK (source IN ('claude_stream','codex_jsonl','sdk_trace')),
  complete INTEGER NOT NULL,                   -- 0 means TRAJECTORY_INCOMPLETE
  turns INTEGER, tool_calls INTEGER, tool_errors INTEGER, retries INTEGER,
  refusals INTEGER, repeated_reads INTEGER, loops INTEGER,
  caps_hit TEXT,                               -- 'turns' | 'wall_clock' | NULL
  tests_before_done INTEGER,                   -- 1, 0, or NULL
  subagents INTEGER, unknown_events INTEGER,
  input_tokens INTEGER, output_tokens INTEGER, cost_usd REAL, quota_used REAL,
  wall_ms INTEGER
) STRICT;

INSERT INTO schema_version VALUES (1);
