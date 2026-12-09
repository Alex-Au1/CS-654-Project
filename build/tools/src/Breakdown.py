from pathlib import Path
from statistics import mean
from typing import Dict, List, Optional, Tuple

from .Results import ResultsTools

Summary = Dict[str, float]

TIME_CATS = ["Useful Work", "Txn Manager", "CC Manager", "2PC", "Abort", "Idle"]   # bottom to top, as in the paper
LAT_CATS = ["Processing", "CC Blocking", "CC Manager", "Work Queue", "Message Queue", "Other", "Network"]
CAT_COLORS = {"Useful Work": "#4c72b0", "Txn Manager": "#55a868", "CC Manager": "#c44e52", "2PC": "#8172b2",
              "Abort": "#ccb974", "Idle": "#bbbbbb", "Processing": "#4c72b0", "CC Blocking": "#dd8452",
              "Work Queue": "#64b5cd", "Message Queue": "#8172b2", "Other": "#bbbbbb", "Network": "#937860"}
WORKLOADS = [("readonly", "Read-only (theta=0)"), ("medium", "Medium contention (theta=0.6, 50% updates)"),
             ("high", "High contention (theta=0.7, 50% updates)")]
LAT_CAP_S = 60.0   # upstream caps latencies at the 60 s measurement window


def serverSummaries(trialDir: Path, n: int) -> Optional[List[Summary]]:
    sums = [ResultsTools.parseSummary(trialDir / f"{i}.out") for i in range(n)]
    return None if any(s is None for s in sums) else sums


def timeBreakdown(sums: List[Summary]) -> Dict[str, float]:
    """Fraction of worker time per component (upstream time_breakdown, normalized)."""
    a = lambda k: mean(s.get(k, 0.0) for s in sums)
    msgTime = lambda t: a(f"proc_time_type{t}")   # 6 RFIN, 11 RACK_PREP, 12 RACK_FIN, 16 RPREPARE
    idle = a("worker_idle_time") + a("seq_idle_time") + a("sched_idle_time")
    cc = (a("txn_manager_time") + a("txn_validate_time") + a("seq_process_time") + a("seq_ack_time")
          + a("seq_prep_time") + a("calvin_sched_time"))
    twopc = msgTime(6) + msgTime(11) + msgTime(12) + msgTime(16) - a("txn_validate_time")
    if twopc > a("txn_cleanup_time"):
        twopc -= a("txn_cleanup_time")
    parts = {"Useful Work": a("txn_process_time"),
             "Txn Manager": a("txn_cleanup_time") + a("txn_table_release_time") + a("txn_table_get_time"),
             "CC Manager": cc, "2PC": max(twopc, 0.0), "Abort": a("abort_time"), "Idle": idle}
    total = sum(parts.values())
    return {k: (v / total if total > 0 else 0.0) for k, v in parts.items()}


def latencyBreakdown(sums: List[Summary], alg: str) -> Dict[str, float]:
    """Average latency (s) of a committed txn's final execution, by component (upstream latency_breakdown, "sa").
    As upstream: CALVIN divides by the sequenced txn count and has no message-queue term; Network is the
    measured network time capped at what is left of lscl_avg; Other is the rest. Negative leftovers -> 0."""
    s = lambda k: sum(x.get(k, 0.0) for x in sums)
    txn = s("seq_txn_cnt") if alg == "CALVIN" else s("txn_cnt")
    if txn <= 0:
        return {k: 0.0 for k in LAT_CATS}
    part = {"Processing": s("lat_short_process_time") / txn, "CC Blocking": s("lat_short_cc_block_time") / txn,
            "CC Manager": s("lat_short_cc_time") / txn, "Work Queue": s("lat_short_work_queue_time") / txn,
            "Message Queue": 0.0 if alg == "CALVIN" else (s("lat_short_msg_queue_time")
                                                          + s("lat_short_batch_time")) / txn}
    avgLat = mean(x.get("lscl_avg", 0.0) for x in sums)
    left = avgLat - sum(part.values())
    part["Network"] = max(0.0, min(s("lat_short_network_time") / txn, left))
    part["Other"] = max(0.0, left - part["Network"])
    return part


def p99Latency(sums: List[Summary]) -> float:
    return min(mean(x.get("fscl99", 0.0) for x in sums), LAT_CAP_S)


def _algs(root: Path, wl: str, n: int) -> List[str]:
    rep = root / wl / f"n{n}" / "rep1"
    present = {d.name.rsplit("_d", 1)[0] for d in rep.glob("*_d0")} if rep.is_dir() else set()
    return [a for a in ResultsTools.ALG_ORDER if a in present]


def _label(alg: str) -> str:
    return "OCC" if alg == "MAAT" else alg


def _stackBars(ax, algs: List[str], rows: List[Dict[str, float]], cats: List[str]):
    xs = range(len(algs))
    bottom = [0.0] * len(algs)
    for c in cats:
        vals = [r[c] for r in rows]
        ax.bar(xs, vals, bottom=bottom, color=CAT_COLORS[c], label=c, width=0.7, edgecolor="white", linewidth=0.4)
        bottom = [b + v for b, v in zip(bottom, vals)]
    ax.set_xticks(list(xs))
    ax.set_xticklabels([_label(a) for a in algs], rotation=35, ha="right", fontsize=8)
    ax.grid(True, axis="y", alpha=0.3)


