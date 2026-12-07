-- The four tables the Java code touches, as defined in the complete reference
-- schema of chapter 2 (companion/postgres/listings/listing_2_1.sql; the book
-- prints it abridged as Listing 2.1).
-- ListingsTest drops and recreates them, so point it at a scratch database.

DROP TABLE IF EXISTS effects, step_journal, tasks, agents;

CREATE TABLE agents (
    agent_id      TEXT PRIMARY KEY,
    manifest      JSONB NOT NULL,          -- model, prompts, tools, memory schema
    manifest_ver  INT   NOT NULL,
    created_at    TIMESTAMPTZ NOT NULL DEFAULT now()
);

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

CREATE TABLE step_journal (
    task_id       TEXT NOT NULL REFERENCES tasks,
    seq           INT  NOT NULL,
    kind          TEXT NOT NULL CHECK (kind IN ('model', 'tool')),
    request_hash  TEXT NOT NULL,
    response      JSONB NOT NULL,
    recorded_at   TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (task_id, seq)
);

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

INSERT INTO agents (agent_id, manifest, manifest_ver) VALUES ('scout', '{}', 1);
INSERT INTO tasks (task_id, agent_id, status, state) VALUES
    ('t-journal', 'scout', 'running', '{}'),
    ('t-ledger',  'scout', 'running', '{}');
