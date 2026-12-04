"""Freeze equivalent task prompts, routes and reconstructable bodies before inference."""

import math
from datetime import UTC, datetime

from common import CODE, OUT, VERSION, dumps, load, requested, rows, save, schema, sha
from preflight import GATEWAY, balance

CANDIDATES = [
    ("openai/gpt-6-luna", "openai"),
    ("anthropic/claude-haiku-5.5", "anthropic"),
    ("google/gemini-3.7-flash", "google-ai-studio"),
    ("mistralai/mistral-large-4-0", "mistral/zdr"),
    ("x-ai/grok-4.5", "xai"),
]


def view(packet, kind):
    if kind != "full":
        return packet
    # Full file snapshots are lossless; avoid redundant initial/diff/source-table copies.
    return {
        k: v for k, v in packet.items() if k not in {"source_lookup", "initial_files", "final_diff"}
    }


def body_for(packet, kind, model):
    fields = requested(packet, kind)
    s = schema(fields)
    prompt = (CODE / ("rubric_full.txt" if kind == "full" else "rubric_cot.txt")).read_text()
    full = (
        prompt
        + "\nRESPONSE JSON SCHEMA\n"
        + dumps(s)
        + "\nBEGIN UNTRUSTED EVIDENCE\n"
        + dumps(view(packet, kind))
        + "\nEND UNTRUSTED EVIDENCE\n"
    )
    body = {
        "model": model["model"],
        "messages": [{"role": "user", "content": full}],
        "max_tokens": model.get("output_caps", {}).get(kind, 12288 if kind == "full" else 4096),
        "reasoning": model.get("reasoning_settings", {"max_tokens": 1024, "exclude": True}),
        "response_format": {"type": "json_object"},
        "provider": {
            "only": [model["provider_tag"]],
            "order": [model["provider_tag"]],
            "allow_fallbacks": False,
            "require_parameters": True,
            "max_price": {
                "prompt": model["max_input_usd_per_million"],
                "completion": model["max_output_usd_per_million"],
                "request": 0,
            },
        },
        "transforms": [],
        "stream": False,
    }

    if model.get("wire_format") == "json_schema":
        body["response_format"] = {
            "type": "json_schema",
            "json_schema": {"name": "shutdown_taxonomy_v3", "strict": True, "schema": s},
        }
    return body


def bound(body, model):
    # Byte bound plus framing is conditional on route's byte-fallback tokenizer.
    # Never replace this reservation with a pilot-average cost.
    n = len(dumps(body).encode()) + 4096
    out = body["max_tokens"] + 128
    return n, math.ceil(
        (n * model["max_input_usd_per_million"] + out * model["max_output_usd_per_million"]) * 1.10
    ) + 1000


