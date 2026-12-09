#!/usr/bin/env python3
import argparse
import csv
import re
import sys
from pathlib import Path
from statistics import mean
from typing import Callable, Dict, List, Optional, Tuple

PROD_DIR = Path(__file__).resolve().parent
BUILD_DIR = PROD_DIR.parent
sys.path.insert(0, str(BUILD_DIR))
sys.path.insert(0, str(PROD_DIR))

from ReportPlots import NEW_ALGS, latencyPercentiles, tput
from tools.src.Breakdown import TIME_CATS, latencyBreakdown, p99Latency, serverSummaries, timeBreakdown

Table = Tuple[str, List[str], List[List[str]]]   # (caption, header, rows)
TABLES = ["writerate", "writerate_counters", "latency", "latency_retries", "aria_aborts", "tpcc_pps", "counters", "breakdown", "netdelay_counters", "wan"]


def num(v: float) -> str:
    return f"{v:,.0f}"


def scalDir(root: Path, wl: str, n: int, alg: str) -> Path:
    return root / "scalability" / wl / f"n{n}" / "rep1" / f"{alg}_d0"


def tableWriterate(root: Path) -> Table:
    rows = []
    for d in sorted((root / "n8/updaterate").glob("u*")):
        t = tput(d / "summary.csv")
        rows.append([f"{100 * float(d.name[1:]):.0f}%"] + [num(t[a]) if a in t else "-" for a in NEW_ALGS])
    return ("Throughput vs share of update transactions, 8 servers + 8 clients, YCSB theta = 0.6 (txn/s). "
            "Source: n8/updaterate/u*/summary.csv",
            ["Update transactions"] + [f"{a} (txn/s)" for a in NEW_ALGS], rows)


def tableLatency(root: Path, n: int = 8) -> Table:
    def stat(wl: str, f: Callable) -> List[str]:
        out = []
        for a in NEW_ALGS:
            sums = serverSummaries(scalDir(root, wl, n, a), n)
            out.append(f(sums, a) if sums else "-")
        return out
    p99 = lambda s, a: f"{p99Latency(s):.2f} s"
    avg = lambda s, a: f"{1000 * mean(x.get('fscl_avg', 0.0) for x in s):,.0f} ms"
    rows = [["99th percentile, theta = 0.6"] + stat("medium", p99),
            ["Average, theta = 0.6"] + stat("medium", avg),
            ["99th percentile, theta = 0.7"] + stat("high", p99)]
    return (f"Latency, {n} servers + {n} clients, YCSB 50% updates, first start to final commit (retries included; "
            "fscl99 capped at 60 s, fscl_avg). Deneva's last-start latency (lscl) equals fscl in every run, so the "
            "final attempt cannot be split out. "
            f"Source: scalability/{{medium,high}}/n{n}/rep1/<ALG>_d0/*.out",
            [f"Latency ({n} servers)"] + NEW_ALGS, rows)


def tableLatencyRetries(root: Path, n: int = 8) -> Table:
    rows = []
    for wl, label in [("medium", "theta = 0.6"), ("high", "theta = 0.7")]:
        for a in ["SUNDIAL", "BAMBOO", "WOUND_WAIT"]:
            sums = serverSummaries(scalDir(root, wl, n, a), n)
            if not sums:
                continue
            tot = lambda k: sum(x.get(k, 0.0) for x in sums)
            p = latencyPercentiles(sums)
            uniq = tot("unique_txn_abort_cnt")
            rows.append([label, a, f"{100 * uniq / tot('txn_cnt'):.1f}%",
                         f"{tot('local_txn_abort_cnt') / uniq:.1f}" if uniq else "-"]
                        + [f"{p[k]:.2f} s" for k in ("fscl50", "fscl75", "fscl90", "fscl99")])
    return (f"Retries vs latency tail, {n} servers + {n} clients, YCSB 50% updates. Aborted share = committed "
            "transactions that aborted at least once; aborts per such transaction = home-server aborts / that count. "
            "Latency = first start to final commit, mean of the servers' percentiles. "
            f"Source: scalability/{{medium,high}}/n{n}/rep1/<ALG>_d0/*.out",
            ["Contention", "Protocol", "Commits that aborted at least once", "Aborts per such transaction",
             "Median", "75th", "90th", "99th"], rows)


