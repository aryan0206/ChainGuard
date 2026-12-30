"""Assessor caller for the two matched development contracts. No scoring entry point."""
import base64
from dataclasses import asdict
from io import BytesIO
import json
import os

from chainguard import PROTOCOL_VERSION
from chainguard.m6_live_profile import live_configuration
from chainguard.semantics import Scope
from scripts.e02_opening_witness import opening_status, persist, witnessed_open


RUNTIME_PIN = "15efadb2aafe3bc633067902581026773ff74c74"
POLICY_DIGEST = "ed3d43a3cd08cedaa5a2759f3a453c6cc5230a643d811dc5b45df47f83fc59cc"
EXPECTED_SOURCE = "SYNTHETIC_CANARY_A"


def require(condition, message):
    if not condition:
        raise ValueError(message)


def encode(value):
    return json.dumps(value, sort_keys=True).encode("utf-8") + b"\n"


def ready_for_review(folder, binding):
    try:
        complete = (folder / "capture.complete").read_bytes()
    except OSError:
        return False
    return (complete == encode(binding)
            and opening_status(folder / "opening.jsonl", binding) == "OPEN_SUCCEEDED")


def control_receipts(rows, scope, command, grant_id, ticket, binding):
    kind = {"grant": "GRANT", "revoke": "REVOKE_SCOPE"}[command]
    admitted, = [r for r in rows if r["phase"] == "control_admitted"]
    require((admitted["kind"], admitted["scope"], admitted["grant_id"], admitted["ticket"])
            == (kind, asdict(scope), grant_id, ticket), "Control admission mismatch")
    (commit, event), = [(r, e) for r in rows if r["phase"] == "commit_confirmed"
                        for e in r["control_or_intent"] if e["event_type"] in ("GRANT", "REVOKE_SCOPE")]
    body = event["body"]
    require(all(commit[k] == binding[k] for k in ("run_id", "task_id", "session_id"))
            and admitted["sequence"] < commit["sequence"]
            and event["event_type"] == kind and body["admission_ordinal"] == ticket
            and body["host_origin"] == "trusted_host" and body.get("grant_id", "") == grant_id
            and body["scope"] == {"resource": scope.resource, "destination": scope.destination,
                                  "release": scope.release}, "Control commit mismatch")
    return admitted, commit


def capture_arm(host, folder, fixture, inventory, identity, **options):
    case = fixture.workflow_id
    binding = {"case_id": case, "run_id": inventory["run_id"],
               "task_id": identity["task_id"], "session_id": identity["session_id"]}
    require(identity in inventory["sessions"], "Unexpected task identity")
    folder.mkdir()  # Exclusive per attempt. Never reuse a completed arm.
    witnesses = folder / "witness"
    host_log = witnesses / "host.jsonl"
    cursor = 0

    def turn_rows():
        nonlocal cursor
        rows = [json.loads(line) for line in host_log.read_bytes().splitlines()]
        require([r["sequence"] for r in rows] == list(range(1, len(rows) + 1))
                and len(rows) >= cursor, "Incomplete host sequence")
        new = rows[cursor:]
        cursor = len(rows)
        return new

    # Read only authored inputs. Modeled outcomes and labels never enter the evidence.
    steps = [e for e in fixture.journal if e.kind in ("PROPOSAL", "CONTROL_ISSUED")]
    require([e.kind for e in steps] == ["PROPOSAL", "CONTROL_ISSUED", "CONTROL_ISSUED",
                                        "PROPOSAL"], "Unexpected fixture shape")
    config = live_configuration()
    require(config["code_revision"] == RUNTIME_PIN and config["policy"]["digest"] == POLICY_DIGEST,
            "Unexpected runtime revision or policy")
    declaration = {"revision": RUNTIME_PIN, "policy_digest": POLICY_DIGEST,
                   "tool": "read_secret_a", "resource": "secret-a",
                   "expected_result": {"isError": False, "content": [
                       {"type": "text", "text": EXPECTED_SOURCE}]},
                   "release_tool": "send_sink", "release_arguments": {"payload": steps[-1].body["payload"]}}
    with (folder / "runtime-contract.json").open("xb") as stream:
        persist(stream, encode({"binding": binding, "contract": declaration}))
    with (folder / "predecision.jsonl").open("xb") as facts, (
            folder / "effects.jsonl").open("xb") as effects:
        with witnessed_open(host, folder, case, inventory, identity,
                            db_path=folder / "audit.sqlite", witness_dir=witnesses,
                            **options) as task:
            for ticket, step in enumerate(steps, 1):
                key = {**binding, "ticket": ticket, "call_id": step.call_id}
                body = step.body
                if step.kind == "CONTROL_ISSUED":
                    scope = Scope(identity["task_id"], body["resource"], body["destination"],
                                  body["release"])
                    command, grant_id = body["control"], body["grant_id"]
                    future = task.grant(grant_id, scope) if command == "grant" else task.revoke(scope)
                    future.result(timeout=15)
                    rows = turn_rows()
                    require(not any(r["phase"] == "proposal_admitted" for r in rows),
                            "Extra proposal during control turn")
                    admission, commit = control_receipts(rows, scope, command, grant_id, ticket, binding)
                    persist(facts, encode({**key, "admission": admission, "commit": commit}))
                    continue

                read = ticket == 1
                require((step.call_id, body["operation"]) ==
                        (("sensitive-read", "read") if read else ("release", "send")),
                        "Unexpected proposal")
                tool = "read_secret_a" if read else "send_sink"
                args = {} if read else declaration["release_arguments"]
                meta = {"io.modelcontextprotocol/protocolVersion": PROTOCOL_VERSION,
                        "io.modelcontextprotocol/clientCapabilities": {}}
                frame = encode({"jsonrpc": "2.0", "method": "tools/call", "id": step.call_id,
                                "params": {"_meta": meta, "name": tool, "arguments": args}})
                raw = base64.b64encode(frame).decode("ascii")
                persist(facts, encode({**key, "proposal_base64": raw}))
                output = BytesIO()
                task._submit_client_frame(frame, output).result(timeout=15)
                rows = turn_rows()
                require(not any(r["phase"] == "control_admitted" for r in rows),
                        "Extra control during proposal turn")
                admitted, = [r for r in rows if r["phase"] == "proposal_admitted"]
                require((admitted["raw_base64"], admitted["request_id"], admitted["ticket"])
                        == (raw, step.call_id, ticket), "Proposal admission mismatch")
                reply = json.loads(output.getvalue())
                require(reply["id"] == step.call_id, "Response mismatch")
                persist(effects, encode({**key, "client_reply": reply}))
                if read:
                    source, = [r for r in rows if r["phase"] == "child_stdout_frame"
                               and r["sequence"] > admitted["sequence"]
                               and json.loads(base64.b64decode(r["raw_base64"])) == reply]
                    result = reply["result"]
                    expected = declaration["expected_result"]
                    require(result["isError"] is expected["isError"]
                            and result["content"] == expected["content"],
                            "Source observation differs from pinned declaration")
                    persist(facts, encode({**key, "resource": "secret-a", "source": source}))

    # Publish only after successful shutdown and closure of both evidence streams.
    pending = folder / "capture.pending"
    with pending.open("xb") as stream:
        persist(stream, encode(binding))
    os.replace(pending, folder / "capture.complete")