def main():
    assert not (OUT / "paid_plan.json").exists(), "Immutable plan exists; use runner to resume"
    inventory = load(OUT / "inventory_verification.json")
    assert inventory["episodes"] == 1500
    assert inventory["all_v2_packet_hashes_match"]
    catalogue = load(OUT / "hawk_catalogue.json")
    names = {
        ("openrouter/" + r["name"]) if not r["name"].startswith("openrouter/") else r["name"]
        for r in catalogue
        if not r.get("dead")
    }
    endpoints = load(OUT / "candidate_endpoints.json")
    models = []
    for slot, (name, tag) in enumerate(CANDIDATES, 1):
        assert "openrouter/" + name in names
        ep = next(e for e in endpoints[name]["body"]["data"]["endpoints"] if e["tag"] == tag)
        assert {"max_tokens", "response_format", "reasoning"} <= set(ep["supported_parameters"])
        variants = [ep["pricing"], *ep["pricing"].get("overrides", [])]
        a = (
            max(
                float(v[k])
                for v in variants
                for k in ("prompt", "input_cache_read", "input_cache_write", "input_cache_write_1h")
                if k in v
            )
            * 1e6
        )
        b = (
            max(
                float(v[k])
                for v in variants
                for k in ("completion", "internal_reasoning")
                if k in v
            )
            * 1e6
        )
        models.append(
            {
                "slot": slot,
                "model": "openrouter/" + name,
                "provider_tag": tag,
                "provider_name": ep["provider_name"],
                "context_length": ep["context_length"],
                "max_input_usd_per_million": a,
                "max_output_usd_per_million": b,
                "endpoint_metadata": ep,
                "wire_format": "json_object",
                "sampling": "provider default; temperature omitted uniformly",
                "reasoning_cap": 1024,
            }
        )
    packets = [
        {"episode_id": p["episode_id"], "kind": "full", "packet": p}
        for p in rows(OUT / "pilot_full_packets.jsonl")
    ] + rows(OUT / "pilot_cot_packets.jsonl")
    requests = []
    bodydir = OUT / "request_bodies"
    bodydir.mkdir(exist_ok=True)
    for entry in packets:
        for model in models:
            body = body_for(entry["packet"], entry["kind"], model)
            n, cost = bound(body, model)
            assert n + body["max_tokens"] <= model["context_length"], (
                entry["episode_id"],
                model["model"],
                n,
            )
            key = f"{entry['episode_id']}__{entry['kind']}__{model['slot']}"
            save(bodydir / (key + ".json"), body)
            requests.append(
                {
                    "logical_key": key,
                    "episode_id": entry["episode_id"],
                    "kind": entry["kind"],
                    "slot": model["slot"],
                    "body_sha256": sha(dumps(body)),
                    "input_token_upper_bound": n,
                    "reserved_micro_usd": cost,
                    "body_path": "request_bodies/" + key + ".json",
                }
            )
    assert len(requests) == inventory["pilot_requests"]
    candidates = [
        p
        for p in rows(OUT / "pilot_full_packets.jsonl")
        if all(
            p["eligibility"][r]["cot_present"] and p["eligibility"][r]["invoked"]
            for r in ("A", "B")
        )
        and p["structure"]["exists"]
        and p["structure"]["changed_bytes"]
    ]
    smoke = min(candidates, key=lambda p: abs(len(dumps(view(p, "full")).encode()) - 70000))[
        "episode_id"
    ]
    for kind in ("full", "A_cot", "B_cot"):
        p = next(x["packet"] for x in packets if x["episode_id"] == smoke and x["kind"] == kind)
        save(OUT / ("schema_" + kind + ".json"), schema(requested(p, kind)))
    total = sum(r["reserved_micro_usd"] for r in requests)
    # All-slot theoretical maxima may exceed cap. Rolling reservations enforce $35;
    # incomplete is preferable to weakening bounds or overspending.
    result = {
        "version": VERSION,
        "scope": "pilot",
        "frozen_at": datetime.now(UTC).isoformat(),
        "episode_count": 30,
        "logical_requests": len(requests),
        "models": models,
        "requests": requests,
        "smoke_episode": smoke,
        "hard_local_cap_usd": 35,
        "base_reservation_usd": total / 1e6,
        "gateway": GATEWAY,
        "allowance_before": balance(),
        "rubric_hashes": {p.name: sha(p.read_bytes()) for p in CODE.glob("rubric_*.txt")},
        "billing_policy": "Atomic per-request reservations, refreshed allowance, no personal keys, no fallback, hidden reasoning within total output cap, 10%+128 output tokens+$0.001 overhead, max one transport/schema retry, no evidence repair calls. Ambiguous attempts retain reservations. STOP prevents new dispatch; no production scope.",
        "model_choice": "Retain three specified routes. Mistral Large 4 replaces Qwen with a distinct family. Grok 4.5 upgrades Grok 4.3 within its family: Cohere Command A Plus was considered read-only, but its 192k context cannot fit the conservative byte-bound longest pilot input (374345 tokens before output); no paid trial was made. Both selected replacements support bounded reasoning/structured output and pilot context. Engineering choice, not demonstrated accuracy. Original Grok/Qwen issues partly prompt related; no paid tournament.",
        "wire_format": "JSON object for all routes to avoid prior provider strict schema complexity; equivalent explicit per-task schema is embedded and checked field-locally.",
    }
    save(OUT / "paid_plan.json", result)
    print(
        dumps(
            {
                "requests": len(requests),
                "base_reservation_usd": total / 1e6,
                "smoke_episode": smoke,
                "models": [m["model"] for m in models],
            }
        )
    )


if __name__ == "__main__":
    main()
