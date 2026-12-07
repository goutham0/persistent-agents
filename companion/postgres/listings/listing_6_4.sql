WITH support AS (
    SELECT value,
           COUNT(DISTINCT source_site) AS sites,                   -- (1)
           MAX(as_of)                  AS latest
    FROM memories
    WHERE agent_id = %(agent)s
      AND subject = %(subject)s
      AND attribute = %(attribute)s
      AND retracted_at IS NULL                                    -- (2)
      AND as_of <= now()
    GROUP BY value
)
SELECT value, sites, latest
FROM support
WHERE sites >= %(min_sites)s                                      -- (3)
ORDER BY latest DESC                                              -- (4)
LIMIT 1;
