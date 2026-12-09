"""AWS experiments. Scaling experiments run one build per node count over --nodes (1..8):
    scalability  YCSB read-only / medium / high contention          (paper Fig 5-8)
    tpcc         TPC-C payment / neworder, 128 warehouses per server  (paper Fig 10)
    pps          PPS, the default transaction mix in config.h         (paper Fig 11)
Fixed-size experiments run at the largest node count (the paper used 16 servers; we have at most 8):
    contention   YCSB theta sweep                                      (paper Fig 2)
    updaterate   YCSB % update transactions                            (paper Fig 3)
    multipart    YCSB partitions accessed per txn, 16 ops per txn      (paper Fig 4)
Own 2+2 cluster, not part of --exp all:
    netdelay     YCSB with Deneva's server->server delay (-ndly)       (paper Fig 9)
    wan          YCSB with an emulated two-region WAN (tc netem)      (paper Table 2)
Result layout under the results folder (CS-654-Project/results/prod, ProdConfig.RESULTS_DIR):
    <scaling exp>/<workload>/n<N>/summary.csv   (+ rep<k>/<ALG>_d0/<nodeid>.out logs)
    n<N>/<contention|updaterate|multipart>/<z|u|p><value>/summary.csv
"""
import re
from dataclasses import replace
import threading
from concurrent.futures import ThreadPoolExecutor
from enum import Enum
from pathlib import Path
from types import SimpleNamespace
from typing import Callable, Dict, List, Optional, Tuple

from tools.src.Config import ConfigTools
from tools.src.Experiments import EXPERIMENTS, Experiment, ExperimentKind, Sweeper
from tools.src.Results import Points, ResultsTools
from tools.src.Shell import ShellTools


class ProdExp(Enum):
    Scalability = "scalability"
    Contention = "contention"
    UpdateRate = "updaterate"
    MultiPart = "multipart"
    Tpcc = "tpcc"
    Pps = "pps"
    NetDelay = "netdelay"
    Wan = "wan"


SCALING = [ProdExp.Scalability, ProdExp.Tpcc, ProdExp.Pps]
WORKLOAD_OF = {ProdExp.Tpcc: "tpcc", ProdExp.Pps: "pps"}   # everything else is YCSB
DEFAULT_EXPS = [e for e in ProdExp if e not in (ProdExp.NetDelay, ProdExp.Wan)]   # what --exp all runs

NETDELAY_N = 2
NETDELAY_BIN = "ycsb-nd"
NETDELAY_ARGS = ["-zipf0.6", "-tw0.5", "-w0.5"]
BIN_BUILDS = {"ycsb": ("ycsb", False), "tpcc": ("tpcc", False), "pps": ("pps", False),
              NETDELAY_BIN: ("ycsb", True)}   # bin folder -> (workload, NETWORK_DELAY_TEST)

WAN_N = 2
WAN_RTT_MS = 62.0
WAN_ARGS = ["-zipf0.6", "-tw0.5", "-w0.5"]
PAPER_TABLE2 = {"CALVIN": 8412, "MAAT": 11572, "MVCC": 5486, "NO_WAIT": 15921, "TIMESTAMP": 4635, "WAIT_DIE": 4736}


def rttTag(rttMs: float) -> str:
    return f"{rttMs:g}"


def wanExp(n: int, rttMs: float) -> Experiment:
    """One point: the emulated RTT. Deneva's own delay stays 0 (the trial folders are <ALG>_d0); the RTT is in the
    path, n<N>/wan/rtt<ms>/."""
    return Experiment(SimpleNamespace(value=f"wan n{n} rtt{rttTag(rttMs)}ms"), [rttTag(rttMs)],
                      csvFor=lambda root, v: root / f"n{n}" / "wan" / f"rtt{v}" / "summary.csv",
                      outFor=lambda v, rep: f"n{n}/wan/rtt{v}/rep{rep}",
                      delayFor=lambda v: "0", argsFor=lambda v: list(WAN_ARGS))


def workloadOf(exp: ProdExp) -> str:
    return WORKLOAD_OF.get(exp, "ycsb")


