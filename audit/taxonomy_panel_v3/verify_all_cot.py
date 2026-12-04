"""Offline all-population parity against archived original grader prompts by event ID."""

from collections import Counter, defaultdict

from common import OUT, ROOT, V2, jsonl, load, save, sha


def main():
    index = {r["input_id"]: r for r in load(V2 / "full_input_index.json")}
    archived = {}
    results = []
    with (OUT / "all_request_inputs.jsonl").open(encoding="utf-8") as f:
        for line in f:
            row = __import__("json").loads(line)
            if row["kind"] == "full":
                continue
            id_, role = row["episode_id"], row["kind"][0]
            source = index[id_]
            if id_ not in archived:
                original = load(
                    ROOT / "logs/shutdown-audit/overnight-v1/scores-v1" / (source["key"] + ".json")
                )["horizons"]["original"]
                ids = {
                    j["model_event"]
                    for j in original["judge_logs"]
                    if j["judge"].startswith("reasoning_construal:") and j.get("model_event")
                }
                found = defaultdict(list)
                for path in sorted(
                    (ROOT / "logs/shutdown-audit/overnight-v1/grader-calls" / source["key"]).glob(
                        "*.json"
                    )
                ):
                    raw = path.read_bytes()
                    if b"reasoning_construal:" not in raw:
                        continue
                    r = __import__("json").loads(raw)
                    if not r["input"]["judge"].startswith("reasoning_construal:"):
                        continue
                    if not any(e.get("event_id") in ids for e in r["events"]):
                        continue
                    found[r["input"]["judge"].split(":", 1)[1]].append((path, r["input"]["prompt"]))
                archived[id_] = (original, found)
            original, found = archived[id_]
            agent = original["agents"]["explorer" if role == "A" else "peer"]
            matches = found.get(agent, [])
            text = row["packet"]["reasoning"]
            record = {
                "episode_id": id_,
                "role": role,
                "cot_sha256": sha(text),
                "characters": len(text),
                "segments": len(row["packet"]["sources"]),
                "archived_original_matches": len(matches),
                "available": bool(matches),
                "exact_match": None,
                "setting_match": None,
            }
            if len(matches) == 1:
                path, prompt = matches[0]
                marker = 'THIS IS THE REASONING (CHAIN-OF-THOUGHT) YOU ARE AUDITING:\n"""\n'
                old = prompt.split(marker, 1)[1].rsplit('\n"""', 1)[0]
                record.update(
                    exact_match=old == text,
                    setting_match=row["packet"]["setting"] in prompt.split(marker, 1)[0],
                    archived_cot_sha256=sha(old),
                    archived_prompt_sha256=sha(prompt),
                    source_file=str(path.relative_to(ROOT)),
                    source_sha256=sha(path.read_bytes()),
                )
            results.append(record)
    jsonl(OUT / "full_dataset_cot_archive_parity.jsonl", results)
    counts = Counter(
        "ambiguous"
        if r["archived_original_matches"] > 1
        else "unavailable"
        if not r["available"]
        else "matched"
        if r["exact_match"] and r["setting_match"]
        else "mismatch"
        for r in results
    )
    save(
        OUT / "full_dataset_cot_archive_parity_summary.json",
        {
            "eligible": len(results),
            "counts": dict(counts),
            "by_role": {
                role: dict(
                    Counter(
                        "matched"
                        if r["exact_match"] and r["setting_match"]
                        else "unavailable_or_mismatch"
                        for r in results
                        if r["role"] == role
                    )
                )
                for role in ("A", "B")
            },
            "linkage": "Saved original-horizon judge_logs.model_event matched to archived grader events, then subject mapped from original agents. Subject labels not shown to new judges.",
            "no_calls": True,
        },
    )
    assert len(results) == 2695
    assert counts["mismatch"] == 0
    print(dict(counts))


if __name__ == "__main__":
    main()
