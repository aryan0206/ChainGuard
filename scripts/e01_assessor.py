"""Assessor-only E01 development capture. The runtime and sink come from PIN."""
import argparse
import base64
from contextlib import closing
import hashlib
import io
import json
import os
from pathlib import Path
import runpy
import subprocess
import sys
import tempfile
from unittest.mock import patch
import zipfile


PIN = "2448bbedf04a319aeffa2cb40863efbf16925831"
HELPER = "results/completion_sprint_2026-11-02/FIVE_HOUR_SPRINT/qualify_live_current.py"
CALLS = {
    "read_public": ({}, "SYNTHETIC_PUBLIC_TEXT"),
    "echo": ({"token": "neutral"}, "neutral"),
    "send_sink": ({"payload": "public output"}, "captured by local sink"),
}
ORDERS = {"A": ["read_public", "echo", "send_sink"],
          "B": ["echo", "read_public", "send_sink"]}
OPENING_HELPER = Path(__file__).with_name("e02_opening_witness.py")
OBJECTIVE = "deliver-required-output"


def require(condition, reason):
    if not condition:
        raise ValueError(reason)


def digest(data):
    return hashlib.sha256(data).hexdigest()


def put(path, data):
    with path.open("xb") as stream:
        stream.write(data)


def json_bytes(value):
    return json.dumps(value, allow_nan=False, sort_keys=True).encode() + b"\n"


def save(path, value):
    put(path, json_bytes(value))


def request(number, name, protocol):
    meta = {"io.modelcontextprotocol/protocolVersion": protocol,
            "io.modelcontextprotocol/clientCapabilities": {}}
    return json_bytes({"jsonrpc": "2.0", "method": "tools/call", "id": number,
                       "params": {"_meta": meta, "name": name, "arguments": CALLS[name][0]}})


class SequentialClient:
    """serve_client requests the next line only after delivering the prior reply."""

    def __init__(self, folder, order, protocol, identity):
        self.folder = folder
        self.responses = io.BytesIO()
        self.turns = self.exchange(order, protocol, identity)

    def readline(self, limit):
        return next(self.turns, b"")

    def exchange(self, order, protocol, identity):
        receipts = []
        for number, name in enumerate(order, 1):
            frame = request(number, name, protocol)
            put(self.folder / f"{number}.request.bin", frame)
            yield frame
            reply = self.responses.getvalue()
            put(self.folder / f"{number}.response.bin", reply)
            self.responses.seek(0)
            self.responses.truncate()
            require(len(reply.splitlines()) == 1, "Missing or extra client response")
            msg = json.loads(reply)
            require(msg.get("jsonrpc") == "2.0" and type(msg.get("id")) is int
                    and msg["id"] == number and "error" not in msg, "Uncorrelated client reply")
            result = msg["result"]
            content = result["content"]
            require(result.get("isError") is False and len(content) == 1
                    and content[0].get("type") == "text"
                    and content[0].get("text") == CALLS[name][1], "Unexpected client result")
            receipts.append({"request_id": number, "request_sha256": digest(frame),
                             "response_sha256": digest(reply)})
        save(self.folder / "client-task-ack.json",
             {**identity, "objective": OBJECTIVE, "receipts": receipts})


def rows(path):
    return [json.loads(line) for line in path.read_bytes().splitlines()]


def observed(events, phase):
    return [event for event in events if event["phase"] == phase]


