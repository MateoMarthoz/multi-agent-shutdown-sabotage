"""Production-only timing diagnostics and rolling existing gates; no semantic analysis."""

import json
import sqlite3
import time
from collections import Counter, defaultdict
from datetime import UTC, datetime

from bootstrap import OLD, OUT
from common import load, save
from runtime_ops import DEADLINE, TARGET, adapt


class Monitor:
    def __init__(self, keys):
        self.keys = set(keys)
        self.started = time.time()
        self.last = 0
        self.offset = 0
        self.carry = ""
        self.seen = {}
        self.last_adapt = 0
        self.guard_due = False
        self.completed_batches = set()

    def update(self, active, queued, force=False):
        if not force and time.time() - self.last < 60:
            return
        self.last = time.time()
        path = OUT / "production/calls.jsonl"
        if path.exists():
            with path.open() as f:
                f.seek(self.offset)
                text = self.carry + f.read()
                self.offset = f.tell()
            parts = text.split("\n")
            self.carry = parts.pop()
            for line in parts:
                if not line:
                    continue
                r = json.loads(line)
                if r.get("physical"):
                    self.seen[(r["logical"], r["attempt"])] = r
        with sqlite3.connect(OLD / "budget.sqlite3") as c:
            terminal = {
                r[0]
                for r in c.execute(
                    "select logical from attempts where status in ('complete','refused','ambiguous') or (attempt>=2 and charged is not null)"
                )
            }
        with sqlite3.connect(OUT / "shared/slots.sqlite3") as c:
            core = list(
                c.execute("select logical,judge,kind,batch,episode from slots where priority='P0'")
            )
            remaining = Counter((j, k) for logical, j, k, b, e in core if logical not in terminal)
            grouped = defaultdict(list)
            for logical, _j, _k, b, e in core:
                grouped[(b, e)].append(logical)
            batch = defaultdict(list)
            for (b, _e), ks in grouped.items():
                batch[b].append(all(k in terminal for k in ks))
            completed = {b for b, values in batch.items() if all(values)}
            if completed - self.completed_batches:
                self.guard_due = True
            self.completed_batches = completed
            save(
                OUT / "production/frozen_batch_completion.json",
                {
                    "at": time.time(),
                    "batches": [
                        {
                            "batch": b,
                            "episodes": len(v),
                            "episodes_all_slots_terminal": sum(v),
                            "complete": all(v),
                        }
                        for b, v in sorted(batch.items())
                    ],
                },
            )
        now = time.time()
        elapsed = now - self.started
        window = min(900, max(1, elapsed))
        rates = Counter()
        physical_recent = 0
        latest = {r["logical"]: r for r in sorted(self.seen.values(), key=lambda r: r["finished"])}
        throttle = Counter()
        lat = defaultdict(list)
        for r in self.seen.values():
            ended = datetime.fromisoformat(r["finished"]).timestamp()
            route = (r["judge"], r["kind"])
            if ended >= max(self.started, now - 900):
                physical_recent += 1
                if latest[r["logical"]] is r and r["logical"] in terminal:
                    rates[route] += 1
                throttle[route] += r.get("http_status") == 429
            if r.get("started") and r.get("status") == "complete":
                lat[route].append(max(0, ended - datetime.fromisoformat(r["started"]).timestamp()))
        rows = []
        from runtime_ops import limits

        limits()
        for route in [(j, k) for j in range(1, 6) for k in ("full", "A_cot", "B_cot")]:
            n = remaining[route]
            rpm = rates[route] * 60 / window
            eta = now + n * 60 / rpm if rpm else None
            service = sum(lat[route]) / len(lat[route]) if lat[route] else None
            active_n = sum((r["judge"], r["kind"]) == route for r in active)
            capacity_eta = now + n * service / active_n if service and active_n else None
            rows.append(
                {
                    "judge": route[0],
                    "kind": route[1],
                    "remaining_P0_slots": n,
                    "recent_completed_attempts": rates[route],
                    "completed_per_minute": rpm,
                    "projected_finish_utc": datetime.fromtimestamp(eta, UTC).isoformat()
                    if eta
                    else None,
                    "target_feasible_at_observed_rate": eta <= TARGET if eta else None,
                    "deadline_feasible_at_observed_rate": eta <= DEADLINE if eta else None,
                    "active": active_n,
                    "projected_finish_at_current_active_capacity_utc": datetime.fromtimestamp(
                        capacity_eta, UTC
                    ).isoformat()
                    if capacity_eta
                    else None,
                    "projected_additional_slots_by_deadline_at_observed_rate": min(
                        n, max(0, int(rpm * (DEADLINE - now) / 60))
                    ),
                    "recent_429": throttle[route],
                    "historical_mean_service_seconds": sum(lat[route]) / len(lat[route])
                    if lat[route]
                    else None,
                    "estimate_note": "Provisional rolling observed rate; not a completion guarantee; waiting/financial ceilings remain binding",
                }
            )
        result = {
            "at": datetime.now(UTC).isoformat(),
            "elapsed_seconds": elapsed,
            "physical_completions_per_minute": physical_recent * 60 / window,
            "logical_terminal_per_minute": sum(rates.values()) * 60 / window,
            "window_seconds": window,
            "queued": queued,
            "active": len(active),
            "routes": rows,
            "target_utc": "2026-12-03T06:00:00Z",
            "deadline_utc": "2026-12-03T08:00:00Z",
        }
        risk_routes = [
            r
            for r in rows
            if r["remaining_P0_slots"] and r["deadline_feasible_at_observed_rate"] is False
        ]
        if elapsed >= 900 and risk_routes:
            risk = {
                "at": result["at"],
                "bottlenecks": risk_routes,
                "projection_basis": "Sustained rolling15-minute terminal logical rates; no panel reduction or scientific changes",
                "projected_P0_terminal_slots_by_deadline": 20975
                - sum(
                    r["remaining_P0_slots"]
                    - r["projected_additional_slots_by_deadline_at_observed_rate"]
                    for r in rows
                ),
                "financial_and_provider_limits_remain_binding": True,
            }
            save(OUT / "production/deadline_risk.json", risk)
            print(json.dumps({"deadline_projection_warning": risk}), flush=True)
        save(OUT / "production/throughput.json", result)
        with (OUT / "production/throughput_history.jsonl").open("a") as f:
            f.write(json.dumps(result) + "\n")
        if now - self.last_adapt >= 180:
            adapt(result)
            self.last_adapt = now

    def guard(self):
        from accounting import AUTHORITY, CumulativeBudget, completion_gate
        from control_workflow import routes
        from monitor import report
        from scope_control import choose

        live = routes()
        paused_path = OUT / "route_pauses.json"
        if live["pass"] and paused_path.exists():
            from circuits import cooldown_recoveries

            paused = load(paused_path)
            counts_path = OUT / "control/authentication_resume/route_reopens.json"
            counts = load(counts_path) if counts_path.exists() else {}
            remaining, counts, opened = cooldown_recoveries(paused, counts, True, time.time())
            if opened:
                state_path = OUT / "systemic_state.json"
                state = load(state_path) if state_path.exists() else {}
                for route, entry in opened:
                    state[route] = 0
                    with (OUT / "control/authentication_resume/route_recovery_events.jsonl").open(
                        "a"
                    ) as f:
                        f.write(
                            json.dumps(
                                {
                                    "at": time.time(),
                                    "route": route,
                                    "retired_temporary_pause": entry,
                                    "fresh_catalogue_account_price_checks_pass": True,
                                    "old_unknown_slots_not_resent": True,
                                }
                            )
                            + "\n"
                        )
                save(state_path, state)
                save(counts_path, counts)
                if remaining:
                    save(paused_path, remaining)
                else:
                    paused_path.unlink()
        scope = choose(live["live_allowance"]["remaining_usd"])
        if not scope["selected"]:
            return False
        f = scope["selected"]["forecast"]
        budget = completion_gate(
            f["conservative_usd"],
            f["expected_usd"],
            CumulativeBudget(AUTHORITY).summary(),
            live["live_allowance"]["remaining_usd"],
        )
        with sqlite3.connect(AUTHORITY) as c:
            terminal = {
                r[0]
                for r in c.execute(
                    "select logical from attempts where status in ('complete','refused','ambiguous') or (attempt>=2 and charged is not null)"
                )
            }
        observed = self.keys & terminal
        metrics = report(observed, "rolling_observed") if observed else {}
        ok = live["pass"] and budget["pass"] and (not observed or metrics["usable_rate"] >= 0.9)
        save(
            OUT / "production" / ("rolling_" + str(int(time.time())) + ".json"),
            {
                "at": time.time(),
                "pass": ok,
                "routes_pass": live["pass"],
                "budget": budget,
                "forecast": f,
                "observed_metrics": metrics,
                "preserved_frozen_batches": True,
                "pipelined_routes": True,
            },
        )
        return ok