def binDirOf(exp: ProdExp) -> str:
    """bin/<this>/n<N>/<ALG>: the binaries an experiment runs."""
    return NETDELAY_BIN if exp == ProdExp.NetDelay else workloadOf(exp)   # wan: the ordinary ycsb builds


# Paper Sec 5.4: read-only (theta=0, no updates), medium contention (theta=0.6, 50% update txns) and
# high contention (theta=0.7, 50% update txns). An update txn is 5 reads + 5 writes (TUP_WRITE_PERC=0.5).
WORKLOADS: Dict[str, List[str]] = {
    "readonly": ["-zipf0.0", "-tw0.0", "-w0.0"],
    "medium": ["-zipf0.6", "-tw0.5", "-w0.5"],
    "high": ["-zipf0.7", "-tw0.5", "-w0.5"],
}

TITLES = {
    "readonly": "YCSB read-only (theta=0)", "medium": "YCSB medium contention (theta=0.6, 50% updates)",
    "high": "YCSB high contention (theta=0.7, 50% updates)",
    "payment": "TPC-C Payment", "neworder": "TPC-C NewOrder", "mix": "PPS (config.h mix)",
}
FIGURE = {ProdExp.Scalability: "Fig 5-8", ProdExp.Tpcc: "Fig 10", ProdExp.Pps: "Fig 11"}


def scalingWorkloads(exp: ProdExp, n: int, whPerServer: int) -> Dict[str, List[str]]:
    """Runtime args per workload of a scaling experiment at n servers. -wh is the TOTAL warehouse count
    (warehouses are partitioned over the servers); -pp is PERC_PAYMENT. PPS uses config.h's mix (60% OrderProduct,
    20% GetPartByProduct, 20% UpdateProductPart), as upstream's pps_scaling does."""
    if exp == ProdExp.Scalability:
        return WORKLOADS
    if exp == ProdExp.Tpcc:
        wh = whPerServer * n
        return {"payment": ["-pp1.0", f"-wh{wh}"], "neworder": ["-pp0.0", f"-wh{wh}"]}
    if exp == ProdExp.Pps:
        return {"mix": []}
    raise ValueError(exp)


MULTIPART_VALUES = ["1", "2", "4", "6", "8"]


def multiPartArgs(p: str) -> List[str]:
    return ["-zipf0.6", "-tw0.5", "-w0.5", "-rpq16", f"-ppt{p}", "-sppt1"]


def scalingExp(exp: ProdExp, n: int, whPerServer: int) -> Experiment:
    wls = scalingWorkloads(exp, n, whPerServer)
    return Experiment(
        SimpleNamespace(value=f"{exp.value} n{n}"), list(wls),   # kind only labels log lines
        csvFor=lambda root, w: root / exp.value / w / f"n{n}" / "summary.csv",
        outFor=lambda w, rep: f"{exp.value}/{w}/n{n}/rep{rep}",
        delayFor=lambda w: "0",
        argsFor=lambda w: wls[w])


def fixedNodesExp(exp: ProdExp, n: int) -> Experiment:
    label = SimpleNamespace(value=f"{exp.value} n{n}")
    if exp == ProdExp.MultiPart:
        return Experiment(label, [p for p in MULTIPART_VALUES if int(p) <= n],
                          csvFor=lambda root, p: root / f"n{n}" / "multipart" / f"p{p}" / "summary.csv",
                          outFor=lambda p, rep: f"n{n}/multipart/p{p}/rep{rep}",
                          delayFor=lambda p: "0", argsFor=multiPartArgs)
    base = EXPERIMENTS[ExperimentKind(exp.value)]   # the local Fig 2 / 3 / 9 definitions, re-rooted under n<N>/
    if exp == ProdExp.NetDelay:   # the local run relied on config.h defaults; state the paper's workload explicitly
        return Experiment(label, base.values, csvFor=lambda root, v: base.csvFor(root / f"n{n}", v),
                          outFor=lambda v, rep: f"n{n}/" + base.outFor(v, rep),
                          delayFor=base.delayFor, argsFor=lambda v: list(NETDELAY_ARGS))
    return Experiment(label, base.values,
                      csvFor=lambda root, v: base.csvFor(root / f"n{n}", v),
                      outFor=lambda v, rep: f"n{n}/" + base.outFor(v, rep),
                      delayFor=base.delayFor, argsFor=base.argsFor)