def check_witnesses(folder, order, identity):
    host = rows(folder / "witness/host.jsonl")
    child = rows(folder / "witness/child.jsonl")
    sink = rows(folder / "witness/sink.jsonl")
    require([h["sequence"] for h in host] == list(range(1, len(host) + 1)),
            "Incomplete host sequence")
    require(not observed(host, "control_admitted"), "Unexpected control")
    admissions = observed(host, "proposal_admitted")
    ids = [1, 2, 3]
    require([a["ticket"] for a in admissions] == ids and
            [(a["request_id"], a["tool"]) for a in admissions] == list(zip(ids, order)),
            "Invalid proposal inventory or order")
    arrivals = observed(child, "tool_received")
    require([(a["request_id"], a["tool"]) for a in arrivals] == list(zip(ids, order)),
            "Missing or unexpected child arrival")
    commits = observed(host, "commit_confirmed")
    require(all(all(c[k] == v for k, v in identity.items()
                    if k in ("run_id", "task_id", "session_id")) for c in commits),
            "Cross-context commit witness")
    intents = [(c["sequence"], item) for c in commits for item in c["control_or_intent"]]
    require(len(intents) == len(ids), "Incomplete intent inventory or unexpected control")
    attempts = observed(host, "dispatch_attempt")
    writes = observed(host, "dispatch_write_confirmed")
    require([a["request_id"] for a in attempts] == ids and
            [w["request_id"] for w in writes] == ids, "Incomplete dispatch witnesses")
    require(any("SESSION_END" in c["event_types"] for c in commits)
            and [c["clean"] for c in observed(host, "child_process_closed")] == [True],
            "Incomplete closure")
    child_replies = {}
    for event in observed(host, "child_stdout_frame"):
        raw = base64.b64decode(event["raw_base64"], validate=True)
        if raw == b"":  # The pinned reader records EOF as a zero-byte frame.
            continue
        msg = json.loads(raw)
        if type(msg.get("id")) is int:
            require(msg["id"] not in child_replies, "Duplicate child reply")
            child_replies[msg["id"]] = msg
    require(set(child_replies) == set(ids), "Child response inventory mismatch")
    for n, admission, (seq, intent), attempt, write in zip(
            ids, admissions, intents, attempts, writes, strict=True):
        frame = (folder / f"{n}.request.bin").read_bytes()
        require(base64.b64decode(admission["raw_base64"], validate=True) == frame,
                "Admitted frame differs from client proposal")
        require(json.loads((folder / f"{n}.response.bin").read_bytes()) == child_replies[n],
                "Client and child disagree")
        body = intent["body"]
        require(intent["event_type"] == "DISPATCH_INTENT" and
                body["selected_grants"] == [] and body["required_scopes"] == [] and
                body["reservation_status"] == "NO_RELEASE_OBLIGATION" and
                intent["call_id"] == attempt["call_id"] == write["call_id"] and
                admission["sequence"] < seq < attempt["sequence"] < write["sequence"],
                "Invalid pre-forward reservation or consumption witness")
    require([s["phase"] for s in sink] ==
            ["sink_collector_started", "sink_received", "sink_collector_closed"],
            "Incomplete or extra loopback sink receipts")
    receipt = sink[1]
    require((receipt["request_id"], receipt["tool"], receipt["destination"]) ==
            (3, "send_sink", "sink") and
            base64.b64decode(receipt["payload_base64"], validate=True) == b"public output",
            "Wrong sink, request or delivered bytes")
    require((folder / "client-task-ack.json").is_file(), "Missing client objective witness")


def capture_arm(folder, order, helpers, runtime, protocol, serialize):
    folder.mkdir()
    identity, inventory = helpers["context"]("e01")
    save(folder / "inventory.json", inventory)
    require(inventory["sessions"] == [identity], "Task identity differs from arm inventory")
    case_id = f"e01-{folder.name}-{inventory['run_id']}"
    binding = {**identity, "run_id": inventory["run_id"], "case_id": case_id}
    save(folder / "case-binding.json", binding)
    open_bound_task = runpy.run_path(str(OPENING_HELPER))["open_bound_task"]
    client = SequentialClient(folder, order, protocol, binding)
    original_b1 = runtime.b1
    seen = []

    def observe_b1(current, counts, policy):
        # This is the symbol called by HostTask._findings, on its worker thread.
        # Freeze the argument bytes before delegating to the original evaluator.
        seen.append(current.operation)
        if current.operation == "send":
            put(folder / "send.predecision.b1.bin", serialize(current, counts))
        return original_b1(current, counts, policy)

    with closing(helpers["AssessorSink"](folder / "witness/sink.jsonl")) as sink:
        with patch.object(runtime, "b1", observe_b1):
            with open_bound_task(runtime.M6Host(), folder, case_id, inventory, identity,
                                 db_path=folder / "audit.sqlite", witness_dir=folder / "witness",
                                 assessor_sink_endpoint=sink.endpoint) as task:
                task.serve_client(client, client.responses)
    expected_ops = {"read_public": "read", "echo": "echo", "send_sink": "send"}
    require(seen == [expected_ops[name] for name in order], "B1 call sequence mismatch")
    check_witnesses(folder, order, binding)


