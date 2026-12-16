"""Replay a MoE hybrid routing dump against slot policies, offline: the share of selected experts that would be resident and the experts
moved per generated token, for the rebalance settings and fill-on-miss values to compare (fill is simulated only; the server flag was removed
2026-12-16 after measuring worse). No model, no GPU.

Make a dump with the patched llama-server (patch 0002): set LLAMA_MOE_HYBRID_DUMP=<file> in the environment of one real run (e.g. a
moe_cache_bench.py run or a normal chat session), then:

usage: python tools/moe_route_sim.py DUMP --slots N [--max-tokens 64] [--swap-every 16,32] [--swap-max 8,32] [--fill 0,4,8,16]
  --slots       experts per layer in the GPU slots (the server logs "llama_moe_hybrid: N of M experts per layer")
  --max-tokens  batches up to this size count as generated tokens (--moe-hybrid-max-tokens)
  lists         every combination is simulated; the table is sorted by hit rate

Record format (llama-moe-hybrid.cpp): int32 kind (0 = hybrid batch, 1 = prompt batch copied to the device), il, n_used, n_tokens, then
n_used*n_tokens int32 ids and, for kind 0, as many float32 router weights (kind 1: n_used = 0, n_tokens = number of ids, no weights).

The policy model follows llama-moe-hybrid.cpp: scores +1 per selection, rebalance every swap_every generated tokens moving at most swap_max
experts over all layers by score gain (candidate >= 2.0, gain >= 1.5, victims from the coldest half of each layer), scores x0.7 after a
rebalance that moved something, 2048 moves after a prompt; fill: the missed experts of the last token by weight take the slot of their
layer's lowest-score expert not used by the last token, if its own score is at least that one's. It is a model: the server's own statistics line is the measurement.
"""
import argparse
import itertools
import struct
import sys
from array import array


def read_dump(path: str):
    """[(kind, il, n_used, n_tokens, ids, weights)]"""
    out = []
    with open(path, "rb") as f:
        data = f.read()
    off = 0
    n = len(data)
    while off + 16 <= n:
        kind, il, n_used, n_tok = struct.unpack_from("<4i", data, off)
        off += 16
        cnt = n_used*n_tok if kind == 0 else n_tok
        if cnt < 0 or off + 4*cnt > n:
            break
        ids = array("i")
        ids.frombytes(data[off:off + 4*cnt])
        off += 4*cnt
        w = None
        if kind == 0:
            if off + 4*cnt > n:
                break
            w = array("f")
            w.frombytes(data[off:off + 4*cnt])
            off += 4*cnt
        out.append((kind, il, n_used, n_tok, ids, w))
    return out


