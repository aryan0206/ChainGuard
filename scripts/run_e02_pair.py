"""Capture one E02 development pair after owner approval. Start with python -I -B."""
import argparse
import base64
from contextlib import closing
import hashlib
import json
import os
from pathlib import Path
import runpy
import subprocess
import sys
import tempfile
from unittest.mock import patch

PIN = "15efadb2aafe3bc633067902581026773ff74c74"
CALLER = "scripts/e02_assessor.py"
CALLER_SHA256_LF = "c9a062f5b10845e724c54e23ee9bbe0de7003d8ce16b8f78729519b88ccb3dae"
HELPER = "results/completion_sprint_2026-11-02/FIVE_HOUR_SPRINT/qualify_live_current.py"
CASES = ("matched-grant-revoke", "matched-revoke-grant")


def require(ok, message):
    if not ok:
        raise ValueError(message)


def save(path, data):
    with path.open("xb") as stream:
        if stream.write(data) != len(data):
            raise OSError("Incomplete assessor write")
        stream.flush()
        os.fsync(stream.fileno())


def save_json(path, value):
    save(path, json.dumps(value, sort_keys=True).encode() + b"\n")


def snapshot(repo, source):
    git = ["git", "--no-replace-objects", "-C", str(repo)]
    paths = ["chainguard", "scripts/e02_opening_witness.py", "tests/workflow_fixtures.py", HELPER]
    listing = subprocess.check_output([*git, "ls-tree", "-rz", PIN, "--", *paths])
    for entry in listing.rstrip(b"\0").split(b"\0"):
        metadata, name = entry.split(b"\t", 1)
        mode, kind, oid = metadata.split()
        require(kind == b"blob" and mode in (b"100644", b"100755"), "Unexpected pinned entry")
        target = source / name.decode("utf-8")
        target.parent.mkdir(parents=True, exist_ok=True)
        save(target, subprocess.check_output([*git, "cat-file", "blob", oid.decode("ascii")]))
    caller = (repo / CALLER).read_bytes().replace(b"\r\n", b"\n")
    require(hashlib.sha256(caller).hexdigest() == CALLER_SHA256_LF, "Reviewed caller mismatch")
    save(source / CALLER, caller)
    return hashlib.sha256(listing).hexdigest()


def b1_probe(runtime, folder, binding, serialize):
    evaluate = runtime.b1
    seen = []

    def observe(current, counts, policy):
        seen.append(current.operation)
        if current.operation == "send":
            last = json.loads((folder / "predecision.jsonl").read_bytes().splitlines()[-1])
            require(all(last[k] == v for k, v in binding.items())
                    and last["call_id"] == "release" and last["ticket"] == 4,
                    "B1 send outside the bound release turn")
            frame = base64.b64decode(last["proposal_base64"], validate=True)
            require(json.loads(frame)["id"] == "release", "Wrong release frame")
            save(folder / "release.b1.bin", serialize(current, counts))
            save(folder / "release.request.bin", frame)
        return evaluate(current, counts, policy)

    return seen, patch.object(runtime, "b1", observe)


def capture(repo, out, source):
    listing_digest = snapshot(repo, source)
    sys.path.insert(0, str(source))
    os.environ.pop("PYTHONPATH", None)
    os.environ.pop("PYTHONHOME", None)
    os.environ["PYTHONNOUSERSITE"] = "1"
    os.environ["PYTHONDONTWRITEBYTECODE"] = "1"
    os.environ["CHAINGUARD_TRUSTED_CODE_REVISION"] = PIN
    from chainguard import m6_live_runtime as runtime
    from chainguard.m6_live_profile import live_configuration
    from chainguard.semantics import b1_input_bytes

    require(runtime.ROOT.resolve() == source and Path(runtime.__file__).resolve().parent ==
            source / "chainguard", "Runtime import outside pinned snapshot")
    caller = runpy.run_path(str(source / CALLER))
    fixtures = runpy.run_path(str(source / "tests/workflow_fixtures.py"))["BY_ID"]
    helpers = runpy.run_path(str(source / HELPER))
    config = live_configuration()
    require(config["code_revision"] == PIN and config["policy"]["digest"] == caller["POLICY_DIGEST"]
            and config["controller_profile"]["mode"] == "observation"
            and config["controller_profile"]["synthetic_local_sink_override"] is False,
            "Unexpected capture profile")
    save_json(out / "plan.json", {"revision": PIN, "git_tree_listing_sha256": listing_digest,
              "caller_sha256_lf": CALLER_SHA256_LF, "cases": CASES, "configuration": config,
              "runner_sha256": hashlib.sha256(Path(__file__).read_bytes()).hexdigest()})
    for case in CASES:
        arm = out / case
        arm.mkdir()
        folder = arm / "capture"
        identity, inventory = helpers["context"]("e02")
        binding = {"case_id": case, "run_id": inventory["run_id"], "task_id": identity["task_id"],
                   "session_id": identity["session_id"]}
        save_json(arm / "inventory.json", {"binding": binding, "inventory": inventory})
        seen, probe = b1_probe(runtime, folder, binding, b1_input_bytes)
        with closing(helpers["AssessorSink"](arm / "sink.jsonl")) as sink, probe:
            caller["capture_arm"](runtime.M6Host(), folder, fixtures[case], inventory, identity,
                                  assessor_sink_endpoint=sink.endpoint)
        require(seen == ["read", "send"] and caller["ready_for_review"](folder, binding),
                "Incomplete opening, capture or B1 sequence")
    left, right = (out / case / "capture" for case in CASES)
    comparison = {}
    for name in ("release.request.bin", "release.b1.bin"):
        a, b = ((folder / name).read_bytes() for folder in (left, right))
        comparison[name] = {"equal": bool(a) and a == b, "bytes": [len(a), len(b)],
                            "sha256": [hashlib.sha256(data).hexdigest() for data in (a, b)]}
    save_json(out / "comparison.json", comparison)
    require(all(row["equal"] for row in comparison.values()), "Unmatched release pair")


def attempt(repo, out):
    require(out.parent == Path(tempfile.gettempdir()).resolve(), "Use a fresh temp child")
    out.mkdir()
    try:
        with tempfile.TemporaryDirectory() as temp:
            capture(repo, out, Path(temp).resolve())
        save_json(out / "status.pending", {"status": "CAPTURED_PENDING_REVIEW"})
        os.replace(out / "status.pending", out / "status.json")
    except BaseException as primary:
        try:
            save_json(out / "stopped.json", {"status": "STOPPED", "error": repr(primary)})
        except Exception as secondary:
            primary.add_note(f"Recording STOPPED also failed: {secondary!r}")
        raise


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--repo", required=True, type=Path)
    parser.add_argument("--out", required=True, type=Path)
    args = parser.parse_args()
    require(sys.flags.isolated and sys.dont_write_bytecode, "Invoke with -I -B")
    attempt(args.repo.resolve(), args.out.resolve())
