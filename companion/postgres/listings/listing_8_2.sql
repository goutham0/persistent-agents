SELECT coalesce(split_part(w.correlation_key, ':', 1), 'timer') AS waiting_for,
       count(*)                                                AS tasks,
       max(now() - t.updated_at)                               AS longest_wait,
       count(*) FILTER (WHERE t.wake_at < now() - interval '1 minute')
                                                               AS overdue,
       min(w.expires_at)                                       AS next_deadline
  FROM tasks t
  LEFT JOIN wake_conditions w ON w.task_id = t.task_id
 WHERE t.status = 'suspended'
 GROUP BY 1
 ORDER BY tasks DESC;
