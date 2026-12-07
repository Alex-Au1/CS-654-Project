import struct
from collections import defaultdict, deque
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, List, Set, Tuple


# BambooVerifyReport: the outcome of BambooVerifyTools.check
@dataclass
class BambooVerifyReport:
    nodes: int = 0
    parts: int = 0                # logged committed txn parts, summed over nodes
    txns: int = 0                 # distinct committed txns (txn_id)
    reads: int = 0
    writes: int = 0
    rows: int = 0
    edges: int = 0                # precedence-graph edges between distinct txns
    readsOfDirtyChains: int = 0   # reads of a version whose writer was not the last one before the reader's own
                                  # commit (informational: what Bamboo's retiring makes possible)
    violations: Dict[str, int] = field(default_factory=dict)
    examples: List[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return not any(self.violations.values())

    def text(self) -> str:
        lines = [f"bamboo-verify: {self.nodes} nodes, {self.txns} committed txns ({self.parts} parts), "
                 f"{self.reads} reads, {self.writes} writes on {self.rows} rows",
                 f"  precedence graph: {self.edges} edges",
                 "  violations: " + (", ".join(f"{k}={v}" for k, v in sorted(self.violations.items())) or "none"),
                 "  RESULT: " + ("SERIALIZABLE (single version chain per row, committed reads, acyclic graph)"
                                 if self.ok else "VIOLATIONS FOUND")]
        lines += [f"  e.g. {e}" for e in self.examples[:10]]
        return "\n".join(lines)


# BambooVerifyTools: offline serializability check of a BB_VERIFY run (BAMBOO or WOUND_WAIT).
class BambooVerifyTools:
    WR_BIT = 1 << 63
    ATT_BITS = 20
    MAX_EXAMPLES = 20
    VERIFY_BIN = "BB_VERIFY"
    LOG_DIR = "bamboo_verify"

    @staticmethod
    def tid(stamp: int) -> int:
        return (stamp >> BambooVerifyTools.ATT_BITS) - 1

    @staticmethod
    def verifyBin(alg: str) -> str:
        return f"{BambooVerifyTools.VERIFY_BIN}_{alg}"

    @staticmethod
    def check(logDir: Path) -> BambooVerifyReport:
        T = BambooVerifyTools
        rep = BambooVerifyReport()
        files = sorted(logDir.glob("node*.bin"))
        if not files:
            raise RuntimeError(f"no node*.bin in {logDir}: was the binary built with --bamboo-verify?")

        def bad(kind: str, msg: str):
            rep.violations[kind] = rep.violations.get(kind, 0) + 1
            if len(rep.examples) < T.MAX_EXAMPLES:
                rep.examples.append(f"{kind}: {msg}")

        txnStamp: Dict[int, int] = {}                                  # txn_id -> stamp
        installed: Dict[int, Dict[int, int]] = defaultdict(dict)       # key -> {version: version overwritten}
        overwrittenBy: Dict[int, Dict[int, int]] = defaultdict(dict)   # key -> {version: writer stamp}
        reads: List[Tuple[int, int, int]] = []                         # (key, version read, reader stamp)
        rows: Set[int] = set()
        for f in files:
            rep.nodes += 1
            words = struct.unpack(f"<{f.stat().st_size // 8}Q", f.read_bytes())
            seenHere: Set[int] = set()
            i = 0
            while i < len(words):
                stamp, n = words[i], words[i + 1]
                i += 2
                rep.parts += 1
                txn = T.tid(stamp)
                if txn in seenHere:
                    bad("dup_part", f"txn {txn} committed twice in {f.name}")
                seenHere.add(txn)
                prev = txnStamp.setdefault(txn, stamp)
                if prev != stamp:
                    bad("attempt_mismatch", f"txn {txn}: attempt {prev & 0xfffff} vs {stamp & 0xfffff} ({f.name})")
                for _ in range(n):
                    kw, ver = words[i], words[i + 1]
                    i += 2
                    key = kw & ~T.WR_BIT
                    rows.add(key)
                    if kw & T.WR_BIT:
                        rep.writes += 1
                        if stamp in installed[key]:
                            bad("write_twice", f"key {key}: version {stamp:#x} installed twice")
                        installed[key][stamp] = ver
                        other = overwrittenBy[key].get(ver)
                        if other is not None and other != stamp:
                            bad("lost_update", f"key {key}: txns {T.tid(other)} and {txn} both overwrote "
                                               f"version {ver:#x}")
                        overwrittenBy[key][ver] = stamp
                    else:
                        rep.reads += 1
                        reads.append((key, ver, stamp))
        rep.txns = len(txnStamp)
        rep.rows = len(rows)

        succ: Dict[int, Set[int]] = defaultdict(set)

        def edge(a: int, b: int):
            if a != b and b not in succ[a]:
                succ[a].add(b)
                rep.edges += 1

        for key, vers in installed.items():
            for v, before in vers.items():
                if before != 0 and before not in vers:
                    bad("dirty_write", f"key {key}: txn {T.tid(v)} overwrote uncommitted version {before:#x}")
                if before != 0:
                    edge(before, v)                                     # ww
        for key, ver, stamp in reads:
            if ver != 0 and ver not in installed.get(key, {}):
                bad("dirty_read", f"key {key}: txn {T.tid(stamp)} read uncommitted version {ver:#x}")
                continue
            if ver != 0:
                edge(ver, stamp)                                        # wr
            nxt = overwrittenBy.get(key, {}).get(ver)
            if nxt is not None:
                edge(stamp, nxt)                                        # rw

        # Cycle check (Kahn): every committed txn must drain.
        nodes = set(txnStamp.values())
        indeg: Dict[int, int] = {n: 0 for n in nodes}
        for a, bs in succ.items():
            for b in bs:
                if b in indeg:
                    indeg[b] += 1
        q = deque(n for n, d in indeg.items() if d == 0)
        seen = 0
        while q:
            n = q.popleft()
            seen += 1
            for b in succ.get(n, ()):
                if b in indeg:
                    indeg[b] -= 1
                    if indeg[b] == 0:
                        q.append(b)
        left = len(nodes) - seen
        if left:
            stuck = sorted(n for n, d in indeg.items() if d > 0)[:5]
            rep.violations["cycle"] = left
            rep.examples.append(f"cycle: {left} txns on or after cycles, e.g. txn "
                                + ", ".join(str(T.tid(k)) for k in stuck))
        return rep
