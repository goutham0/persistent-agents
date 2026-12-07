CREATE INDEX tasks_pending ON tasks (updated_at)  WHERE status = 'pending';
CREATE INDEX tasks_due     ON tasks (wake_at)     WHERE status = 'suspended';
CREATE INDEX tasks_stale   ON tasks (lease_until) WHERE status = 'running';

-- The timer branch. The pending and expired-lease branches differ only
-- in the WHERE and ORDER BY of the inner query.
UPDATE tasks
   SET status      = 'running',
       lease_owner = %(worker)s,
       lease_until = now() + %(lease_s)s * interval '1 second',
       updated_at  = now()
 WHERE task_id IN (
         SELECT task_id FROM tasks
          WHERE status = 'suspended' AND wake_at <= now()
          ORDER BY wake_at
          LIMIT %(batch)s
          FOR UPDATE SKIP LOCKED)
RETURNING task_id, agent_id, state;