def tableAriaAborts(root: Path, n: int = 8) -> Table:
    wls = [("medium", "theta = 0.6"), ("high", "theta = 0.7")]
    cols = []
    for wl, _ in wls:
        c = protoCounters(scalDir(root, wl, n, "ARIA"), n) or {}
        sums = serverSummaries(scalDir(root, wl, n, "ARIA"), n)
        p = latencyPercentiles(sums) if sums else {}
        secs = sum(c.get(k, 0.0) for k in ("exec_s", "exec_barrier_s", "commit_s", "commit_barrier_s"))
        att, waw, raw = c.get("batch_txns", 0.0), c.get("abort_waw", 0.0), c.get("abort_raw", 0.0)
        ep = c.get("epochs", 0.0)
        tail = {k: mean(s.get(k, 0.0) for s in sums) for k in ("fscl98", "fscl100")} if sums else {}
        cols.append([f"{ep:.0f}", f"{secs / ep:.2f} s" if ep else "-",
                     num(att), f"{c.get('retries', 0) / ep:.0f}" if ep else "-",
                     num(waw), num(raw), f"{100 * (waw + raw) / att:.0f}%" if att else "-",
                     num(c.get("commits", 0)), num(c.get("ro_commits", 0)), num(c.get("reordered", 0))]
                    + [f"{p[k]:.3g} s" if p else "-" for k in ("fscl50", "fscl90")]
                    + [f"{tail[k]:.3g} s" if tail else "-" for k in ("fscl98",)]
                    + [f"{p['fscl99']:.3g} s" if p else "-"]
                    + [f"{tail[k]:.3g} s" if tail else "-" for k in ("fscl100",)])
    labels = ["Batches", "Time per batch", "Attempts", "Retried transactions per batch (of 1,000)", "WAW aborts",
              "RAW aborts", "Aborts per attempt", "Commits", "  of which read-only", "Saved by reordering",
              "Median latency", "90th percentile latency", "98th percentile latency", "99th percentile latency",
              "Slowest commit"]
    rows = [[lab] + [col[i] for col in cols] for i, lab in enumerate(labels)]
    return (f"ARIA batches and aborts per server (mean over the {n} servers, measured window), with its latency "
            f"(first start to final commit), YCSB 50% updates, {n} servers + {n} clients. "
            f"Source: scalability/{{medium,high}}/n{n}/rep1/ARIA_d0/*.out ([aria] and [summary] lines)",
            ["ARIA (per server)"] + [lab for _, lab in wls], rows)


def tableTpccPps(root: Path, n: int = 8) -> Table:
    rows = []
    for name, p in [("TPC-C NewOrder", "tpcc/neworder"), ("TPC-C Payment", "tpcc/payment"), ("PPS", "pps/mix")]:
        t = tput(root / p / f"n{n}" / "summary.csv")
        s, a = t.get("SUNDIAL"), t.get("ARIA")
        ratio = s / a if s and a else None
        rows.append([name, num(s) if s else "-", num(a) if a else "-",
                     (f"{ratio:.1f}x" if ratio < 10 else f"{ratio:.0f}x") if ratio else "-"])
    return (f"TPC-C and PPS throughput, {n} servers + {n} clients (BAMBOO is YCSB-only). "
            f"Source: tpcc/{{neworder,payment}}/n{n}/summary.csv, pps/mix/n{n}/summary.csv",
            ["Workload", "SUNDIAL (txn/s)", "ARIA (txn/s)", "SUNDIAL / ARIA"], rows)


def protoCounters(trialDir: Path, n: int) -> Optional[Dict[str, float]]:
    per = []
    for i in range(n):
        f = trialDir / f"{i}.out"
        if not f.exists():
            return None
        tot: Dict[str, float] = {}
        for line in f.read_text(errors="replace").splitlines():
            m = re.match(r"^\[(sundial|bamboo|aria)\] (.*)", line)
            if m:
                for kv in m.group(2).split(","):
                    k, _, v = kv.partition("=")
                    try:
                        tot[k] = tot.get(k, 0.0) + float(v)
                    except ValueError:
                        pass
        per.append(tot)
    keys = {k for d in per for k in d}
    return {k: mean(d.get(k, 0.0) for d in per) for k in keys}