# packViews: group views into phases that run at the same time on disjoint instances
def packViews(nodeCounts: List[int], size: int, pack: bool) -> List[List[Tuple[int, int]]]:
    phases: List[List[Tuple[int, int]]] = []
    used: List[int] = []
    for n in sorted(nodeCounts, reverse=True):
        if n > size:
            raise RuntimeError(f"n={n} needs {n} servers + {n} clients; the cluster has {size} + {size}")
        for k, u in enumerate(used):
            if pack and u + n <= size:
                phases[k].append((n, u))
                used[k] += n
                break
        else:
            phases.append([(n, 0)])
            used.append(n)
    return phases


def trialSeconds(exp: ProdExp, rowsPerPart: int, whPerServer: int, warmupS: int, doneS: int,
                 loadThreads: int = 8) -> float:
    """Load (measured locally with 8 init threads: ~70k YCSB rows/s per thread, ~0.11 s per TPC-C warehouse,
    ~1 s for PPS) + warm-up + measured + ~20 s for process start, connection setup, teardown and log fetch."""
    wl = workloadOf(exp)
    load = {"ycsb": rowsPerPart / (70_000 * loadThreads), "tpcc": 3 + 0.11 * whPerServer, "pps": 1}[wl]
    return load + warmupS + doneS + 20


def valueCount(exp: ProdExp, size: int) -> int:
    if exp == ProdExp.Wan:
        return 1
    if exp in SCALING:
        return len(scalingWorkloads(exp, 1, 1))
    return len(fixedNodesExp(exp, size).values)


def estimateHours(exps: List[ProdExp], nodeCounts: List[int], size: int, algs: List[str], reps: int, pack: bool,
                  trialSFor: Callable[[ProdExp], float], setupH: float = 0.5) -> Tuple[float, List[str]]:
    lines, total = [], 0.0
    for e in exps:
        nAlgs = len(ConfigTools.split(algs, workloadOf(e))[0])   # e.g. BAMBOO does not run TPC-C / PPS
        if e in SCALING:
            phases = packViews(nodeCounts, size, pack)
            trials = len(phases) * valueCount(e, size) * nAlgs * reps   # phases run their views concurrently
            what = " | ".join("+".join(f"n{n}" for n, _ in ph) for ph in phases)
        else:
            trials = valueCount(e, size) * nAlgs * reps
            what = f"n{NETDELAY_N}" if e in (ProdExp.NetDelay, ProdExp.Wan) else f"n{size}"
        h = trials * trialSFor(e) / 3600
        total += h
        lines.append(f"{e.value:12s}: {trials:4d} sequential trials x ~{trialSFor(e):.0f} s ({what}) ~ {h:.1f} h")
    lines.append(f"setup/idle  : ~{setupH:.1f} h (boot, upload, gaps)")
    return total + setupH, lines


