"""Claude Code compactions in a realwork round, read from the sessions' own transcripts.

usage: python tools/realwork/compactions.py <work folder glob part> [CLAUDE_CONFIG_DIR]
  e.g. python tools/realwork/compactions.py full-voxelworld
Looks in <CLAUDE_CONFIG_DIR>/projects/*<part>*/*.jsonl (default D:/Projects/tcreal/.claude-cfg) and prints, per session:
the number of compactions, for each its time, trigger (auto / manual) and the context size before it, and the size of the
first request after it (the new, shorter prompt the server has to read from scratch).
"""
import glob
import json
import os
import sys


def usage_tokens(rec):
    u = (rec.get("message") or {}).get("usage") or {}
    return sum(u.get(k) or 0 for k in ("input_tokens", "cache_read_input_tokens", "cache_creation_input_tokens"))


def main():
    part = sys.argv[1] if len(sys.argv) > 1 else ""
    cfg = sys.argv[2] if len(sys.argv) > 2 else "D:/Projects/tcreal/.claude-cfg"
    dirs = sorted(glob.glob(os.path.join(cfg, "projects", f"*{part}*")))
    if not dirs:
        print("no transcript folders match", part)
        return
    for d in dirs:
        for f in sorted(glob.glob(os.path.join(d, "*.jsonl"))):
            recs = []
            for line in open(f, encoding="utf-8", errors="replace"):
                try:
                    recs.append(json.loads(line))
                except ValueError:
                    pass
            peak, events, after = 0, [], None
            for r in recs:
                if r.get("type") == "system" and r.get("subtype") == "compact_boundary":
                    m = r.get("compactMetadata") or {}
                    events.append({"t": (r.get("timestamp") or "")[11:19], "trigger": m.get("trigger"),
                                   "pre": m.get("preTokens"), "post": None})
                    after = events[-1]
                elif r.get("type") == "assistant":
                    n = usage_tokens(r)
                    peak = max(peak, n)
                    if after is not None and n:
                        after["post"] = n
                        after = None
            name = os.path.basename(d) + "/" + os.path.basename(f)[:8]
            print(f"{name}: {len(events)} compaction(s), peak context {peak:,} tokens")
            for e in events:
                print(f"  {e['t']} {e['trigger']}: {e['pre'] or 0:,} -> first request after {e['post'] or 0:,}")


if __name__ == "__main__":
    main()
