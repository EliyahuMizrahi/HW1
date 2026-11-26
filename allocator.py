#!/usr/bin/env python3
import argparse

POLICIES = {"first": "first-fit", "best": "best-fit", "worst": "worst-fit"}


class AllocError(Exception):
    pass


class Allocator:
    """Heap allocator over a simulated pool. Only metadata is tracked, no real bytes.

    blocks is one list sorted by start address, every entry is [start, size, name].
    name is None for a hole. Blocks cover the whole pool with no gaps or overlaps.
    """

    def __init__(self, size=1000, policy="first"):
        self.size = size
        self.blocks = [[0, size, None]]   # starts as one big hole
        self.freed = set()                
        self.set_policy(policy)

    def set_policy(self, policy):
        if policy not in POLICIES:
            raise AllocError(f"unknown policy '{policy}' (use first, best or worst)")
        self.policy = policy
        return POLICIES[policy]

    def _find(self, name):
        for i, b in enumerate(self.blocks):
            if b[2] == name:
                return i
        return None

    def _pick_hole(self, size):
        best = None
        for i, (start, hsize, name) in enumerate(self.blocks):
            if name is not None or hsize < size:
                continue
            if self.policy == "first":
                return i
            if best is None:
                best = i
            elif self.policy == "best" and hsize < self.blocks[best][1]:
                best = i
            elif self.policy == "worst" and hsize > self.blocks[best][1]:
                best = i
        return best

    def alloc(self, name, size):
        """Returns the start address. Raises AllocError and changes nothing on failure."""
        if size <= 0:
            raise AllocError(f"size must be positive (got {size})")
        if self._find(name) is not None:
            raise AllocError(f"name '{name}' is already allocated")
        i = self._pick_hole(size)
        if i is None:
            st = self.stats()
            raise AllocError(f"out of memory: no hole of {size} bytes "
                             f"(free {st['free']}, largest hole {st['largest']})")
        start, hsize, _ = self.blocks[i]
        if hsize == size:                      # exact fit: the hole just becomes the block
            self.blocks[i][2] = name
        else:                                 
            self.blocks[i] = [start + size, hsize - size, None]
            self.blocks.insert(i, [start, size, name])
        self.freed.discard(name)
        return start

    def free(self, name):
        """Returns (start, size) of the resulting hole after coalescing."""
        i = self._find(name)
        if i is None:
            if name in self.freed:
                raise AllocError(f"double free: '{name}' was already freed")
            raise AllocError(f"unknown name '{name}'")
        self.blocks[i][2] = None
        self.freed.add(name)
        
        if i + 1 < len(self.blocks) and self.blocks[i + 1][2] is None:
            self.blocks[i][1] += self.blocks[i + 1][1]
            del self.blocks[i + 1]
        if i > 0 and self.blocks[i - 1][2] is None:
            self.blocks[i - 1][1] += self.blocks[i][1]
            del self.blocks[i]
            i -= 1
        return self.blocks[i][0], self.blocks[i][1]

    def holes(self):
        return [(s, sz) for s, sz, n in self.blocks if n is None]

    def stats(self):
        holes = self.holes()
        free = sum(sz for _, sz in holes)
        largest = max((sz for _, sz in holes), default=0)
       
        frag = (1 - largest / free) * 100 if free else 0.0
        return {"pool": self.size, "used": self.size - free, "free": free,
                "holes": len(holes), "largest": largest, "frag": frag, "free_list": holes}

    def check(self):
        """Invariant: blocks are contiguous from 0 to size, no overlaps, no zero-size
        blocks, no two holes next to each other, and used + free = pool size."""
        pos = 0
        for i, (start, size, name) in enumerate(self.blocks):
            assert start == pos and size > 0, f"bad block {self.blocks[i]}"
            if i > 0:
                assert not (name is None and self.blocks[i - 1][2] is None), "uncoalesced holes"
            pos += size
        assert pos == self.size
        st = self.stats()
        assert st["used"] + st["free"] == self.size



def rng(start, size):
    return f"[{start}-{start + size})"


def fmt_stats(st):
    fl = " ".join(rng(s, sz) for s, sz in st["free_list"]) or "(none)"
    return (f"pool {st['pool']}   used {st['used']}   free {st['free']}   holes {st['holes']}\n"
            f"largest hole {st['largest']}   fragmentation {st['frag']:.1f}%\n"
            f"free list: {fl}")


def fmt_map(a):
    lines = []
    for start, size, name in a.blocks:
        lines.append(f"  {rng(start, size):<14} {size:>6}  {name if name else '(free)'}")
    return "\n".join(lines)


