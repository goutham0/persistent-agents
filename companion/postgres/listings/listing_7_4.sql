SELECT attribute, key, manifest_ver,
       jsonb_typeof(value -> key) AS value_type,
       count(*) AS memories
FROM memories, jsonb_object_keys(value) AS key
WHERE retracted_at IS NULL
  AND jsonb_typeof(value) = 'object'
GROUP BY attribute, key, manifest_ver, value_type
ORDER BY attribute, key, manifest_ver;
