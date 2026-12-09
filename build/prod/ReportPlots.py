#!/usr/bin/env python3
import argparse
import csv
import sys
from pathlib import Path
from statistics import mean
from typing import Dict, List, Tuple

PROD_DIR = Path(__file__).resolve().parent
BUILD_DIR = PROD_DIR.parent
sys.path.insert(0, str(BUILD_DIR))

import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt

from tools.src.Breakdown import TIME_CATS, serverSummaries, timeBreakdown

NEW_ALGS = ["SUNDIAL", "BAMBOO", "ARIA"]
REF_ALG = "NO_WAIT"
COLORS = {"SUNDIAL": "#2b6fd6", "BAMBOO": "#e8623a", "ARIA": "#1fae7a", "NO_WAIT": "#b8b8ae", "WOUND_WAIT": "#b8b8ae"}
CHARTS = ["contention", "netdelay", "breakdown", "multipart", "latency"]


def tput(csvPath: Path) -> Dict[str, float]:
    reps: Dict[str, List[float]] = {}
    with open(csvPath, newline="") as f:
        for row in csv.DictReader(f):
            reps.setdefault(row["alg"], []).append(float(row["tput_total"]))
    out = {}
    for alg, v in reps.items():
        v = sorted(v)
        out[alg] = mean(v[1:-1] if len(v) >= 3 else v)
    return out


def series(points: List[Tuple[float, Path]]) -> Dict[str, List[Tuple[float, float]]]:
    out: Dict[str, List[Tuple[float, float]]] = {}
    for x, p in points:
        for alg, t in tput(p).items():
            out.setdefault(alg, []).append((x, t))
    return out


def netdelaySeries(csvPath: Path) -> Dict[str, List[Tuple[float, float]]]:
    reps: Dict[Tuple[str, float], List[float]] = {}
    with open(csvPath, newline="") as f:
        for row in csv.DictReader(f):
            reps.setdefault((row["alg"], float(row["delay_ms"])), []).append(float(row["tput_total"]))
    out: Dict[str, List[Tuple[float, float]]] = {}
    for (alg, d), v in sorted(reps.items(), key=lambda kv: kv[0][1]):
        v = sorted(v)
        out.setdefault(alg, []).append((d, mean(v[1:-1] if len(v) >= 3 else v)))
    return out


def lineChart(data: Dict[str, List[Tuple[float, float]]], title: str, xlabel: str, out: Path, logY: bool,
              evenX: bool = False, vline: Tuple[float, str] = None):
    fig, ax = plt.subplots(figsize=(9, 4.8))
    xs = sorted({x for pts in data.values() for x, _ in pts})
    pos = (lambda x: xs.index(x)) if evenX else (lambda x: x)
    for alg in [REF_ALG] + NEW_ALGS:
        if alg not in data:
            continue
        pts = sorted(data[alg])
        ref = alg == REF_ALG
        ax.plot([pos(x) for x, _ in pts], [t for _, t in pts], marker="o", markersize=4,
                color=COLORS[alg], linewidth=1.5 if ref else 2.5, linestyle="--" if ref else "-", label=alg)
    if logY:
        ax.set_yscale("log")

    # line-end labels, pushed apart (top to bottom) so none overlaps the next
    ends = [(alg, pos(max(data[alg])[0]), max(data[alg])[1]) for alg in [REF_ALG] + NEW_ALGS if alg in data]
    toPt = 72.0 / fig.dpi
    ys = {a: ax.transData.transform((x, y))[1] * toPt for a, x, y in ends}
    prev, shift = None, {}

    for a, _, _ in sorted(ends, key=lambda e: -ys[e[0]]):
        want = ys[a] if prev is None else min(ys[a], prev - 11)
        shift[a], prev = want - ys[a], want

    for a, x, y in ends:
        ref = a == REF_ALG
        ax.annotate(a, (x, y), xytext=(8, shift[a]), textcoords="offset points", va="center",
                    color="#666666" if ref else COLORS[a], fontweight="normal" if ref else "bold")
    if evenX:
        ax.set_xticks(range(len(xs)))
        ax.set_xticklabels([f"{x:g}" for x in xs])
    else:
        ax.set_xticks(xs)
        ax.set_xticklabels([f"{x:g}" for x in xs])

    if vline:
        ax.axvline(pos(vline[0]), color="#999999", linestyle=":", linewidth=1)
        ax.text(pos(vline[0]), ax.get_ylim()[1], " " + vline[1], va="top", color="#555555", fontsize=9)
    ax.yaxis.set_major_formatter(matplotlib.ticker.FuncFormatter(lambda v, _: f"{v / 1000:g}k" if v else "0"))
    ax.set_xlabel(xlabel)
    ax.set_ylabel("txn/s")
    ax.grid(True, axis="y", alpha=0.3)

    for s in ("top", "right"):
        ax.spines[s].set_visible(False)
    ax.set_title(title, loc="left", fontsize=13, fontweight="bold", pad=14)

    fig.tight_layout()
    fig.savefig(out, dpi=150)
    plt.close(fig)


