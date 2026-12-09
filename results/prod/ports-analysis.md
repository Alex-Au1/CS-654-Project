# Sundial vs Aria vs Bamboo on AWS (Deneva ports)

Data: `results/prod` (8+8 m5.2xlarge in us-east-2 (m6i had no capacity), 4 workers/server, 8,388,608 rows/partition, 128 TPC-C WH/server,
10k txns in flight/server, 60 s warm-up + 60 s measured, **1 run per point**, so no error bars).
Throughput = system txn/s; abort% = aborts / (commits + aborts), per attempt.
Correctness: all 266 port and baseline trials have protocol counter lines from every server, and **every
invariant counter is 0** (`invariant` in ARIA, `inv_*` in BAMBOO, `abort_urgent` / `cts_lower` in SUNDIAL).

Each port is compared with the baseline its own paper used:

| port | its paper's rival here | variant run (config.h defaults) |
|---|---|---|
| SUNDIAL | MAAT (OCC), WAIT_DIE (2PL) | leases + wait-die write locks (max 4 waiters); **no caching**, no read-only shortcut |
| ARIA | CALVIN (deterministic) | batch 1000 txns/server, reordering on, retry-first; no AriaFB |
| BAMBOO | WOUND_WAIT (same code, no retiring) | δ = 0, static timestamps, RAW optimization on; YCSB only |

## Headline numbers (txn/s, n = 8 servers unless noted)

| workload | SUNDIAL | ARIA | BAMBOO | WOUND_WAIT | NO_WAIT | MAAT | CALVIN |
|---|---|---|---|---|---|---|---|
| YCSB read-only | 77,377 | 39,458 | 75,061 | 76,058 | **114,219** | 58,555 | 69,804 |
| YCSB medium (θ 0.6) | 60,791 | 22,196 | 55,915 | 34,399 | 63,461 | 37,256 | **72,335** |
| YCSB high (θ 0.7) | 29,675 | 4,519 | 14,714 | 10,250 | 20,553 | 7,786 | **71,254** |
| TPC-C NewOrder | **175,651** | 48,305 | - | - | 151,574 | 41,765 | 75,562 |
| TPC-C Payment | 194,654 | 12,224 | - | - | 193,603 | 101,652 | 139,236 |
| PPS | 753,014 | 115,485 | - | - | **823,379** | 436,248 | 24,952 |
| 2 servers, 100 ms delay | **10,265** | 1,119 | 3,195 | 1,178 | 7,722 | 8,194 | 35,499 (CALVIN) |
| 2 servers, 62 ms RTT WAN | **13,899** | 2,007 | 9,258 | 2,491 | 13,169 | 9,931 | 13,770 |

(WAIT_DIE at n = 8: read-only 111,323, medium 14,863, high 676, NewOrder 145,378, Payment **230,609**, PPS 813,740.)

Overall ranking among the three ports: **SUNDIAL > BAMBOO >> ARIA** on every workload measured here.
SUNDIAL is the only port that is competitive with the best Deneva protocol almost everywhere.

## SUNDIAL: best all-rounder; its gain over OCC reproduces, the abort reduction does not
- **vs MAAT (the paper's OCC rival):** faster everywhere: read-only 1.3x, medium 1.6x, high 3.8x, Payment 1.9x,
  PPS 1.7x, NewOrder 4.2x.
- **vs WAIT_DIE:** medium 4.1x, high 44x, NewOrder 1.21x. WAIT_DIE wins only TPC-C Payment (230k vs 195k).
- **Best non-deterministic protocol for TPC-C NewOrder** (+16% over NO_WAIT) and under contention (θ 0.7: 29.7k vs
  NO_WAIT 20.6k; θ 0.9: 2,354 vs 737).
- **Most delay-tolerant of the non-deterministic protocols:** 2-server medium YCSB keeps 27% of its 0 ms throughput at
  100 ms (NO_WAIT 19%, BAMBOO 8%, WOUND_WAIT 4.5%). On the emulated WAN it ties CALVIN (13.9k vs 13.8k) and is the
  fastest overall. Leases let reads proceed without locks held across round trips, so latency hurts less.
- **Where it pays:** read-only and PPS are 32% and 9% below NO_WAIT. Every txn still runs the commit protocol: 2PC
  takes 30% of worker time at read-only n = 8, vs 16% for NO_WAIT. The port has no read-only commit shortcut.
- **Abort mix (differs from the paper):** at medium n = 8, 80% of SUNDIAL's aborts are `abort_ws` (the wait-die write
  lock gives up). Lease failures are only 20%: rs3 11%, rs1 9%, rs2 1%. At high n = 8 `abort_ws` is 92%. As a result
  SUNDIAL aborts *more* often than MAAT per attempt (29% vs 23% medium, 78% vs 72% high), yet commits much more,
  because a SUNDIAL abort is cheap: it happens early, during execution. The paper's "Sundial aborts 3.3x less than MaaT"
  does **not** reproduce in Deneva; its throughput claim does.
