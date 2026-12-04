"""Read-only canonical packet/slot lookup; deterministic body reconstruction."""

import json
import sqlite3

from authorship import attach_sources
from common import SHARED


def packet(episode, kind, lookup=True):
    with sqlite3.connect(SHARED / "packets.sqlite3") as c:
        r = c.execute(
            "SELECT body FROM packets WHERE episode=? AND kind=?", (episode, kind)
        ).fetchone()
    if r is None:
        raise KeyError((episode, kind))
    p = json.loads(r[0])
    return attach_sources(p) if kind == "full" and lookup else p


def entries():
    with sqlite3.connect(SHARED / "packets.sqlite3") as c:
        for episode, kind, h, body in c.execute(
            "SELECT episode,kind,sha,body FROM packets ORDER BY episode,kind"
        ):
            yield {"episode_id": episode, "kind": kind, "sha256": h, "packet": json.loads(body)}