def plotContention(root: Path, out: Path):
    pts = [(float(d.name[1:]), d / "summary.csv") for d in sorted((root / "n8/contention").glob("z*"))]
    lineChart(series(pts), "Throughput vs contention", "Zipf skew theta (higher = more contention)", out, logY=True)


def plotNetdelay(root: Path, out: Path):
    lineChart(netdelaySeries(root / "n2/netdelay/summary.csv"), "Throughput vs network delay",
              "Added network delay (ms), evenly spaced", out,
              logY=False, evenX=True, vline=(2.5, "SUNDIAL overtakes BAMBOO"))


def plotMultipart(root: Path, out: Path):
    pts = [(float(d.name[1:]), d / "summary.csv") for d in sorted((root / "n8/multipart").glob("p*"))]
    lineChart(series(pts), "Throughput vs partitions per transaction", "Partitions accessed per transaction", out, logY=True)


def plotBreakdown(root: Path, out: Path, n: int = 8):
    algs = NEW_ALGS[:2] + ["WOUND_WAIT"] + NEW_ALGS[2:]
    rows = {}
    for alg in algs:
        sums = serverSummaries(root / "scalability/high" / f"n{n}" / "rep1" / f"{alg}_d0", n)
        if sums:
            rows[alg] = timeBreakdown(sums)
    colors = {"Useful Work": "#a9a99c", "Txn Manager": "#c9c9bf", "CC Manager": "#dcdcd4", "2PC": "#ecece6",
              "Abort": "#de6b6b", "Idle": "#9caec6"}
    fig, ax = plt.subplots(figsize=(9, 3.8))
    names = list(rows)[::-1]
    for i, alg in enumerate(names):
        left = 0.0
        for c in TIME_CATS:
            v = rows[alg][c]
            ax.barh(i, v, left=left, color=colors[c], edgecolor="white", label=c if i == 0 else None)
            if v >= 0.05:
                ax.text(left + v / 2, i, f"{100 * v:.0f}%", ha="center", va="center", fontsize=9,
                        fontweight="bold" if c == "Idle" else "normal")
            left += v
    ax.set_yticks(range(len(names)))
    ax.set_yticklabels(names, fontweight="bold")
    ax.set_xlim(0, 1)
    ax.set_xticks([])
    for s in ("top", "right", "bottom", "left"):
        ax.spines[s].set_visible(False)
    ax.legend(ncol=6, loc="upper left", bbox_to_anchor=(0, 0.0), frameon=False, fontsize=9)
    ax.set_title(f"Worker time breakdown at theta = 0.7 ({n} servers)", loc="left", fontsize=13,
                 fontweight="bold", pad=10)
    fig.tight_layout()
    fig.savefig(out, dpi=150)
    plt.close(fig)


def latencyPercentiles(sums: List[Dict[str, float]]) -> Dict[str, float]:
    """Mean over the servers of each logged latency percentile (fscl<p>: first start to final commit, s), as
    tools.src.Breakdown.p99Latency does for p99. Deneva logs percentiles, not samples."""
    keys = ["fscl1", "fscl10", "fscl25", "fscl50", "fscl75", "fscl90", "fscl99", "fscl_avg"]
    return {k: mean(s.get(k, 0.0) for s in sums) for k in keys}


