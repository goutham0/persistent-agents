-- CREATE TABLE erasures (subject_hash TEXT NOT NULL,
--     requested_at TIMESTAMPTZ NOT NULL, reason TEXT NOT NULL);

BEGIN;
INSERT INTO erasures (subject_hash, requested_at, reason)          -- (1)
VALUES (encode(sha256(convert_to(%(subject)s, 'UTF8')), 'hex'), now(), %(reason)s);

UPDATE step_journal j                                              -- (2)
SET response = '{"erased": true}'::jsonb
FROM memories m
WHERE m.subject = %(subject)s
  AND j.task_id = m.task_id AND j.seq = m.journal_seq;

UPDATE memories                                                    -- (3)
SET subject = 'erased', value = NULL, content = '[erased]',
    source_url = '[erased]',
    retracted_at = COALESCE(retracted_at, now()),
    retracted_why = 'erased: ' || %(reason)s
WHERE subject = %(subject)s;
COMMIT;
