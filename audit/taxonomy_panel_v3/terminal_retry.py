"""Explicit bounded retry of one terminal upstream error, holding all unknown cost."""

from datetime import UTC, datetime

from common import OUT, Ledger, dumps, load, rows, save
from preflight import balance


def main():
    ledger = Ledger(OUT / "paid_ledger.sqlite3", cap=35_000_000)
    calls = rows(OUT / "judge_calls.jsonl")
    missing = [r for r in calls if r.get("charged_micro_usd") is None]
    assert len(missing) == 1
    r = missing[0]
    raw = __import__("json").loads(r["raw_response"])
    assert raw["error"]["code"] == 502
    assert raw["error"]["metadata"]["error_type"] == "provider_unavailable"
    assert raw["id"] == r["generation_id"]
    assert r["attempt"] == 1
    assert not any(v["logical_key"] == r["logical_key"] for v in rows(OUT / "judge_votes.jsonl"))
    allowance = balance()
    with ledger.connect() as c:
        c.execute("BEGIN IMMEDIATE")
        assert (
            c.execute("SELECT COUNT(*) FROM attempts WHERE status='reserved'").fetchone()[0] == 0
        ), "Wait for all in-flight calls to finish"
        prior = c.execute(
            "SELECT attempt,status,charged,reserved FROM attempts WHERE logical=?",
            (r["logical_key"],),
        ).fetchall()
        assert prior == [(1, "ambiguous", None, r["reserved_micro_usd"])]
        total = c.execute("SELECT SUM(COALESCE(charged,reserved)) FROM attempts").fetchone()[0]
        request = next(
            q
            for q in load(OUT / "paid_plan.json")["requests"]
            if q["logical_key"] == r["logical_key"]
        )
        assert total + request["reserved_micro_usd"] < 35_000_000
        assert allowance["remaining_usd"] > (total + request["reserved_micro_usd"]) / 1e6
        # Retain cost=NULL and the entire first reservation. This is not a zero-cost assumption.
        c.execute(
            "UPDATE attempts SET status='terminal_error_held' WHERE logical=? AND attempt=1",
            (r["logical_key"],),
        )
    action = {
        "at": datetime.now(UTC).isoformat(),
        "logical_key": r["logical_key"],
        "generation_id": r["generation_id"],
        "reason": "Completed HTTP response explicitly reports terminal upstream stream interruption (502), no classification and no usage. No active request remains. One transport retry is authorised by the user policy; both attempt reservations count toward $35. Unknown original cost stays fully reserved. No third attempt, no valid vote replaced.",
        "old_status": "ambiguous",
        "new_status": "terminal_error_held",
        "held_micro_usd": r["reserved_micro_usd"],
        "charged_micro_usd": None,
        "allowance": allowance,
        "observed_receipt_sum_usd": sum(c.get("usage", {}).get("cost", 0) or 0 for c in calls),
    }
    save(OUT / "terminal_error_retry_authorisation.json", action)
    if (OUT / "STOP").exists():
        (OUT / "STOP").rename(OUT / "STOP.receipt_gap_preserved")
    print(dumps(action))


if __name__ == "__main__":
    main()