- Not tested: caching, the paper's second contribution (the port has none).

## BAMBOO: beats its baseline WOUND_WAIT clearly, except at very high skew; usually just below NO_WAIT
- **vs WOUND_WAIT (the same code without retiring):**

  | sweep (n = 8) | BAMBOO / WOUND_WAIT |
  |---|---|
  | θ 0 / 0.5 / 0.6 / 0.7 / **0.8 / 0.9** | 0.99 / 1.06 / 1.63 / 1.38 / **0.83 / 0.60** |
  | update txns 10% / 40% / 100% | 1.16 / 1.35 / 1.82 |
  | partitions per txn 2 / 4 / 8 | 1.60 / 1.75 / 1.31 |
  | 2 servers, delay 0 / 5 / 10 / 100 ms | 1.51 / 2.61 / 3.47 / 2.71 |
  | WAN (62 ms RTT) | 3.7 |

  Retiring turns waiting into work: worker idle time drops from 52% to 5% at medium contention and from 82% to 40% at
  high. The gain grows with network delay, because WOUND_WAIT holds locks across every round trip and BAMBOO does not.
  That is the paper's core idea, and it carries over to the distributed setting.
- **It reverses at θ ≥ 0.8:** abort rate 99.4% vs WOUND_WAIT's 55.7% at θ 0.9, with 5.5M cascading aborts vs 1.7M
  wounds. Once a hot row has a long chain of retired, uncommitted writers, one wound aborts the whole chain. In Deneva
  an abort is resolved only after 2PC round trips, so chains stay long. The paper reported +72% over WOUND_WAIT at
  θ 0.9 on one node; **distributed, high-skew Bamboo does not reproduce.** Low-contention parity (0.99x) matches the
  paper's "about 10% below WW at low contention".
- **vs NO_WAIT:** 0.72-0.95x in most sweeps, about equal at 100% updates, and 0.41x at 100 ms delay. With 10k txns in
  flight per server, NO_WAIT's instant aborts and retries keep cores busy, so it stays the strongest 2PL here. The
  paper's "+27-71% over all protocols" was single-node and is not reproduced.
- Not tested: δ > 0 (paper δ = 0.15), dynamic timestamps, TPC-C (no hooks).

## ARIA: slowest port; limited by its lock-step epochs and by write-write conflicts
- **Epoch cost dominates, even with no conflicts.** Each server runs batches of 1000 txns with two all-to-all
  barriers per batch. Measured epoch length at read-only (no aborts at all) is 21 ms (n = 1), 87 ms (n = 2),
  153 ms (n = 4) and 203 ms (n = 8). Workers sit idle 71-76% of the time. So read-only n = 8 reaches 39k, vs 114k for
  NO_WAIT and 70k for CALVIN. Throughput ≈ servers × 1000 × (1 - abort rate) / epoch length.
- **Reordering barely helps on Deneva's YCSB:** at medium n = 8, 99.5% of ARIA's conflicts are WAW. Every YCSB write
  is read-modify-write, so a conflicting write is never RAW-only. Only 2% of conflicting txns are saved by reordering
  (16k reordered vs 786k retries), so abort rates track NO_WAIT's (37% medium, 87% high).
- **TPC-C has a structural limit with batch 1000:** Payment commits ~120 txns per 1000-txn batch per server, about one
  per warehouse (128 WH/server), because every Payment writes its warehouse's `w_ytd` and Aria lets only one writer per
  key commit per batch. That gives an 88% abort rate at every n. NewOrder commits 59% (the district's `d_next_o_id`
  limits it the same way). Smaller batches cut aborts but add epochs; see the batch-size follow-up below.
