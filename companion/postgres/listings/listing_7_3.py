from datetime import timedelta

MARGIN = timedelta(days=7)      # move pinned tasks a week before retirement


def version_for_next_step(conn, task, now, waking: bool) -> int:
    """Called at a step boundary, after the checkpoint, before the next step."""
    ver = task.manifest_ver
    while True:
        row = conn.execute(
            "SELECT m.manifest_ver, m.upgrade, p.retire_by"
            " FROM manifests m"
            " JOIN manifests p ON p.agent_id = m.agent_id"
            "                 AND p.manifest_ver = m.parent_ver"
            " WHERE m.agent_id = %s AND m.parent_ver = %s"
            "   AND m.status = 'live'",
            (task.agent_id, ver)).fetchone()
        if row is None:
            return ver                                        # (1)
        child, upgrade, retire_by = row
        retiring = retire_by is not None and now >= retire_by - MARGIN
        if upgrade == "at_boundary" or (upgrade == "at_wake" and waking) or retiring:
            ver = child                                       # (2)
        else:
            return ver                                        # (3)