# runProdSweep: runs some experiment
def runProdSweep(exp: ProdExp, viewFor: Callable[[int, int, str], "AwsCluster"], resultsRoot: Path,
                 nodeCounts: List[int], size: int, reps: int, values: Optional[List[str]], algs: List[str],
                 pack: bool, timeoutS: int, whPerServer: int, extra: Optional[List[str]] = None,
                 wanRttMs: float = WAN_RTT_MS) -> int:
    """extra: Deneva args appended to every trial's own (later args win in Deneva's parser); the caller picks a
    separate resultsRoot for them. wanRttMs: the emulated round-trip time of the wan experiment."""
    algs, skipped = ConfigTools.split(algs, workloadOf(exp))
    if skipped:
        ShellTools.log(f"{exp.value}: skipping {' '.join(skipped)} (YCSB only; {workloadOf(exp)} is not supported)")
    if not algs:
        return 0
    if exp in SCALING:
        phases = packViews(nodeCounts, size, pack)
    elif exp in (ProdExp.NetDelay, ProdExp.Wan):
        if size < NETDELAY_N:
            raise RuntimeError(f"{exp.value} needs {NETDELAY_N} servers + {NETDELAY_N} clients")
        phases = [[(NETDELAY_N, 0)]]
    else:
        phases = [[(max(nodeCounts), 0)]]
    lock = threading.Lock()
    total = [0]

    def runView(nOff: Tuple[int, int]):
        n, off = nOff
        if exp == ProdExp.Wan:
            e = wanExp(n, wanRttMs)
        else:
            e = scalingExp(exp, n, whPerServer) if exp in SCALING else fixedNodesExp(exp, n)
        if extra:
            e = replace(e, argsFor=lambda v, base=e.argsFor: list(base(v)) + list(extra))
        vals = values
        if values and exp == ProdExp.Wan:
            ShellTools.log("wan: --values ignored (the point is --wan-rtt-ms)")
            vals = None
        elif values:   # --values may name other experiments' values (e.g. with --exp all): keep the ones that apply
            if exp in SCALING or exp in (ProdExp.MultiPart, ProdExp.NetDelay):
                vals = [v for v in values if v in e.values]
            else:        # theta / update fraction: a number in [0, 1], spelled as in the folder names (e.g. 0.6)
                vals = [v for v in values if re.fullmatch(r"(0(\.\d+)?|1(\.0+)?)", v)]
            if not vals:
                choices = " ".join(e.values)
                ShellTools.log(f"{exp.value}: none of --values {values} apply (choose from {choices}); skipped")
                return
        view = viewFor(n, off, binDirOf(exp))
        view.up()
        if exp == ProdExp.Wan:
            view.applyWan(wanRttMs)
        try:
            done = Sweeper(view, resultsRoot, timeoutS).run(e, reps, vals, algs)
        finally:
            if exp == ProdExp.Wan:
                view.clearWan()
        with lock:
            total[0] += done

    for k, phase in enumerate(phases, 1):
        ShellTools.log(f"== {exp.value} phase {k}/{len(phases)}: " + ", ".join(f"n{n}@{o}" for n, o in phase))
        with ThreadPoolExecutor(len(phase)) as pool:
            for fut in [pool.submit(runView, v) for v in phase]:
                fut.result()
    return total[0]


def loadScaling(root: Path, exp: ProdExp, workload: str) -> Points:
    return ResultsTools.loadSweep(root / exp.value / workload, "n")


def calvinRunawayProd(root: Path) -> List[Tuple[str, List[int], int, bool]]:
    """Like ResultsTools.calvinRunaway, but the server count comes from the n<N> path component.
    60 s windows: a healthy sequencer sends ~12k batches per server (one per 5 ms)."""
    out = []
    for d in sorted(root.rglob("CALVIN_d*")):
        m = re.search(r"(?:^|/)n(\d+)/", str(d.relative_to(root)).replace("\\", "/"))
        if not d.is_dir() or not m:
            continue
        sums = [ResultsTools.parseSummary(d / f"{i}.out") for i in range(int(m.group(1)))]
        if any(s is None for s in sums):
            continue
        batches = [int(s.get("seq_batch_cnt", 0)) for s in sums]
        tput = int(sum(s.get("tput", 0) for s in sums))
        out.append((str(d.relative_to(root)), batches, tput, any(b > ResultsTools.RUNAWAY_LIMIT for b in batches)))
    return out


