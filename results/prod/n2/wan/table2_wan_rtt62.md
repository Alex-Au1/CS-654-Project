Emulated WAN: 62 ms RTT between (s0, c0) and (s1, c1); YCSB theta=0.6, 50% update txns, 2 servers + 2 clients. WAN = mean without min/max over the runs (range in brackets). LAN = scalability/medium/n2 (same instance type and binaries, 1 run). Paper = Table 2 (real Virginia <-> California WAN over a VPN, m4.2xlarge; its LAN numbers exist only as Fig 5b's plot).

| protocol | LAN txn/s | WAN txn/s | runs | WAN / LAN | paper Table 2 WAN txn/s |
|---|---|---|---|---|---|
| CALVIN | 37,566 | 13,770 (13,653-13,877) | 5 | 0.37 | 8,412 |
| OCC (MAAT) | 22,443 | 9,931 (9,494-10,160) | 5 | 0.44 | 11,572 |
| NO_WAIT | 39,328 | 13,169 (12,752-13,553) | 5 | 0.33 | 15,921 |
| WAIT_DIE | 10,702 | 2,216 (1,476-3,845) | 5 | 0.21 | 4,736 |
| SUNDIAL | 36,836 | 13,899 (13,581-14,004) | 5 | 0.38 | - |
| ARIA | 11,858 | 2,007 (1,972-2,031) | 5 | 0.17 | - |
| BAMBOO | 38,633 | 9,258 (8,580-9,828) | 5 | 0.24 | - |
| WOUND_WAIT | 27,808 | 2,491 (2,391-2,702) | 5 | 0.09 | - |
