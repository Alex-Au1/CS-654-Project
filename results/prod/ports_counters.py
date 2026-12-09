import csv, re, sys
from collections import defaultdict
from pathlib import Path

root = Path(sys.argv[1])
ALGS = ["SUNDIAL", "ARIA", "BAMBOO", "WOUND_WAIT", "NO_WAIT"]
INV = {"aria": ["invariant"], "bamboo": ["inv_rollback", "inv_barrier", "inv_prepared"],
       "sundial": ["abort_urgent", "cts_lower"]}
invBad, trials = [], 0
rows = []

for csvp in sorted(root.rglob("summary.csv")):
    rel = csvp.parent.relative_to(root).as_posix()
    if rel.startswith("smoke"):
        continue
    for r in csv.DictReader(open(csvp)):
        if r["alg"] not in ALGS:
            continue
        c, a = int(r["commits"]), int(r["aborts"])
        rep = f"rep{r['rep']}"
        d = csvp.parent / rep / f"{r['alg']}_d{r['delay_ms']}"
        if not d.is_dir():   # scaling layout: <exp>/<wl>/n<N>/rep<k>/<ALG>_d0 ; fixed: n8/<exp>/<v>/rep<k>/...
            cands = list(csvp.parent.glob(f"rep{r['rep']}/{r['alg']}_d*"))
            d = cands[0] if cands else d
        m = re.search(r"(?:^|/)n(\d+)(?:/|$)", rel)
        n = int(m.group(1)) if m else 2
        tot = defaultdict(float)
        found = 0
        for i in range(n):
            f = d / f"{i}.out"
            if not f.exists():
                continue
            for line in f.read_text(errors="replace").splitlines():
                mm = re.match(r"^\[(aria|bamboo|sundial)\] (.*)", line)
                if mm:
                    found += 1
                    for kv in mm.group(2).split(","):
                        k, _, v = kv.partition("=")
                        try:
                            tot[k] += float(v)
                        except ValueError:
                            pass
                    for k in INV[mm.group(1)]:
                        if tot.get(k, 0):
                            invBad.append((rel, r["alg"], k, tot[k]))
        trials += 1
        rows.append(dict(exp=rel, alg=r["alg"], delay=r["delay_ms"], rep=r["rep"], tput=int(r["tput_total"]),
                         abort=a / (a + c) if a + c else 0, n=n, logs=found, **{k: v for k, v in tot.items() if k not in ("alg", "delta")}))

def show(alg, keys, filt=lambda r: True):
    print(f"\n### {alg}")
    print("exp | d | tput | abort% | " + " | ".join(keys))
    for r in rows:
        if r["alg"] == alg and filt(r):
            vals = []
            for k in keys:
                v = r.get(k, 0)
                vals.append(f"{v:.0f}" if not isinstance(v, str) else v)
            print(f"{r['exp']} | {r['delay']} | {r['tput']} | {100*r['abort']:.1f} | " + " | ".join(vals))

show("SUNDIAL", ["renewals", "no_renew", "abort_rs1", "abort_rs2", "abort_rs3", "abort_ws", "lock_waits"])
show("ARIA", ["epochs", "batch_txns", "commits", "retries", "reordered", "abort_waw", "abort_raw", "exec_barrier_s", "commit_barrier_s", "exec_s"])
show("BAMBOO", ["wounds", "cascade", "retires", "raw_reads", "lock_waits", "barrier_waits", "early_abort"])
show("WOUND_WAIT", ["wounds", "cascade", "lock_waits", "barrier_waits"])
show("NO_WAIT", [])
print(f"\n{trials} port/baseline trials; missing port counter lines:",
      [(r['exp'], r['alg']) for r in rows if r['alg'] in ('SUNDIAL', 'ARIA', 'BAMBOO', 'WOUND_WAIT') and r['logs'] < r['n']][:20])
print("NONZERO INVARIANTS:", invBad[:20] if invBad else "none")