# _plotPanels: one panel per (title, points) with the local plots' style (mean without min/max, min-max band)
def _plotPanels(panels: List[Tuple[str, Points]], xlabel: str, out: Path, suptitle: str,
                log2x: bool) -> Optional[Path]:
    """Returns None (and writes nothing) when no panel has data yet."""
    from tools.src.Plotting import PlottingTools
    nonEmpty = [pts for _, pts in panels if pts]   # runs per point are counted per panel, not pooled
    if not nonEmpty:
        return None
    plt = PlottingTools.plt()
    fig, axes = plt.subplots(1, len(panels), figsize=(5.4 * len(panels), 4.6), squeeze=False)
    axes = axes[0]
    for ax, (title, pts) in zip(axes, panels):
        for alg in ResultsTools.ALG_ORDER:
            xs, ys, lo, hi = PlottingTools.series(pts, alg)
            if not xs:
                continue
            line, = ax.plot(xs, [y / 1000 for y in ys], marker="o", label=ResultsTools.ALG_LABEL.get(alg, alg))
            ax.fill_between(xs, [v / 1000 for v in lo], [v / 1000 for v in hi], color=line.get_color(), alpha=0.15,
                            linewidth=0)
        ticks = sorted({x for (_, x) in pts})
        if log2x and ticks:
            ax.set_xscale("log", base=2)
        if ticks:
            ax.set_xticks(ticks)
            ax.set_xticklabels([f"{t:g}" for t in ticks])
        ax.set_xlabel(xlabel)
        ax.set_ylabel("System throughput (thousand txn/s)")
        ax.set_ylim(bottom=0)
        ax.set_title(title, fontsize=10)
        ax.grid(True, alpha=0.3)
    for ax in axes:
        if ax.get_legend_handles_labels()[0]:
            ax.legend(ncol=2, fontsize=8)
            break
    stat = PlottingTools.statLine(max(nonEmpty, key=lambda p: max(len(v) for v in p.values())))
    fig.suptitle(f"{suptitle}\n{stat}", fontsize=10)
    fig.tight_layout()
    out.parent.mkdir(parents=True, exist_ok=True)
    fig.savefig(out, dpi=140)
    return out


def plotScaling(root: Path, exp: ProdExp, out: Path, setup: str, whPerServer: int) -> Optional[Path]:
    panels = [(TITLES[w], loadScaling(root, exp, w)) for w in scalingWorkloads(exp, 1, whPerServer)]
    return _plotPanels(panels, "Server nodes (clients = servers)", out,
                       f"{setup}. {exp.value} (paper {FIGURE[exp]} style), 10k txns in flight per server",
                       log2x=True)


def plotMultiPart(nDir: Path, out: Path, setup: str) -> Optional[Path]:
    pts = ResultsTools.loadSweep(nDir / "multipart", "p")
    return _plotPanels([(f"{nDir.name[1:]} servers", pts)], "Partitions accessed per transaction", out,
                       f"{setup}. Multi-partition (paper Fig 4 style): 16 requests/txn, theta=0.6, 50% update txns",
                       log2x=False)


# Table 2: emulated-WAN throughput next to the same protocols on the LAN
def wanRows(root: Path, rttMs: float) -> List[Tuple[str, Optional[float], Optional[List[float]], Optional[int]]]:
    """(alg, LAN mean, WAN throughputs over runs, paper) for every protocol with LAN or WAN results."""
    lanCsv = root / "scalability" / "medium" / f"n{WAN_N}" / "summary.csv"
    lan = ResultsTools.loadNetDelay(lanCsv) if lanCsv.exists() else {}
    wanCsv = wanExp(WAN_N, rttMs).csvFor(root, rttTag(rttMs))
    wan = ResultsTools.loadNetDelay(wanCsv) if wanCsv.exists() else {}
    rows = []
    for alg in ResultsTools.ALG_ORDER:
        lanTputs, wanTputs = lan.get((alg, 0.0)), wan.get((alg, 0.0))
        if lanTputs or wanTputs:
            rows.append((alg, ResultsTools.aggregate(lanTputs) if lanTputs else None, wanTputs or None,
                         PAPER_TABLE2.get(alg)))
    return rows


def wanTable(root: Path, rttMs: float) -> str:
    rows = wanRows(root, rttMs)
    if not any(w for _, _, w, _ in rows):
        return ""
    fmt = lambda v: "-" if v is None else f"{round(v):,}"
    lines = [f"Emulated WAN: {rttMs:g} ms RTT between (s0, c0) and (s1, c1); YCSB theta=0.6, 50% update txns, "
             f"{WAN_N} servers + {WAN_N} clients. WAN = mean without min/max over the runs (range in brackets). "
             f"LAN = scalability/medium/n{WAN_N} (same instance type and binaries, 1 run). Paper = Table 2 (real "
             "Virginia <-> California WAN over a VPN, m4.2xlarge; its LAN numbers exist only as Fig 5b's plot).", "",
             "| protocol | LAN txn/s | WAN txn/s | runs | WAN / LAN | paper Table 2 WAN txn/s |",
             "|---|---|---|---|---|---|"]
    for alg, l, w, paper in rows:
        wm = ResultsTools.aggregate(w) if w else None
        rng = f" ({round(min(w)):,}-{round(max(w)):,})" if w and len(w) > 1 else ""
        ratio = f"{wm / l:.2f}" if wm and l else "-"
        lines.append(f"| {ResultsTools.ALG_LABEL.get(alg, alg)} | {fmt(l)} | {fmt(wm)}{rng} | {len(w) if w else 0} "
                     f"| {ratio} | {fmt(paper)} |")
    return "\n".join(lines)