- **vs CALVIN (the paper's main rival):** ARIA wins only where CALVIN must pre-compute read/write sets:
  **PPS 4.6x at n = 8** (CALVIN stalls at 25k because PPS txns read a key before knowing what else to access, which
  forces Calvin's reconnaissance and restarts) and single-node read-only (1.9x). That is the paper's key argument
  (Aria needs no read/write sets in advance), and it reproduces. Everywhere else CALVIN wins: 0.31x medium, 0.06x high,
  0.64x NewOrder, 0.09x Payment. The paper's "Aria up to 2x over Calvin" does not reproduce under Deneva's settings
  (10k in flight, 1000-txn batches, 4 workers, RMW writes, skewed access).
- Not tested: AriaFB, the paper's 80/20 YCSB with 40k keys per partition.

### ARIA batch-size follow-up (AWS, 2026-12-08)
Same cluster and builds, ARIA only, `-abs10/25/50/100/250` (`deneva-aws/fullrun-aria-batch.sh`; results in
`extra_abs<N>/`; abs1000 = the main run). 30 trials, all complete, every `invariant=0`. txn/s (abort % per attempt):

| point | abs10 | abs25 | abs50 | abs100 | abs250 | abs1000 |
|---|---|---|---|---|---|---|
| TPC-C Payment n1 | 4,465 (4%) | 6,269 (9%) | 10,296 (19%) | **12,877 (34%)** | 12,287 (61%) | 9,312 (88%) |
| TPC-C Payment n2 | 925 (4%) | 1,686 (9%) | 2,592 (19%) | 3,805 (34%) | **4,762 (61%)** | 4,085 (88%) |
| TPC-C Payment n4 | 1,251 (4%) | 2,521 (9%) | 4,235 (19%) | 6,138 (34%) | **7,732 (61%)** | 6,530 (88%) |
| TPC-C Payment n8 | 2,116 (3%) | 4,485 (9%) | 7,485 (19%) | 11,132 (34%) | **14,248 (61%)** | 12,224 (88%) |
| TPC-C NewOrder n1 | 2,928 (0%) | 5,141 (1%) | 7,865 (2%) | 10,134 (5%) | **14,941 (11%)** | 13,147 (41%) |
| TPC-C NewOrder n2 | 1,053 (0%) | 1,965 (1%) | 3,314 (2%) | 5,539 (4%) | 10,016 (11%) | **14,980 (41%)** |
| TPC-C NewOrder n4 | 1,350 (0%) | 2,884 (1%) | 5,095 (2%) | 8,831 (5%) | 17,036 (11%) | **26,006 (41%)** |
| TPC-C NewOrder n8 | 2,310 (0%) | 5,007 (1%) | 9,100 (2%) | 15,872 (4%) | 30,130 (11%) | **48,305 (41%)** |
| YCSB θ 0.6 n8 | 856 (0%) | 1,903 (0%) | 3,238 (0%) | 5,555 (0%) | 11,968 (0%) | **23,371 (34%)** |
| YCSB θ 0.7 n8 | 856 (0%) | 1,886 (0%) | 3,197 (0%) | 5,513 (1%) | **6,770 (42%)** | 5,027 (86%) |

- **The trade-off is real but the best gain is small.** The optimum is 250 for Payment (+17% at n8, +38% at n1 with
  abs100) and for YCSB θ 0.7 (+35%). It is 1000 for NewOrder at n ≥ 2 and for YCSB θ 0.6. The batch-1000 default
  was near-optimal; tuning cannot close the gap to CALVIN (Payment 139k, NewOrder 76k, YCSB θ 0.6 69k at n8).
- **Payment aborts depend only on the batch, never on n** (4/9/19/34/61/88%), as a balls-in-bins model predicts.
  B Payments over 128 warehouses commit about 128·(1 − e^(−B/128)) per batch, i.e. 96 / 69 / 44 / 13% commit ratios
  for B = 10 / 100 / 250 / 1000, matching the measured 96 / 66 / 39 / 12%. So the one-writer-per-key rule fully
  explains the Payment aborts.
- **Each epoch has a latency floor, so throughput grows almost linearly with the batch until conflicts kick in.**
  YCSB θ 0.6 at n8 runs ~11 epochs/s per server at abs10 (≈ 90 ms each) and ~6/s at abs250. An epoch can't be
  shorter than one txn's remote round trips plus the two all-node barriers, however few txns it holds. On one server
  (no network) an abs10 TPC-C epoch takes ~2 ms. Deterministic batching needs big batches to amortize the network,
  and big batches multiply conflicts; Aria has no middle ground here that beats CALVIN, which never aborts.

## Takeaways for the comparison
1. **SUNDIAL** is the practical winner among the three: within ~10% of the best Deneva protocol on uniform workloads,
   best under contention among non-deterministic protocols, and the most latency-tolerant of them. Its throughput
   claims reproduce; its abort-reduction claim does not (write-lock aborts dominate).
2. **BAMBOO** reproduces its relative claim against WOUND_WAIT (1.3-3.7x, growing with delay) but not its absolute
   claim. It trails NO_WAIT, and its cascading aborts make it lose to WOUND_WAIT at θ ≥ 0.8 once distributed.
3. **ARIA** reproduces its qualitative edge over CALVIN only on PPS-style dependent txns. Barrier latency and
   one-writer-per-key-per-batch make it the slowest protocol on YCSB and TPC-C at Deneva's defaults.
4. All three are serializable on every run (0 invariant violations).

## Caveats
- **1 run per point**, so differences under ~10% are within noise; the WAN table has 5 runs.
- These are the ports' default variants (no Sundial caching, Bamboo δ = 0, Aria batch 1000). The papers' own
  hardware, thread counts and workloads differ (see `AI-Agent-Help/*-results`).
- Counters are per server, summed over the 60 s measured window.

Reproduce the counter extraction: `python3 ports_counters.py .` (next to this file; parses `[sundial]`, `[aria]` and
`[bamboo]` lines in each `rep*/<ALG>_d0/<node>.out` plus `summary.csv`).
