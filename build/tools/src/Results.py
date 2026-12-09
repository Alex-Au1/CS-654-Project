import csv
from collections import defaultdict
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, List, Optional, Tuple

# Points: (alg, x) -> list of throughputs over reps
Points = Dict[Tuple[str, float], List[float]]


# ResultsTools: parsing node logs, loading result folders, and summarising them
class ResultsTools:
    CSV_HEADER = ["alg", "delay_ms", "rep", "tput_total", "tput_s0", "tput_s1", "commits", "aborts", "extra"]
    ALG_ORDER = ["CALVIN", "MAAT", "NO_WAIT", "MVCC", "TIMESTAMP", "WAIT_DIE",   # the paper's six
                 "SUNDIAL", "ARIA", "BAMBOO", "WOUND_WAIT"]                        # our ports
    ALG_LABEL = {"MAAT": "OCC (MAAT)"}
    RUNAWAY_LIMIT = 50000   # normal CALVIN seq_batch_cnt is ~7.4k per server per 30 s window

    # parseSummary: the first "[summary] k=v,k=v,..." line of a node log, as floats
    @staticmethod
    def parseSummary(logFile: Path) -> Optional[Dict[str, float]]:
        try:
            with open(logFile, "r", errors="replace") as f:
                for line in f:
                    if line.startswith("[summary]"):
                        out: Dict[str, float] = {}
                        for kv in line[len("[summary]"):].strip().split(","):
                            k, _, v = kv.partition("=")
                            try:
                                out[k.strip()] = float(v)
                            except ValueError:
                                pass
                        return out
        except FileNotFoundError:
            return None
        return None

    @staticmethod
    def loadNetDelay(csvPath: Path) -> Points:
        pts: Points = defaultdict(list)
        for r in SummaryCsv(csvPath).rows():
            pts[(r["alg"], float(r["delay_ms"]))].append(float(r["tput_total"]))
        return pts

    @staticmethod
    def loadSweep(root: Path, prefix: str, scale: float = 1.0) -> Points:
        pts: Points = defaultdict(list)
        for f in sorted(root.glob(f"{prefix}*/summary.csv")):
            try:
                x = float(f.parent.name[len(prefix):]) * scale
            except ValueError:
                continue
            for r in SummaryCsv(f).rows():
                pts[(r["alg"], x)].append(float(r["tput_total"]))
        return pts

    # aggregate: paper-style average (min and max dropped when there are >= 3 reps)
    @staticmethod
    def aggregate(values: List[float]) -> float:
        v = sorted(values)
        if len(v) >= 3:
            v = v[1:-1]
        return sum(v) / len(v)

    # markdownTable: median per point with +-half the min-max spread as % of the median
    @staticmethod
    def markdownTable(pts: Points) -> str:
        algs = [a for a in ResultsTools.ALG_ORDER if any(k[0] == a for k in pts)]
        xs = sorted({x for (_, x) in pts})
        lines = ["| x | " + " | ".join("OCC(MAAT)" if a == "MAAT" else a for a in algs) + " |",
                 "|---" * (len(algs) + 1) + "|"]
        for x in xs:
            cells = []
            for a in algs:
                v = sorted(pts.get((a, x), []))
                if not v:
                    cells.append("-")
                    continue
                med = v[len(v) // 2]
                spread = 100 * (v[-1] - v[0]) / med if med else 0
                cells.append(f"{round(med):,} (±{round(spread / 2)}%)")
            lines.append(f"| {x:g} | " + " | ".join(cells) + " |")
        return "\n".join(lines)

    # calvinRunaway: scan CALVIN trial logs for a runaway sequencer (seq_batch_cnt far above one batch per 5 ms)
    @staticmethod
    def calvinRunaway(root: Path, serverIds: Tuple[int, ...] = (0, 1)) -> List[Tuple[str, List[int], int, bool]]:
        out = []
        for d in sorted(root.rglob("CALVIN_d*")):
            if not d.is_dir():
                continue
            sums = [ResultsTools.parseSummary(d / f"{i}.out") for i in serverIds]
            if any(s is None for s in sums):
                continue
            batches = [int(s.get("seq_batch_cnt", 0)) for s in sums]
            tput = int(sum(s.get("tput", 0) for s in sums))
            out.append((str(d.relative_to(root)), batches, tput, any(b > ResultsTools.RUNAWAY_LIMIT for b in batches)))
        return out

    # recountCalvin: rewrite the CALVIN rows of every summary.csv under root from the trial logs, counting each
    # txn once (TrialResult.calvinScale). Idempotent. Trials are <csv dir>/rep<r>/CALVIN_d<delay>/<id>.out, the
    # first half of the ids servers, the second half clients. Returns (csv, old tput, new tput) per changed row.
    @staticmethod
    def recountCalvin(root: Path) -> List[Tuple[str, float, float]]:
        changed = []
        for p in sorted(root.rglob("summary.csv")):
            with open(p, newline="") as f:
                rows = list(csv.reader(f))
            if not rows or rows[0] != ResultsTools.CSV_HEADER:
                continue
            dirty = False
            for r in rows[1:]:
                if r[0] != "CALVIN":
                    continue
                trial = p.parent / f"rep{r[2]}" / f"CALVIN_d{r[1]}"
                ids = sorted(int(o.stem) for o in trial.glob("*.out") if o.stem.isdigit())
                if len(ids) < 2 or len(ids) % 2:
                    continue
                half = len(ids) // 2
                res = TrialResult.fromLogs(trial, "CALVIN", r[1], ids[:half], ids[half:])
                if res is None:
                    continue
                new = res.csvRow(int(r[2]), r[8] if len(r) > 8 else "")
                new[7] = r[7]   # keep the recorded aborts
                if new[3] != r[3]:
                    changed.append((str(p.relative_to(root)), float(r[3]), float(new[3])))
                    r[3:7] = new[3:7]
                    dirty = True
            if dirty:
                with open(p, "w", newline="") as f:
                    w = csv.writer(f, quoting=csv.QUOTE_MINIMAL)
                    w.writerows(rows)
        return changed


# TrialResult: one trial's system throughput (sum over servers) and commit/abort counts
@dataclass
class TrialResult:
    alg: str
    delayMs: str
    tputs: List[float]
    commits: int
    aborts: int

    @property
    def tputTotal(self) -> float:
        return sum(self.tputs)

    # fromLogs: system throughput = sum of the servers' committed txns, except CALVIN (see calvinScale)
    @staticmethod
    def fromLogs(trialDir: Path, alg: str, delayMs: str, serverIds: List[int],
                 clientIds: Optional[List[int]] = None) -> Optional["TrialResult"]:
        sums = [ResultsTools.parseSummary(trialDir / f"{i}.out") for i in serverIds]
        if any(s is None or "tput" not in s for s in sums):
            return None
        tputs = [s["tput"] for s in sums]
        commits = sum(int(s.get("txn_cnt", 0)) for s in sums)
        scale = TrialResult.calvinScale(trialDir, alg, commits, clientIds)
        if scale is not None:
            tputs, commits = [t * scale for t in tputs], round(commits * scale)
        return TrialResult(alg, delayMs, tputs, commits,
                           # aborted attempts of txns homed on each server; total_txn_abort_cnt also counts
                           # every remote part of an aborted txn (one abort per server touched)
                           sum(int(s.get("local_txn_abort_cnt", 0)) for s in sums))

    # calvinScale: CALVIN runs every txn on each server it touches and each of those servers counts it as a
    # commit (single_part_txn_cnt), so the server sum is (partitions touched) x too high: ~5.9x for YCSB at
    # n=8, 3.8x at n=4, 2x at n=2. The clients get exactly one reply per txn, so scale the server numbers to
    # the clients' total (per-server columns become shares). Other protocols: server sum == client sum
    # within 0.3% (checked on the 8+8 AWS run), so they keep the server sum. None = no change.
    @staticmethod
    def calvinScale(trialDir: Path, alg: str, serverCommits: int, clientIds: Optional[List[int]]) -> Optional[float]:
        if alg != "CALVIN" or not clientIds or serverCommits <= 0:
            return None
        cl = [ResultsTools.parseSummary(trialDir / f"{i}.out") for i in clientIds]
        if any(s is None for s in cl):
            return None
        return sum(int(s.get("txn_cnt", 0)) for s in cl) / serverCommits

    def line(self) -> str:
        parts = [self.alg, self.delayMs, f"{self.tputTotal:.0f}", *[f"{t:.0f}" for t in self.tputs],
                 str(self.commits), str(self.aborts)]
        return " ".join(parts)

    def csvRow(self, rep: int, extra: str) -> List[str]:
        t = self.tputs + [0.0] * (2 - len(self.tputs))
        return [self.alg, self.delayMs, str(rep), f"{self.tputTotal:.0f}", f"{t[0]:.0f}", f"{t[1]:.0f}",
                str(self.commits), str(self.aborts), extra]


# SummaryCsv: append-only results file; a trial is identified by (alg, delay_ms, rep), so sweeps can resume
class SummaryCsv:
    def __init__(self, path: Path):
        self.path = path

    def rows(self) -> List[Dict[str, str]]:
        if not self.path.exists():
            return []
        with open(self.path, newline="") as f:
            return list(csv.DictReader(f))

    def has(self, alg: str, delayMs: str, rep: int) -> bool:
        return any(r["alg"] == alg and r["delay_ms"] == delayMs and r["rep"] == str(rep) for r in self.rows())

    def append(self, row: List[str]):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        new = not self.path.exists()
        with open(self.path, "a", newline="") as f:
            w = csv.writer(f, quoting=csv.QUOTE_MINIMAL)
            if new:
                w.writerow(ResultsTools.CSV_HEADER)
            w.writerow(row)
