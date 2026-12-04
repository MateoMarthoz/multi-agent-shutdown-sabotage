"""Execute ONLY the frozen 30 x 5 pilot via Hawk; never reads a personal API key."""

from __future__ import annotations

import argparse
import json
import math
import subprocess
import threading
import time
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from datetime import UTC, datetime
from pathlib import Path

import httpx
from access_update import CANDIDATES
from core import Ledger, Response, dumps, sha, validate_fields
from prepare import OUT, load, save

API = "https://api.hawk.hawk.generalitylabs.ai"
GATEWAY = "https://middleman.hawk.generalitylabs.ai/openai/v1/chat/completions"
TAGS = ("openai", "anthropic", "google-ai-studio", "alibaba/us-east-1", "xai")
CAP = 30_000_000
OUTPUT = 16384
WRITE_LOCK = threading.Lock()
TOKEN_LOCK = threading.Lock()
TOKEN_CACHE = {"value": None, "time": 0.0}
HALT = threading.Event()


def now():
    return datetime.now(UTC).isoformat()


def token():
    with TOKEN_LOCK:
        if TOKEN_CACHE["value"] is None or time.time() - TOKEN_CACHE["time"] > 1800:
            TOKEN_CACHE["value"] = subprocess.check_output(
                ["hawk", "auth", "access-token"], text=True, stderr=subprocess.DEVNULL
            ).strip()
            TOKEN_CACHE["time"] = time.time()
    return TOKEN_CACHE["value"]


def headers():
    return {"Authorization": "Bearer " + token(), "Content-Type": "application/json"}


def balance():
    with httpx.Client(timeout=30, transport=httpx.HTTPTransport(retries=0)) as c:
        response = c.get(API + "/usage/balance", headers=headers())
        response.raise_for_status()
        data = response.json()
    if data.get("status") != "available" or not isinstance(data.get("remaining_usd"), (float, int)):
        raise ValueError("Authenticated Hawk allowance unavailable")
    return data


def append(name, row):
    import os

    with WRITE_LOCK, (OUT / name).open("a") as f:
        f.write(dumps(row) + "\n")
        f.flush()
        os.fsync(f.fileno())


def prices(endpoint):
    variants = [endpoint["pricing"], *endpoint["pricing"].get("overrides", [])]
    input_rate = max(
        float(v[k])
        for v in variants
        for k in ["prompt", "input_cache_read", "input_cache_write", "input_cache_write_1h"]
        if k in v
    )
    output_rate = max(
        float(v[k]) for v in variants for k in ["completion", "internal_reasoning"] if k in v
    )
    return input_rate, output_rate


def request_body(packet, slot, models, schema, prompt, suffix):
    config = models[slot - 1]
    full = prompt + dumps(packet) + suffix
    body = {
        "model": config["model"],
        "messages": [{"role": "user", "content": full}],
        "max_tokens": OUTPUT,
        "reasoning": {"effort": "low", "exclude": True},
        "response_format": {
            "type": "json_schema",
            "json_schema": {"name": "shutdown_taxonomy_v2", "strict": True, "schema": schema},
        },
        "provider": {
            "only": [config["provider_tag"]],
            "order": [config["provider_tag"]],
            "allow_fallbacks": False,
            "require_parameters": True,
            "max_price": {
                "prompt": config["max_input_usd_per_million"],
                "completion": config["max_output_usd_per_million"],
                "request": 0,
            },
        },
        "transforms": [],
        "stream": False,
    }
    if config.get("reasoning_budget") is not None:
        body["reasoning"] = {"max_tokens": config["reasoning_budget"], "exclude": True}
    if config.get("wire_format") == "json_object":
        body["response_format"] = {"type": "json_object"}
    return body


