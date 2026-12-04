"""Supported Mistral setting revision following catalogue diagnosis, no semantic change."""

from datetime import UTC, datetime

from common import OUT, dumps, load, save, sha
from plan import bound


def main():
    assert not (OUT / "paid_plan.v4.json").exists()
    plan = load(OUT / "paid_plan.json")
    save(OUT / "paid_plan.v3.json", plan)
    m = plan["models"][3]
    m["reasoning_settings"] = {"effort": "low", "exclude": True}
    m["output_caps"] = {"full": 32768, "A_cot": 16384, "B_cot": 16384}
    m["reasoning_note"] = (
        "Provider 400 rejects catalogue-advertised none and names high/low/medium as supported. Use actual provider low, larger fixed total caps (32768 full,16384 CoT). Separate reasoning cap is not enforceable; total output remains bounded. One exhausted slot retains both failures, never a third attempt. Complete earlier votes retained under actual settings."
    )

    for r in plan["requests"]:
        if r["slot"] != 4:
            continue
        body = load(OUT / r["body_path"])
        body.update(reasoning=m["reasoning_settings"], max_tokens=m["output_caps"][r["kind"]])
        path = "request_bodies_v4/" + r["logical_key"] + ".json"
        save(OUT / path, body)
        n, cost = bound(body, m)
        r.update(
            body_path=path,
            body_sha256=sha(dumps(body)),
            input_token_upper_bound=n,
            reserved_micro_usd=cost,
            transport_version=4,
        )
    plan.update(
        transport_version=4,
        revised_at=datetime.now(UTC).isoformat(),
        base_reservation_usd=sum(r["reserved_micro_usd"] for r in plan["requests"]) / 1e6,
    )
    save(OUT / "paid_plan.v4.json", plan)
    save(OUT / "paid_plan.json", plan)
    save(
        OUT / "transport_revision_v4.json",
        {
            "reason": m["reasoning_note"],
            "source": "https://openrouter.ai/api/v1/models; saved model_reasoning_metadata.json",
            "semantic_prompt_changes": False,
            "completed_slots_repeated": False,
            "probe_episode": "p-c289e5251d458d43",
            "probe_slot": 4,
            "probe_types": ["full", "A_cot", "B_cot"],
            "policy": "One failed known-charge full slot retry; two first eligible CoT calls. No extra votes or paid evidence repair. Existing full/CoT completed votes retained under their actual settings.",
        },
    )


if __name__ == "__main__":
    main()
