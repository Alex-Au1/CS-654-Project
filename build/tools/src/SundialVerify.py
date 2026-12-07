import bisect
import struct
from collections import defaultdict
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, List, Tuple


# VerifyReport: the outcome of SundialVerifyTools.check
@dataclass
class VerifyReport:
    nodes: int = 0
    commits: int = 0              # committed (parts of) txns, summed over nodes
    txns: int = 0                 # distinct committed txn ids
    reads: int = 0
    writes: int = 0
    rows: int = 0
    tieReads: int = 0             # reads of a version written at exactly the reader's commit_ts (by another txn)
    violations: Dict[str, int] = field(default_factory=dict)
    examples: List[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return not any(self.violations.values())

    def text(self) -> str:
        lines = [f"sundial-verify: {self.nodes} nodes, {self.txns} committed txns ({self.commits} node commits), "
                 f"{self.reads} reads, {self.writes} writes on {self.rows} rows, {self.tieReads} same-ts reads",
                 "  violations: " + ", ".join(f"{k}={v}" for k, v in sorted(self.violations.items())),
                 "  RESULT: " + ("SERIALIZABLE in commit_ts order" if self.ok else "VIOLATIONS FOUND")]
        lines += [f"  e.g. {e}" for e in self.examples[:10]]
        return "\n".join(lines)


# SundialVerifyTools: offline serializability check of a SUNDIAL_VERIFY run.
class SundialVerifyTools:
    WRITE_FLAG = 1 << 63
    MAX_EXAMPLES = 20
    VERIFY_BIN = "SUNDIAL_VERIFY"
    LOG_DIR = "sundial_verify"

    @staticmethod
    def check(logDir: Path) -> VerifyReport:
        rep = VerifyReport()
        writes: Dict[Tuple[int, int], List[Tuple[int, int]]] = defaultdict(list)   # row -> [(cts, txn)]
        reads: List[Tuple[Tuple[int, int], int, int, int]] = []                     # (row, wts, cts, txn)
        txnCts: Dict[int, int] = {}
        files = sorted(logDir.glob("node*.bin"))
        if not files:
            raise RuntimeError(f"no node*.bin in {logDir}: was the binary built with --sundial-verify?")

        def bad(kind: str, msg: str):
            rep.violations[kind] = rep.violations.get(kind, 0) + 1
            if len(rep.examples) < SundialVerifyTools.MAX_EXAMPLES:
                rep.examples.append(f"{kind}: {msg}")

        for f in files:
            node = int(f.stem[4:])
            rep.nodes += 1
            data = f.read_bytes()
            words = struct.unpack(f"<{len(data) // 8}Q", data)
            i = 0
            while i < len(words):
                cts, txn, n = words[i], words[i + 1], words[i + 2]
                i += 3
                rep.commits += 1
                prev = txnCts.setdefault(txn, cts)
                if prev != cts:
                    bad("cts_mismatch", f"txn {txn}: commit_ts {prev} vs {cts} on node {node}")
                for _ in range(n):
                    rowWord, wts = words[i], words[i + 1]
                    i += 2
                    row = (node, rowWord & ~SundialVerifyTools.WRITE_FLAG)
                    if rowWord & SundialVerifyTools.WRITE_FLAG:
                        writes[row].append((cts, txn))
                        rep.writes += 1
                    else:
                        reads.append((row, wts, cts, txn))
                        rep.reads += 1
        rep.txns = len(txnCts)

        versions: Dict[Tuple[int, int], List[int]] = {}
        writerOf: Dict[Tuple[Tuple[int, int], int], int] = {}
        for row, ws in writes.items():
            ws.sort()
            for (c1, t1), (c2, t2) in zip(ws, ws[1:]):
                if c1 == c2:
                    bad("write_ts_unique", f"row {row}: txns {t1} and {t2} both wrote at {c1}")
            versions[row] = [c for c, _ in ws]
            for c, t in ws:
                writerOf[(row, c)] = t
        rep.rows = len(set(versions) | {r[0] for r in reads})

        tieEdges: Dict[int, List[int]] = defaultdict(list)
        for row, wts, cts, txn in reads:
            vs = versions.get(row, [])
            if wts > cts:
                bad("read_future", f"row {row}: txn {txn} (cts {cts}) read version {wts}")
                continue
            if wts != 0 and (row, wts) not in writerOf:
                bad("read_phantom", f"row {row}: txn {txn} read version {wts}, never committed")
                continue
            j = bisect.bisect_right(vs, wts)           # first committed version newer than the one read
            if j < len(vs) and vs[j] <= cts and not (vs[j] == cts and writerOf[(row, cts)] == txn):
                bad("read_stale", f"row {row}: txn {txn} (cts {cts}) read version {wts}, "
                                  f"but txn {writerOf[(row, vs[j])]} wrote version {vs[j]}")
            if wts == cts and wts != 0 and writerOf[(row, wts)] != txn:
                rep.tieReads += 1
                tieEdges[writerOf[(row, wts)]].append(txn)   # writer must precede reader (same commit_ts)

        # equal-ts precedence must be acyclic (iterative DFS)
        state: Dict[int, int] = {}
        for start in list(tieEdges):
            if state.get(start):
                continue
            stack = [(start, iter(tieEdges.get(start, ())))]
            state[start] = 1
            while stack:
                node, it = stack[-1]
                nxt = next(it, None)
                if nxt is None:
                    state[node] = 2
                    stack.pop()
                elif state.get(nxt) == 1:
                    bad("tie_cycle", f"txns {node} -> {nxt} form a cycle at commit_ts {txnCts.get(nxt)}")
                elif not state.get(nxt):
                    state[nxt] = 1
                    stack.append((nxt, iter(tieEdges.get(nxt, ()))))

        for kind in ("write_ts_unique", "read_future", "read_phantom", "read_stale", "cts_mismatch", "tie_cycle"):
            rep.violations.setdefault(kind, 0)
        return rep
