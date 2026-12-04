"""Bounded format recovery and presampled comparison; no scientific changes."""

import argparse
import ast
import collections
import inspect
import json
import os
import sqlite3
import textwrap
import time

import accounting
import transport
from accounting import AUTHORITY, CumulativeBudget, completion_gate
from auth_control import balance, now
from bootstrap import OUT
from common import load, save, sha
from costing import forecast
from lease import controller_lease
from planning import body_for_slot, slot
from recovery_pass import receipt_settled, replace_complete_guard, scoped_attempt

DEST = OUT / "control/overnight_followup"


def schema_format_only(fields):
    """A parsed answer is retryable only for structural format, not enum/evidence disputes."""
    if not fields:
        return False
    for f in fields.values():
        errors = f.get("schema_errors", [])
        if not errors or any(
            not any(
                token in e
                for token in (
                    "Additional properties are not allowed",
                    "is a required property",
                    "is not of type",
                    "is not of type",
                )
            )
            for e in errors
        ):
            return False
    return True


def effective_field(old, new, authorised):
    if old is None:
        return new
    if authorised and old.get("schema_errors") and not new.get("schema_errors"):
        return {**new, "replaces_schema_invalid_attempt": old.get("attempt")}
    return old


def install_export_overlay():
    """Use the first schema-valid retry, retaining earlier schema-valid rejected evidence."""
    import monitor

    path = DEST / "manifest.json"
    if not path.exists() or getattr(monitor.records, "recovery_overlay", False):
        return
    manifest = load(path)
    allowed = {r["logical"]: r["baseline_attempts"] for r in manifest["recovery"]}
    original = monitor.records

    def records():
        calls, effective, votes = original()
        replacements = []
        for v in sorted(votes, key=lambda r: (r["logical"], r["attempt"])):
            k = v["logical"]
            if k not in allowed or v["attempt"] != allowed[k] + 1:
                continue
            for name, f in v["fields"].items():
                old = effective.get(k, {}).get(name)
                new = {**f, "attempt": v["attempt"]}
                selected = effective_field(old, new, True)
                effective.setdefault(k, {})[name] = selected
                if selected is not old:
                    replacements.append(
                        {
                            "logical": k,
                            "field": name,
                            "old_attempt": old.get("attempt") if old else None,
                            "new_attempt": v["attempt"],
                            "valid": f.get("valid"),
                        }
                    )
        for key, source in load(OUT / "shared/exact_aliases.json").items():
            if source in effective:
                effective[key] = effective[source]
        save(DEST / "export_recovery_selections.json", replacements)
        return calls, effective, votes

    records.recovery_overlay = True
    monitor.records = records


