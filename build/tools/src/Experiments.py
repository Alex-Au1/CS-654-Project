import time
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path
from typing import Callable, Dict, List

from .Cluster import Cluster
from .Config import ALL_ALGS
from .Results import SummaryCsv
from .Shell import ShellTools


# ExperimentKind: the paper experiments reproduced so far
class ExperimentKind(Enum):
    NetDelay = "netdelay"      # paper Fig 9
    Contention = "contention"  # paper Fig 2
    UpdateRate = "updaterate"  # paper Fig 3


# Experiment: Parameters for the experiment
@dataclass
class Experiment:
    kind: ExperimentKind
    values: List[str]
    csvFor: Callable[[Path, str], Path]
    outFor: Callable[[str, int], str]
    delayFor: Callable[[str], str]
    argsFor: Callable[[str], List[str]]
    algs: List[str] = field(default_factory=lambda: list(ALL_ALGS))


EXPERIMENTS: Dict[ExperimentKind, Experiment] = {
    ExperimentKind.NetDelay: Experiment(
        ExperimentKind.NetDelay, ["0", "0.1", "0.5", "1", "2.5", "5", "10", "25", "50", "100"],
        csvFor=lambda root, v: root / "netdelay" / "summary.csv",
        outFor=lambda v, rep: f"netdelay/rep{rep}",
        delayFor=lambda v: v,
        argsFor=lambda v: []),
    ExperimentKind.Contention: Experiment(
        ExperimentKind.Contention, ["0.0", "0.25", "0.5", "0.6", "0.7", "0.8", "0.9"],
        csvFor=lambda root, v: root / "contention" / f"z{v}" / "summary.csv",
        outFor=lambda v, rep: f"contention/z{v}/rep{rep}",
        delayFor=lambda v: "0",
        argsFor=lambda v: [f"-zipf{v}"]),
    ExperimentKind.UpdateRate: Experiment(
        # -tw<f> is TXN_WRITE_PERC (fraction of update txns); -w<f> is TUP_WRITE_PERC (writes within a txn)
        ExperimentKind.UpdateRate, ["0.0", "0.1", "0.2", "0.4", "0.6", "0.8", "1.0"],
        csvFor=lambda root, v: root / "updaterate" / f"u{v}" / "summary.csv",
        outFor=lambda v, rep: f"updaterate/u{v}/rep{rep}",
        delayFor=lambda v: "0",
        argsFor=lambda v: ["-zipf0.6", f"-tw{v}", "-w0.5"]),
}


# Sweeper: runs every (value, rep, alg) point not yet in its CSV, so a crash or reboot only costs one trial
class Sweeper:
    def __init__(self, cluster: Cluster, resultsRoot: Path, timeoutS: int = 600):
        self.cluster = cluster
        self.resultsRoot = resultsRoot
        self.timeoutS = timeoutS

    def run(self, exp: Experiment, reps: int, values: List[str] = None, algs: List[str] = None) -> int:
        values = values or exp.values
        algs = algs or exp.algs
        done = 0
        for value in values:
            csv = SummaryCsv(exp.csvFor(self.resultsRoot, value))
            delay = exp.delayFor(value)
            extra = exp.argsFor(value)
            for rep in range(1, reps + 1):
                for alg in algs:
                    if csv.has(alg, delay, rep):
                        continue
                    res = self.cluster.runTrial(alg, delay, exp.outFor(value, rep), extra, self.timeoutS)
                    stamp = time.strftime("%H:%M:%S")
                    if res is None:
                        ShellTools.log(f"{stamp} {exp.kind.value} {value} rep{rep} {alg} FAILED")
                        continue
                    ShellTools.log(f"{stamp} {exp.kind.value} {value} rep{rep} {res.line()}")
                    csv.append(res.csvRow(rep, " ".join(extra)))
                    done += 1
        ShellTools.log(f"sweep {exp.kind.value} done ({done} new trials)")
        return done
