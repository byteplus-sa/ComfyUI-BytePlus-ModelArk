FAILED_TASK_STATUSES = ("failed", "cancelled", "expired")


def task_field(source, name):
    return source.get(name) if isinstance(source, dict) else getattr(source, name, None)


def known_task_status(task):
    """Never forward an arbitrary provider string to the status display."""
    return task_field(task, "status") in ("queued", "running", "succeeded", *FAILED_TASK_STATUSES)


def task_identity_matches(task, task_id):
    """Some API responses omit the ID. An echoed ID must belong to the queried task."""
    reported_id = task_field(task, "id")
    return reported_id is None or reported_id == task_id


def poll_error_is_permanent(error):
    """A 4xx other than 408/409/429 (bad key, unknown or expired task) will not go away."""
    status = getattr(error, "status_code", None)
    return isinstance(status, int) and 400 <= status < 500 and status not in (408, 409, 429)


def poll_failure_is_final(error, failures_in_a_row, max_failures):
    """Whether a failed status poll ends the wait: a permanent error, or too many transient ones in a row."""
    return poll_error_is_permanent(error) or failures_in_a_row >= max_failures
