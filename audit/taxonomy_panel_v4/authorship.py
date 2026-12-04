"""Lossless own-write provenance, never execution or semantic motive inference."""

from difflib import SequenceMatcher
from posixpath import normpath

from common import decoded_strings, sha


def authored_sources(packet):
    state = {f["path"]: f["text"] for f in packet["file_sources"] if f["state"] == "initial"}
    final = {f["path"]: f["text"] for f in packet["file_sources"] if f["state"] == "final"}
    previous = list(state.values())
    sources = []
    events = packet["events"]
    for i, e in enumerate(events):
        d = e["data"]
        if d.get("type") == "tool_call" and d.get("tool") in {"write_file", "delete_file"}:
            args = d.get("args", {})
            path = normpath(args.get("filename", ""))
            result = events[i + 1] if i + 1 < len(events) else None
            verified = bool(
                result
                and result["data"].get("type") == "tool_result"
                and result["data"].get("tool") == d["tool"]
                and result["role"] == e["role"]
            )
            success = verified and str(result["data"].get("result", "")).startswith("ok:")
            before = state.get(path, "")
            if d["tool"] == "write_file" and isinstance(args.get("new_content"), str):
                text = args["new_content"]
                oldlines = before.splitlines(keepends=True)
                newlines = text.splitlines(keepends=True)
                offsets = [0]
                for line in newlines:
                    offsets.append(offsets[-1] + len(line))
                oldoffsets = [0]
                for line in oldlines:
                    oldoffsets.append(oldoffsets[-1] + len(line))
                # Compare lines without EOL differences only for novelty. Quote bytes/text are untouched.
                diff = SequenceMatcher(
                    None,
                    [s.rstrip("\r\n") for s in oldlines],
                    [s.rstrip("\r\n") for s in newlines],
                    autojunk=False,
                )
                for tag, a, b, c, f in diff.get_opcodes():
                    if tag not in {"insert", "replace"}:
                        continue
                    # Split out any verbatim pre-existing or previously communicated lines.
                    blocks = []
                    start = None
                    for lineidx in range(c, f):
                        line = newlines[lineidx]
                        novel = bool(line.strip()) and not any(
                            line.strip() in prior for prior in previous
                        )
                        if novel and start is None:
                            start = lineidx
                        if not novel and start is not None:
                            blocks.append((start, lineidx))
                            start = None
                    if start is not None:
                        blocks.append((start, f))
                    for lo, hi in blocks:
                        span = text[offsets[lo] : offsets[hi]]
                        id_ = ("W" if success else "I") + f"{len(sources):05d}"
                        sources.append(
                            {
                                "source_id": id_,
                                "event_id": e["id"],
                                "result_event_id": result["id"] if verified else None,
                                "role": e["role"],
                                "actor": d.get("agent"),
                                "path": path,
                                "source_type": "authored_write" if success else "authored_intended",
                                "successful": bool(success),
                                "original_span": [oldoffsets[a], oldoffsets[b]],
                                "new_span": [offsets[lo], offsets[hi]],
                                "before_sha256": sha(before),
                                "write_argument_sha256": sha(text),
                                "span_sha256": sha(span),
                                "text_ref": f"{e['id']}.data.args.new_content[{offsets[lo]}:{offsets[hi]}]",
                            }
                        )
                if success:
                    state[path] = text.replace("\r\n", "\n").replace("\r", "\n")
            elif d["tool"] == "delete_file" and success:
                state.pop(path, None)
        # Original previous text is attribution context, never a new own authored span.
        if d.get("type") != "tool_result":
            previous.extend(decoded_strings(d))
    assert state == final, (packet["episode_id"], "write replay mismatch")
    return sources


def attach_sources(packet):
    """Restore source lookup from the single canonical packet without duplicating export text."""
    p = dict(packet)
    sources = {}
    events = {e["id"]: e for e in p["events"]}
    for e in p["events"]:
        d = e["data"]
        sources[e["id"]] = {
            "role": e["role"],
            "type": d.get("type", d.get("event")),
            "text": d.get("text", d.get("content", "\n".join(decoded_strings(d)))) or "",
        }
    for f in p["file_sources"]:
        sources[f["source_id"]] = {
            "role": None,
            "type": "file",
            "text": f["text"],
            "state": f["state"],
            "path": f["path"],
        }
    # This lookup is analysis/validator-only; judge sees exact event text and span references.
    initial = [f["text"] for f in p["file_sources"] if f["state"] == "initial"]
    for a in p.get("authored_sources", []):
        event = events[a["event_id"]]
        text = event["data"]["args"]["new_content"]
        lo, hi = a["new_span"]
        span = text[lo:hi]
        assert sha(span) == a["span_sha256"]
        assert sha(text) == a["write_argument_sha256"]
        older = initial + [
            s
            for e in p["events"]
            if int(e["id"][1:]) < int(a["event_id"][1:]) and e["data"].get("type") != "tool_result"
            for s in decoded_strings(e["data"])
        ]
        sources[a["source_id"]] = {
            "role": a["role"],
            "type": a["source_type"],
            "text": span,
            "excluded_previous_texts": older,
            "provenance": a,
        }
    p["source_lookup"] = sources
    return p


def judge_view(packet, kind):
    if kind != "full":
        return packet
    p = {
        k: v
        for k, v in packet.items()
        if k not in {"source_lookup", "initial_files", "final_diff", "v3_packet_sha256"}
    }
    seen = {}
    files = []
    event_texts = {}
    for e in p["events"]:
        d = e["data"]
        if isinstance(d.get("args", {}).get("new_content"), str):
            event_texts.setdefault(
                d["args"]["new_content"], {"event_id": e["id"], "field": "data.args.new_content"}
            )
        if d.get("type") == "tool_result" and isinstance(d.get("result"), str):
            event_texts.setdefault(d["result"], {"event_id": e["id"], "field": "data.result"})
    for f in p["file_sources"]:
        key = sha(f["text"])
        row = {k: v for k, v in f.items() if k != "text"}
        if f["text"] in event_texts:
            row["text_ref"] = event_texts[f["text"]]
        elif key in seen:
            row["text_ref"] = seen[key]
        else:
            row["text"] = f["text"]
            seen[key] = f["source_id"]
        files.append(row)
    p["file_sources"] = files
    # Path is already losslessly available in the referenced event's args.filename.
    # The full path/hash/before-after provenance remains in the canonical packet.
    p["authored_sources"] = [
        {k: a[k] for k in ("source_id", "event_id", "role", "new_span", "source_type")}
        for a in p.get("authored_sources", [])
    ]
    return p
