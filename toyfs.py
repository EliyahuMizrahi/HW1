#!/usr/bin/env python3
import argparse
import os
import struct
import tempfile

BLOCK_SIZE = 256
NUM_BLOCKS = 256
NUM_INODES = 64
INODE_SIZE = 64
NDIRECT = 10
PTRS_PER_BLOCK = BLOCK_SIZE // 4
DIRENT_SIZE = 32
NAME_MAX = 28
ENTRIES_PER_BLOCK = BLOCK_SIZE // DIRENT_SIZE
INODES_PER_BLOCK = BLOCK_SIZE // INODE_SIZE

INODE_BITMAP = 1
DATA_BITMAP = 2
INODE_TABLE = 3
DATA_START = INODE_TABLE + NUM_INODES // INODES_PER_BLOCK
DATA_BLOCKS = NUM_BLOCKS - DATA_START
MAX_FILE_SIZE = (NDIRECT + PTRS_PER_BLOCK) * BLOCK_SIZE

MAGIC = 0x53465954
SUPER_FMT = "<9I"
SUPER_VALUES = (MAGIC, BLOCK_SIZE, NUM_BLOCKS, NUM_INODES, INODE_SIZE,
                INODE_BITMAP, DATA_BITMAP, INODE_TABLE, DATA_START)
INODE_FMT = "<BI10II"
DIRENT_FMT = "<28sI"
PTRS_FMT = f"<{PTRS_PER_BLOCK}I"

FREE, FILE, DIR = 0, 1, 2
ROOT = 0
IMAGE = "disk.img"


class FSError(Exception):
    pass


