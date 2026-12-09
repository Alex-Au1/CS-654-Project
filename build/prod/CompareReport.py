#!/usr/bin/env python3
import argparse
import csv

import sys
from pathlib import Path
from typing import Dict, List, Optional, Tuple

PROD_DIR = Path(__file__).resolve().parent
BUILD_DIR = PROD_DIR.parent
sys.path.insert(0, str(BUILD_DIR))
sys.path.insert(0, str(PROD_DIR))

import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt


from ReportPlots import netdelaySeries, series, tput
from tools.src.Breakdown import p99Latency, serverSummaries

NEW = ["SUNDIAL", "BAMBOO", "WOUND_WAIT", "ARIA"]
OLD = ["NO_WAIT", "WAIT_DIE", "MAAT", "CALVIN"]
ALGS = NEW + OLD
LABEL = {"MAAT": "MAAT (OCC)"}
# newer = saturated solid lines; traditional = darker dashed lines
STYLE = {"SUNDIAL": ("#2b6fd6", "-"), "BAMBOO": ("#e8623a", "-"), "WOUND_WAIT": ("#f2a57f", "-"),
         "ARIA": ("#1fae7a", "-"), "NO_WAIT": ("#333333", "--"), "WAIT_DIE": ("#8a5cb8", "--"),
         "MAAT": ("#a07a2c", "--"), "CALVIN": ("#888888", "--")}
CSV_ALG = {"MAAT": ["MAAT", "OCC"]}   # summary.csv may name MAAT either way

# (column label, summary.csv relative to results/prod, delay_ms filter for netdelay or None)
REGIMES: List[Tuple[str, str, Optional[float]]] = [
    ("Read-only", "scalability/readonly/n8/summary.csv", None),
    ("theta 0.6", "n8/contention/z0.6/summary.csv", None),
    ("theta 0.7", "n8/contention/z0.7/summary.csv", None),
    ("theta 0.8", "n8/contention/z0.8/summary.csv", None),
    ("100% updates", "n8/updaterate/u1.0/summary.csv", None),
    ("2 partitions", "n8/multipart/p2/summary.csv", None),
    ("8 partitions", "n8/multipart/p8/summary.csv", None),
    ("10 ms delay*", "n2/netdelay/summary.csv", 10.0),
    ("100 ms delay*", "n2/netdelay/summary.csv", 100.0),
    ("WAN 62 ms*", "n2/wan/rtt62/summary.csv", None),
    ("TPC-C NewOrder", "tpcc/neworder/n8/summary.csv", None),
    ("TPC-C Payment", "tpcc/payment/n8/summary.csv", None),
    ("PPS", "pps/mix/n8/summary.csv", None),
]
PAIRS = [("SUNDIAL", "WAIT_DIE"), ("SUNDIAL", "MAAT"), ("SUNDIAL", "NO_WAIT"), ("BAMBOO", "WOUND_WAIT"),
         ("BAMBOO", "NO_WAIT"), ("ARIA", "CALVIN")]


def lookup(t: Dict[str, float], alg: str) -> Optional[float]:
    for name in CSV_ALG.get(alg, [alg]):
        if name in t:
            return t[name]
    return None


def regimeTput(root: Path) -> Dict[str, Dict[str, Optional[float]]]:
    """regime label -> alg -> txn/s (None = not run)."""
    out = {}
    for label, rel, delay in REGIMES:
        p = root / rel
        if delay is None:
            t = tput(p)
        else:
            t = {a: dict(pts).get(delay) for a, pts in netdelaySeries(p).items()}
            t = {a: v for a, v in t.items() if v is not None}
        out[label] = {a: lookup(t, a) for a in ALGS}
    return out


def fmt(v: Optional[float]) -> str:
    return "-" if v is None else f"{v:,.0f}"


