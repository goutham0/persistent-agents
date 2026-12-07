CREATE TABLE memories (
    memory_id     BIGSERIAL PRIMARY KEY,
    agent_id      TEXT NOT NULL REFERENCES agents,
    memory_key    TEXT NOT NULL UNIQUE,      -- '<task_id>:mem:<step>:<n>'
    subject       TEXT NOT NULL,
    attribute     TEXT NOT NULL,             -- 'price.large_team', or 'note'
    value         JSONB,                     -- NULL for a note
    content       TEXT NOT NULL,
    as_of         TIMESTAMPTZ NOT NULL,
    as_of_stated  BOOLEAN NOT NULL,
    written_at    TIMESTAMPTZ NOT NULL DEFAULT now(),
    source_url    TEXT NOT NULL,
    source_site   TEXT NOT NULL,
    task_id       TEXT NOT NULL,
    step          INT  NOT NULL,
    journal_seq   INT  NOT NULL,
    manifest_ver  INT  NOT NULL,
    retracted_at  TIMESTAMPTZ,
    retracted_why TEXT
);
CREATE INDEX memories_current ON memories (agent_id, subject, attribute, as_of DESC);
CREATE INDEX memories_by_task ON memories (task_id, step);
CREATE INDEX memories_by_site ON memories (source_site);
