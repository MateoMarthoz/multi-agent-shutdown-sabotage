"""Explicit smoke-only mechanical revision; preserve every frozen plan and body."""

from datetime import UTC, datetime

from common import OUT, dumps, load, save, sha
from plan import bound


def main():
    prior = load(OUT / "paid_plan.json")
    assert not (OUT / "paid_plan.v1.json").exists()
    save(OUT / "paid_plan.v1.json", prior)
    plan = load(OUT / "paid_plan.json")
    m = plan["models"][3]
    m["reasoning_settings"] = {"effort": "low", "exclude": True}
    m["reasoning_cap"] = None
    m["output_caps"] = {"full": 16384, "A_cot": 12288, "B_cot": 12288}
    m["reasoning_note"] = (
        "Mistral ignored requested max_tokens=1024 for reasoning; total output cap was honored. Use advertised low effort, total cap remains enforced; hidden reasoning not independently guaranteed below total cap."
    )
    changed = []
    for r in plan["requests"]:
        if r["slot"] != 4:
            continue
        oldbody = load(OUT / r["body_path"])
        body = {
            **oldbody,
            "reasoning": m["reasoning_settings"],
            "max_tokens": m["output_caps"][r["kind"]],
        }
        path = "request_bodies_v2/" + r["logical_key"] + ".json"
        save(OUT / path, body)
        n, reserve = bound(body, m)
        changed.append(
            {
                "logical_key": r["logical_key"],
                "old_sha256": r["body_sha256"],
                "new_sha256": sha(dumps(body)),
            }
        )
        r.update(
            budget_identity_sha256=r["body_sha256"],
            body_sha256=sha(dumps(body)),
            body_path=path,
            input_token_upper_bound=n,
            reserved_micro_usd=reserve,
            transport_version=2,
        )
    plan.update(
        transport_version=2,
        revised_at=datetime.now(UTC).isoformat(),
        base_reservation_usd=sum(r["reserved_micro_usd"] for r in plan["requests"]) / 1e6,
    )
    save(OUT / "paid_plan.v2.json", plan)
    save(OUT / "paid_plan.json", plan)
    save(
        OUT / "transport_revision.json",
        {
            "reason": "Mistral reasoning-only truncation at smoke, requested separate reasoning max was not honored; total output bound held. No semantic prompt/schema changes, no paid evidence repair. Completed slots retained under v1, failed Mistral A CoT retried under explicit v2; all other future Mistral calls use v2.",
            "changed": changed,
        },
    )


if __name__ == "__main__":
    main()