def writeTable(base: Path, caption: str, header: List[str], rows: List[List[str]]):
    md = [caption, "", "| " + " | ".join(header) + " |", "|" + "---|" * len(header)]
    md += ["| " + " | ".join(r) + " |" for r in rows]
    base.with_suffix(".md").write_text("\n".join(md) + "\n", encoding="utf-8")
    with open(base.with_suffix(".csv"), "w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(header)
        w.writerows(rows)


def styledLines(ax, data: Dict[str, List[Tuple[float, float]]], pos):
    for alg in OLD + NEW:   # traditional underneath
        pts = sorted(data.get(alg) or data.get("OCC" if alg == "MAAT" else alg, []))
        if not pts:
            continue
        c, ls = STYLE[alg]
        ax.plot([pos(x) for x, _ in pts], [t for _, t in pts], marker="o", markersize=3.5, color=c, linestyle=ls,
                linewidth=2.4 if alg in NEW else 1.6, label=LABEL.get(alg, alg))


def finishLineChart(fig, ax, title: str, xlabel: str, out: Path):
    ax.set_yscale("log")
    ax.yaxis.set_major_formatter(matplotlib.ticker.FuncFormatter(
        lambda v, _: f"{v / 1000:g}k" if v >= 1000 else f"{v:g}"))
    ax.set_xlabel(xlabel)
    ax.set_ylabel("txn/s (log scale)")
    ax.grid(True, axis="y", alpha=0.3)
    for s in ("top", "right"):
        ax.spines[s].set_visible(False)
    h, l = ax.get_legend_handles_labels()
    order = [l.index(LABEL.get(a, a)) for a in NEW + OLD if LABEL.get(a, a) in l]
    ax.legend([h[i] for i in order], [l[i] for i in order], ncol=4, loc="upper center",
              bbox_to_anchor=(0.5, -0.16), frameon=False, fontsize=9,
              title="solid = newer (ported)      dashed = traditional", title_fontsize=9)
    ax.set_title(title, loc="left", fontsize=13, fontweight="bold", pad=12)
    fig.tight_layout()
    fig.savefig(out, dpi=150)
    plt.close(fig)


def plotContention(root: Path, out: Path):
    pts = [(float(d.name[1:]), d / "summary.csv") for d in sorted((root / "n8/contention").glob("z*"))]
    data = series(pts)
    fig, ax = plt.subplots(figsize=(9, 5.4))
    xs = sorted({x for v in data.values() for x, _ in v})
    styledLines(ax, data, lambda x: x)
    ax.set_xticks(xs)
    ax.set_xticklabels([f"{x:g}" for x in xs])
    finishLineChart(fig, ax, "Throughput vs contention (8 servers)", "Zipf skew theta (higher = more contention)", out)


def plotNetdelay(root: Path, out: Path):
    data = netdelaySeries(root / "n2/netdelay/summary.csv")
    xs = sorted({x for v in data.values() for x, _ in v})
    fig, ax = plt.subplots(figsize=(9, 5.4))
    styledLines(ax, data, lambda x: xs.index(x))
    ax.set_xticks(range(len(xs)))
    ax.set_xticklabels([f"{x:g}" for x in xs])
    finishLineChart(fig, ax, "Throughput vs network delay (2 servers)", "Added network delay (ms), evenly spaced",
                    out)


def ratioRows(reg: Dict[str, Dict[str, Optional[float]]]) -> List[Tuple[str, List[Optional[float]]]]:
    rows = []
    for a, b in PAIRS:
        rows.append((f"{a} / {LABEL.get(b, b)}",
                     [(reg[r][a] / reg[r][b]) if reg[r][a] and reg[r][b] else None for r, _, _ in REGIMES]))
    return rows


# Figure 2: one small chart per main point of the comparison, showing only the protocols and the axis that point
# needs. NO_WAIT (the Deneva paper's best) is the thin grey reference line where the point is about beating it.
REF = "#9a9a9a"


def _plotSeries(ax, data, alg, pos, ref=False, label=None):
    pts = sorted(data.get(alg, []))
    c, ls = (REF, ":") if ref else STYLE[alg]
    ax.plot([pos(x) for x, _ in pts], [t / 1000 for _, t in pts], color=c, linestyle=ls, marker="o",
            markersize=3 if ref else 4, linewidth=1.4 if ref else 2.6, label=label or LABEL.get(alg, alg))


def _tidy(ax, title, xlabel):
    ax.set_title(title, loc="left", fontsize=11.5, fontweight="bold")
    ax.set_xlabel(xlabel, fontsize=9.5)
    ax.set_ylabel("throughput (k txn/s)", fontsize=9.5)
    ax.set_ylim(bottom=0)
    ax.grid(True, axis="y", alpha=0.3)
    for s in ("top", "right"):
        ax.spines[s].set_visible(False)
    ax.legend(fontsize=9, frameon=False)


def plotPoints(root: Path, reg: Dict[str, Dict[str, Optional[float]]], out: Path):
    cont = series([(float(d.name[1:]), d / "summary.csv") for d in sorted((root / "n8/contention").glob("z*"))])
    nd = netdelaySeries(root / "n2/netdelay/summary.csv")
    ndx = sorted({x for v in nd.values() for x, _ in v})
    th = lambda x: x
    dl = lambda x: ndx.index(x)
    fig, axes = plt.subplots(2, 2, figsize=(12.5, 8.6))

    # SUNDIAL vs WAIT_DIE (same write locks, locked reads) and MAAT (dynamic timestamps, heavy validation)
    ax = axes[0][0]
    _plotSeries(ax, cont, "NO_WAIT", th, ref=True, label="NO_WAIT (reference)")
    _plotSeries(ax, cont, "MAAT", th)
    _plotSeries(ax, cont, "WAIT_DIE", th)
    _plotSeries(ax, cont, "SUNDIAL", th)
    _tidy(ax, "SUNDIAL vs WAIT_DIE and MAAT under contention",
          "Zipf skew theta (8 servers)  ->  more contention")

    # (b) early lock release: BAMBOO's gain over WOUND_WAIT grows with network delay, but never reaches NO_WAIT
    ax = axes[0][1]
    _plotSeries(ax, nd, "NO_WAIT", dl, ref=True, label="NO_WAIT (reference)")
    _plotSeries(ax, nd, "WAIT_DIE", dl)
    _plotSeries(ax, nd, "WOUND_WAIT", dl)
    _plotSeries(ax, nd, "BAMBOO", dl)
    ax.set_xticks(range(len(ndx)))
    ax.set_xticklabels([f"{x:g}" for x in ndx], fontsize=8.5)
    _tidy(ax, "BAMBOO vs WOUND_WAIT and WAIT_DIE",
          "added network delay, ms (2 servers, evenly spaced)")

    # (c) determinism: CALVIN flat, ARIA's batches fall with contention
    ax = axes[1][0]
    _plotSeries(ax, cont, "CALVIN", th)
    _plotSeries(ax, cont, "ARIA", th)
    _tidy(ax, "ARIA vs CALVIN under contention",
          "Zipf skew theta (8 servers)  ->  more contention")

    # (d) ARIA wins only where CALVIN must look up its rows first (PPS)
    ax = axes[1][1]
    groups = [("theta 0.6", "YCSB, theta = 0.6\n(rows known in advance)"),
              ("PPS", "PPS\n(rows found by reading)")]
    for i, alg in enumerate(["CALVIN", "ARIA"]):
        ax.bar([j + (i - 0.5) * 0.36 for j in range(len(groups))], [reg[g][alg] / 1000 for g, _ in groups],
               width=0.34, color=STYLE[alg][0], alpha=0.9 if alg == "ARIA" else 0.75, label=alg)
    ax.set_xticks(range(len(groups)))
    ax.set_xticklabels([lab for _, lab in groups], fontsize=9.5)
    _tidy(ax, "ARIA vs CALVIN: YCSB and PPS", "")

    fig.text(0.01, 0.005, "Single runs on EC2 m5.2xlarge; YCSB 50% update transactions unless marked. "
             "Linear scales.", fontsize=8.5, color="#666666")
    fig.tight_layout(rect=(0, 0.015, 1, 1), h_pad=2.2, w_pad=2.5)
    fig.savefig(out, dpi=150)
    plt.close(fig)


# Figure: where SUNDIAL's, WAIT_DIE's and MAAT's worker time goes as contention rises (Deneva's time breakdown, with
# the validation step split out of "CC Manager": MAAT's split again into waiting for its per-server validation
# semaphore and validating).
BD_CATS = [("Useful work", "#4c72b0"), ("Txn manager", "#55a868"), ("Other CC", "#d8a0a0"),
           ("Validation: checking", "#c44e52"), ("Validation: waiting for lock", "#7a1f22"), ("2PC", "#8172b2"),
           ("Abort", "#ccb974"), ("Idle", "#bbbbbb")]
BD_ALGS = ["SUNDIAL", "WAIT_DIE", "MAAT"]
BD_THETAS = [0.0, 0.6, 0.7]


def splitBreakdown(sums) -> Dict[str, float]:
    """Deneva's time breakdown (tools.src.Breakdown.timeBreakdown, same formulas) with txn_validate_time taken out
    of CC Manager (CALVIN's sequencer and scheduler stay in it, as upstream), and MAAT's semaphore wait (maat_cs_wait_time, part of txn_validate_time) shown on its own."""
    from statistics import mean
    a = lambda k: mean(s.get(k, 0.0) for s in sums)
    msg = lambda t: a(f"proc_time_type{t}")
    val, wait = a("txn_validate_time"), a("maat_cs_wait_time")
    twopc = msg(6) + msg(11) + msg(12) + msg(16) - val
    if twopc > a("txn_cleanup_time"):
        twopc -= a("txn_cleanup_time")
    parts = {"Useful work": a("txn_process_time"),
             "Txn manager": a("txn_cleanup_time") + a("txn_table_release_time") + a("txn_table_get_time"),
             "Other CC": (a("txn_manager_time") + a("seq_process_time") + a("seq_ack_time") + a("seq_prep_time")
                          + a("calvin_sched_time")),
             "Validation: checking": max(val - wait, 0.0),
             "Validation: waiting for lock": wait, "2PC": max(twopc, 0.0), "Abort": a("abort_time"),
             "Idle": a("worker_idle_time") + a("seq_idle_time") + a("sched_idle_time")}
    total = sum(parts.values())
    return {k: v / total for k, v in parts.items()}


def breakdownRows(trialDir, groups, algs, n: int) -> List[Dict[str, float]]:
    """One breakdown per (group, alg), group-major; trialDir(group, alg) -> the trial's directory."""
    rows = []
    for g in groups:
        for alg in algs:
            sums = serverSummaries(trialDir(g, alg), n)
            rows.append(splitBreakdown(sums) if sums else {c: 0.0 for c, _ in BD_CATS})
    return rows


def plotBreakdown(rows, groups, algs, groupLabel, title: str, note: str, out: Path):
    """Stacked worker-time bars, one group of algs per x group; categories that are zero everywhere are left out."""
    fig, ax = plt.subplots(figsize=(11, 5.2))
    xs, labels, groupMid = [], [], []
    x = 0.0
    for g in groups:
        start = x
        for alg in algs:
            xs.append(x)
            labels.append(LABEL.get(alg, alg).replace(" (OCC)", ""))
            x += 1
        groupMid.append(((start + x - 1) / 2, g))
        x += 0.8
    bottom = [0.0] * len(rows)
    for cat, color in BD_CATS:
        vals = [d[cat] * 100 for d in rows]
        if not any(v > 0.05 for v in vals):
            continue
        ax.bar(xs, vals, bottom=bottom, color=color, width=0.8, label=cat, edgecolor="white", linewidth=0.5)
        bottom = [b + v for b, v in zip(bottom, vals)]
    ax.set_xticks(xs)
    if len(algs) <= 3:
        ax.set_xticklabels(labels, fontsize=9.5)
    else:
        ax.set_xticklabels(labels, fontsize=8.5, rotation=30, ha="right")
    for mid, g in groupMid:
        ax.text(mid, -13 if len(algs) <= 3 else -22, groupLabel(g), ha="center", fontsize=10.5, fontweight="bold")
    ax.set_ylim(0, 100)
    ax.set_ylabel("share of worker time (%)")
    ax.set_title(title, loc="left", fontsize=13, fontweight="bold")
    h, l = ax.get_legend_handles_labels()
    ax.legend(h[::-1], l[::-1], loc="center left", bbox_to_anchor=(1.01, 0.5), frameon=False, fontsize=9)
    for s in ("top", "right"):
        ax.spines[s].set_visible(False)
    fig.text(0.01, 0.01, note, fontsize=8.5, color="#666666")
    fig.tight_layout(rect=(0, 0.06, 1, 1))
    fig.savefig(out, dpi=150)
    plt.close(fig)


def plotSundialBreakdown(root: Path, out: Path):
    rows = breakdownRows(lambda th, alg: root / "n8/contention" / f"z{th}" / "rep1" / f"{alg}_d0",
                         BD_THETAS, BD_ALGS, 8)
    plotBreakdown(rows, BD_THETAS, BD_ALGS, lambda th: f"theta = {th:g}",
                  "Worker time breakdown: SUNDIAL, WAIT_DIE and MAAT (8 servers)",
                  "YCSB 50% update transactions, mean over the 8 servers, single runs. Source: "
                  "results/prod/n8/contention/z*/rep1/<ALG>_d0/*.out", out)


# Figure: where BAMBOO's, WOUND_WAIT's, WAIT_DIE's and NO_WAIT's worker time goes as network delay grows (2 servers)
BB_ALGS = ["BAMBOO", "WOUND_WAIT", "WAIT_DIE", "NO_WAIT"]
BB_DELAYS = [0, 10, 100]


def plotBambooBreakdown(root: Path, out: Path):
    rows = breakdownRows(lambda d, alg: root / "n2/netdelay" / "rep1" / f"{alg}_d{d:g}", BB_DELAYS, BB_ALGS, 2)
    plotBreakdown(rows, BB_DELAYS, BB_ALGS, lambda d: f"{d:g} ms added delay",
                  "Worker time breakdown: BAMBOO, WOUND_WAIT, WAIT_DIE and NO_WAIT (2 servers)",
                  "YCSB theta = 0.6, 50% update transactions, mean over the 2 servers, single runs. Source: "
                  "results/prod/n2/netdelay/rep1/<ALG>_d<ms>/*.out", out)


# Figure: where ARIA's and CALVIN's worker time goes as contention rises (8 servers) and on PPS
AC_ALGS = ["ARIA", "CALVIN"]
AC_GROUPS = [0.0, 0.6, 0.7, "PPS"]


def plotAriaBreakdown(root: Path, out: Path):
    def trial(g, alg):
        if g == "PPS":
            return root / "pps/mix/n8/rep1" / f"{alg}_d0"
        return root / "n8/contention" / f"z{g}" / "rep1" / f"{alg}_d0"
    rows = breakdownRows(trial, AC_GROUPS, AC_ALGS, 8)
    plotBreakdown(rows, AC_GROUPS, AC_ALGS, lambda g: "PPS" if g == "PPS" else f"YCSB theta = {g:g}",
                  "Worker time breakdown: ARIA and CALVIN (8 servers)",
                  "YCSB 50% update transactions and PPS, mean over the 8 servers, single runs. Source: "
                  "results/prod/n8/contention/z*/rep1 and pps/mix/n8/rep1, <ALG>_d0/*.out", out)


def latencyRows(root: Path, n: int = 8) -> List[List[str]]:
    rows = []
    for wl, label in [("readonly", "Read-only"), ("medium", "theta 0.6"), ("high", "theta 0.7")]:
        row = [label]
        for a in ALGS:
            sums = serverSummaries(root / "scalability" / wl / f"n{n}" / "rep1" / f"{a}_d0", n)
            row.append(f"{p99Latency(sums):.2f} s" if sums else "-")
        rows.append(row)
    return rows


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--results", type=Path, default=BUILD_DIR.parent / "results" / "prod")
    ap.add_argument("--graphs", type=Path, default=BUILD_DIR.parent / "results" / "graphs")
    ap.add_argument("--tables", type=Path, default=BUILD_DIR.parent / "results" / "tables")
    a = ap.parse_args()
    a.graphs.mkdir(parents=True, exist_ok=True)
    a.tables.mkdir(parents=True, exist_ok=True)
    reg = regimeTput(a.results)

    plotContention(a.results, a.graphs / "compare_contention.png")
    plotNetdelay(a.results, a.graphs / "compare_netdelay.png")
    plotPoints(a.results, reg, a.graphs / "compare_pairs.png")
    plotSundialBreakdown(a.results, a.graphs / "compare_sundial_breakdown.png")
    plotBambooBreakdown(a.results, a.graphs / "compare_bamboo_breakdown.png")
    plotAriaBreakdown(a.results, a.graphs / "compare_aria_breakdown.png")

    cols = [r for r, _, _ in REGIMES]
    writeTable(a.tables / "compare_regimes",
               "Throughput (txn/s) of all eight protocols per regime; 8 servers + 8 clients unless * (2 + 2). "
               "Mean of the reps (min and max dropped from 3 on); single runs except the WAN (5). "
               "Source: results/prod/<regime>/summary.csv (see REGIMES in CompareReport.py)",
               ["Protocol"] + cols, [[LABEL.get(x, x)] + [fmt(reg[r][x]) for r in cols] for x in ALGS])
    writeTable(a.tables / "compare_ratios",
               "Newer protocol's throughput divided by a traditional protocol's, per regime (> 1 = newer wins).",
               ["Comparison"] + cols,
               [[name] + ["-" if v is None else f"{v:.2f}" for v in r] for name, r in ratioRows(reg)])
    writeTable(a.tables / "compare_latency",
               "99th-percentile latency, first start to final commit (capped at 60 s), 8 servers + 8 clients, YCSB "
               "50% updates. Source: scalability/<workload>/n8/rep1/<ALG>_d0/*.out",
               ["Workload"] + [LABEL.get(x, x) for x in ALGS], latencyRows(a.results))
    for f in ["compare_contention.png", "compare_netdelay.png", "compare_pairs.png",
              "compare_sundial_breakdown.png", "compare_bamboo_breakdown.png", "compare_aria_breakdown.png"]:
        print(f"wrote {a.graphs / f}")
    for f in ["compare_regimes", "compare_ratios", "compare_latency"]:
        print(f"wrote {a.tables / f}.md, .csv")


if __name__ == "__main__":
    main()
