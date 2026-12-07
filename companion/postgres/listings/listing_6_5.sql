SELECT m.memory_id, m.memory_key, m.task_id, m.step
FROM memories m
LEFT JOIN tasks t ON t.task_id = m.task_id
LEFT JOIN step_journal j
       ON j.task_id = m.task_id AND j.seq = m.journal_seq
WHERE m.retracted_at IS NULL
  AND (j.seq IS NULL                                        -- (1)
       OR m.step >= (t.state ->> 'step')::int);             -- (2)
