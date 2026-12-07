-- Running, but no save for 15 minutes: stuck inside a step.
SELECT task_id, agent_id, lease_owner, now() - updated_at AS since_save
  FROM tasks
 WHERE status = 'running' AND updated_at < now() - interval '15 minutes'
 ORDER BY updated_at;

-- Claimed three times or more without a save: a poison task.
-- Needs: ALTER TABLE tasks ADD COLUMN claims INT NOT NULL DEFAULT 0;
-- the claim sets claims = claims + 1, the fenced save sets claims = 0.
SELECT task_id, agent_id, claims, state -> 'step' AS step
  FROM tasks
 WHERE claims >= 3
 ORDER BY claims DESC;