def plotBreakdowns(scalRoot: Path, outDir: Path, setup: str) -> Tuple[List[Path], str]:
    """scalRoot = results/prod/scalability (<wl>/n<N>/rep1/<ALG>_d0/<id>.out). Writes fig6/7/8 PNGs into outDir and
    returns them with a markdown table of the plotted numbers."""
    from .Plotting import PlottingTools
    plt = PlottingTools.plt()
    ns = sorted({int(p.name[1:]) for p in scalRoot.glob("*/n*") if p.name[1:].isdigit()})
    if not ns:
        return [], ""
    nMax = ns[-1]
    written, md = [], []

    # Fig 6: time breakdown at the largest cluster
    fig, axes = plt.subplots(1, 3, figsize=(16, 4.8), sharey=True)
    md.append(f"#### Fig 6: share of worker time at n={nMax} (" + ", ".join(TIME_CATS) + ")")
    for ax, (wl, title) in zip(axes, WORKLOADS):
        algs, rows = [], []
        for alg in _algs(scalRoot, wl, nMax):
            sums = serverSummaries(scalRoot / wl / f"n{nMax}" / "rep1" / f"{alg}_d0", nMax)
            if sums:
                algs.append(alg)
                rows.append(timeBreakdown(sums))
        _stackBars(ax, algs, rows, TIME_CATS)
        ax.set_ylim(0, 1)
        ax.set_title(title, fontsize=10)
        md.append(f"\n{title}\n\n| protocol | " + " | ".join(TIME_CATS) + " |\n|---" * 1 + "|---" * len(TIME_CATS) + "|")
        md += [f"| {_label(a)} | " + " | ".join(f"{100 * r[c]:.0f}%" for c in TIME_CATS) + " |" for a, r in zip(algs, rows)]
    axes[0].set_ylabel("Fraction of worker time")
    h, l = axes[0].get_legend_handles_labels()
    fig.legend(h[::-1], l[::-1], loc="center right", fontsize=9)
    fig.suptitle(f"{setup}. Time breakdown (paper Fig 6 style), {nMax} servers", fontsize=10)
    fig.tight_layout(rect=(0, 0, 0.9, 1))
    out = outDir / "fig6_breakdown.png"
    fig.savefig(out, dpi=140)
    plt.close(fig)
    written.append(out)

    # Fig 7: 99%ile latency vs server count
    fig, axes = plt.subplots(1, 3, figsize=(16, 4.6))
    md.append("\n#### Fig 7: 99th-percentile latency, first start to final commit (s, capped at 60)")
    for ax, (wl, title) in zip(axes, WORKLOADS):
        table: Dict[str, Dict[int, float]] = {}
        for alg in ResultsTools.ALG_ORDER:
            xs, ys = [], []
            for n in ns:
                sums = serverSummaries(scalRoot / wl / f"n{n}" / "rep1" / f"{alg}_d0", n)
                if sums:
                    xs.append(n)
                    ys.append(p99Latency(sums))
            if xs:
                ax.plot(xs, ys, marker="o", label=ResultsTools.ALG_LABEL.get(alg, alg))
                table[alg] = dict(zip(xs, ys))
        ax.set_xscale("log", base=2)
        ax.set_xticks(ns)
        ax.set_xticklabels([str(n) for n in ns])
        ax.set_yscale("log")
        ax.set_xlabel("Server nodes (clients = servers)")
        ax.set_ylabel("99%ile latency (s, log scale)")
        ax.set_title(title, fontsize=10)
        ax.grid(True, alpha=0.3, which="both")
        md.append(f"\n{title}\n\n| protocol | " + " | ".join(f"n={n}" for n in ns) + " |\n|---" + "|---" * len(ns) + "|")
        md += [f"| {_label(a)} | " + " | ".join(f"{v[n]:.3g}" if n in v else "-" for n in ns) + " |"
               for a, v in table.items()]
    axes[0].legend(ncol=2, fontsize=8)
    fig.suptitle(f"{setup}. 99%ile latency (paper Fig 7 style)", fontsize=10)
    fig.tight_layout()
    out = outDir / "fig7_latency99.png"
    fig.savefig(out, dpi=140)
    plt.close(fig)
    written.append(out)

    # Fig 8: latency breakdown, medium contention, largest cluster
    wl, title = WORKLOADS[1]
    algs, rows = [], []
    for alg in _algs(scalRoot, wl, nMax):
        sums = serverSummaries(scalRoot / wl / f"n{nMax}" / "rep1" / f"{alg}_d0", nMax)
        if sums:
            algs.append(alg)
            rows.append(latencyBreakdown(sums, alg))
    fig, ax = plt.subplots(figsize=(8.5, 4.8))
    _stackBars(ax, algs, rows, LAT_CATS)
    ax.set_ylabel("Average latency (s)")
    h, l = ax.get_legend_handles_labels()
    ax.legend(h[::-1], l[::-1], fontsize=8, loc="upper left", bbox_to_anchor=(1.01, 1))
    ax.set_title(f"{title}, {nMax} servers", fontsize=10)
    fig.suptitle(f"{setup}.\nLatency breakdown of a txn's final execution (paper Fig 8 style)", fontsize=9)
    fig.tight_layout()
    out = outDir / "fig8_latency_breakdown.png"
    fig.savefig(out, dpi=140)
    plt.close(fig)
    written.append(out)
    md.append(f"\n#### Fig 8: average latency of the final execution at n={nMax}, {title} (ms)\n\n| protocol | "
              + " | ".join(LAT_CATS) + " | total |\n|---" + "|---" * (len(LAT_CATS) + 1) + "|")
    md += [f"| {_label(a)} | " + " | ".join(f"{1000 * r[c]:.1f}" for c in LAT_CATS) + f" | {1000 * sum(r.values()):.1f} |"
           for a, r in zip(algs, rows)]
    return written, "\n".join(md) + "\n"
