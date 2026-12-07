CREATE TABLE manifests (
    agent_id      TEXT NOT NULL REFERENCES agents,
    manifest_ver  INT  NOT NULL,
    parent_ver    INT,                                   -- (1)
    body          JSONB NOT NULL,          -- model, prompts, tools, policy, schemas
    status        TEXT NOT NULL DEFAULT 'candidate' CHECK (status IN
                  ('candidate', 'shadow', 'canary', 'live', 'retired')),
    upgrade       TEXT NOT NULL DEFAULT 'at_boundary' CHECK (upgrade IN
                  ('pin', 'at_boundary', 'at_wake')),     -- (2)
    retire_by     TIMESTAMPTZ,                           -- (3)
    created_at    TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (agent_id, manifest_ver)
);

ALTER TABLE tasks   ADD COLUMN manifest_ver INT;            -- (4)
UPDATE tasks t SET manifest_ver = a.manifest_ver
  FROM agents a WHERE a.agent_id = t.agent_id;
ALTER TABLE tasks   ALTER COLUMN manifest_ver SET NOT NULL;
ALTER TABLE effects ADD COLUMN manifest_ver INT;