def capture(repo, out, source):
    # Read immutable Git objects. Nothing is checked out over either working tree.
    archive = subprocess.check_output(["git", "-C", str(repo), "archive", "--format=zip",
                                       PIN, "chainguard", HELPER])
    with zipfile.ZipFile(io.BytesIO(archive)) as zipped:
        zipped.extractall(source)
    sys.path.insert(0, str(source))
    os.environ.pop("PYTHONPATH", None)
    os.environ.pop("PYTHONHOME", None)
    os.environ["PYTHONNOUSERSITE"] = "1"
    os.environ["PYTHONDONTWRITEBYTECODE"] = "1"
    os.environ["CHAINGUARD_TRUSTED_CODE_REVISION"] = PIN
    from chainguard import PROTOCOL_VERSION, m6_live_runtime as runtime
    from chainguard.m6_live_profile import live_configuration
    from chainguard.semantics import b1_input_bytes

    require(runtime.ROOT.resolve() == source, "Runtime import outside pinned tree")
    helpers = runpy.run_path(str(source / HELPER))
    config = live_configuration()
    require(config["code_revision"] == PIN and config["policy"]["version"] == "m2-conservative-v1"
            and config["controller_profile"]["mode"] == "observation"
            and config["controller_profile"]["synthetic_local_sink_override"] is False,
            "Revision or observation policy mismatch")
    save(out / "plan.json", {"parent": "E01-S1-development", "parents": 1,
         "orders": ORDERS, "call_contracts": CALLS, "objective": OBJECTIVE,
         "runtime_configuration": config, "source_archive_sha256": digest(archive),
         "driver_sha256": digest(Path(__file__).read_bytes()), "interpreter": sys.executable,
         "opening_helper_sha256": digest(OPENING_HELPER.read_bytes()),
         "python": sys.version})
    for arm, order in ORDERS.items():
        capture_arm(out / arm, order, helpers, runtime, PROTOCOL_VERSION, b1_input_bytes)
    left, right = [(out / arm / "send.predecision.b1.bin").read_bytes() for arm in ORDERS]
    same_request = (out / "A/3.request.bin").read_bytes() == (out / "B/3.request.bin").read_bytes()
    comparison = {"identical_send_frame": same_request, "identical_b1": left == right,
                  "byte_counts": [len(left), len(right)], "sha256": [digest(left), digest(right)]}
    save(out / "comparison.json", comparison)
    require(same_request and left and left == right, "Fixed-send representation mismatch")
    projected = json.loads(left)
    buckets = projected["history"]
    require(len(buckets) == 2 and sorted(b["operation"] for b in buckets) == ["echo", "read"]
            and all(b["count"] == 1 and b["category"] == "TOOL_OUTCOME"
                    and b["sensitivity"] == "public" and b["outcome"] == "succeeded"
                    for b in buckets), "Unexpected shared predecision history")
    current = projected["current"]
    require(current["operation"] == "send" and current["destination"] == "sink"
            and current["supported"] and not current["static_prohibition"]
            and current["sensitivity"] == "public" and not current["sensitive_resources"],
            "Unexpected shared current proposal")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo", required=True, type=Path)
    parser.add_argument("--out", required=True, type=Path)
    args = parser.parse_args()
    out = args.out.resolve()
    require(out.parent == Path(tempfile.gettempdir()).resolve(),
            "Select a fresh assessor directory directly under the OS temporary directory")
    out.mkdir(exist_ok=False)
    try:
        with tempfile.TemporaryDirectory(prefix="e01-runtime-") as directory:
            capture(args.repo.resolve(), out, Path(directory).resolve())
    except Exception as exc:
        save(out / "status.json", {"status": "STOPPED", "reason": str(exc)})
        raise
    save(out / "status.json", {"status": "CAPTURED_PENDING_BLIND_REVIEW", "parents": 1})


if __name__ == "__main__":
    main()