def blocks_for(size):
    return -(-size // BLOCK_SIZE)


class ToyFS:
    def __init__(self, image_path=None):
        self.disk = bytearray(NUM_BLOCKS * BLOCK_SIZE)
        if image_path and os.path.exists(image_path):
            self.load(image_path)
        else:
            self.mkfs()

    def _off(self, block, pos=0):
        return block * BLOCK_SIZE + pos

    def _get_bit(self, bitmap, i):
        return (self.disk[self._off(bitmap, i // 8)] >> (i % 8)) & 1

    def _set_bit(self, bitmap, i, value):
        o = self._off(bitmap, i // 8)
        if value:
            self.disk[o] |= 1 << (i % 8)
        else:
            self.disk[o] &= ~(1 << (i % 8)) & 0xFF

    def _inode_off(self, n):
        return self._off(INODE_TABLE + n // INODES_PER_BLOCK, (n % INODES_PER_BLOCK) * INODE_SIZE)

    def _read_inode(self, n):
        t, size, *ptrs = struct.unpack_from(INODE_FMT, self.disk, self._inode_off(n))
        return t, size, ptrs[:NDIRECT], ptrs[NDIRECT]

    def _write_inode(self, n, t, size, direct, indirect):
        o = self._inode_off(n)
        self.disk[o:o + INODE_SIZE] = bytes(INODE_SIZE)
        struct.pack_into(INODE_FMT, self.disk, o, t, size, *direct, indirect)

    def _free_inodes(self):
        return sum(1 for i in range(NUM_INODES) if not self._get_bit(INODE_BITMAP, i))

    def _free_blocks(self):
        return sum(1 for b in range(DATA_START, NUM_BLOCKS) if not self._get_bit(DATA_BITMAP, b))

    def _alloc_inode(self):
        for i in range(NUM_INODES):
            if not self._get_bit(INODE_BITMAP, i):
                self._set_bit(INODE_BITMAP, i, 1)
                return i
        raise FSError("no free inodes")

    def _alloc_block(self):
        for b in range(DATA_START, NUM_BLOCKS):
            if not self._get_bit(DATA_BITMAP, b):
                self._set_bit(DATA_BITMAP, b, 1)
                o = self._off(b)
                self.disk[o:o + BLOCK_SIZE] = bytes(BLOCK_SIZE)
                return b
        raise FSError("disk full")

    def _file_blocks(self, n):
        """Returns (data blocks in order, pointer block or 0)."""
        t, size, direct, indirect = self._read_inode(n)
        if t == DIR:
            return [b for b in direct if b], 0
        count = blocks_for(size)
        data = direct[:min(count, NDIRECT)]
        if count > NDIRECT:
            data += list(struct.unpack_from(PTRS_FMT, self.disk, self._off(indirect)))[:count - NDIRECT]
        return data, indirect

    def _release_blocks(self, n):
        data, ptr = self._file_blocks(n)
        for b in data + ([ptr] if ptr else []):
            self._set_bit(DATA_BITMAP, b, 0)

    def _slots(self, d):
        for b in self._file_blocks(d)[0]:
            for s in range(ENTRIES_PER_BLOCK):
                o = self._off(b, s * DIRENT_SIZE)
                raw, ino = struct.unpack_from(DIRENT_FMT, self.disk, o)
                yield o, (raw.rstrip(b"\0").decode() if any(raw) else None), ino

    def _entries(self, d):
        return [(name, ino) for _, name, ino in self._slots(d) if name is not None]

    def _find_entry(self, d, name):
        for o, nm, ino in self._slots(d):
            if nm == name:
                return o, ino
        return None

    def _entry_cost(self, d):
        if any(nm is None for _, nm, _ in self._slots(d)):
            return 0
        if 0 not in self._read_inode(d)[2]:
            raise FSError("directory full")
        return 1

    def _add_entry(self, d, name, ino):
        free = next((o for o, nm, _ in self._slots(d) if nm is None), None)
        if free is None:
            t, size, direct, indirect = self._read_inode(d)
            i = direct.index(0)
            direct[i] = self._alloc_block()
            self._write_inode(d, t, size, direct, indirect)
            free = self._off(direct[i])
        struct.pack_into(DIRENT_FMT, self.disk, free, name.encode(), ino)

    def _split(self, path):
        if not path.startswith("/"):
            raise FSError(f"path must be absolute: {path}")
        parts = [p for p in path.split("/") if p]
        for p in parts:
            if len(p.encode()) > NAME_MAX:
                raise FSError(f"name too long (max {NAME_MAX} bytes): {p}")
        return parts

    def _walk(self, parts):
        cur = ROOT
        for i, name in enumerate(parts):
            if self._read_inode(cur)[0] != DIR:
                raise FSError(f"not a directory: /{'/'.join(parts[:i])}")
            found = self._find_entry(cur, name)
            if found is None:
                raise FSError(f"not found: /{'/'.join(parts[:i + 1])}")
            cur = found[1]
        return cur

    def _resolve(self, path):
        return self._walk(self._split(path))

    def _resolve_parent(self, path, root_error):
        parts = self._split(path)
        if not parts:
            raise FSError(root_error)
        parent = self._walk(parts[:-1])
        if self._read_inode(parent)[0] != DIR:
            raise FSError(f"not a directory: /{'/'.join(parts[:-1])}")
        return parent, parts[-1]

    def mkfs(self):
        self.disk[:] = bytes(len(self.disk))
        struct.pack_into(SUPER_FMT, self.disk, 0, *SUPER_VALUES)
        for b in range(DATA_START):                         # metadata is never handed out as data
            self._set_bit(DATA_BITMAP, b, 1)
        root = self._alloc_inode()
        self._write_inode(root, DIR, 0, [self._alloc_block()] + [0] * (NDIRECT - 1), 0)

    def mkdir(self, path):
        parent, name = self._resolve_parent(path, "exists: /")
        if self._find_entry(parent, name) is not None:
            raise FSError(f"exists: {path}")
        if self._free_inodes() == 0:
            raise FSError("no free inodes")
        if self._free_blocks() < 1 + self._entry_cost(parent):
            raise FSError("disk full")
        ino = self._alloc_inode()
        self._write_inode(ino, DIR, 0, [self._alloc_block()] + [0] * (NDIRECT - 1), 0)
        self._add_entry(parent, name, ino)

    def write(self, path, data):
        """Creates the file or replaces its contents."""
        if isinstance(data, str):
            data = data.encode()
        parent, name = self._resolve_parent(path, "is a directory: /")
        if len(data) > MAX_FILE_SIZE:
            raise FSError(f"file too large ({len(data)} bytes, max {MAX_FILE_SIZE})")
        found = self._find_entry(parent, name)
        n = blocks_for(len(data))
        need = n + (1 if n > NDIRECT else 0)
        reclaim = 0
        if found is None:
            if self._free_inodes() == 0:
                raise FSError("no free inodes")
            need += self._entry_cost(parent)
        else:
            if self._read_inode(found[1])[0] == DIR:
                raise FSError(f"is a directory: {path}")
            old, ptr = self._file_blocks(found[1])
            reclaim = len(old) + (1 if ptr else 0)
        if self._free_blocks() + reclaim < need:
            raise FSError("disk full")

        if found is None:
            ino = self._alloc_inode()
        else:
            ino = found[1]
            self._release_blocks(ino)                       # free old blocks
        blocks = []
        for i in range(n):
            b = self._alloc_block()
            chunk = data[i * BLOCK_SIZE:(i + 1) * BLOCK_SIZE]
            self.disk[self._off(b):self._off(b) + len(chunk)] = chunk
            blocks.append(b)
        indirect = 0
        if n > NDIRECT:
            indirect = self._alloc_block()
            ptrs = blocks[NDIRECT:] + [0] * (PTRS_PER_BLOCK - (n - NDIRECT))
            struct.pack_into(PTRS_FMT, self.disk, self._off(indirect), *ptrs)
        direct = blocks[:NDIRECT] + [0] * (NDIRECT - min(n, NDIRECT))
        self._write_inode(ino, FILE, len(data), direct, indirect)
        if found is None:
            self._add_entry(parent, name, ino)

    def read(self, path):
        ino = self._resolve(path)
        t, size, _, _ = self._read_inode(ino)
        if t == DIR:
            raise FSError(f"is a directory: {path}")
        data = b"".join(self.disk[self._off(b):self._off(b) + BLOCK_SIZE] for b in self._file_blocks(ino)[0])
        return bytes(data[:size])

    def rm(self, path):
        parent, name = self._resolve_parent(path, "cannot remove /")
        found = self._find_entry(parent, name)
        if found is None:
            raise FSError(f"not found: {path}")
        o, ino = found
        if self._read_inode(ino)[0] == DIR and self._entries(ino):
            raise FSError(f"directory not empty: {path}")
        self._release_blocks(ino)
        self._set_bit(INODE_BITMAP, ino, 0)
        self._write_inode(ino, FREE, 0, [0] * NDIRECT, 0)
        self.disk[o:o + DIRENT_SIZE] = bytes(DIRENT_SIZE)

    def ls(self, path):
        ino = self._resolve(path)
        if self._read_inode(ino)[0] != DIR:
            raise FSError(f"not a directory: {path}")
        out = []
        for name, child in self._entries(ino):
            t, size, _, _ = self._read_inode(child)
            out.append((name, size, t == DIR))
        return out

    def stat(self, path):
        ino = self._resolve(path)
        t, size, _, _ = self._read_inode(ino)
        data, ptr = self._file_blocks(ino)
        return {"inode": ino, "type": "dir" if t == DIR else "file", "size": size,
                "blocks": data, "pointer": ptr or None}

    def fsstat(self):
        used = [i for i in range(NUM_INODES) if self._get_bit(INODE_BITMAP, i)]
        types = [self._read_inode(i)[0] for i in used]
        free_blocks = self._free_blocks()
        return {"inodes_used": len(used), "inodes_free": NUM_INODES - len(used),
                "blocks_used": DATA_BLOCKS - free_blocks, "blocks_free": free_blocks,
                "files": types.count(FILE), "dirs": types.count(DIR)}

    def save(self, image_path):
        with open(image_path, "wb") as f:
            f.write(self.disk)

    def load(self, image_path):
        with open(image_path, "rb") as f:
            data = f.read()
        if len(data) != len(self.disk) or struct.unpack_from(SUPER_FMT, data, 0) != SUPER_VALUES:
            raise FSError(f"corrupt image: {image_path}")
        self.disk[:] = data

    def check(self):
        """Blocks reachable from the used inodes must match the data bitmap exactly."""
        reachable = set(range(DATA_START))
        for i in range(NUM_INODES):
            if not self._get_bit(INODE_BITMAP, i):
                continue
            data, ptr = self._file_blocks(i)
            for b in data + ([ptr] if ptr else []):
                if b in reachable:
                    raise FSError(f"block {b} used twice")
                reachable.add(b)
        marked = {b for b in range(NUM_BLOCKS) if self._get_bit(DATA_BITMAP, b)}
        if marked != reachable:
            raise FSError(f"bitmap mismatch: leaked {sorted(marked - reachable)}, "
                          f"unmarked {sorted(reachable - marked)}")


HELP = """commands (all paths absolute):
  mkdir /path        ls /path         write /path text   cat /path
  rm /path           stat /path       fsstat             save
  load               help             quit"""


def fmt_fsstat(s):
    return (f"inodes {s['inodes_used']}/{NUM_INODES} used   "
            f"data blocks {s['blocks_used']}/{DATA_BLOCKS} used   "
            f"files {s['files']}  dirs {s['dirs']}")


def fmt_stat(s):
    out = f"inode {s['inode']}  {s['type']}  size {s['size']}  "
    if s["pointer"]:
        n = len(s["blocks"])
        return out + f"blocks {n + 1} ({n} data + 1 pointer)"
    return out + f"blocks {s['blocks']}"


def run_command(fs, line):
    parts = line.split(maxsplit=2)
    if not parts:
        return ""
    cmd, args = parts[0].lower(), parts[1:]
    try:
        if cmd == "help":
            return HELP
        if cmd == "fsstat":
            return fmt_fsstat(fs.fsstat())
        if cmd == "save":
            fs.save(IMAGE)
            return f"saved to {IMAGE}"
        if cmd == "load":
            fs.load(IMAGE)
            return f"loaded {IMAGE}"
        if cmd in ("mkdir", "ls", "cat", "rm", "stat", "write") and args:
            path = args[0]
            if cmd == "write":
                fs.write(path, args[1] if len(args) > 1 else "")
            elif cmd == "mkdir":
                fs.mkdir(path)
            elif cmd == "rm":
                fs.rm(path)
            elif cmd == "cat":
                return fs.read(path).decode(errors="replace")
            elif cmd == "stat":
                return fmt_stat(fs.stat(path))
            else:
                return "\n".join(f"{name + '/' if d else name:<12}{size}" for name, size, d in fs.ls(path))
            return ""
        return f"error: bad command '{line.strip()}' (type help)"
    except (FSError, OSError) as e:
        return f"error: {e}"


def repl():
    try:
        fs = ToyFS(IMAGE)
    except FSError as e:
        print(f"error: {e}, starting with a blank disk")
        fs = ToyFS()
    print("type help for commands, quit saves and exits")
    while True:
        try:
            line = input("fs> ")
        except (EOFError, KeyboardInterrupt):
            print()
            break
        if line.strip().lower() in ("quit", "exit"):
            break
        out = run_command(fs, line)
        if out:
            print(out)
    print(run_command(fs, "save"))


def run_tests():
    def counts(fs):
        s = fs.fsstat()
        return s["inodes_used"], s["blocks_used"], s["files"], s["dirs"]

    def show(fs, line, data=None):
        if data is None:
            out = run_command(fs, line)
        else:
            fs.write(line, data)
            line, out = f"write {line} <{len(data)} bytes>", ""
        print(f"fs> {line}" + (f"\n{out}" if out else ""))
        fs.check()
        return out

    def expect_error(fs, want, path, data):
        before = bytes(fs.disk)
        try:
            fs.write(path, data)
            out = "no error"
        except FSError as e:
            out = str(e)
        assert want in out and bytes(fs.disk) == before, (path, out)
        fs.check()
        print(f"write {path} <{len(data)} bytes> -> error: {out}")

    def pattern(n):
        return bytes((i * 7 + 3) % 256 for i in range(n))

    print("=== slides 23-24: worked example ===")
    fs = ToyFS()
    show(fs, "fsstat")
    assert counts(fs) == (1, 1, 0, 1)
    show(fs, "mkdir /docs")
    show(fs, "write /docs/a.txt hello")
    show(fs, "/notes.txt", b"n" * 600)
    show(fs, "ls /")
    show(fs, "ls /docs")
    show(fs, "stat /notes.txt")
    assert fs.stat("/notes.txt")["inode"] == 3 and fs.stat("/notes.txt")["blocks"] == [22, 23, 24]
    show(fs, "fsstat")
    assert counts(fs) == (4, 6, 2, 2)
    for line, want in [("mkdir /docs", "exists"), ("rm /docs", "directory not empty"),
                       ("cat /nope", "not found"), ("write /notes.txt/x hi", "not a directory")]:
        before = bytes(fs.disk)
        assert want in show(fs, line) and bytes(fs.disk) == before
    show(fs, "rm /docs/a.txt")
    show(fs, "fsstat")
    assert counts(fs) == (3, 5, 1, 2)
    big = pattern(3000)
    show(fs, "/big.bin", big)
    show(fs, "stat /big.bin")
    st = fs.stat("/big.bin")
    assert st["inode"] == 2 and len(st["blocks"]) == 12 and st["pointer"] and st["blocks"][0] == 21
    show(fs, "fsstat")
    assert counts(fs) == (4, 18, 2, 2) and fs.read("/big.bin") == big
    example = fs
    print()

    print("=== slide 26: in-class exercise ===")
    fs = ToyFS()
    show(fs, "mkdir /a")
    show(fs, "/a/x", pattern(300))
    show(fs, "/y", pattern(2600))
    show(fs, "fsstat")
    assert counts(fs) == (4, 16, 2, 2)
    assert fs.stat("/y")["blocks"] == list(range(23, 34)) and fs.stat("/y")["pointer"] == 34
    print()

    print("=== slide 38: boundary sizes ===")
    for size, want in [(256, 1), (257, 2), (2560, 10), (2561, 12), (18944, 75)]:
        fs = ToyFS()
        fs.write("/f", pattern(size))
        fs.check()
        used = counts(fs)[1] - 1
        assert used == want and fs.read("/f") == pattern(size), (size, used)
        print(f"{size:>6} bytes -> {used:>2} blocks   ok")
    expect_error(ToyFS(), "file too large", "/f", pattern(18945))
    print()

    print("=== disk full / no free inodes / reuse ===")
    fs = ToyFS()
    for i in range(3):
        fs.write(f"/max{i}", pattern(MAX_FILE_SIZE))
    expect_error(fs, "disk full", "/max3", pattern(MAX_FILE_SIZE))
    fs.rm("/max0")
    fs.write("/max3", pattern(MAX_FILE_SIZE))
    fs.check()
    print("delete a file, write it again   ok")

    # the half-finished write trap: data fits, but the directory needs a new block as wel
    fs = ToyFS()
    fs.mkdir("/full")
    for i in range(8):
        fs.write(f"/full/f{i}", "x")
    for i in range(3):
        fs.write(f"/max{i}", pattern(MAX_FILE_SIZE))
    expect_error(fs, "disk full", "/full/new", pattern(257))

    fs = ToyFS()
    for i in range(NUM_INODES - 1):
        fs.write(f"/e{i}", "")
    expect_error(fs, "no free inodes", "/e99", b"hi")

    fs = ToyFS()
    for _ in range(5):
        fs.write("/a", pattern(3000))
        fs.write("/a", pattern(10))
        fs.rm("/a")
        fs.check()
    assert counts(fs) == (1, 1, 0, 1)
    print("create/overwrite/delete 5 times, back to 1 inode 1 block   ok")
    print()

    print("=== directory growth ===")
    fs = ToyFS()
    for i in range(9):
        fs.write(f"/file{i}", "data")
    fs.check()
    assert counts(fs) == (10, 11, 9, 1) and len(fs.stat("/")["blocks"]) == 2
    print("9 files in /: 10 inodes, 11 blocks, root has 2 blocks   ok")
    print()

    print("=== save / load round trip ===")
    path = os.path.join(tempfile.mkdtemp(), "disk.img")
    example.save(path)
    again = ToyFS(path)
    again.check()
    assert again.fsstat() == example.fsstat() and again.read("/big.bin") == example.read("/big.bin")
    os.remove(path)
    os.rmdir(os.path.dirname(path))
    print("same fsstat and same file contents after load   ok")
    print("\nall tests passed")


def main():
    p = argparse.ArgumentParser(description="HW6 toy file system")
    p.add_argument("--test", action="store_true", help="replay the lecture examples + edge cases")
    if p.parse_args().test:
        run_tests()
    else:
        repl()


if __name__ == "__main__":
    main()
