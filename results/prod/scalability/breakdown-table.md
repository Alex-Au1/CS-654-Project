#### Fig 6: share of worker time at n=8 (Useful Work, Txn Manager, CC Manager, 2PC, Abort, Idle)

Read-only (theta=0)

| protocol | Useful Work | Txn Manager | CC Manager | 2PC | Abort | Idle |
|---|---|---|---|---|---|---|
| CALVIN | 6% | 17% | 12% | 0% | 0% | 65% |
| OCC | 7% | 30% | 43% | 19% | 0% | 0% |
| NO_WAIT | 17% | 56% | 11% | 16% | 0% | 0% |
| WAIT_DIE | 17% | 56% | 12% | 14% | 0% | 0% |
| SUNDIAL | 13% | 46% | 11% | 30% | 0% | 0% |
| ARIA | 4% | 13% | 1% | 8% | 0% | 73% |
| BAMBOO | 13% | 49% | 9% | 30% | 0% | 0% |
| WOUND_WAIT | 13% | 49% | 8% | 30% | 0% | 0% |

Medium contention (theta=0.6, 50% updates)

| protocol | Useful Work | Txn Manager | CC Manager | 2PC | Abort | Idle |
|---|---|---|---|---|---|---|
| CALVIN | 7% | 18% | 12% | 0% | 0% | 63% |
| OCC | 4% | 24% | 52% | 18% | 1% | 0% |
| NO_WAIT | 10% | 44% | 13% | 30% | 2% | 0% |
| WAIT_DIE | 3% | 30% | 15% | 34% | 7% | 11% |
| SUNDIAL | 11% | 43% | 13% | 32% | 1% | 0% |
| ARIA | 3% | 14% | 3% | 10% | 1% | 71% |
| BAMBOO | 10% | 50% | 9% | 26% | 1% | 5% |
| WOUND_WAIT | 5% | 25% | 6% | 12% | 0% | 52% |

High contention (theta=0.7, 50% updates)

| protocol | Useful Work | Txn Manager | CC Manager | 2PC | Abort | Idle |
|---|---|---|---|---|---|---|
| CALVIN | 7% | 18% | 12% | 0% | 0% | 64% |
| OCC | 1% | 11% | 72% | 13% | 3% | 0% |
| NO_WAIT | 4% | 32% | 15% | 39% | 5% | 5% |
| WAIT_DIE | 0% | 19% | 13% | 29% | 6% | 33% |
| SUNDIAL | 6% | 39% | 14% | 37% | 4% | 1% |
| ARIA | 1% | 9% | 3% | 9% | 2% | 76% |
| BAMBOO | 3% | 25% | 10% | 17% | 5% | 40% |
| WOUND_WAIT | 2% | 8% | 4% | 4% | 0% | 82% |

#### Fig 7: 99th-percentile latency, first start to final commit (s, capped at 60)

Read-only (theta=0)

| protocol | n=1 | n=2 | n=4 | n=8 |
|---|---|---|---|---|
| CALVIN | 0.438 | 0.683 | 1.04 | 1.63 |
| OCC | 0.00178 | 0.223 | 0.35 | 0.55 |
| NO_WAIT | 6.7e-05 | 0.0849 | 0.221 | 0.329 |
| WAIT_DIE | 0.000126 | 0.0895 | 0.194 | 0.31 |
| SUNDIAL | 0.000106 | 0.232 | 0.354 | 0.696 |
| ARIA | 0.0163 | 0.0901 | 0.129 | 0.153 |
| BAMBOO | 5.2e-05 | 0.292 | 0.415 | 0.621 |
| WOUND_WAIT | 5.2e-05 | 0.249 | 0.363 | 0.644 |

Medium contention (theta=0.6, 50% updates)

| protocol | n=1 | n=2 | n=4 | n=8 |
|---|---|---|---|---|
| CALVIN | 0.424 | 0.679 | 1.03 | 1.63 |
| OCC | 0.00197 | 1.35 | 1.62 | 2.44 |
| NO_WAIT | 5.3e-05 | 1.41 | 2.21 | 2.92 |
| WAIT_DIE | 0.000484 | 42.9 | 54.7 | 46.4 |
| SUNDIAL | 0.000175 | 1.19 | 1.6 | 2.26 |
| ARIA | 0.443 | 4.11 | 1.31 | 0.376 |
| BAMBOO | 7.2e-05 | 2.96 | 8.98 | 13.6 |
| WOUND_WAIT | 5.2e-05 | 6.39 | 12.6 | 20.7 |

High contention (theta=0.7, 50% updates)

| protocol | n=1 | n=2 | n=4 | n=8 |
|---|---|---|---|---|
| CALVIN | 0.455 | 0.659 | 1.06 | 1.61 |
| OCC | 0.00197 | 30.7 | 26.3 | 31.9 |
| NO_WAIT | 0.00033 | 23.4 | 42.5 | 47.5 |
| WAIT_DIE | 0.000558 | 60 | 60 | 60 |
| SUNDIAL | 5.4e-05 | 11.6 | 24.2 | 27.8 |
| ARIA | 2.66 | 46.8 | 44 | 57.5 |
| BAMBOO | 6.1e-05 | 15.8 | 36.8 | 57.6 |
| WOUND_WAIT | 6.1e-05 | 15.1 | 32.6 | 45.5 |

#### Fig 8: average latency of the final execution at n=8, Medium contention (theta=0.6, 50% updates) (ms)

| protocol | Processing | CC Blocking | CC Manager | Work Queue | Message Queue | Other | Network | total |
|---|---|---|---|---|---|---|---|---|
| CALVIN | 0.0 | 0.0 | 0.0 | 0.1 | 0.0 | 1339.3 | 4.4 | 1343.8 |
| OCC | 0.1 | 0.1 | 0.0 | 236.8 | 15.4 | 70.9 | 57.6 | 380.9 |
| NO_WAIT | 0.1 | 0.0 | 0.0 | 126.8 | 28.0 | 195.2 | 54.3 | 404.5 |
| WAIT_DIE | 0.1 | 23.8 | 0.0 | 64.7 | 16.0 | 1026.8 | 56.6 | 1188.0 |
| SUNDIAL | 0.1 | 0.3 | 0.0 | 225.9 | 43.9 | 91.8 | 60.0 | 422.0 |
| ARIA | 0.1 | 0.0 | 0.0 | 11.7 | 29.4 | 181.7 | 48.4 | 271.2 |
| BAMBOO | 0.1 | 0.0 | 0.0 | 103.7 | 26.2 | 1113.4 | 59.3 | 1302.7 |
| WOUND_WAIT | 0.1 | 0.0 | 0.0 | 11.0 | 19.7 | 2225.7 | 59.8 | 2316.2 |