HELP = """commands:
  alloc <name> <size>     allocate a block
  free <name>             free a block
  policy first|best|worst switch placement policy
  stats                   used / free / holes / largest hole / fragmentation
  map                     print every block
  quit"""


def run_command(a, line):
    """Runs one command line and returns the text to print."""
    parts = line.split()
    if not parts:
        return ""
    cmd, args = parts[0].lower(), parts[1:]
    try:
        if cmd == "alloc" and len(args) == 2:
            try:
                size = int(args[1])
            except ValueError:
                raise AllocError(f"size must be an integer (got '{args[1]}')")
            start = a.alloc(args[0], size)
            return f"{args[0]}: {size} bytes at {rng(start, size)}"
        if cmd == "free" and len(args) == 1:
            start, size = a.free(args[0])
            return f"{args[0]} freed (hole {rng(start, size)} {size} bytes)"
        if cmd == "policy" and len(args) == 1:
            return f"policy: {a.set_policy(args[0].lower())}"
        if cmd == "stats" and not args:
            return fmt_stats(a.stats())
        if cmd == "map" and not args:
            return fmt_map(a)
        if cmd == "help":
            return HELP
        return f"error: bad command '{line.strip()}' (type help)"
    except AllocError as e:
        return f"error: {e}"


def repl(a):
    print(f"pool {a.size} bytes, policy {POLICIES[a.policy]}. type help for commands")
    while True:
        try:
            line = input("alloc> ")
        except (EOFError, KeyboardInterrupt):
            print()
            break
        if line.strip().lower() in ("quit", "exit"):
            break
        out = run_command(a, line)
        if out:
            print(out)



TRACE = ["alloc A 200", "alloc B 300", "alloc C 150", "alloc D 100",
         "free B", "free D", "alloc E 280", "alloc F 100", "alloc G 260"]

# from the lecture slide: where E and F land, holes at the end. G fails for all three
EXPECTED = {"first": (200, 650, [(480, 20), (750, 250)]),
            "best":  (200, 650, [(480, 20), (750, 250)]),
            "worst": (650, 200, [(300, 200), (930, 70)])}


def run_tests():
    for pol in ("first", "best", "worst"):
        print(f"=== 9-step trace, {POLICIES[pol]} ===")
        a = Allocator(1000, pol)
        for line in TRACE:
            print(f"alloc> {line}\n{run_command(a, line)}")
            a.check()
        print(fmt_stats(a.stats()))
        e, f, holes = EXPECTED[pol]
        assert a.blocks[a._find("E")][0] == e and a.blocks[a._find("F")][0] == f
        assert a.holes() == holes and a._find("G") is None
        print("matches lecture slide\n")

    print("=== slide 36 example ===")
    a = Allocator()
    for line in ["policy first", "alloc A 200", "alloc B 300", "alloc C 150", "free B", "stats"]:
        print(f"alloc> {line}\n{run_command(a, line)}")
    st = a.stats()
    assert (st["used"], st["free"], st["holes"], st["largest"]) == (350, 650, 2, 350)
    assert round(st["frag"], 1) == 46.2
    print()

    print("=== edge cases ===")
    a = Allocator()
    a.alloc("A", 300); a.alloc("B", 200); a.alloc("C", 500)   
    assert a.holes() == []
    a.free("B")
    a.alloc("X", 200)                                       
    assert a.holes() == [] and len(a.blocks) == 3
    print("exact fit: hole disappears                 ok")
    a.free("A"); a.free("C"); a.free("X")                    
    assert a.blocks == [[0, 1000, None]]
    print("coalesce both sides / free all -> one hole  ok")
    a.alloc("A", 100)
    before = [b[:] for b in a.blocks]
    for line, want in [("alloc Z 5000", "out of memory"), ("alloc A 10", "already allocated"),
                       ("free nope", "unknown name"), ("free X", "double free"),
                       ("alloc Q 0", "positive"), ("alloc Q -5", "positive"),
                       ("alloc Q abc", "integer"), ("policy next", "unknown policy")]:
        out = run_command(a, line)
        assert want in out and a.blocks == before, (line, out)
        a.check()
        print(f"{line:<14} -> {out}")
    print("pool unchanged after every error            ok")
    print("\nall tests passed")


def main():
    p = argparse.ArgumentParser(description="HW5 memory allocator simulator")
    p.add_argument("--size", type=int, default=1000, help="pool size in bytes (default 1000)")
    p.add_argument("--policy", choices=POLICIES, default="first")
    p.add_argument("--test", action="store_true", help="replay the lecture trace + edge cases")
    args = p.parse_args()
    if args.size <= 0:
        p.error("--size must be positive")
    if args.test:
        run_tests()
    else:
        repl(Allocator(args.size, args.policy))


if __name__ == "__main__":
    main()
