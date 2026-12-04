"""Final mechanical validation replay; raw prior records untouched, no paid repair."""

import json

from bootstrap import CODE, OUT
from common import dumps, save, sha
from evidence import validate
from planning import body_for_slot, slot
from preflight import now


def main():
    path = OUT / "calibration/votes.jsonl"
    rows = [json.loads(x) for x in path.read_text().splitlines()]
    replay = []
    changes = []
    for r in rows:
        _, p = body_for_slot(slot(r["logical"]))
        new = validate(r["parsed_response"], p, r["kind"])
        replay.append(
            {
                "logical": r["logical"],
                "attempt": r["attempt"],
                "fields": new,
                "original_fields": r["fields"],
                "body_sha256": r["body_sha256"],
                "phase": "calibration",
                "finish_reason": r.get("finish_reason"),
            }
        )
        for field, value in new.items():
            old = r["fields"].get(field, {})
            if old.get("valid") != value["valid"] or old.get("errors") != value["errors"]:
                changes.append(
                    {
                        "logical": r["logical"],
                        "attempt": r["attempt"],
                        "field": field,
                        "old_valid": old.get("valid"),
                        "new_valid": value["valid"],
                        "raw_label_unchanged": old.get("raw_label") == value["raw_label"],
                        "old_errors": old.get("errors"),
                        "new_errors": value["errors"],
                    }
                )
    with (OUT / "calibration/final_validation.jsonl").open("w") as f:
        for r in replay:
            f.write(dumps(r) + "\n")
    save(
        OUT / "calibration/final_validation_summary.json",
        {
            "at": now(),
            "raw_votes_sha256": sha(path.read_bytes()),
            "validator_sha256": sha((CODE / "evidence.py").read_bytes()),
            "records": len(replay),
            "changes": changes,
            "paid_calls": 0,
            "scientific_labels_not_rewritten": True,
            "reason": "Enforce mechanically known physical branch; preserve every unrelated valid field. Task-trigger corrected parent independent of physical fine availability per pinned first correction branch.",
        },
    )


if __name__ == "__main__":
    main()
