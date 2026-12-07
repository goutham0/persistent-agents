DELETE FROM step_journal j
 USING tasks t
 WHERE j.task_id = t.task_id
   AND t.status IN ('completed', 'failed')
   AND t.updated_at < now() - interval '180 days'
   AND NOT EXISTS (SELECT 1 FROM memories m
                    WHERE m.task_id = j.task_id
                      AND m.journal_seq = j.seq);
