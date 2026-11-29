from pathlib import Path

from .Experiments import ExperimentKind
from .Results import Points, ResultsTools


# PlottingTools: paper-style figures (Fig 9 network delay, Fig 2/3 sweeps) plus the helpers prod plots reuse
class PlottingTools:
    SETUP = "Deneva YCSB, 2 servers + 2 clients (2 cores each)"
    ZERO_X = 0.03   # where delay=0 is drawn on a log axis

    SWEEP_SPECS = {   # prefix, x scale, x label, title
        ExperimentKind.Contention: ("z", 1, "Skew factor (Zipf theta)",
                                    "Contention (paper Fig 2): 50% update txns, 10k in flight per server, 0 ms delay"),
        ExperimentKind.UpdateRate: ("u", 100, "% of update transactions (5 reads + 5 writes; the rest are 10 reads)",
                                    "Update rate (paper Fig 3): theta=0.6, 10k in flight per server, 0 ms delay"),
    }

    @staticmethod
    def plt():
        import matplotlib   # imported lazily: only plotting needs it (use ~/deneva-build/venv/bin/python)
        matplotlib.use("Agg")
        import matplotlib.pyplot as plt
        return plt

    @staticmethod
    def statLine(pts: Points) -> str:
        nrep = max(len(v) for v in pts.values())
        return f"line = {'mean without min/max' if nrep >= 3 else 'mean'} of {nrep} runs, band = min-max"

    # series: one protocol's x values, aggregated line, and min/max band
    @staticmethod
    def series(pts: Points, alg: str):
        xs = sorted(x for (a, x) in pts if a == alg)
        agg = ResultsTools.aggregate
        return xs, [agg(pts[(alg, x)]) for x in xs], [min(pts[(alg, x)]) for x in xs], [max(pts[(alg, x)]) for x in xs]

    # plotNetDelay: paper Fig 9 style; absolute throughput plus each protocol normalised to its 0 ms value
    @staticmethod
    def plotNetDelay(csvPath: Path, out: Path, setup: str = SETUP) -> Path:
        plt = PlottingTools.plt()
        label = ResultsTools.ALG_LABEL
        zeroX = PlottingTools.ZERO_X
        pts = ResultsTools.loadNetDelay(csvPath)
        fig, (ax, axn) = plt.subplots(1, 2, figsize=(12, 4.4))
        for alg in ResultsTools.ALG_ORDER:
            xs, ys, lo, hi = PlottingTools.series(pts, alg)
            if not xs:
                continue
            px = [x if x > 0 else zeroX for x in xs]
            line, = ax.plot(px, [y / 1000 for y in ys], marker="o", label=label.get(alg, alg))
            ax.fill_between(px, [v / 1000 for v in lo], [v / 1000 for v in hi], color=line.get_color(),
                            alpha=0.15, linewidth=0)
            if 0.0 in xs:
                b = ys[xs.index(0.0)]
                axn.plot(px, [y / b for y in ys], marker="o", label=label.get(alg, alg))
                axn.fill_between(px, [v / b for v in lo], [v / b for v in hi], color=line.get_color(),
                                 alpha=0.15, linewidth=0)
        ticks = [zeroX] + sorted({x for (_, x) in pts if x > 0})
        for a in (ax, axn):
            a.set_xscale("log")
            a.set_xticks(ticks)
            a.set_xticklabels(["0"] + [f"{t:g}" for t in ticks[1:]])
            a.axvspan(0.1, 10, color="grey", alpha=0.08, label="paper Fig 9 range")
            a.set_xlabel("Server-to-server delay (ms, log scale)")
            a.grid(True, which="major", alpha=0.3)
            a.set_ylim(bottom=0)
        ax.set_ylabel("System throughput (thousand txn/s)")
        ax.set_title("Absolute throughput")
        axn.set_ylabel("Throughput / throughput at 0 ms")
        axn.set_title("Normalised to each protocol's 0 ms value")
        axn.legend(ncol=2, fontsize=8, loc="lower left")
        fig.suptitle(f"{setup}, theta=0.6, 50% update txns, 10k txns in flight per server\n"
                     + PlottingTools.statLine(pts), fontsize=10)
        fig.tight_layout()
        fig.savefig(out, dpi=140)
        return out

    # plotSweep: paper Fig 2 / Fig 3 style; linear and log panels
    @staticmethod
    def plotSweep(kind: ExperimentKind, root: Path, out: Path, setup: str = SETUP) -> Path:
        plt = PlottingTools.plt()
        prefix, scale, xlabel, title = PlottingTools.SWEEP_SPECS[kind]
        pts = ResultsTools.loadSweep(root, prefix, scale)
        fig, (ax, axl) = plt.subplots(1, 2, figsize=(12, 4.4))
        for alg in ResultsTools.ALG_ORDER:
            xs, ys, lo, hi = PlottingTools.series(pts, alg)
            if not xs:
                continue
            for a in (ax, axl):
                line, = a.plot(xs, [y / 1000 for y in ys], marker="o", label=ResultsTools.ALG_LABEL.get(alg, alg))
                a.fill_between(xs, [v / 1000 for v in lo], [v / 1000 for v in hi], color=line.get_color(),
                               alpha=0.15, linewidth=0)
        for a in (ax, axl):
            a.set_xlabel(xlabel)
            a.grid(True, alpha=0.3)
        ax.set_ylabel("System throughput (thousand txn/s)")
        ax.set_ylim(bottom=0)
        ax.set_title("Linear scale")
        axl.set_yscale("log")
        axl.set_ylabel("System throughput (thousand txn/s, log)")
        axl.set_title("Log scale")
        ax.legend(ncol=2, fontsize=8)
        fig.suptitle(f"{setup}. {title}\n" + PlottingTools.statLine(pts), fontsize=10)
        fig.tight_layout()
        fig.savefig(out, dpi=140)
        return out
