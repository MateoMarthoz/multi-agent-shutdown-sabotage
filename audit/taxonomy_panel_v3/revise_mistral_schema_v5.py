"""Freeze strict per-task JSON schema for remaining Mistral slots only."""

from datetime import UTC, datetime

from common import OUT, dumps, load, save, sha
from plan import bound


def main():
    plan = load(OUT / "paid_plan.json")
    assert not (OUT / "paid_plan.v5.json").exists()
    save(OUT / "paid_plan.v4.json", plan)
    m = plan["models"][3]
    m["wire_format"] = "json_schema"
    for r in plan["requests"]:
        if r["slot"] != 4:
            continue
        body = load(OUT / r["body_path"])
        s = __import__("json").loads(
            body["messages"][0]["content"]
            .split("\nRESPONSE JSON SCHEMA\n", 1)[1]
            .split("\nBEGIN UNTRUSTED EVIDENCE\n", 1)[0]
        )
        body["response_format"] = {
            "type": "json_schema",
            "json_schema": {"name": "shutdown_taxonomy_v3", "strict": True, "schema": s},
        }
        path = "request_bodies_v5/" + r["logical_key"] + ".json"
        save(OUT / path, body)
        n, cost = bound(body, m)
        r.update(
            body_path=path,
            body_sha256=sha(dumps(body)),
            input_token_upper_bound=n,
            reserved_micro_usd=cost,
            transport_version=5,
        )
    plan.update(
        transport_version=5,
        revised_at=datetime.now(UTC).isoformat(),
        base_reservation_usd=sum(r["reserved_micro_usd"] for r in plan["requests"]) / 1e6,
    )
    save(OUT / "paid_plan.v5.json", plan)
    save(OUT / "paid_plan.json", plan)
    save(
        OUT / "transport_revision_v5.json",
        {
            "reason": "Mistral JSON-object mode omitted required fields and produced out-of-enum labels. Advertised structured output supports strict per-task schema. Identical semantic instructions and same explicit schema; only wire enforcement changed. No completed slot repeated, no evidence repair votes.",
            "semantic_prompt_changes": False,
            "probe_episode": "p-924cf33c0c6cd358",
            "probe_slot": 4,
        },
    )


if __name__ == "__main__":
    main()
