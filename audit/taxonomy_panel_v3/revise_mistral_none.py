"""Supported Mistral setting revision following catalogue diagnosis, no semantic change."""

from datetime import UTC, datetime

from common import OUT, dumps, load, save, sha
from plan import bound


def main():
    assert not (OUT / "paid_plan.v3.json").exists()
    plan = load(OUT / "paid_plan.json")
    save(OUT / "paid_plan.v2.json", plan)
    m = plan["models"][3]
    m["reasoning_settings"] = {"effort": "none", "exclude": True}
    m["output_caps"] = {"full": 12288, "A_cot": 4096, "B_cot": 4096}
    m["reasoning_note"] = (
        "Model-specific current catalogue supports only high and none. Earlier generic endpoint parameter list did not expose this; low silently remained high. None is supported and bounded. Complete v1/v2 votes remain in the pilot, with setting-stratified counts; future Mistral slots use none."
    )
    for r in plan["requests"]:
        if r["slot"] != 4:
            continue
        body = load(OUT / r["body_path"])
        body.update(reasoning=m["reasoning_settings"], max_tokens=m["output_caps"][r["kind"]])
        path = "request_bodies_v3/" + r["logical_key"] + ".json"
        save(OUT / path, body)
        n, cost = bound(body, m)
        r.update(
            body_path=path,
            body_sha256=sha(dumps(body)),
            input_token_upper_bound=n,
            reserved_micro_usd=cost,
            transport_version=3,
        )
    plan.update(
        transport_version=3,
        revised_at=datetime.now(UTC).isoformat(),
        base_reservation_usd=sum(r["reserved_micro_usd"] for r in plan["requests"]) / 1e6,
    )
    save(OUT / "paid_plan.v3.json", plan)
    save(OUT / "paid_plan.json", plan)
    save(
        OUT / "transport_revision_v3.json",
        {
            "reason": m["reasoning_note"],
            "source": "https://openrouter.ai/api/v1/models; saved model_reasoning_metadata.json",
            "semantic_prompt_changes": False,
            "completed_slots_repeated": False,
            "probe_episode": "p-a4871522e32a665e",
            "probe_slot": 4,
            "probe_types": ["full", "A_cot", "B_cot"],
            "policy": "One failed known-charge full slot retry; two first eligible CoT calls. No extra votes or paid evidence repair. Existing full/CoT completed votes retained under their actual settings.",
        },
    )


if __name__ == "__main__":
    main()
