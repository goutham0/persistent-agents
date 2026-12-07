CREATE TABLE memories (
    memory_id     BIGSERIAL PRIMARY KEY,
    agent_id      TEXT NOT NULL REFERENCES agents,
    memory_key    TEXT NOT NULL UNIQUE,      -- '<task_id>:mem:<step>:<n>' (section 6.4)

    -- What it claims: comparable by code, readable by the model
    subject       TEXT NOT NULL,             -- 'company/harbor-grid'
    attribute     TEXT NOT NULL,             -- 'price.large_team', or 'note'
    value         JSONB,                     -- {"usd_per_seat": 24}; NULL for a note
    content       TEXT NOT NULL,             -- 'Harbor Grid charges $24 a seat for large teams.'

    -- When: two different times
    as_of         TIMESTAMPTZ NOT NULL,      -- when the source says the claim held
    as_of_stated  BOOLEAN NOT NULL,          -- false: the source gave no date (fetch time used)
    written_at    TIMESTAMPTZ NOT NULL DEFAULT now(),

    -- Where from, outside the agent
    source_url    TEXT NOT NULL,
    source_site   TEXT NOT NULL,             -- who controls the content: 'reviews.example'

    -- Where from, inside the agent
    task_id       TEXT NOT NULL,
    step          INT  NOT NULL,
    journal_seq   INT  NOT NULL,             -- the model answer that produced the claim
    manifest_ver  INT  NOT NULL,             -- the agent version that wrote it (chapter 7)

    -- Never edited in place; withdrawn by marking (section 6.8)
    retracted_at  TIMESTAMPTZ,
    retracted_why TEXT
);

CREATE INDEX memories_current ON memories (agent_id, subject, attribute, as_of DESC);
CREATE INDEX memories_by_task ON memories (task_id, step);
CREATE INDEX memories_by_site ON memories (source_site);
