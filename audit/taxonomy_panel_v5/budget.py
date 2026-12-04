"""One transactional v4 budget across calibration, reuse, production and liabilities."""

import sqlite3
from decimal import ROUND_CEILING, ROUND_FLOOR, Decimal


def micro_ceil(value):
    return int((Decimal(str(value)) * 1_000_000).to_integral_value(rounding=ROUND_CEILING))


def micro_floor(value):
    return int((Decimal(str(value)) * 1_000_000).to_integral_value(rounding=ROUND_FLOOR))


class Budget:
    def __init__(self, path):
        self.path = str(path)

    def connect(self):
        return sqlite3.connect(self.path, timeout=60)

    def initialize(self, start, prior_hold, protected=75_000_000, cap=None):
        actual = min(400_000_000, start - prior_hold - protected) if cap is None else cap
        if actual <= 0 or actual > min(400_000_000, start - prior_hold - protected):
            raise ValueError("No authorised v4 funds")
        with self.connect() as c:
            c.execute(
                "CREATE TABLE IF NOT EXISTS config (singleton INTEGER PRIMARY KEY,start INTEGER,prior_hold INTEGER,protected INTEGER,cap INTEGER)"
            )
            c.execute(
                "CREATE TABLE IF NOT EXISTS attempts (logical TEXT,attempt INTEGER,phase TEXT,fingerprint TEXT,reserved INTEGER,charged INTEGER,status TEXT,physical INTEGER DEFAULT 0, PRIMARY KEY(logical,attempt))"
            )
            old = c.execute("SELECT start,prior_hold,protected,cap FROM config").fetchone()
            if old and old != (start, prior_hold, protected, actual):
                raise ValueError("Budget cannot reset on resume")
            if not old:
                c.execute(
                    "INSERT INTO config VALUES (1,?,?,?,?)", (start, prior_hold, protected, actual)
                )
        return actual

    def summary(self):
        with self.connect() as c:
            start, prior, protected, cap = c.execute(
                "SELECT start,prior_hold,protected,cap FROM config"
            ).fetchone()
            charged, held = c.execute(
                "SELECT COALESCE(SUM(charged),0),COALESCE(SUM(CASE WHEN charged IS NULL THEN reserved ELSE 0 END),0) FROM attempts"
            ).fetchone()
            cal = c.execute(
                "SELECT COALESCE(SUM(COALESCE(charged,reserved)),0) FROM attempts WHERE phase='calibration'"
            ).fetchone()[0]
        return {
            "start": start,
            "prior_hold": prior,
            "protected": protected,
            "cap": cap,
            "charged": charged,
            "held": held,
            "used": charged + held,
            "calibration_used": cal,
            "headroom": cap - charged - held,
        }

    def reserve(self, key, phase, fingerprint, amount, live, stop=False):
        if phase not in {"calibration", "production"} or type(amount) is not int or amount <= 0:
            raise ValueError("Invalid reservation")
        with self.connect() as c:
            c.execute("BEGIN IMMEDIATE")
            if stop:
                raise ValueError("STOP")
            rows = c.execute(
                "SELECT attempt,fingerprint,status FROM attempts WHERE logical=?", (key,)
            ).fetchall()
            if any(r[1] != fingerprint for r in rows):
                raise ValueError("Fingerprint changed")
            if any(r[2] in {"complete", "refused"} for r in rows):
                return None
            if any(r[2] in {"reserved", "ambiguous"} for r in rows):
                raise ValueError("Held/in-flight slot must not be resent")
            if len(rows) >= 2:
                raise ValueError("Attempt limit")
            start, prior, protected, cap = c.execute(
                "SELECT start,prior_hold,protected,cap FROM config"
            ).fetchone()
            charged, held = c.execute(
                "SELECT COALESCE(SUM(charged),0),COALESCE(SUM(CASE WHEN charged IS NULL THEN reserved ELSE 0 END),0) FROM attempts"
            ).fetchone()
            if charged + held + amount > cap:
                raise ValueError("Global cap")
            if phase == "calibration":
                used = c.execute(
                    "SELECT COALESCE(SUM(COALESCE(charged,reserved)),0) FROM attempts WHERE phase='calibration'"
                ).fetchone()[0]
                if used + amount > 20_000_000:
                    raise ValueError("Calibration cap")
            if start - live > charged + held + 10_000:
                raise ValueError("Unexpected external spend")
            # min avoids double-counting settled charges against live balance and covers balance-cache lag.
            if min(live, start - charged) - held - prior - amount < protected:
                raise ValueError("Protected reserve")
            attempt = len(rows) + 1
            c.execute(
                "INSERT INTO attempts VALUES (?,?,?,?,?,NULL,'reserved',0)",
                (key, attempt, phase, fingerprint, amount),
            )
            return attempt

    def dispatched(self, key, attempt):
        with self.connect() as c:
            c.execute(
                "UPDATE attempts SET physical=1 WHERE logical=? AND attempt=?", (key, attempt)
            )

    def settle(self, key, attempt, charge, status):
        if charge is not None and (type(charge) is not int or charge < 0):
            raise ValueError("Invalid receipt")
        with self.connect() as c:
            c.execute("BEGIN IMMEDIATE")
            reserved, old, _oldstatus = c.execute(
                "SELECT reserved,charged,status FROM attempts WHERE logical=? AND attempt=?",
                (key, attempt),
            ).fetchone()
            if old is not None:
                if old != charge:
                    raise ValueError("Conflicting receipt")
                return
            if charge is not None and charge > reserved:
                raise ValueError("Charge exceeds bounded reservation")
            c.execute(
                "UPDATE attempts SET charged=?,status=? WHERE logical=? AND attempt=?",
                (charge, status if charge is not None else "ambiguous", key, attempt),
            )

    def state(self, key):
        with self.connect() as c:
            return c.execute(
                "SELECT attempt,status,charged FROM attempts WHERE logical=? ORDER BY attempt",
                (key,),
            ).fetchall()
