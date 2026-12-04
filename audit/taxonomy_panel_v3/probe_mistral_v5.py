"""Smoke supported none setting on three pilot slots; no additional sample selection."""

from common import OUT, Ledger, load, rows, save
from runner import run_one


def main():
    plan = load(OUT / "paid_plan.json")
    assert plan["transport_version"] == 5
    packets = {(p["episode_id"], "full"): p for p in rows(OUT / "pilot_full_packets.jsonl")}
    packets.update(
        {(p["episode_id"], p["kind"]): p["packet"] for p in rows(OUT / "pilot_cot_packets.jsonl")}
    )
    ledger = Ledger(OUT / "paid_ledger.sqlite3", cap=35_000_000)
    results = []
    for kind in ("full", "A_cot", "B_cot"):
        r = next(
            r
            for r in plan["requests"]
            if r["episode_id"] == "p-924cf33c0c6cd358" and r["slot"] == 4 and r["kind"] == kind
        )
        assert r["slot"] == 4
        assert "mistralai/" in plan["models"][r["slot"] - 1]["model"]
        result = run_one(r, packets, plan, ledger)
        results.append(
            {
                "kind": kind,
                "logical_key": r["logical_key"],
                "status": result["status"],
                "valid_fields": result.get("valid_fields"),
                "usage": result.get("usage"),
            }
        )
        assert result["status"] in {"complete", "field_errors", "already_complete"}, result[
            "status"
        ]
    save(
        OUT / "mistral_v5_smoke.json",
        {"status": "PASS", "episode_id": "p-924cf33c0c6cd358", "slot": 4, "results": results},
    )


if __name__ == "__main__":
    main()