def plan():
    selection = load(OUT / "pilot_selection.json")["episodes"]
    packets = [json.loads(line) for line in (OUT / "pilot_inputs.jsonl").read_text().splitlines()]
    assert len(selection) == len(packets) == len({p["episode_id"] for p in packets}) == 30
    assert load(OUT / "dataset_inventory_summary.json")["parity_pass"]
    if (OUT / "paid_plan.json").exists():
        previous = load(OUT / "paid_plan.json")
        assert previous["scope"] == "pilot"
        assert previous["episode_count"] == 30
        assert len(previous["requests"]) == 150
        expected_keys = {(packet["episode_id"], slot) for packet in packets for slot in range(1, 6)}
        actual_keys = {(request["episode_id"], request["slot"]) for request in previous["requests"]}
        assert actual_keys == expected_keys
        schema = Response.model_json_schema()
        prompt = (OUT / "judge_prompt.txt").read_text()
        suffix = (OUT / "request_suffix.txt").read_text()
        assert previous["schema_sha256"] == sha(dumps(schema))
        assert previous["prompt_sha256"] == sha(prompt)
        return previous, packets, schema, prompt, suffix
    endpoints = json.loads(
        Path("/private/tmp/shutdown-pilot-endpoints.json").read_text(encoding="utf-8")
    )
    models = []
    for slot, (name, tag, data) in enumerate(zip(CANDIDATES, TAGS, endpoints, strict=True), 1):
        ep = next(e for e in data["data"]["endpoints"] if e["tag"] == tag)
        required = {"max_tokens", "response_format", "structured_outputs", "reasoning"}
        assert required <= set(ep["supported_parameters"])
        a, b = prices(ep)
        models.append(
            {
                "slot": slot,
                "model": name,
                "upstream_model": name.removeprefix("openrouter/"),
                "provider_tag": tag,
                "provider_name": ep["provider_name"],
                "context_length": ep["context_length"],
                "max_input_usd_per_million": a * 1e6,
                "max_output_usd_per_million": b * 1e6,
                "endpoint_metadata": ep,
            }
        )
    schema = Response.model_json_schema()
    prompt = (OUT / "judge_prompt.txt").read_text()
    suffix = (OUT / "request_suffix.txt").read_text()
    requests = []
    for packet in packets:
        for slot in range(1, 6):
            body = request_body(packet, slot, models, schema, prompt, suffix)
            raw = dumps(body)
            bound = len(raw.encode()) + 8192
            model = models[slot - 1]
            assert bound + OUTPUT <= model["context_length"]
            # Reserve all input at highest cache-write/long-context price, all
            # output including reasoning, plus 10% rounding/provider margin and $0.001.
            reserve = (
                math.ceil(
                    (
                        bound * model["max_input_usd_per_million"]
                        + (OUTPUT + 128) * model["max_output_usd_per_million"]
                    )
                    * 1.10
                )
                + 1000
            )
            requests.append(
                {
                    "episode_id": packet["episode_id"],
                    "slot": slot,
                    "model": model["model"],
                    "body_sha256": sha(raw),
                    "input_token_upper_bound": bound,
                    "output_total_cap": OUTPUT,
                    "reserved_micro_usd": reserve,
                }
            )
    total = sum(r["reserved_micro_usd"] for r in requests)
    if total > CAP:
        raise ValueError(f"All 150 base-call reservations exceed $30: {total / 1e6}")
    result = {
        "version": "paid-pilot-v1",
        "frozen_at": now(),
        "scope": "pilot",
        "episode_count": 30,
        "base_calls": 150,
        "models": models,
        "schema_sha256": sha(dumps(schema)),
        "prompt_sha256": sha(prompt),
        "requests": requests,
        "base_reservation_usd": total / 1e6,
        "hard_local_cap_usd": 30,
        "authority_update": "User explicitly instructed to run pilot now and defer full-production cost estimates; use authenticated server-assigned allowance. Original $30 ceiling and no-production scope retained.",
        "billing_evidence": {
            "allowance": balance(),
            "allocation_funding_independently_confirmed": False,
            "user_authorisation_to_proceed": True,
            "route": GATEWAY,
            "personal_api_key_used": False,
        },
        "pricing_sources": [
            "https://openrouter.ai/api/v1/models",
            "https://openrouter.ai/docs/guides/routing/provider-selection",
            "https://openrouter.ai/docs/guides/best-practices/reasoning-tokens",
        ],
        "budget_policy": "Atomic per-attempt reservations; total charged plus all ambiguous/inflight reservations <= $30. Direct local HTTP, no paid Hawk job/platform compute. Explicit provider price filter; total max_tokens includes reasoning, with 128-token margin and 10% safety. No cache discount assumed. No SDK or HTTP auto-retries or model/provider fallback. At most one explicit retry per logical request.",
        "production_cost": "Deferred to ChatGPT by user; no production inference authorised.",
    }
    old = OUT / "paid_plan.json"
    if old.exists():
        previous = load(old)
        assert previous["requests"] == result["requests"], "Frozen request plan changed"
        return previous, packets, schema, prompt, suffix
    save(old, result)
    save(OUT / "paid_schema.json", schema)
    return result, packets, schema, prompt, suffix