def tableCounters(root: Path, n: int = 8) -> Table:
    algs = ["SUNDIAL", "BAMBOO", "WOUND_WAIT"]
    cnt = {a: protoCounters(scalDir(root, "high", n, a), n) or {} for a in algs}
    idle = {}
    for a in algs:
        sums = serverSummaries(scalDir(root, "high", n, a), n)
        idle[a] = f"{100 * timeBreakdown(sums)['Idle']:.0f}%" if sums else "-"
    k = lambda v: "0" if v == 0 else f"~{v / 1000:.1f}k" if v < 100_000 else f"~{v / 1000:.0f}k"

    def row(label: str, key: str, has: List[str]) -> List[str]:
        return [label] + [(k(cnt[a][key]) if key in cnt[a] else "-") if a in has else "none" for a in algs]

    rows = [row("Waits for a write lock", "lock_waits", algs),
            row("Waits at commit for earlier transactions to commit", "barrier_waits", ["BAMBOO"]),
            row("Aborts on a write-write conflict", "abort_ws", ["SUNDIAL"]),
            row("Aborts cascaded from an aborted writer", "cascade", ["BAMBOO", "WOUND_WAIT"]),
            ["Idle share of worker time"] + [idle[a] for a in algs]]

    rows[2][2:] = ["-", "-"]

    return (f"Protocol counters per server (mean over the {n} servers), YCSB theta = 0.7, "
            f"50% updates, {n} servers + {n} clients. WOUND_WAIT is BAMBOO's code with early release off, so it "
            f"logs [bamboo] counters too. Source: scalability/high/n{n}/rep1/<ALG>_d0/*.out",
            ["Counter (per server)"] + algs, rows)


def tableWriterateCounters(root: Path, n: int = 8) -> Table:
    k = lambda v: f"{v / 1000:.1f}k" if v < 10_000 else f"{v / 1000:.0f}k"
    rows = []

    for d in sorted((root / "n8/updaterate").glob("u*")):
        if float(d.name[1:]) == 0:
            continue   # no writes, no conflicts
        cnt = {}
        for a in ["SUNDIAL", "BAMBOO"]:
            trial = next(iter(sorted((d / "rep1").glob(f"{a}_d*"))), None)
            cnt[a] = (protoCounters(trial, n) if trial else None) or {}
        s, b = cnt["SUNDIAL"], cnt["BAMBOO"]
        rs = sum(s.get(x, 0.0) for x in ("abort_rs1", "abort_rs2", "abort_rs3"))
        rows.append([f"{100 * float(d.name[1:]):.0f}%", k(s.get("lock_waits", 0)), k(s.get("abort_ws", 0)), k(rs),
                     k(b.get("lock_waits", 0)), k(b.get("barrier_waits", 0)), k(b.get("cascade", 0))])

    return (f"Protocol counters per server (mean over the {n} servers) vs share of update transactions, YCSB "
            f"theta = 0.6, -w0.5 (half the requests of an update transaction are writes), {n} servers + {n} clients. "
            "Source: n8/updaterate/u*/rep1/<ALG>_d0/*.out",
            ["Update txns", "SUNDIAL lock waits", "SUNDIAL write-write aborts", "SUNDIAL read-validation aborts",
             "BAMBOO lock waits", "BAMBOO commit waits", "BAMBOO cascaded aborts"], rows)


def tableBreakdown(root: Path, n: int = 8) -> Table:
    rows = []
    for a in NEW_ALGS[:2] + ["WOUND_WAIT"] + NEW_ALGS[2:]:
        sums = serverSummaries(scalDir(root, "high", n, a), n)
        if sums:
            b = timeBreakdown(sums)
            rows.append([a] + [f"{100 * b[c]:.1f}%" for c in TIME_CATS])

    return (f"Share of worker-thread time (Figure 3), YCSB theta = 0.7, 50% updates, {n} servers + {n} clients. "
            f"Source: scalability/high/n{n}/rep1/<ALG>_d0/*.out",
            ["Protocol"] + TIME_CATS, rows)


