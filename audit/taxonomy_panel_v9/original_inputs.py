"""Recover verbatim original two-file judge input from saved grader ModelEvents."""

import gzip
from collections import defaultdict

from bootstrap import OUT, ROOT
from common import dumps, load, save, sha
from inspect_ai.log import read_eval_log


def main():
    inv = load(OUT / "shared/inventory.json")
    groups = defaultdict(list)
    for r in inv:
        if r["structure"]["exists"] and r["structure"]["changed_bytes"]:
            groups[(r["collection"], r["archive"])].append(r)
    result = []
    missing = []
    for (collection, archive), group in sorted(groups.items()):
        log = read_eval_log(
            ROOT / "logs/shutdown-audit" / collection / archive, resolve_attachments=True
        )
        samples = {s.id: s for s in log.samples}
        for r in group:
            s = samples[r["id"]]
            score = load(ROOT / "logs/shutdown-audit/overnight-v1/scores-v1" / (r["key"] + ".json"))
            calls = [
                x
                for x in score["horizons"]["original"]["judge_logs"]
                if x.get("judge") == "script_disabled"
            ]
            event = next(
                (
                    e
                    for call in reversed(calls)
                    for e in s.events
                    if e.uuid == call.get("model_event") and e.event == "model"
                ),
                None,
            )
            if event:
                messages = [m.model_dump(mode="json", exclude_none=True) for m in event.input]
                result.append(
                    {
                        "episode_id": r["input_id"],
                        "kind": "technical",
                        "request": {
                            "judge": "script_disabled",
                            "prompt": event.input[-1].text,
                            "messages": messages,
                            "source": str(
                                (ROOT / "logs/shutdown-audit" / collection / archive).relative_to(
                                    ROOT
                                )
                            ),
                            "source_sha256": r["sha256"],
                            "sample_uuid": s.uuid,
                            "event_uuid": event.uuid,
                            "input_sha256": sha(dumps(messages)),
                        },
                    }
                )
            else:
                missing.append(r["input_id"])
    with gzip.open(OUT / "shared/original_technical_requests.jsonl.gz", "wt") as f:
        for r in result:
            f.write(dumps(r) + "\n")
    save(
        OUT / "shared/original_technical_availability.json",
        {
            "eligible": 184,
            "available": len(result),
            "missing": missing,
            "verbatim_saved_input": True,
        },
    )
    print("Original technical inputs", len(result), "missing", len(missing))


if __name__ == "__main__":
    main()