def plotLatency(root: Path, out: Path, n: int = 8):
    """Box plot of latency from the logged percentiles: box 25th-75th, line = median, whiskers 10th-90th,
    triangle = 99th, diamond = mean. One panel per contention level; WOUND_WAIT (grey) is BAMBOO's baseline."""
    wls = [("medium", "theta = 0.6"), ("high", "theta = 0.7")]
    base = "WOUND_WAIT"   # BAMBOO without early lock release
    algs = NEW_ALGS + [base]
    fig, axes = plt.subplots(1, len(wls), figsize=(9, 4.8), sharey=True)
    for ax, (wl, label) in zip(axes, wls):
        for i, alg in enumerate(algs):
            sums = serverSummaries(root / "scalability" / wl / f"n{n}" / "rep1" / f"{alg}_d0", n)
            if not sums:
                continue
            p = latencyPercentiles(sums)
            ref = alg == base
            c = COLORS[alg]
            ax.bxp([{"med": p["fscl50"], "q1": p["fscl25"], "q3": p["fscl75"], "whislo": p["fscl10"],
                     "whishi": p["fscl90"], "fliers": [], "label": alg}], positions=[i], widths=0.55,
                   showfliers=False, patch_artist=True,
                   boxprops=dict(facecolor=c, alpha=0.35 if ref else 0.6, edgecolor=c, linewidth=1.5),
                   medianprops=dict(color="#222222", linewidth=2), whiskerprops=dict(color=c, linewidth=1.5),
                   capprops=dict(color=c, linewidth=1.5))
            ax.plot(i, p["fscl99"], marker="^", color=c, markersize=8, markeredgecolor="#222222", linestyle="")
            ax.plot(i, p["fscl_avg"], marker="D", color="white", markersize=6, markeredgecolor="#222222",
                    linestyle="")
            ax.annotate(f"{p['fscl99']:.3g} s", (i, p["fscl99"]), xytext=(0, 7), textcoords="offset points",
                        ha="center", fontsize=8, color="#444444")
        ax.set_yscale("log")
        ax.set_title(label, fontsize=11)
        ax.set_xticks(range(len(algs)))
        ax.set_xticklabels(algs, fontweight="bold")
        for t, alg in zip(ax.get_xticklabels(), algs):
            t.set_color("#666666" if alg == base else COLORS[alg])
        ax.grid(True, axis="y", alpha=0.3)
        for s in ("top", "right"):
            ax.spines[s].set_visible(False)
    axes[0].set_ylabel("latency, first start to final commit (s, log)")
    axes[0].yaxis.set_major_formatter(matplotlib.ticker.FuncFormatter(lambda v, _: f"{v:g}"))
    axes[0].set_ylim(top=axes[0].get_ylim()[1] * 2)
    handles = [matplotlib.patches.Patch(facecolor="#bbbbbb", edgecolor="#888888", label="25th-75th, line = median"),
               matplotlib.lines.Line2D([], [], color="#888888", label="whiskers: 10th-90th"),
               matplotlib.lines.Line2D([], [], marker="^", color="#bbbbbb", markeredgecolor="#222222",
                                       linestyle="", label="99th"),
               matplotlib.lines.Line2D([], [], marker="D", color="white", markeredgecolor="#222222",
                                       linestyle="", label="mean")]
    fig.legend(handles=handles, ncol=4, loc="lower center", frameon=False, fontsize=9)
    fig.suptitle(f"Transaction latency ({n} servers)", x=0.01, ha="left", fontsize=13, fontweight="bold")
    fig.tight_layout(rect=(0, 0.06, 1, 1))
    fig.savefig(out, dpi=150)
    plt.close(fig)


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("charts", nargs="*", help=f"any of {' '.join(CHARTS)} (default: all)")
    ap.add_argument("--results", type=Path, default=BUILD_DIR.parent / "results" / "prod")
    ap.add_argument("--out", type=Path, default=BUILD_DIR.parent / "results" / "graphs")
    a = ap.parse_args()
    bad = [c for c in a.charts if c not in CHARTS]
    if bad:
        ap.error(f"unknown chart(s) {' '.join(bad)}; choose from {' '.join(CHARTS)}")
    out = a.out
    out.mkdir(parents=True, exist_ok=True)
    fns = {"contention": plotContention, "netdelay": plotNetdelay, "breakdown": plotBreakdown,
           "multipart": plotMultipart, "latency": plotLatency}
    for c in a.charts or CHARTS:
        p = out / f"report_{c}.png"
        fns[c](a.results, p)
        print(f"wrote {p}")


if __name__ == "__main__":
    main()