def prepare():
    DEST.mkdir(parents=True, exist_ok=True)
    if (DEST / "manifest.json").exists():
        return load(DEST / "manifest.json")
    transport.frozen()
    calls, votes = {}, {}
    for phase in ("calibration", "production"):
        for line in (OUT / phase / "calls.jsonl").open():
            r = json.loads(line)
            calls[(r["logical"], r["attempt"])] = r
        for line in (OUT / phase / "votes.jsonl").open():
            r = json.loads(line)
            votes[(r["logical"], r["attempt"])] = r
    revalidated = OUT / "calibration/final_validation.jsonl"
    if revalidated.exists():
        for line in revalidated.open():
            r = json.loads(line)
            identity = (r["logical"], r["attempt"])
            if identity in votes and votes[identity].get("phase") == "calibration":
                votes[identity] = {**votes[identity], "fields": r["fields"]}
    with sqlite3.connect(AUTHORITY) as c:
        c.row_factory = sqlite3.Row
        attempts = collections.defaultdict(list)
        for a in c.execute("SELECT * FROM attempts WHERE logical LIKE 'v9::%'"):
            attempts[a["logical"]].append(dict(a))
    with sqlite3.connect(OUT / "shared/slots.sqlite3") as c:
        c.row_factory = sqlite3.Row
        core = [dict(r) for r in c.execute("SELECT * FROM slots WHERE priority='P0'")]
        comparison = [dict(r) for r in c.execute("SELECT * FROM slots WHERE priority='P2'")]
    previous = load(OUT / "control/settled_api_recovery/manifest.json")
    prior_recovery = {r["logical"]: r["baseline_attempts"] for r in previous["slots"]}
    counts = collections.defaultdict(collections.Counter)
    recovery, failure_rows = [], []
    for r in core:
        k = r["logical"]
        aa = sorted(attempts.get(k, []), key=lambda a: a["attempt"])
        if not aa:
            continue
        if not any(
            a["status"] in {"complete", "refused", "ambiguous"}
            or (a["attempt"] >= 2 and a["charged"] is not None)
            for a in aa
        ):
            continue
        rows = [calls.get((k, a["attempt"]), {}) for a in aa]
        latest = rows[-1]
        fields = {}
        for a in aa:
            for n, f in votes.get((k, a["attempt"]), {}).get("fields", {}).items():
                fields.setdefault(n, f)
        if latest.get("parseable") and any(
            f.get("valid") and f.get("label") is not None for f in fields.values()
        ):
            continue
        if any(a["charged"] is None for a in aa):
            reason = "unknown_charge"
        elif any(a["status"] == "refused" for a in aa):
            reason = "refusal"
        elif latest.get("finish_reason") == "length":
            reason = "truncation"
        elif latest.get("http_status", 200) >= 400:
            reason = "HTTP_" + str(latest["http_status"])
        elif latest.get("upstream_fault"):
            reason = "upstream_transport"
        elif latest.get("parseable"):
            reason = (
                "schema_format" if schema_format_only(fields) else "evidence_or_semantic_failure"
            )
        elif latest.get("raw_text") == "":
            reason = "empty_response"
        else:
            reason = "format_parse_error"
        counts[r["judge"]][reason] += 1
        allowed = reason in {
            "truncation",
            "schema_format",
            "format_parse_error",
            "empty_response",
            "upstream_transport",
            "HTTP_408",
            "HTTP_429",
            "HTTP_500",
            "HTTP_502",
            "HTTP_503",
            "HTTP_504",
        }
        excluded = (
            "Mistral remains under its existing independent controller"
            if r["judge"] == 4
            else "Prior authorised extra attempt already used"
            if k in prior_recovery and len(aa) > prior_recovery[k]
            else "Maximum three physical attempts"
            if len(aa) >= 3
            else "Unknown/refused/in-flight financial or response status"
            if any(
                a["charged"] is None or a["status"] in {"reserved", "ambiguous", "refused"}
                for a in aa
            )
            else "No qualifying API/structural-format failure; evidence and semantics are not retried"
            if not allowed
            else "Authoritative settled receipt missing or inconsistent"
            if any(not receipt_settled(call, a) for call, a in zip(rows, aa, strict=True))
            else None
        )
        failure_rows.append(
            {
                "logical": k,
                "judge": r["judge"],
                "reason": reason,
                "exclusion": excluded,
                "baseline_attempts": len(aa),
            }
        )
        if excluded:
            continue
        body, _ = body_for_slot(slot(k))
        if sha(transport.dumps(body).encode()) != r["fingerprint"]:
            raise ValueError("Scientific request fingerprint mismatch")
        recovery.append(
            {
                "logical": k,
                "judge": r["judge"],
                "baseline_attempts": len(aa),
                "fingerprint": r["fingerprint"],
                "reserved": r["reserved"],
                "reason": reason,
            }
        )
    result = {
        "at": now(),
        "plan_hash": load(OUT / "shared/plan.json")["plan_hash"],
        "authority": "User authorised settled formatting, truncation and empty-response recovery, periodic operational monitoring, and the frozen comparison when higher-priority work permits.",
        "counts": dict(counts),
        "failures": failure_rows,
        "recovery": sorted(
            recovery, key=lambda r: (r["logical"].split("::")[-2] == "full", r["logical"])
        ),
        "comparison": [r["logical"] for r in comparison],
        "no_new_sample": True,
        "maximum_recovery_micro_usd": sum(r["reserved"] for r in recovery),
    }
    save(DEST / "manifest.json", result)
    return result


def scoped_budget():
    tree = ast.parse(textwrap.dedent(inspect.getsource(CumulativeBudget.reserve)))
    replace_complete_guard(tree)
    namespace = dict(accounting.__dict__)
    exec(compile(tree, "<settled-schema-recovery-budget>", "exec"), namespace)
    return type(
        "SettledSchemaRecoveryBudget", (CumulativeBudget,), {"reserve": namespace["reserve"]}
    )


def terminal_keys():
    with sqlite3.connect(AUTHORITY) as c:
        return {
            r[0]
            for r in c.execute(
                "SELECT logical FROM attempts WHERE status IN ('complete','refused','ambiguous') OR (attempt>=2 AND charged IS NOT NULL)"
            )
        }


