class IntervalSet:
    def __init__(self):
        self._iv = []
    def add(self, a, b):
        if b < a:
            raise ValueError("end before start")
        if a == b:
            return
        out = []; placed = False
        for s, e in self._iv:
            if e < a:
                out.append((s, e))
            elif b < s:
                if not placed:
                    out.append((a, b)); placed = True
                out.append((s, e))
            else:
                a, b = min(a, s), max(b, e)
        if not placed:
            out.append((a, b))
        self._iv = sorted(out)
    def remove(self, a, b):
        out = []
        for s, e in self._iv:
            if e <= a or b <= s:
                out.append((s, e)); continue
            if s < a: out.append((s, a))
            if b < e: out.append((b, e))
        self._iv = out
    def contains(self, x):
        return any(s <= x < e for s, e in self._iv)
    def total_length(self):
        return sum(e - s for s, e in self._iv)
    def __iter__(self):
        return iter(list(self._iv))