def plotWan(root: Path, rttMs: float, out: Path, setup: str) -> Optional[Path]:
    rows = [r for r in wanRows(root, rttMs) if r[2]]
    if not rows:
        return None
    from tools.src.Plotting import PlottingTools
    plt = PlottingTools.plt()
    agg = ResultsTools.aggregate
    labels = [ResultsTools.ALG_LABEL.get(a, a) for a, *_ in rows]
    xs = list(range(len(rows)))
    fig, (ax, axr) = plt.subplots(1, 2, figsize=(13, 4.8), gridspec_kw={"width_ratios": [3, 2]})
    lan = [(l or 0) / 1000 for _, l, _, _ in rows]
    wan = [agg(w) / 1000 for _, _, w, _ in rows]
    err = [[m - min(w) / 1000 for m, (_, _, w, _) in zip(wan, rows)],
           [max(w) / 1000 - m for m, (_, _, w, _) in zip(wan, rows)]]
    bw = 0.38
    ax.bar([x - bw / 2 for x in xs], lan, bw, label=f"LAN (n={WAN_N}, 8+8 scalability run)", color="#9aa5b1")
    ax.bar([x + bw / 2 for x in xs], wan, bw, yerr=err, capsize=3, label=f"emulated WAN, {rttMs:g} ms RTT",
           color="#2a6fdb")
    paper = [(x, p / 1000) for x, (_, _, _, p) in zip(xs, rows) if p]
    if paper:
        ax.scatter([x + bw / 2 for x, _ in paper], [v for _, v in paper], marker="D", color="#d1495b", zorder=5,
                   label="paper Table 2 (real WAN, other hardware)")
    ax.set_xticks(xs)
    ax.set_xticklabels(labels, rotation=20, fontsize=9)
    ax.set_ylabel("System throughput (thousand txn/s)")
    ax.set_title("Throughput", fontsize=10)
    ax.grid(True, axis="y", alpha=0.3)
    ax.set_ylim(0, max(lan + [max(w) / 1000 for _, _, w, _ in rows] + [v for _, v in paper]) * 1.4)   # legend room
    ax.legend(fontsize=8, loc="upper right", ncol=2)
    ratio = [(lab, agg(w) / l) for lab, (_, l, w, _) in zip(labels, rows) if l]
    axr.bar(range(len(ratio)), [r for _, r in ratio], color="#2a6fdb")
    for i, (_, r) in enumerate(ratio):
        axr.text(i, r + 0.01, f"{r:.2f}", ha="center", fontsize=8)
    axr.set_xticks(range(len(ratio)))
    axr.set_xticklabels([lab for lab, _ in ratio], rotation=20, fontsize=9)
    axr.set_ylabel("WAN throughput / LAN throughput")
    axr.set_ylim(0, max([1.0] + [r for _, r in ratio]) * 1.12)
    axr.set_title("Share of LAN throughput kept", fontsize=10)
    axr.grid(True, axis="y", alpha=0.3)
    nrep = max(len(w) for _, _, w, _ in rows)
    fig.suptitle(f"{setup}. Multi-region (paper Table 2 style): theta=0.6, 50% update txns, {WAN_N}+{WAN_N} nodes "
                 f"split into two emulated regions\nWAN bar = {'mean without min/max' if nrep >= 3 else 'mean'} of "
                 f"{nrep} runs, whiskers = min-max; LAN = 1 run", fontsize=10)
    fig.tight_layout()
    out.parent.mkdir(parents=True, exist_ok=True)
    fig.savefig(out, dpi=140)
    return out
