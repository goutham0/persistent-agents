SELECT value, content, as_of, as_of_stated, source_url, memory_id
FROM memories
WHERE agent_id = %(agent)s
  AND subject = %(subject)s
  AND attribute = %(attribute)s
  AND as_of <= %(valid_at)s                                    -- (1)
  AND written_at <= %(known_at)s                               -- (2)
  AND (retracted_at IS NULL OR retracted_at > %(known_at)s)    -- (3)
ORDER BY as_of DESC, written_at DESC                           -- (4)
LIMIT 1;
