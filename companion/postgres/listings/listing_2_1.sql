-- Identity (chapter 7): who the agent is
CREATE TABLE agents (
    agent_id      TEXT PRIMARY KEY,
    manifest      JSONB NOT NULL,          -- model, prompts, tools, memory schema
    manifest_ver  INT   NOT NULL,
    created_at    TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- State (chapter 3): where each task is
CREATE TABLE tasks (
    task_id       TEXT PRIMARY KEY,
    agent_id      TEXT NOT NULL REFERENCES agents,
    status        TEXT NOT NULL CHECK (status IN
                  ('pending', 'running', 'suspended', 'completed', 'failed')),
    state         JSONB NOT NULL,          -- latest checkpoint
    state_ver     INT   NOT NULL DEFAULT 1, -- schema version of state
    lease_owner   TEXT,
    lease_until   TIMESTAMPTZ,
    wake_at       TIMESTAMPTZ,             -- timer for suspended tasks
    updated_at    TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- Durable execution (chapter 3): recorded model and tool responses
CREATE TABLE step_journal (
    task_id       TEXT NOT NULL REFERENCES tasks,
    seq           INT  NOT NULL,
    kind          TEXT NOT NULL CHECK (kind IN ('model', 'tool')),
    request_hash  TEXT NOT NULL,
    response      JSONB NOT NULL,
    recorded_at   TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (task_id, seq)
);

-- Durable execution (chapter 4): external actions, intent and outcome
CREATE TABLE effects (
    effect_key    TEXT PRIMARY KEY,        -- idempotency key
    task_id       TEXT NOT NULL REFERENCES tasks,
    action        TEXT NOT NULL,
    payload       JSONB NOT NULL,
    status        TEXT NOT NULL CHECK (status IN
                  ('intended', 'done', 'failed', 'unknown', 'compensated')),
    outcome       JSONB,
    updated_at    TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- Durable execution (chapter 5): what suspended tasks are waiting for
CREATE TABLE wake_conditions (
    correlation_key TEXT PRIMARY KEY,      -- e.g. 'approval:briefing-2027-w14'
    task_id         TEXT NOT NULL REFERENCES tasks,
    expires_at      TIMESTAMPTZ
);

-- Durable execution (chapter 5): events kept for the tasks that wait for them
CREATE TABLE events (
    correlation_key TEXT PRIMARY KEY,
    body            JSONB NOT NULL,
    received_at     TIMESTAMPTZ NOT NULL
);

-- Memory (chapter 6): what the agent knows, with provenance
CREATE TABLE memories (
    memory_id     BIGSERIAL PRIMARY KEY,
    agent_id      TEXT NOT NULL REFERENCES agents,
    content       TEXT NOT NULL,
    source        TEXT NOT NULL,           -- where this fact came from
    confidence    REAL NOT NULL,
    valid_from    TIMESTAMPTZ NOT NULL,
    valid_until   TIMESTAMPTZ,
    status        TEXT NOT NULL DEFAULT 'active' CHECK (status IN
                  ('active', 'superseded', 'quarantined'))
);