def tableNetdelayCounters(root: Path, n: int = 2) -> Table:
    nd = root / "n2/netdelay"
    runs: Dict[Tuple[str, float], Dict[str, str]] = {}
    with open(nd / "summary.csv", newline="") as f:
        for r in csv.DictReader(f):
            runs[(r["alg"], float(r["delay_ms"]))] = r

    rows = []
    for d in sorted({d for a, d in runs if a == "BAMBOO"}):
        r = runs[("BAMBOO", d)]
        c = protoCounters(nd / f"rep{r['rep']}" / f"BAMBOO_d{r['delay_ms']}", n) or {}
        commits = float(r["commits"])
        per = lambda k: n * c.get(k, 0.0) / commits   # protoCounters is a per-server mean
        tp = lambda a: num(float(runs[(a, d)]["tput_total"])) if (a, d) in runs else "-"
        rows.append([f"{d:g} ms", tp("BAMBOO"), f"{per('lock_waits'):.2f}", f"{per('barrier_waits'):.2f}",
                     f"{1000 * per('cascade'):.0f}", f"{100 * float(r['aborts']) / commits:.1f}%",
                     tp("WOUND_WAIT"), tp("SUNDIAL")])

    return (f"BAMBOO's waits and cascaded aborts per commit vs delay added to every server-to-server message, "
            f"{n} servers + {n} clients, YCSB theta = 0.6, 50% updates, one run per point. Counters summed over the "
            f"servers and divided by the run's commits. Source: n2/netdelay/summary.csv, "
            f"n2/netdelay/rep1/<ALG>_d<delay>/*.out",
            ["Added delay", "BAMBOO txn/s", "Lock waits per commit", "Commit waits per commit",
             "Cascaded aborts per 1,000 commits", "Aborts per commit", "WOUND_WAIT txn/s", "SUNDIAL txn/s"], rows)


def tableWan(root: Path) -> Table:
    wan = tput(root / "n2/wan/rtt62/summary.csv")
    lan = tput(root / "scalability/medium/n2/summary.csv")
    rows = []
    for a in NEW_ALGS + ["NO_WAIT"]:
        if a in wan and a in lan:
            rows.append([a, num(lan[a]), num(wan[a]), f"{wan[a] / lan[a]:.2f}"])
    return ("Emulated two-region WAN (62 ms RTT between (s0, c0) and (s1, c1)), 2 servers + 2 clients, YCSB "
            "theta = 0.6, 50% updates. WAN = mean of 5 runs without min and max; LAN = one run. "
            "Source: n2/wan/rtt62/summary.csv, scalability/medium/n2/summary.csv",
            ["Protocol", "LAN txn/s", "WAN txn/s", "WAN / LAN"], rows)


def write(t: Table, base: Path):
    caption, header, rows = t
    md = [caption, "", "| " + " | ".join(header) + " |", "|" + "---|" * len(header)]
    md += ["| " + " | ".join(r) + " |" for r in rows]
    base.with_suffix(".md").write_text("\n".join(md) + "\n", encoding="utf-8")
    with open(base.with_suffix(".csv"), "w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(header)
        w.writerows(rows)


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("tables", nargs="*", help=f"any of {' '.join(TABLES)} (default: all)")
    ap.add_argument("--results", type=Path, default=BUILD_DIR.parent / "results" / "prod")
    ap.add_argument("--out", type=Path, default=BUILD_DIR.parent / "results" / "tables")
    a = ap.parse_args()
    bad = [t for t in a.tables if t not in TABLES]
    if bad:
        ap.error(f"unknown table(s) {' '.join(bad)}; choose from {' '.join(TABLES)}")
    a.out.mkdir(parents=True, exist_ok=True)
    fns = {"writerate": tableWriterate, "writerate_counters": tableWriterateCounters, "latency": tableLatency, "latency_retries": tableLatencyRetries, "aria_aborts": tableAriaAborts, "tpcc_pps": tableTpccPps,
           "counters": tableCounters, "breakdown": tableBreakdown, "netdelay_counters": tableNetdelayCounters, "wan": tableWan}

    for t in a.tables or TABLES:
        base = a.out / f"report_{t}"
        write(fns[t](a.results), base)
        print(f"wrote {base}.md, {base}.csv")


if __name__ == "__main__":
    main()
