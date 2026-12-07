from collections import defaultdict
from dataclasses import dataclass
from pathlib import Path
from statistics import median
from typing import Dict, List, Optional

from .Results import ResultsTools


# CompareRow: one protocol in one configuration, medians over the reps found
@dataclass
class CompareRow:
    config: str
    alg: str
    reps: int
    tput: float               # committed txn/s, both servers
    abortRate: float          # local aborts / (local aborts + local commits)
    causes: Optional[Dict[str, float]]   # SUNDIAL only: abort causes as a share of executed txns


# SundialCompareTools: tables for the Deneva-vs-original-Sundial comparison.
class SundialCompareTools:
    SERVERS = (0, 1)
    CAUSES = ["abort_rs1", "abort_rs2", "abort_rs3", "abort_ws"]
    CAUSE_LABEL = {"abort_rs1": "(a) rs1", "abort_rs2": "(b) rs2", "abort_rs3": "(c) rs3 locked", "abort_ws": "W/W"}

    @staticmethod
    def parseSundial(logFile: Path) -> Optional[Dict[str, float]]:
        try:
            for line in logFile.read_text(errors="replace").splitlines():
                if line.startswith("[sundial]"):
                    return {k: float(v) for k, _, v in
                            (kv.partition("=") for kv in line[len("[sundial]"):].strip().split(","))}
        except FileNotFoundError:
            pass
        return None

    @staticmethod
    def load(root: Path) -> List[CompareRow]:
        trials: Dict[tuple, List[dict]] = defaultdict(list)
        for runDir in sorted(p for p in root.iterdir() if p.is_dir()):
            config, _, _ = runDir.name.rpartition("_r")
            for algDir in sorted(p for p in runDir.iterdir() if p.is_dir()):
                alg = algDir.name.rpartition("_d")[0]
                sums = [ResultsTools.parseSummary(algDir / f"{s}.out") for s in SundialCompareTools.SERVERS]
                if any(s is None for s in sums):
                    continue
                commits = sum(s["txn_cnt"] for s in sums)
                aborts = sum(s["local_txn_abort_cnt"] for s in sums)
                t = {"tput": sum(s["tput"] for s in sums), "rate": aborts / max(1.0, commits + aborts)}
                sd = [SundialCompareTools.parseSundial(algDir / f"{s}.out") for s in SundialCompareTools.SERVERS]
                if all(sd):
                    t["causes"] = {c: sum(x[c] for x in sd) / max(1.0, commits + aborts)
                                   for c in SundialCompareTools.CAUSES}
                trials[(config, alg)].append(t)
        rows = []
        for (config, alg), ts in sorted(trials.items()):
            causes = None
            if all("causes" in t for t in ts):
                causes = {c: median(t["causes"][c] for t in ts) for c in SundialCompareTools.CAUSES}
            rows.append(CompareRow(config, alg, len(ts), median(t["tput"] for t in ts),
                                   median(t["rate"] for t in ts), causes))
        return rows

    @staticmethod
    def markdown(rows: List[CompareRow]) -> str:
        out = ["| config | protocol | reps | throughput (txn/s) | abort rate | Sundial abort causes (% of executed) |",
               "|---|---|---|---|---|---|"]
        for r in rows:
            causes = ""
            if r.causes:
                causes = ", ".join(f"{SundialCompareTools.CAUSE_LABEL[c]} {100 * v:.2f}%" for c, v in r.causes.items())
            out.append(f"| {r.config} | {r.alg} | {r.reps} | {r.tput:,.0f} | {100 * r.abortRate:.1f}% | {causes} |")
        return "\n".join(out)
