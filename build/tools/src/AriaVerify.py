import bisect
import struct
from collections import defaultdict, deque
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, List, Tuple


# AriaVerifyReport: the outcome of AriaVerifyTools.check
@dataclass
class AriaVerifyReport:
    nodes: int = 0
    records: int = 0              # logged accesses of committed txns, summed over nodes
    txns: int = 0                 # distinct committed txns
    roTxns: int = 0               # of which read-only (no reservations, always commit)
    reads: int = 0
    writes: int = 0
    rows: int = 0
    epochs: int = 0
    edges: int = 0                # precedence-graph edges between distinct txns
    sameEpochRw: int = 0          # rw edges inside one batch (a txn read the old version of a tuple that another txn
                                  # of the same batch overwrote): the cases Aria's commit rule must order correctly
    violations: Dict[str, int] = field(default_factory=dict)
    examples: List[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return not any(self.violations.values())

    def text(self) -> str:
        lines = [f"aria-verify: {self.nodes} nodes, {self.txns} committed txns ({self.roTxns} read-only) in "
                 f"{self.epochs} batches, {self.records} accesses ({self.reads} reads, {self.writes} writes) on "
                 f"{self.rows} rows",
                 f"  precedence graph: {self.edges} edges, {self.sameEpochRw} same-batch rw edges",
                 "  violations: " + (", ".join(f"{k}={v}" for k, v in sorted(self.violations.items())) or "none"),
                 "  RESULT: " + ("SERIALIZABLE (acyclic precedence graph, snapshot reads)" if self.ok
                                 else "VIOLATIONS FOUND")]
        lines += [f"  e.g. {e}" for e in self.examples[:10]]
        return "\n".join(lines)


# AriaVerifyTools: offline serializability check of an ARIA_VERIFY run.
class AriaVerifyTools:
    REC = struct.Struct("<5Q")
    RO_BIT = 1 << 63
    TID_BITS = 40
    MAX_EXAMPLES = 20
    VERIFY_BIN = "ARIA_VERIFY"
    LOG_DIR = "aria_verify"   

    @staticmethod
    def epoch(key: int) -> int:
        return key >> AriaVerifyTools.TID_BITS

    @staticmethod
    def check(logDir: Path) -> AriaVerifyReport:
        T = AriaVerifyTools
        rep = AriaVerifyReport()
        files = sorted(logDir.glob("node*.bin"))
        if not files:
            raise RuntimeError(f"no node*.bin in {logDir}: was the binary built with --aria-verify?")

        def bad(kind: str, msg: str):
            rep.violations[kind] = rep.violations.get(kind, 0) + 1
            if len(rep.examples) < T.MAX_EXAMPLES:
                rep.examples.append(f"{kind}: {msg}")

        txnStamp: Dict[int, int] = {}                                   # txn_id -> stamp
        keyTxn: Dict[int, int] = {}                                     # epoch|tid -> txn_id
        writes: Dict[Tuple[int, int], List[int]] = defaultdict(list)    # row -> [writer key]
        reads: List[Tuple[Tuple[int, int], int, int]] = []              # (row, version read, reader key)
        for f in files:
            rep.nodes += 1
            for txn, ts, row, nodeType, ver in T.REC.iter_unpack(f.read_bytes()):
                rep.records += 1
                node, typ = nodeType >> 8, nodeType & 0xff
                prev = txnStamp.setdefault(txn, ts)
                if prev != ts:
                    bad("stamp_mismatch", f"txn {txn}: stamp {prev:#x} vs {ts:#x} on node {node}")
                key = ts & ~T.RO_BIT
                other = keyTxn.setdefault(key, txn)
                if other != txn:
                    bad("stamp_reuse", f"txns {other} and {txn} share epoch {T.epoch(key)} tid {key & ((1 << 40) - 1)}")
                rid = (node, row)
                reads.append((rid, ver, key))
                rep.reads += 1
                if typ == 1:
                    if ts & T.RO_BIT:
                        bad("ro_write", f"read-only txn {txn} wrote row {rid}")
                    writes[rid].append(key)
                    rep.writes += 1
        rep.txns = len(txnStamp)
        rep.roTxns = sum(1 for ts in txnStamp.values() if ts & T.RO_BIT)
        rep.epochs = len({T.epoch(k) for k in keyTxn})
        rep.rows = len({r for r, _, _ in reads})
        maxEpoch = max((T.epoch(k) for k in keyTxn), default=0)

        # Versions per row, in install order (one batch after another; at most one write per row per batch).
        for rid, ws in writes.items():
            ws.sort()
            for a, b in zip(ws, ws[1:]):
                if T.epoch(a) == T.epoch(b):
                    bad("waw_same_batch", f"row {rid}: writers {keyTxn[a]} and {keyTxn[b]} in batch {T.epoch(a)}")

        # Precedence graph over committed txn keys.
        succ: Dict[int, set] = defaultdict(set)

        def edge(a: int, b: int):
            if a != b and b not in succ[a]:
                succ[a].add(b)
                rep.edges += 1

        for rid, ws in writes.items():
            for a, b in zip(ws, ws[1:]):
                edge(a, b)                                              # ww
        for rid, ver, key in reads:
            ws = writes.get(rid, [])
            e = T.epoch(key)
            i = bisect.bisect_left(ws, e << T.TID_BITS)                 # first write of the reader's batch or later
            snap = ws[i - 1] if i > 0 else 0
            if ver != snap:
                if ver != 0 and (ver not in keyTxn or ver not in ws):
                    if T.epoch(ver) < maxEpoch:                         # the last batch may be cut off mid-commit
                        bad("read_phantom", f"row {rid}: reader {keyTxn[key]} read version {ver:#x}")
                else:
                    bad("read_not_snapshot", f"row {rid}: reader {keyTxn[key]} (batch {e}) read {ver:#x}, "
                                             f"snapshot is {snap:#x}")
            if ver != 0:
                edge(ver, key)                                          # wr
            j = bisect.bisect_right(ws, ver)                            # next version after the one read
            if j < len(ws) and ws[j] != key:
                edge(key, ws[j])                                        # rw
                if T.epoch(ws[j]) == e:
                    rep.sameEpochRw += 1

        # Cycle check (Kahn): every txn must drain.
        nodes = set(keyTxn)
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
            rep.examples.append(f"cycle: {left} txns on cycles, e.g. batch/tid "
                                + ", ".join(f"{T.epoch(k)}/{k & ((1 << 40) - 1)}" for k in stuck))
        return rep