def simulate(recs, n_expert, slots, max_tokens, swap_every, swap_max, fill, swap_prompt=2048, prompt_min=64):
    layers = sorted({r[1] for r in recs})
    score = {il: [0.0]*n_expert for il in layers}
    last = {il: [-1]*n_expert for il in layers}
    slot_of = {il: [-1]*n_expert for il in layers}
    in_slot = {il: list(range(slots)) for il in layers}
    for il in layers:
        for s in range(slots):
            slot_of[il][s] = s
    tick = 0
    since = 0
    prompt_pending = False
    missed = []
    sel = hit = moves = gen_tokens = 0
    prev_il = None

    def apply(mv):
        nonlocal moves
        for il, x, s in mv:
            y = in_slot[il][s]
            slot_of[il][y] = -1
            slot_of[il][x] = s
            in_slot[il][s] = x
        moves += len(mv)

    def rebalance(max_swaps):
        cand = []
        for il in layers:
            sc = score[il]
            order = sorted(range(n_expert), key=lambda x: -sc[x])[:slots]
            victims = sorted(range(slots), key=lambda s: sc[in_slot[il][s]])[:max(1, slots//2)]
            vi = 0
            for x in order:
                if vi >= len(victims):
                    break
                if slot_of[il][x] >= 0:
                    continue
                s = victims[vi]
                if sc[x] < 2.0:
                    break
                gain = sc[x] - sc[in_slot[il][s]]
                if gain < 1.5:
                    break
                cand.append((gain, il, x, s))
                vi += 1
        cand.sort(key=lambda c: -c[0])
        cand = cand[:max(max_swaps, 0)]
        apply([(il, x, s) for _, il, x, s in cand])
        if cand:
            for il in layers:
                score[il] = [v*0.7 for v in score[il]]

    def fill_missed():
        missed.sort(key=lambda m: -m[0])
        mv = []
        for w, il, e in missed:
            if len(mv) >= fill:
                break
            if slot_of[il][e] >= 0 or any(o[0] == il and o[1] == e for o in mv):
                continue
            # victim: the lowest score among the slots this round did not fill and the last batch did not use; admitted only when the
            # missed expert's score is at least the victim's (a one-off miss does not push out a hot expert)
            best = -1
            for s in range(slots):
                if any(o[0] == il and o[2] == s for o in mv) or last[il][in_slot[il][s]] >= tick:
                    continue
                if best < 0 or score[il][in_slot[il][s]] < score[il][in_slot[il][best]]:
                    best = s
            if best >= 0 and score[il][e] >= score[il][in_slot[il][best]]:
                mv.append((il, e, best))
        missed.clear()
        apply(mv)

    def before_compute(n_tokens):
        nonlocal tick, since, prompt_pending, gen_tokens
        if n_tokens > max_tokens:
            prompt_pending = prompt_pending or n_tokens >= prompt_min
            missed.clear()
            return
        tick += 1
        gen_tokens += n_tokens
        if prompt_pending:
            prompt_pending = False
            since = 0
            missed.clear()
            rebalance(swap_prompt)
            return
        if fill > 0:
            fill_missed()
        since += n_tokens
        if since >= swap_every:
            since = 0
            rebalance(swap_max)

    for kind, il, n_used, n_tok, ids, w in recs:
        # a new compute starts when the layer index goes back
        if prev_il is None or il <= prev_il:
            before_compute(n_tok)
        prev_il = il
        gen = kind == 0 and n_tok <= max_tokens
        sc = score[il]
        for i, e in enumerate(ids):
            if e < 0 or e >= n_expert:
                continue
            sc[e] += 1.0
            if not gen:
                continue
            last[il][e] = tick
            sel += 1
            if slot_of[il][e] >= 0:
                hit += 1
            elif fill > 0:
                missed.append((w[i] if w is not None else 0.0, il, e))
    return {"hit": hit/sel if sel else 0.0, "moves_per_token": moves/gen_tokens if gen_tokens else 0.0, "tokens": gen_tokens}


def simulate_follow(recs, n_expert, slots, max_tokens, half_life, max_moves, ratio=2.0, plus=2.0):
    """PolyStrata's follower (engine/src/poly/engine.cpp follow()): recent use decays with a half-life in generated tokens, an expert
    comes in when its recent use is at least ratio x the outgoing one's + plus; checked every generated token, at most max_moves per
    token over all layers (hottest candidates first). Per-layer slots (their global cross-layer budget is not modelled)."""
    layers = sorted({r[1] for r in recs})
    decay = 0.5 ** (1.0 / half_life)
    score = {il: [0.0]*n_expert for il in layers}
    slot_of = {il: [-1]*n_expert for il in layers}
    in_slot = {il: list(range(slots)) for il in layers}
    used_now = {il: set() for il in layers}
    for il in layers:
        for s_ in range(slots):
            slot_of[il][s_] = s_
    sel = hit = moves = gen_tokens = 0
    prev_il = None

    def step():
        nonlocal moves
        cand = []
        for il in layers:
            sc = score[il]
            out = sorted((s_ for s_ in range(slots) if in_slot[il][s_] not in used_now[il]), key=lambda s_: sc[in_slot[il][s_]])
            ins = sorted((e for e in range(n_expert) if slot_of[il][e] < 0), key=lambda e: -sc[e])
            k = 0
            for e in ins[:8]:
                if k >= len(out):
                    break
                s_ = out[k]
                if sc[e] >= ratio*sc[in_slot[il][s_]] + plus:
                    cand.append((sc[e] - sc[in_slot[il][s_]], il, e, s_))
                    k += 1
                else:
                    break
        cand.sort(key=lambda c: -c[0])
        for _, il, e, s_ in cand[:max_moves]:
            y = in_slot[il][s_]
            slot_of[il][y] = -1
            slot_of[il][e] = s_
            in_slot[il][s_] = e
            moves += 1

    for kind, il, n_used, n_tok, ids, w in recs:
        new_compute = prev_il is None or il <= prev_il
        if new_compute and n_tok <= max_tokens:
            if gen_tokens:
                step()
            for l in layers:
                score[l] = [v*decay for v in score[l]]
                used_now[l] = set()
            gen_tokens += n_tok
        prev_il = il
        gen = kind == 0 and n_tok <= max_tokens
        for e in ids:
            if e < 0 or e >= n_expert:
                continue
            score[il][e] += 1.0
            if gen:
                used_now[il].add(e)
                sel += 1
                if slot_of[il][e] >= 0:
                    hit += 1
    return {"hit": hit/sel if sel else 0.0, "moves_per_token": moves/gen_tokens if gen_tokens else 0.0}


def ints(s: str) -> list[int]:
    return [int(x) for x in s.split(",") if x.strip()]


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("dump")
    ap.add_argument("--slots", type=int, required=True)
    ap.add_argument("--experts", type=int, default=0, help="experts per layer (default: the largest id in the dump + 1)")
    ap.add_argument("--max-tokens", type=int, default=64)
    ap.add_argument("--swap-every", default="16,32")
    ap.add_argument("--swap-max", default="8,32")
    ap.add_argument("--fill", default="0,4,8,16")
    ap.add_argument("--follow", default="", help="also simulate PolyStrata's follower: half-life:max_moves pairs, e.g. 128:4,128:8,64:8")
    a = ap.parse_args()
    recs = read_dump(a.dump)
    if not recs:
        print("no records", file=sys.stderr)
        return 1
    n_expert = a.experts or 1 + max(max(r[4]) for r in recs if len(r[4]))
    print(f"{len(recs)} records, {len({r[1] for r in recs})} layers, {n_expert} experts, {a.slots} slots per layer")
    rows = []
    for se, sm, fi in itertools.product(ints(a.swap_every), ints(a.swap_max), ints(a.fill)):
        r = simulate(recs, n_expert, a.slots, a.max_tokens, se, sm, fi)
        rows.append((r["hit"], se, sm, fi, r["moves_per_token"], r["tokens"]))
    rows.sort(reverse=True)
    print(f"{'hit %':>7} {'swap_every':>10} {'swap_max':>8} {'fill':>5} {'moves/token':>11}")
    for hit, se, sm, fi, mpt, _ in rows:
        print(f"{100*hit:7.2f} {se:10d} {sm:8d} {fi:5d} {mpt:11.2f}")
    print(f"generated tokens in the dump: {rows[0][5]}; a move is one expert over PCIe (all its tensors)")
    for pair in [x for x in a.follow.split(",") if x.strip()]:
        hl, mm = pair.split(":")
        r = simulate_follow(recs, n_expert, a.slots, a.max_tokens, float(hl), int(mm))
        print(f"follower half-life {hl:>4} max {mm:>3}/token: hit {100*r['hit']:6.2f}%  moves/token {r['moves_per_token']:.2f}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
