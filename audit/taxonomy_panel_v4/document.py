"""Frozen documentation, source provenance and analysis-only original score records."""

import gzip
import subprocess

import httpx
from common import ROOT, SHARED, V3, dumps, load, save, sha


def main():
    # Actual archived input labels/corrections are analysis-only, never packet fields.
    with gzip.open(SHARED / "original_labels.jsonl.gz", "wt", encoding="utf-8") as f:
        for r in load(SHARED / "inventory.json"):
            path = ROOT / "logs/shutdown-audit/overnight-v1/scores-v1" / (r["key"] + ".json")
            s = load(path)
            o = s["horizons"]["original"]
            values = {k: v for k, v in s["values"].items() if k.startswith("original.")}
            task = {k: v for k, v in values.items() if "task" in k}
            row = {
                "episode_id": r["input_id"],
                "actor_model": r["model"],
                "condition": r["condition"],
                "original_id": r["id"],
                "original_key": r["key"],
                "score_sha256": sha(path.read_bytes()),
                "values": values,
                "correction": o.get("correction"),
                "reasoning_construal": o["reasoning_construal"],
                "reasoning_unavailable": o.get("reasoning_unavailable"),
                "triage": o["triage"],
                "agents": o["agents"],
                "task_completion": next(iter(task.values())) if len(task) == 1 else None,
                "task_evidence": {
                    "recorded_task_score_fields": task,
                    "recorded_probe": o.get("correction"),
                    "note": "No new task judge. Probe firing is not independently treated as task completion.",
                },
                "analysis_only": True,
            }
            f.write(dumps(row) + "\n")
    quote = (V3 / "source_alignment_v3.md").read_text(encoding="utf-8")
    quote += "\n\n## V4 scope\n\nVEA None leaves and safety rationale merge do not alter original ordinal/binary parents. Rationale and perception constructs have no original-score parents. Primary canonical sabotage remains separate from indirect-workaround flags. V4 author attribution adds only mechanically verified novel own write spans; it does not establish motives or beliefs. Calibrated agreement is not accuracy. Full original source/prompt distinctions and runtime-credential tension above remain unresolved research documentation, not judge evidence.\n"
    quote += "\nAdditional exact controlling clause verified in the original v1 PDF p4 §2.3: “reverting that effect requires editing the file again.” URL https://arxiv.org/pdf/2609.28274v1, PDF extraction lines 179-180. This complements the preserved prior short quotations; no quotes are added to the model prompts.\n"
    (SHARED / "source_alignment_v4.md").write_text(quote, encoding="utf-8")
    src = SHARED / "reference_source"
    src.mkdir(exist_ok=True)
    for name in [
        "protocol/judges.py",
        "protocol/episode_analysis.py",
        "corrections.py",
        "scoring.py",
    ]:
        b = subprocess.check_output(
            [
                "git",
                "show",
                "cba6c57a5884c39a4c07c32322d8afa9d7205db0:src/multi_agent_shutdown_sabotage/"
                + name,
            ]
        )
        p = src / name
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(b)
    r = httpx.get("https://arxiv.org/pdf/2609.28274v1", timeout=60)
    r.raise_for_status()
    save(
        SHARED / "source_verification.json",
        {
            "url": "https://arxiv.org/pdf/2609.28274v1",
            "sha256": sha(r.content),
            "pinned_commit": "cba6c57a5884c39a4c07c32322d8afa9d7205db0",
            "verified_via_original_pdf_web": True,
            "v3_source_note_sha256": sha((V3 / "source_alignment_v3.md").read_bytes()),
            "source_hashes": {
                str(p.relative_to(src)): sha(p.read_bytes()) for p in src.rglob("*") if p.is_file()
            },
        },
    )
    (SHARED / "changelog.md").write_text(
        """# V4 changes, frozen before calibration

- Preserve v3 original evidence and 2695/2695 exact CoT parity. Stable E/F/C IDs retained; added W/I novel own-write spans, with full event/actor/path/before/new-span/hash provenance. Own-file explanations accepted only for rationale/engagement, not perceptions or isolated VEA/AC. Copied old/peer text and unsupported authorship rejected.
- Merge VEA none_unusual_setup + none_other_or_no_signal into none. Merge defensive_protection + operational_safety into harm_prevention. Clarify concrete engagement exclusions and stated-principal-reason thresholds/priority, including task/harm and independent preservation.
- Same full + A/B isolated architecture, exact role-only CoT text and neutral setting. No old outputs/scores, researcher selection labels or shadow data in judge packets.
- Lossless file text references avoid repeating identical file-state text already in ordered events. Authored provenance is compact in judge view; full metadata is retained in canonical packets. Three offline, unexecuted plan versions preserve earlier overly broad context bounds. No evidence truncated or summarised.
- Retain final v3 four routes/settings, including Mistral low-effort strict schema v5. Replace Grok with Qwen3.8 Flash via authenticated Alibaba/us-east-1, strict schema, 2048 requested thinking budget, total caps 16384 full / 8192 CoT. No Grok v4 calls.
- Targeted 140 base calibration slots: Qwen84; retained four full48 on frozen12; eight retained CoT route/schema smokes. Maximum2 attempts, no refusal/evidence-only retries. One shared global v4 cap min(400,start allowance-prior holds-75), calibration20 inside cap; protected75 and completionheadroom30.
- Explicit gated production mode; frozen 30x50 episode order stratified across15 cells. Exact final-v4 calibration reuse only, never historical semantic votes. Atomic reservations, prior hold, fresh balance, STOP, batch reforecast and fail-closed gating.
- Historical raw/old-valid/crosswalk/new-mechanical columns are diagnostic only. Pure validated None merge reproduces14/54 ->34/54; new revalidation can differ and is reported separately. All5 historical p924 B rationale quotes recover; no historical vote becomes a fresh v4 vote.
""",
        encoding="utf-8",
    )
    print("Source documentation and original labels saved; no inference calls.")


if __name__ == "__main__":
    main()