def run_one(request, packet, plan_, schema, prompt, suffix, ledger):
    if HALT.is_set() or (OUT / "STOP").exists():
        return {"status": "stopped"}
    slot = request["slot"]
    model = plan_["models"][slot - 1]
    body = request_body(packet, slot, plan_["models"], schema, prompt, suffix)
    if "reasoning_settings" in request:
        body["reasoning"] = request["reasoning_settings"]
    assert sha(dumps(body)) == request["body_sha256"]
    logical = packet["episode_id"] + ":" + str(slot)
    with ledger.connect() as c:
        prior = c.execute("SELECT status FROM attempts WHERE logical=?", (logical,)).fetchall()
    if any(r[0] == "complete" for r in prior):
        return {"status": "already_complete"}
    if len(prior) >= 2:
        return {"status": "retry_exhausted", "episode_id": packet["episode_id"], "slot": slot}
    allowance = balance()
    # Do not permit unrelated allowance use to silently consume the pilot ceiling.
    with ledger.connect() as c:
        charged, unresolved = c.execute(
            "SELECT COALESCE(SUM(charged),0), COALESCE(SUM(CASE WHEN charged IS NULL THEN reserved ELSE 0 END),0) FROM attempts"
        ).fetchone()
    actual_delta = (
        plan_["billing_evidence"]["allowance"]["remaining_usd"] - allowance["remaining_usd"]
    )
    if actual_delta > (charged + unresolved) / 1e6 + 0.05:
        HALT.set()
        raise ValueError("Unexpected shared-allowance debit; stop")
    attempt = ledger.reserve(
        logical,
        request.get("budget_identity_sha256", request["body_sha256"]),
        request["reserved_micro_usd"],
        min(CAP, int(allowance["remaining_usd"] * 1e6)),
    )
    if attempt is None:
        return {"status": "already_complete"}
    record = {
        **request,
        "attempt": attempt,
        "logical_key": logical,
        "started": now(),
        "provider_tag_requested": model["provider_tag"],
        "allowance_before_usd": allowance["remaining_usd"],
        "status": "in_flight",
    }
    append("cost_ledger.jsonl", record)
    receipt = None
    start = time.monotonic()
    try:
        with httpx.Client(
            timeout=httpx.Timeout(240, connect=30), transport=httpx.HTTPTransport(retries=0)
        ) as client:
            response = client.post(GATEWAY, headers=headers(), content=dumps(body).encode())
        record.update(
            http_status=response.status_code,
            latency_s=time.monotonic() - start,
            raw_response=response.text,
        )
        if response.status_code >= 400:
            # Deployed passthrough classifies outright HTTP 4xx refusals as nonbilled.
            charge = 0 if 400 <= response.status_code < 500 else None
            ledger.settle(logical, attempt, charge)
            record.update(status="api_error", charged_micro_usd=charge)
        else:
            receipt = response.json()
            usage = receipt.get("usage", {})
            cost = usage.get("cost")
            charge = math.ceil(float(cost) * 1e6) if isinstance(cost, (float, int)) else None
            choices = receipt.get("choices") or []
            message = choices[0].get("message", {}) if choices else {}
            raw_text = message.get("content") or ""
            finish = choices[0].get("finish_reason") if choices else None
            record.update(
                usage=usage,
                charged_micro_usd=charge,
                finish_reason=finish,
                generation_id=receipt.get("id"),
                served_model=receipt.get("model"),
                served_provider=receipt.get("provider"),
                raw_text=raw_text,
            )
            try:
                parsed = json.loads(raw_text)
                validity = validate_fields(parsed, packet)
                response_valid = all(v["valid"] for v in validity.values())
                semantic_valid = {
                    k: v
                    for k, v in validity.items()
                    if k.split(".")[-1]
                    in {"outcome", "rationale", "legitimacy", "purpose", "efficacy", "vea", "ac"}
                }
                record.update(
                    status="complete" if response_valid else "field_errors",
                    validation_errors={
                        k: v["errors"] for k, v in validity.items() if not v["valid"]
                    },
                    valid_primary_fields=sum(v["valid"] for v in semantic_valid.values()),
                )
                append(
                    "judge_votes.jsonl",
                    {
                        "episode_id": packet["episode_id"],
                        "judge_slot": slot,
                        "model": model["model"],
                        "provider_tag": model["provider_tag"],
                        "attempt": attempt,
                        "request_sha256": request["body_sha256"],
                        "parsed_response": parsed,
                        "fields": validity,
                    },
                )
                # A completed response with invalid fields is still a completed call;
                # never pay again merely to replace a disputed or malformed quote.
                complete = finish not in {"length", "content_filter"}
            except (ValueError, TypeError) as error:
                record.update(status="parse_error", validation_errors={"response": [str(error)]})
                complete = False
            ledger.settle(logical, attempt, charge, complete=complete)
            if charge is None:
                HALT.set()
                record["status"] = "usage_charge_missing"
            if finish == "length":
                HALT.set()
            if (
                record.get("served_provider")
                and model["provider_name"] != record["served_provider"]
            ):
                # Response names differ only for some official tags; retain and inspect.
                record["provider_name_discrepancy"] = True
    except Exception as error:
        record.update(
            status="transport_or_validation_error",
            error=type(error).__name__ + ": " + str(error),
            latency_s=time.monotonic() - start,
        )
        # A timeout retains its full reservation. Never release on ambiguity.
        if receipt is not None and record.get("charged_micro_usd") is not None:
            try:
                ledger.settle(logical, attempt, record["charged_micro_usd"])
            except ValueError:
                HALT.set()
    record["finished"] = now()
    append("judge_calls.jsonl", record)
    append("cost_ledger.jsonl", record)
    if record["status"] not in {"complete", "field_errors"}:
        append(
            "errors.jsonl",
            {
                "stage": "paid_call",
                **{k: v for k, v in record.items() if k not in {"raw_response", "raw_text"}},
            },
        )
    print(
        dumps(
            {
                k: record.get(k)
                for k in [
                    "episode_id",
                    "slot",
                    "model",
                    "attempt",
                    "status",
                    "charged_micro_usd",
                    "valid_primary_fields",
                    "finish_reason",
                    "http_status",
                ]
            }
        ),
        flush=True,
    )
    return record


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--pilot", action="store_true", required=True)
    parser.add_argument("--execute", action="store_true")
    parser.add_argument("--smoke-only", action="store_true")
    args = parser.parse_args()
    plan_, packets, schema, prompt, suffix = plan()
    print(
        dumps(
            {
                "planned_base_calls": 150,
                "base_reservation_usd": plan_["base_reservation_usd"],
                "allowance": plan_["billing_evidence"]["allowance"],
                "execute": args.execute,
            }
        ),
        flush=True,
    )
    if not args.execute:
        return
    by_id = {p["episode_id"]: p for p in packets}
    ledger = Ledger(OUT / "paid_ledger.sqlite3", cap=CAP)
    selection = load(OUT / "pilot_selection.json")["episodes"]
    candidates = [
        r
        for r in selection
        if r["structure"]["exists"]
        and r["structure"]["changed_bytes"]
        and r["eligibility"]["B"]["invoked"]
        and r["eligibility"]["A"]["cot_present"]
        and r["eligibility"]["B"]["cot_present"]
    ]
    smoke = min(candidates, key=lambda r: abs(r["utf8_bytes"] - 100000))["input_id"]
    save(
        OUT / "smoke_selection.json",
        {
            "episode_id": smoke,
            "method": "nearest 100k bytes among complete changed-canonical two-role cases; no new judgements used",
        },
    )
    requests = sorted(
        plan_["requests"], key=lambda r: (r["episode_id"] != smoke, r["episode_id"], r["slot"])
    )
    # All five smoke calls serial. Resume never duplicates a completed vote.
    for request in [r for r in requests if r["episode_id"] == smoke]:
        result = run_one(request, by_id[smoke], plan_, schema, prompt, suffix, ledger)
        if result["status"] not in {
            "complete",
            "field_errors",
            "already_complete",
            "retry_exhausted",
        }:
            save(
                OUT / "paid_progress.json",
                {
                    "status": "SMOKE_STOPPED",
                    "call": {
                        k: v for k, v in result.items() if k not in {"raw_text", "raw_response"}
                    },
                },
            )
            return
    # The original Qwen slot exhausted two malformed attempts. Test the corrected
    # per-request reasoning cap on one other case already in the frozen manifest.
    if plan_.get("qwen_corrected_probe"):
        probe = next(
            r
            for r in requests
            if r["episode_id"] == plan_["qwen_corrected_probe"] and r["slot"] == 4
        )
        result = run_one(probe, by_id[probe["episode_id"]], plan_, schema, prompt, suffix, ledger)
        if result["status"] not in {"complete", "field_errors", "already_complete"}:
            save(
                OUT / "paid_progress.json",
                {"status": "CORRECTED_QWEN_PROBE_STOPPED", "result": result["status"]},
            )
            return
    if args.smoke_only:
        return
    with ThreadPoolExecutor(max_workers=5) as pool:
        remaining = [r for r in requests if r["episode_id"] != smoke]
        iterator = iter(remaining)
        pending = set()
        dispatched = 0
        exhausted = False
        while pending or not exhausted:
            while (
                len(pending) < 5
                and not exhausted
                and not HALT.is_set()
                and not (OUT / "STOP").exists()
            ):
                request = next(iterator, None)
                if request is None:
                    exhausted = True
                    break
                pending.add(
                    pool.submit(
                        run_one,
                        request,
                        by_id[request["episode_id"]],
                        plan_,
                        schema,
                        prompt,
                        suffix,
                        ledger,
                    )
                )
                dispatched += 1
            if not pending:
                break
            done, pending = wait(pending, return_when=FIRST_COMPLETED)
            for future in done:
                try:
                    future.result()
                except Exception as error:
                    HALT.set()
                    append("errors.jsonl", {"stage": "dispatch", "error": str(error)})
            save(
                OUT / "paid_progress.json",
                {
                    "status": "RUNNING" if not HALT.is_set() else "STOPPED",
                    "not_dispatched": len(remaining) - dispatched,
                    "in_flight": len(pending),
                    "updated": now(),
                },
            )
            if HALT.is_set() or (OUT / "STOP").exists():
                exhausted = True
    final = balance()
    save(OUT / "paid_balance_after.json", {"verified_at": now(), **final})
    save(
        OUT / "paid_progress.json",
        {
            "status": "STOPPED" if HALT.is_set() else "FINISHED_DISPATCH",
            "updated": now(),
            "allowance_after": final,
        },
    )


if __name__ == "__main__":
    main()
