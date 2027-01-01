"""Assessor-side opening boundary for the two E02 development arms."""
from contextlib import contextmanager
import json
import os


def record(binding, sequence, phase):
    row = {**binding, "sequence": sequence, "phase": phase}
    return (json.dumps(row, sort_keys=True) + "\n").encode("utf-8")


def persist(stream, row):
    if stream.write(row) != len(row):
        raise OSError("Incomplete opening journal write")
    stream.flush()
    os.fsync(stream.fileno())


def opening_status(path, expected):
    """Compare the complete opening journal with the assessor's arm inventory."""
    try:
        data = path.read_bytes()
    except OSError:
        return "INDETERMINATE"
    attempt = record(expected, 1, "OPEN_ATTEMPT")
    for phase in ("OPEN_SUCCEEDED", "OPEN_FAILED"):
        if data == attempt + record(expected, 2, phase):
            return phase
    return "INDETERMINATE"


def witnessed_open(host, folder, case_id, inventory, identity, **options):
    """Only the yielded handle may receive this arm's proposals or controls."""
    if case_id not in ("matched-grant-revoke", "matched-revoke-grant"):
        raise ValueError("Unknown E02 fixture case")
    return open_bound_task(host, folder, case_id, inventory, identity, **options)


@contextmanager
def open_bound_task(host, folder, case_id, inventory, identity, **options):
    """Yield the task only after reading back the bound opening evidence."""
    binding = {"case_id": case_id, "run_id": inventory["run_id"],
               "task_id": identity["task_id"], "session_id": identity["session_id"]}
    path = folder / "opening.jsonl"
    with path.open("xb", buffering=0) as journal:
        persist(journal, record(binding, 1, "OPEN_ATTEMPT"))
        try:
            task = host.open_task(trusted_inventory=inventory, **identity, **options)
        except Exception as opening_error:
            try:
                persist(journal, record(binding, 2, "OPEN_FAILED"))
            except BaseException as secondary:
                opening_error.add_note(f"Recording OPEN_FAILED also failed: {secondary!r}")
            raise
        try:
            persist(journal, record(binding, 2, "OPEN_SUCCEEDED"))
            if opening_status(path, binding) != "OPEN_SUCCEEDED":
                raise ValueError("Incomplete or conflicting task-opening witness")
            yield task
        except BaseException as primary:
            try:
                task.shutdown().result(timeout=10)
            except BaseException as secondary:
                primary.add_note(f"Task shutdown also failed: {secondary!r}")
            raise
        else:
            task.shutdown().result(timeout=10)
