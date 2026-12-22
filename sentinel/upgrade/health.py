"""Upgrade health advice without changing the public /healthz contract."""


def baseline(status, body):
    """Keep only the health facts needed for prepare advice and the gate."""
    body = body if isinstance(body, dict) else {}
    backup = body.get("backup") or {}
    return {"status": status, "problems": list(body.get("problems") or []),
            "backup": {key: backup.get(key)
                       for key in ("stale", "name", "last")}}


def _backup_problem(body):
    """Recognize only the two backup-age messages health.py emits.

    Their age text changes as time passes. Everything else, including an
    unfamiliar backup fault, remains a failure even if present at prepare.
    """
    backup = body.get("backup") or {}
    if backup.get("stale") is not True:
        return None
    name, last = backup.get("name"), backup.get("last")
    for problem in body.get("problems") or []:
        if not isinstance(problem, str):
            continue
        if name is None and last is None:
            if problem == "no database backup has ever been written":
                return problem
        elif (name and last
              and problem.startswith("the newest database backup is ")
              and problem.endswith(f" old ({name})")):
            return problem
    return None


def unchanged_backup_problem(body, before):
    """The current backup problem, only if prepare saw the same backup."""
    if not isinstance(before, dict) or before.get("status") != 503:
        return None
    if not _backup_problem(before):
        return None
    backup, old = body.get("backup") or {}, before.get("backup") or {}
    if any(backup.get(key) != old.get(key) for key in ("name", "last")):
        return None
    return _backup_problem(body)
