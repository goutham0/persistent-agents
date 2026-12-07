UPDATE tasks
   SET status      = 'running',
       lease_owner = %(worker)s,
       lease_until = now() + interval '30 seconds',
       updated_at  = now()
 WHERE task_id = (
         SELECT task_id FROM tasks
          WHERE status = 'pending'
             OR (status = 'running'   AND lease_until < now())
             OR (status = 'suspended' AND wake_at <= now())
          ORDER BY updated_at
          LIMIT 1
          FOR UPDATE SKIP LOCKED)
RETURNING task_id, agent_id, state;
