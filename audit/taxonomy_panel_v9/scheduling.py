"""Nonblocking route admission: slow full requests never occupy waiting worker threads."""

from collections import Counter

GLOBAL_WORKERS = 100
PER_JUDGE = {1: 20, 2: 20, 3: 20, 4: 48, 5: 20}
MISTRAL_FULL_LIMIT = 32


def admissible(row, active, caps=None):
    caps = caps or {
        "global": GLOBAL_WORKERS,
        "judges": {str(j): n for j, n in PER_JUDGE.items()},
        "mistral_full": MISTRAL_FULL_LIMIT,
    }
    judges = Counter(r["judge"] for r in active)
    full = sum(r["judge"] == 4 and r["kind"] == "full" for r in active)
    return (
        len(active) < caps["global"]
        and judges[row["judge"]] < caps["judges"][str(row["judge"])]
        and not (row["judge"] == 4 and row["kind"] == "full" and full >= caps["mistral_full"])
    )


def next_index(queue, active, paused, held_micro, prior_micro, ceiling=5_000_000, caps=None):
    seen = set()
    heads = []
    for i, r in enumerate(queue):
        route = (r["judge"], r["kind"])
        if route not in seen:
            heads.append((i, r))
            seen.add(route)
    reliable_ready = any(
        r["judge"] != 4 and str(r["judge"]) + "::" + r["kind"] not in paused for _, r in heads
    )
    mistral_ready = any(
        r["judge"] == 4 and str(r["judge"]) + "::" + r["kind"] not in paused for _, r in heads
    )
    class_used = {
        False: sum(r["reserved"] for r in active if r["judge"] != 4),
        True: sum(r["reserved"] for r in active if r["judge"] == 4),
    }
    by_kind = Counter((r["judge"], r["kind"]) for r in active)
    heads.sort(
        key=lambda pair: (
            pair[1]["judge"] == 4,
            by_kind[(pair[1]["judge"], pair[1]["kind"])]
            / (2 if pair[1]["judge"] == 4 and pair[1]["kind"] == "full" else 1),
            pair[0],
        )
    )
    seen = set()
    for i, r in heads:
        group = r["judge"] == 4
        class_cap = (
            2_000_000
            if group and reliable_ready
            else 3_000_000
            if not group and mistral_ready
            else ceiling
        )
        if class_used[group] + r["reserved"] > class_cap:
            continue
        route = (r["judge"], r["kind"])
        if route in seen:
            continue
        seen.add(route)
        if (
            admissible(r, active, caps)
            and str(r["judge"]) + "::" + r["kind"] not in paused
            and held_micro + r["reserved"] <= ceiling
        ):
            return i
    return None


def unreserved_ceiling(rows, state_for):
    """Include submitted workers and bounded retries not yet in the durable reservation sum."""
    amount = 0
    for row in rows:
        states = state_for(row["logical"])
        if any(s[1] in {"complete", "refused", "ambiguous"} or s[2] is None for s in states):
            continue
        if len(states) < 2:
            amount += row["reserved"]
    return amount