def execute(parent_pid):
    from control_workflow import routes
    from runtime_ops import TARGET

    manifest = load(DEST / "manifest.json")
    plan = transport.frozen()
    if plan["plan_hash"] != manifest["plan_hash"]:
        raise ValueError("Frozen plan mismatch")
    budget = scoped_budget()(AUTHORITY)
    run_recovery, _, _ = scoped_attempt(allow_complete=True)
    jobs = [("recovery", r) for r in manifest["recovery"]]
    jobs += [
        ("comparison", {"logical": k}) for k in manifest["comparison"] if slot(k)["judge"] != 4
    ]
    last_check, permitted, live = 0, False, {}
    scope_extended = False
    with controller_lease(DEST / "service.lock"):
        for kind, entry in jobs:
            if transport.STOP.exists() or time.time() >= TARGET - 3600:
                break
            os.kill(parent_pid, 0)
            if time.time() - last_check >= 300:
                fresh = routes()
                live = fresh["live_allowance"]
                selected = set(load(OUT / "control/effective_scope.json")["selected"]["keys"])
                selected.update(manifest["comparison"])
                remaining = forecast(selected, False)["totals"]
                worst_recovery = (
                    sum(
                        r["reserved"]
                        for r in manifest["recovery"]
                        if len(budget.state(r["logical"])) == r["baseline_attempts"]
                    )
                    / 1e6
                )
                guard = completion_gate(
                    remaining["conservative_usd"] + worst_recovery,
                    remaining["expected_usd"] + worst_recovery,
                    budget.summary(),
                    live["remaining_usd"],
                )
                permitted = fresh["pass"] and guard["pass"]
                transport.append(
                    DEST / "monitor.jsonl",
                    {
                        "at": now(),
                        "routes_pass": fresh["pass"],
                        "budget": budget.summary(),
                        "allowance": live,
                        "forecast": remaining,
                        "gate": guard,
                        "paused": load(OUT / "route_pauses.json")
                        if (OUT / "route_pauses.json").exists()
                        else {},
                        "production": load(OUT / "production/progress.json"),
                    },
                )
                last_check = time.time()
            if not permitted:
                save(
                    DEST / "deferred.json",
                    {
                        "at": now(),
                        "reason": "Fresh combined core/recovery/comparison budget or route gate failed",
                    },
                )
                break
            if kind == "comparison" and not scope_extended:
                path = OUT / "control/effective_scope.json"
                scope = load(path)
                save(DEST / "scope_before_comparison.json", scope)
                scope["selected"]["keys"] = sorted(
                    set(scope["selected"]["keys"]) | set(manifest["comparison"])
                )
                scope["settled_recovery_comparison_authority"] = str(DEST / "manifest.json")
                temporary = path.with_suffix(".overnight.tmp")
                save(temporary, scope)
                os.replace(temporary, path)
                scope_extended = True
            r = slot(entry["logical"])
            prior = budget.state(r["logical"])
            if kind == "recovery":
                if len(prior) != entry["baseline_attempts"] or any(
                    a[2] is None or a[1] == "refused" for a in prior
                ):
                    continue
            elif prior:
                continue
            while budget.summary()["active_reserved"] + r["reserved"] > 4_000_000:
                if transport.STOP.exists() or time.time() >= TARGET - 3600:
                    return
                os.kill(parent_pid, 0)
                time.sleep(5)
            result = (run_recovery if kind == "recovery" else transport.run_attempt)(
                r, "production", budget if kind == "recovery" else CumulativeBudget(AUTHORITY), plan
            )
            transport.append(
                DEST / "results.jsonl",
                {
                    "at": now(),
                    "kind": kind,
                    "logical": r["logical"],
                    "attempt": result.get("attempt"),
                    "status": result.get("status"),
                    "parseable": result.get("parseable"),
                    "valid_fields": result.get("valid_fields", 0),
                    "charged_micro_usd": result.get("charged_micro_usd"),
                    "no_additional_recovery": True,
                },
            )
        save(
            DEST / "paid_work_finished.json",
            {"at": now(), "Mistral_comparison_deferred_until_core_complete": True},
        )
        # Existing main controller continues authenticated route/cooldown/budget checks.
        # This companion additionally checkpoints recovery/comparison and live balance every five minutes.
        while not transport.STOP.exists() and time.time() < TARGET - 3600:
            os.kill(parent_pid, 0)
            transport.append(
                DEST / "periodic_monitor.jsonl",
                {
                    "at": now(),
                    "allowance": balance(force=True),
                    "budget": budget.summary(),
                    "production": load(OUT / "production/progress.json"),
                    "pauses": load(OUT / "route_pauses.json")
                    if (OUT / "route_pauses.json").exists()
                    else {},
                },
            )
            time.sleep(60)
        save(DEST / "finished.json", {"at": now()})


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--prepare", action="store_true")
    parser.add_argument("--execute", action="store_true")
    parser.add_argument("--parent-pid", type=int)
    args = parser.parse_args()
    if args.prepare:
        m = prepare()
        print(
            json.dumps(
                {
                    "counts": m["counts"],
                    "recovery": len(m["recovery"]),
                    "max_usd": m["maximum_recovery_micro_usd"] / 1e6,
                }
            )
        )
    elif args.execute and args.parent_pid:
        execute(args.parent_pid)
    else:
        parser.error("Explicit action required")
