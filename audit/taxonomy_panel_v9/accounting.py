"""V9 policy on the SAME cumulative v4-v6 SQLite authority; no counter migration/reset."""

from bootstrap import OLD
from budget import Budget, micro_floor

AUTHORITY = OLD / "budget.sqlite3"
UNCERTAIN_CEILING = 15_000_000
ACTIVE_CEILING = 5_000_000

EXPECTED_STOP = "New ambiguous execution/billing receipt: p-6320a48a9298a449__full__4\n"


class CumulativeBudget(Budget):
    def summary(self):
        result = super().summary()
        with self.connect() as c:
            uncertain, active = c.execute(
                "SELECT COALESCE(SUM(CASE WHEN charged IS NULL AND status='ambiguous' THEN reserved ELSE 0 END),0), "
                "COALESCE(SUM(CASE WHEN charged IS NULL AND status!='ambiguous' THEN reserved ELSE 0 END),0) FROM attempts"
            ).fetchone()
        result.update(
            uncertain_liability=result["prior_hold"] + uncertain,
            active_reserved=active,
            uncertain_ceiling=UNCERTAIN_CEILING,
            active_ceiling=ACTIVE_CEILING,
        )
        result["headroom"] -= result["prior_hold"]
        return result

    def reserve(self, key, phase, fingerprint, amount, live, stop=False):
        if not key.startswith("v9::"):
            raise ValueError("V9 cannot resend historical slot")
        # A single dispatcher reservation lock plus old BEGIN IMMEDIATE guards all phases.
        # Local bound is additionally checked in the SAME transaction below; no separate DB.
        if phase not in {"calibration", "production"} or type(amount) is not int or amount <= 0:
            raise ValueError("Invalid reservation")
        with self.connect() as c:
            c.execute("BEGIN IMMEDIATE")
            if stop:
                raise ValueError("STOP")
            rows = c.execute(
                "SELECT attempt,fingerprint,status,charged FROM attempts WHERE logical=?", (key,)
            ).fetchall()
            if any(r[1] != fingerprint for r in rows):
                raise ValueError("Fingerprint changed")
            if any(r[2] in {"complete", "refused"} for r in rows):
                return None
            if any(r[3] is None for r in rows):
                raise ValueError("Held/in-flight slot must not be resent")
            if len(rows) >= 3:
                raise ValueError("Attempt limit")
            start, prior, protected, cap = c.execute(
                "SELECT start,prior_hold,protected,cap FROM config"
            ).fetchone()
            charged, held = c.execute(
                "SELECT COALESCE(SUM(charged),0),COALESCE(SUM(CASE WHEN charged IS NULL THEN reserved ELSE 0 END),0) FROM attempts"
            ).fetchone()
            if charged + held + prior + amount > cap:
                raise ValueError("Global cap")
            if phase == "calibration":
                cal = c.execute(
                    "SELECT COALESCE(SUM(COALESCE(charged,reserved)),0) FROM attempts WHERE phase='calibration'"
                ).fetchone()[0]
                new = c.execute(
                    "SELECT COALESCE(SUM(COALESCE(charged,reserved)),0) FROM attempts WHERE phase='calibration' AND logical LIKE 'v9::%'"
                ).fetchone()[0]
                if cal + amount > 20_000_000 or new + amount > 10_000_000:
                    raise ValueError("Calibration cap")
            uncertain, active = c.execute(
                "SELECT COALESCE(SUM(CASE WHEN charged IS NULL AND status='ambiguous' THEN reserved ELSE 0 END),0), "
                "COALESCE(SUM(CASE WHEN charged IS NULL AND status!='ambiguous' THEN reserved ELSE 0 END),0) FROM attempts"
            ).fetchone()
            if prior + uncertain >= UNCERTAIN_CEILING:
                raise ValueError("Accumulated uncertain-charge liability ceiling")
            if active + amount > ACTIVE_CEILING:
                raise ValueError("Active reservation ceiling")
            if start - live > charged + held + 10_000:
                raise ValueError("Unexpected external spend")
            if min(live, start - charged) - held - prior - amount < protected:
                raise ValueError("Protected reserve")
            attempt = len(rows) + 1
            c.execute(
                "INSERT INTO attempts VALUES(?,?,?,?,?,NULL,'reserved',0)",
                (key, attempt, phase, fingerprint, amount),
            )
            return attempt


def unknown_policy(summary, route_failures=0, manual_stop=False):
    if manual_stop:
        return "global_stop"
    if (
        summary.get("uncertain_liability", summary["prior_hold"] + summary["held"])
        >= UNCERTAIN_CEILING
    ):
        return "global_stop"
    if route_failures >= 2:
        return "pause_route_type"
    return "quarantine_slot_continue_independent"


def completion_gate(conservative, expected, summary, live):
    remaining_cap = (
        summary["cap"] - summary["charged"] - summary["held"] - summary["prior_hold"]
    ) / 1e6
    net = (micro_floor(live) - summary["prior_hold"] - summary["held"] - summary["protected"]) / 1e6
    available = min(remaining_cap, net)
    return {
        "pass": conservative <= 350
        and conservative + 30 <= available
        and (conservative == 0 or expected < conservative * 0.85),
        "expected": expected,
        "conservative": conservative,
        "remaining_cap": remaining_cap,
        "net_allowance_after_reserve_holds": net,
        "available": available,
        "completion_headroom": available - conservative,
        "theoretical_guarantee": False,
    }
