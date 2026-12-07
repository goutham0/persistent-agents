CREATE TABLE agents (agent_id TEXT PRIMARY KEY,
    manifest JSONB NOT NULL, manifest_ver INT NOT NULL);
CREATE TABLE tasks (task_id TEXT PRIMARY KEY,
    agent_id TEXT NOT NULL REFERENCES agents,
    status TEXT NOT NULL,                -- one of the five states of Fig. 2.2
    state JSONB NOT NULL,                -- latest checkpoint
    state_ver INT NOT NULL DEFAULT 1,    -- schema version of state
    lease_owner TEXT, lease_until TIMESTAMPTZ,
    wake_at TIMESTAMPTZ,                 -- timer for suspended tasks
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now());
CREATE TABLE step_journal (task_id TEXT NOT NULL REFERENCES tasks,
    seq INT NOT NULL, kind TEXT NOT NULL, request_hash TEXT NOT NULL,
    response JSONB NOT NULL, PRIMARY KEY (task_id, seq));
CREATE TABLE effects (effect_key TEXT PRIMARY KEY,  -- idempotency key
    task_id TEXT NOT NULL REFERENCES tasks, action TEXT NOT NULL,
    payload JSONB NOT NULL, status TEXT NOT NULL, outcome JSONB);
CREATE TABLE wake_conditions (correlation_key TEXT PRIMARY KEY,
    task_id TEXT NOT NULL REFERENCES tasks, expires_at TIMESTAMPTZ);
CREATE TABLE events (correlation_key TEXT PRIMARY KEY,
    body JSONB NOT NULL, received_at TIMESTAMPTZ NOT NULL);
CREATE TABLE memories (memory_id BIGSERIAL PRIMARY KEY,
    agent_id TEXT NOT NULL REFERENCES agents, content TEXT NOT NULL,
    source TEXT NOT NULL, confidence REAL NOT NULL,
    valid_from TIMESTAMPTZ NOT NULL, valid_until TIMESTAMPTZ,
    status TEXT NOT NULL DEFAULT 'active');
