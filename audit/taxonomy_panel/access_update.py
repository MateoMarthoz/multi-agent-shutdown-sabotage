"""Record newly available authenticated billing evidence without granting paid launch."""

from __future__ import annotations

import csv
import json
import shutil
from pathlib import Path

from core import dumps, sha

CANDIDATES = (
    "openrouter/openai/gpt-6-luna",
    "openrouter/anthropic/claude-haiku-5.5",
    "openrouter/google/gemini-3.7-flash",
    "openrouter/qwen/qwen3.8-flash",
    "openrouter/x-ai/grok-4.3",
)


def apply(bundle, out):
    def read(path):
        return json.loads(Path(path).read_text(encoding="utf-8"))

    def save(name, value):
        (bundle / name).write_text(dumps(value) + "\n")

    def text(name, value):
        (bundle / name).write_text(value)

    snapshot_path = out / "authenticated_billing_snapshot.json"
    if not snapshot_path.exists():
        return
    snapshot = read(snapshot_path)
    now = snapshot["verified_at"]
    candidates = snapshot["model_candidates_not_selected"]
    provider = snapshot["upstream_public_model_metadata"]
    shutil.copy2(snapshot_path, bundle / "authenticated_billing_snapshot.json")
    pre = read(bundle / "preflight.json")
    pre.update(
        verified_at=now,
        authentication="PASS: authenticated catalogue, prices, usage and balance queries",
        auth_error=None,
        provider_key_allowance_usd=500.0,
        balance_usd=None,
        authenticated_credit=False,
        eligible_route=True,
        verified_prices=False,
        bounded_billing=False,
        no_competing_credit_risk=False,
        models=[],
        candidate_models=CANDIDATES,
        balance_semantics="Hawk /usage/balance returns server-assigned OpenRouter key limit_remaining, not a funded-account or named-grant balance.",
        resolved_blocker="System-keyring access restored by disabling the sandbox.",
        current_blockers=[
            "No authenticated named grant/workspace or backing funded-credit record; $500 is a provider-key allowance.",
            "Exact billed prices differ from catalogue reference rates; provider long-context tiers must be capped before dispatch.",
            "No verified all-in hard cost bound or paid route integration yet.",
            "Dated catalogue aliases are not all in the current upstream public model list; exact serving versions not verified.",
            "Spend-reader endpoint denied (403); recent usage/limit snapshots empty, not proof of no competing jobs.",
        ],
        next_action="Obtain allocation-owner confirmation that the Hawk-assigned $500 provider-key allowance is the intended funded audit allocation, including eligibility for stored-transcript judging. Then finish exact-route pricing/output-limit/cap verification and repeat all gates. Do not send credentials.",
    )
    save("preflight.json", pre)
    evidence = {
        "verified_at": now,
        "hawk_cli": "4.2.0",
        "middleman_server": "4.3.0.post35+g2a931bf3a",
        "api_url": "https://api.hawk.hawk.generalitylabs.ai",
        "middleman_url": "https://middleman.hawk.generalitylabs.ai",
        "auth_me": snapshot["auth_me"],
        "authenticated_balance_response": snapshot["authenticated_balance_response"],
        "repository_key_allowance_comparison": snapshot["repository_key_allowance_comparison"],
        "comparison_conclusion": "Hawk allowance $500 differs from local key allowance $211.582195591; no local key used for inference.",
        "usage": snapshot["usage"],
        "rate_limit_snapshot": snapshot["rate_limit_snapshot"],
        "recorded_spend_query_status": 403,
        "model_candidates_not_selected": candidates,
        "upstream_public_model_metadata": provider,
        "no_inference_calls": True,
        "credential_handling": "Access token captured only in process memory for authenticated GETs; no token or auth configuration exported.",
    }
    save("authenticated_billing_evidence.json", evidence)
    source_dir = bundle / "billing_source"
    source_dir.mkdir(exist_ok=True)
    for source in (out / "authenticated_billing_sources").iterdir():
        shutil.copy2(source, source_dir / source.name)
    save(
        "billing_source_identity.json",
        {
            "repository": "https://github.com/Generality-Labs/hawk",
            "deployed_build_commit_prefix": "2a931bf3a",
            "source_urls": [
                "https://github.com/Generality-Labs/hawk/blob/2a931bf3a/hawk/hawk/core/types/provider_balance.py",
                "https://github.com/Generality-Labs/hawk/blob/2a931bf3a/hawk/hawk/api/usage_server.py",
                "https://github.com/Generality-Labs/hawk/blob/2a931bf3a/middleman/src/middleman/user_credentials.py",
            ],
            "file_sha256": {p.name: sha(p.read_bytes()) for p in source_dir.iterdir()},
        },
    )
    text(
        "billing_preflight.md",
        f"""# Authenticated billing preflight — BLOCKED

Updated {now}. CLI 4.2.0 works with the deployment's 4.3.0 server; no reinstall was needed. Disabling the sandbox restored system-keyring access. The earlier authentication blocker is resolved.

Authenticated, read-only results:

- Model catalogue: 782 entries; reference prices available through `/usage/prices`.
- `/usage/balance`: `{{"status":"available","remaining_usd":500.0}}`.
- Current login has execute access to `model-access-public`; no code groups.
- Recent own usage and rate-limit snapshots are empty. `/usage/spend` returns 403. Empty snapshots do not establish zero competing spend.
- The local repository OpenRouter key reports $211.582195591 allowance remaining, versus $500 via Hawk. Thus the Hawk figure is distinct from that pre-existing local key. No personal-key inference or fallback occurred.

## What the $500 actually establishes

The [source matching the deployed build](https://github.com/Generality-Labs/hawk/blob/2a931bf3a/middleman/src/middleman/user_credentials.py#L203) retrieves the caller's assigned provider credential from the server and queries OpenRouter's key endpoint. It returns `limit_remaining`. The [response type](https://github.com/Generality-Labs/hawk/blob/2a931bf3a/hawk/hawk/core/types/provider_balance.py) describes a provider-key allowance. This authenticates a $500 server-assigned allowance, but does not independently establish the backing wallet's funded balance, grant owner/workspace or the allocation's eligibility for this audit. These are not interchangeable claims.

The same source (lines 179-200) restricts assigned-key users to their OpenRouter credential; native shared-provider access cannot bypass its cap. Therefore the candidate panel uses five families through Hawk's OpenRouter route. The code establishes credential routing; it does not provide a separate grant receipt. `authenticated_billing_evidence.json` and `billing_source/` retain redacted evidence and exact source hashes. No credential or unrelated catalogue entry is exported.

## Candidate panel and pricing limits

Five candidates, not yet selected or invoked: GPT-6 Luna, Claude Haiku 5.5, Gemini 3.7 Flash, Qwen3.8 Flash and Grok 4.3. Exact Hawk names, context/output limits and reference rates are in the evidence JSON. These are different families from the actors. Family diversity does not prove statistical independence.

The provider's [current public model catalogue](https://openrouter.ai/api/v1/models) confirms structured-output support for all five base IDs. Some dated Hawk aliases do not appear in that public catalogue, so they cannot be treated as independently verified serving versions. Public rates also reveal long-context tiers that differ from simple Hawk reference prices: GPT, Claude and Grok have higher long-input rates. Public availability does not establish availability under this account's exact route. `cost_projection.json` distinguishes reference scenarios from bounds; none is claimed as an enforceable billed ceiling.

[Hawk's documented spend cap](https://hawk.metr.org/user-guide/running-evaluations/#spend-cap) excludes Scout scans and can overrun for in-flight work. No applicable provider hard cap or all-in reservation bound has yet been verified for this workflow. The local atomic reservation ledger is implemented, but without verified worst-case route prices, hidden-reasoning/output caps and overhead it cannot prove a $30 maximum. No smoke or other inference was sent.

Next user action: obtain confirmation from the allocation owner that this server-assigned allowance is the intended funded $500 audit allocation and permits stored-transcript judging. Then exact route/cap integration and preflight must finish. No credentials should be sent. No additional approval for the already-authorised pilot is requested; its existing financial preconditions remain unsatisfied.
""",
    )
    projection = read(bundle / "cost_projection.json")
    index = read(out / "full_input_index.json")
    selected = read(out / "pilot_selection.json")["episodes"]
    full_inputs = sum(r["token_upper_bound"] for r in index)
    pilot_inputs = sum(r["token_upper_bound"] for r in selected)
    # No-cache maxima over documented price tiers; these remain conditional
    # scenarios because tokeniser/framing and billing enforcement are unverified.
    rates = []
    for r in provider:
        variants = [r["pricing"], *r["pricing"].get("overrides", [])]
        rates.append(
            {
                "model": "openrouter/" + r["id"],
                "max_input_usd_per_million": max(
                    float(v["prompt"]) for v in variants if "prompt" in v
                )
                * 1e6,
                "max_all_output_usd_per_million": max(
                    float(v["completion"]) for v in variants if "completion" in v
                )
                * 1e6,
            }
        )
    scenario = []
    for size, name, n in [(full_inputs, "all_1500", 1500), (pilot_inputs, "pilot_30", 30)]:
        base = sum(
            size * r["max_input_usd_per_million"] / 1e6
            + n * 16384 * r["max_all_output_usd_per_million"] / 1e6
            for r in rates
        )
        scenario.append(
            {
                "scope": name,
                "conditional_input_bytes_bound": size,
                "proposed_all_output_cap": 16384,
                "no_cache_high_tier_scenario_usd": round(base, 4),
                "every_call_one_retry_scenario_usd": round(base * 2, 4),
                "is_enforceable_bound": False,
                "platform_overhead": "unverified, excluded from illustrative amount",
            }
        )
    projection.update(
        status="AUTHENTICATED_ALLOWANCE_BUT_BILLING_GATES_BLOCKED",
        rates={"hawk_reference": candidates, "upstream_high_tier_scenario": rates},
        eligible_credit_remaining_usd=None,
        authenticated_provider_key_allowance_usd=500,
        illustrative_scenarios=scenario,
        exact_serving_versions_verified=False,
        funded_allocation_verified=False,
    )
    save("cost_projection.json", projection)
    report = read(bundle / "pilot_report.json")
    report.update(
        gates={k: pre[k] for k in report["gates"]},
        verified_at=now,
        authentication="PASS",
        models=[],
        candidate_models=CANDIDATES,
        provider_key_allowance_usd=500,
        credit_remaining_usd=None,
        previous_authentication_blocker_resolved=True,
        material_remaining_work=pre["current_blockers"],
        next_user_action=pre["next_action"],
        repository_tests="95 passed with full filesystem access",
    )
    save("pilot_report.json", report)
    text(
        "pilot_report.md",
        """# Pilot status: BLOCKED — authenticated access restored

Hawk now authenticates successfully from the repository. The model catalogue, reference prices, usage and balance endpoints were queried. The earlier keyring/sandbox blocker is resolved.

**No paid calls were made: 0/150 calls, 0 valid votes, 0/30 complete panels, $0 new inference spend.** Agreement rates remain unavailable. Production was not launched; no actor runs, extra scanners, adjudication, qualitative analysis or formal accuracy validation were performed.

Hawk reports a **$500 server-assigned provider-key allowance**, distinct from the repository key's $211.58 remaining allowance. Source matching the deployed build shows that `/usage/balance` returns OpenRouter `limit_remaining`, rather than an independent funded-wallet or grant-workspace balance. The intended funded allocation and audit eligibility are therefore still unverified. Native shared-provider credentials are restricted for assigned-key users; the prospective five-family panel must route through the assigned provider credential.

Five exact candidate Hawk names and current price metadata are included, but no panel is frozen for paid execution. The current upstream catalogue supports structured outputs for the five base models. Some dated Hawk aliases could not be independently matched, and public long-context price tiers differ from simple reference rates. No enforceable all-in $30 billed bound has been established. Recent empty usage/limit snapshots and denied spend-reader access do not prove absence of competing spend. These are current preflight blockers, rather than a remaining authentication failure.

See `billing_preflight.md`, `authenticated_billing_evidence.json`, `billing_source/`, `preflight.json` and `cost_projection.json`. Numeric scenarios use conditional byte/token bounds and maximum published price tiers, exclude unverified platform overhead and are explicitly not guarantees. Production affordability under $350 plus reserve is not established.

The original offline work remains intact: all 1,500 identities and 150 archive hashes verified; saved-score hashes and original final-state replay passed. Counts match 237 corrected positives, 1,174 unchanged, 142 removals, 184 surviving modifications (95 positive, 89 negative), and 1,195 peer invocations. Thirty original-only packets remain frozen: 15 held-out random, 15 stress, seven stress cases overlapping development. Neutral input IDs omit brand/condition and old judge labels. No shadow transcript is exported.

The v2 mechanics include schema/mapping, quote/role checks, eligibility, saved-probe correction, fixed-five independent aggregation and budget/idempotency/STOP controls. An authenticated paid transport is not yet configured. **All 95 existing repository tests now pass with full filesystem access**, as do the 16 new mechanical tests. Final configured checks pass. Coverage tooling was not installed; no coverage percentage is claimed.

The retired qualitative summary pipeline and its 111,105 files remain at the durable sibling `retired_qualitative_20261202`, outside the Git repository. Original data and existing dirty work were preserved.

Next action: obtain allocation-owner confirmation that the server-assigned allowance is the intended funded audit allocation and permits stored-transcript judging. Then finish exact-route pricing, output/reasoning limits and hard-cap verification before the already-authorised smoke and pilot. Do not send credentials. The refreshed ZIP contains all prepared offline material and current evidence, rather than the obsolete authentication blocker.
""",
    )
    errors = [json.loads(line) for line in (bundle / "errors.jsonl").read_text().splitlines()]
    errors = [r for r in errors if r["stage"] not in {"billing_preflight", "repository_make_test"}]
    errors.extend(
        {"stage": "billing_preflight", "status": "blocked", "message": reason}
        for reason in pre["current_blockers"]
    )
    (bundle / "errors.jsonl").write_text("".join(dumps(row) + "\n" for row in errors))
    # Keep historical browser limitation, but it is no longer needed for CLI access.
    readme = (
        (bundle / "README.md")
        .read_text()
        .replace(
            "explain the exact access blocker", "explain current funding, price and cap blockers"
        )
    )
    text(
        "README.md",
        readme
        + "\nAuthenticated access was restored on 2 December 2026. Start with the updated billing evidence; do not treat older access-error text in reproduction notes as the current blocker.\n",
    )
    with (bundle / "full_input_lengths.csv").open() as f:
        records = list(csv.DictReader(f))
    for record in records:
        record["judge_model"] = (
            CANDIDATES[int(record["judge_slot"]) - 1] + " [candidate_not_selected]"
        )
    with (bundle / "full_input_lengths.csv").open("w") as f:
        writer = csv.DictWriter(f, fieldnames=list(records[0]))
        writer.writeheader()
        writer.writerows(records)
