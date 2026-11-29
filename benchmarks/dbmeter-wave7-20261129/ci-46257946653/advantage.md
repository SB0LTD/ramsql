# Advantage gate failed — do not merge or claim a win

## Live size-scaling-100000 — qualification

Evidence: https://github.com/benor1470/dbMeter/actions/runs/46257946653/attempts/1

**NOT QUALIFIED — keep the PR unmerged; no README performance claim.**

Original correctness and capacity evidence: **passed**.

All rates are queries/transactions per second at the original JDBC boundary. Bold ratios highlight at least 2× measured leads, including limited leads that do not pass the full gate.

| Workload / clients | RAMSQL | PostgreSQL | IRDB | RAMSQL / fastest reference |
| --- | ---: | ---: | ---: | ---: |
| s100000_filter/1 | 5,841.69 | 259.97 | 1,829.64 | **3.19×** |
| s100000_filter/8 | 15,788.00 | 545.30 | 3,573.29 | **4.42×** |
| s100000_pk/1 | 20,059.10 | 13,338.51 | 1,681.86 | 1.50× |
| s100000_pk/8 | 102,557.43 | 60,191.58 | 3,304.33 | 1.70× |
| s100000_topn/1 | 3,095.83 | 98.09 | 152.94 | **20.24×** |
| s100000_topn/8 | 7,290.33 | 215.28 | 388.00 | **18.79×** |

Gate: all original checks, all declared cases, all three engines, three 60-second trials; at least 2× the faster reference in each case, separated trial ranges, and median p99 no more than 10% worse than either reference. Smoke results never qualify.


## Live size-scaling-1000000 — qualification

Evidence: https://github.com/benor1470/dbMeter/actions/runs/46257946653/attempts/1

**NOT QUALIFIED — keep the PR unmerged; no README performance claim.**

Original correctness and capacity evidence: **passed**.

All rates are queries/transactions per second at the original JDBC boundary. Bold ratios highlight at least 2× measured leads, including limited leads that do not pass the full gate.

| Workload / clients | RAMSQL | PostgreSQL | IRDB | RAMSQL / fastest reference |
| --- | ---: | ---: | ---: | ---: |
| s1000000_filter/1 | 1,023.75 | 61.96 | 526.46 | 1.94× |
| s1000000_filter/8 | 2,378.81 | 78.98 | 700.56 | **3.40×** |
| s1000000_pk/1 | 45,279.02 | 33,715.87 | 993.12 | 1.34× |
| s1000000_pk/8 | 257,653.63 | 186,210.66 | 1,450.51 | 1.38× |
| s1000000_topn/1 | 655.00 | 28.88 | 14.84 | **22.68×** |
| s1000000_topn/8 | 1,383.08 | 34.10 | 38.68 | **35.76×** |

Gate: all original checks, all declared cases, all three engines, three 60-second trials; at least 2× the faster reference in each case, separated trial ranges, and median p99 no more than 10% worse than either reference. Smoke results never qualify.


## Live sales-subset — qualification

Evidence: https://github.com/benor1470/dbMeter/actions/runs/46257946653/attempts/1

**NOT QUALIFIED — keep the PR unmerged; no README performance claim.**

Original correctness and capacity evidence: **passed**.

All rates are queries/transactions per second at the original JDBC boundary. Bold ratios highlight at least 2× measured leads, including limited leads that do not pass the full gate.

| Workload / clients | RAMSQL | PostgreSQL | IRDB | RAMSQL / fastest reference |
| --- | ---: | ---: | ---: | ---: |
| mixed/1 | 145.66 | 3.61 | 256.19 | 0.57× |
| mixed/8 | 375.76 | 5.25 | 346.38 | 1.08× |

Gate: all original checks, all declared cases, all three engines, three 60-second trials; at least 2× the faster reference in each case, separated trial ranges, and median p99 no more than 10% worse than either reference. Smoke results never qualify.

### Query timings within mixed/1

| Original scenario | RAMSQL q/s · p99 ms | PostgreSQL q/s · p99 ms | IRDB q/s · p99 ms |
| --- | ---: | ---: | ---: |
| s1_region | 24.50 · 8.13 | 0.57 · 190.46 | 43.38 · 12.16 |
| s2_category | 11.90 · 23.30 | 0.31 · 1948.65 | 20.93 · 16.64 |
| s3_top_products | 24.70 · 2.98 | 0.55 · 95.23 | 42.95 · 3.74 |
| s4_segment_discount | 24.08 · 14.46 | 0.62 · 214.87 | 43.07 · 12.93 |
| s5_high_value_customers | 11.85 · 8.57 | 0.33 · 218.69 | 21.60 · 8.57 |
| s6_store_category_mix | 48.06 · 2.27 | 1.15 · 52.73 | 84.48 · 9.34 |

### Query timings within mixed/8

| Original scenario | RAMSQL q/s · p99 ms | PostgreSQL q/s · p99 ms | IRDB q/s · p99 ms |
| --- | ---: | ---: | ---: |
| s1_region | 62.63 · 51.71 | 0.85 · 1294.34 | 58.17 · 54.78 |
| s2_category | 31.39 · 74.75 | 0.51 · 11403.26 | 28.50 · 64.00 |
| s3_top_products | 64.19 · 38.40 | 0.77 · 520.19 | 58.10 · 25.34 |
| s4_segment_discount | 62.24 · 64.00 | 0.96 · 1186.46 | 56.46 · 57.85 |
| s5_high_value_customers | 31.12 · 45.57 | 0.50 · 1327.10 | 29.16 · 40.45 |
| s6_store_category_mix | 124.18 · 38.40 | 1.87 · 282.62 | 115.51 · 45.57 |


## Live sales-full — qualification

Evidence: https://github.com/benor1470/dbMeter/actions/runs/46257946653/attempts/1

**NOT QUALIFIED — keep the PR unmerged; no README performance claim.**

Original correctness and capacity evidence: **passed**.

All rates are queries/transactions per second at the original JDBC boundary. Bold ratios highlight at least 2× measured leads, including limited leads that do not pass the full gate.

| Workload / clients | RAMSQL | PostgreSQL | IRDB | RAMSQL / fastest reference |
| --- | ---: | ---: | ---: | ---: |
| mixed/1 | 51.74 | 0.97 | 58.69 | 0.88× |
| mixed/8 | 134.57 | 1.66 | 83.93 | 1.60× |

Gate: all original checks, all declared cases, all three engines, three 60-second trials; at least 2× the faster reference in each case, separated trial ranges, and median p99 no more than 10% worse than either reference. Smoke results never qualify.

### Query timings within mixed/1

| Original scenario | RAMSQL q/s · p99 ms | PostgreSQL q/s · p99 ms | IRDB q/s · p99 ms |
| --- | ---: | ---: | ---: |
| q1_region_month | 8.63 · 32.00 | 0.12 · 991.89 | 10.20 · 22.78 |
| q2_category_rank | 4.36 · 50.69 | 0.08 · 6488.06 | 4.66 · 87.04 |
| q3_top_products | 8.41 · 11.90 | 0.10 · 239.62 | 9.81 · 18.18 |
| q4_segment_discount_rollup | 8.60 · 27.90 | 0.15 · 1288.94 | 9.61 · 44.54 |
| q5_high_value_customers | 4.35 · 13.44 | 0.08 · 421.89 | 4.83 · 7.74 |
| q6_store_category_mix | 16.79 · 10.37 | 0.34 · 119.00 | 19.21 · 10.62 |

### Query timings within mixed/8

| Original scenario | RAMSQL q/s · p99 ms | PostgreSQL q/s · p99 ms | IRDB q/s · p99 ms |
| --- | ---: | ---: | ---: |
| q1_region_month | 22.47 · 157.69 | 0.19 · 4339.35 | 13.84 · 133.12 |
| q2_category_rank | 11.13 · 198.66 | 0.11 · 33292.29 | 7.06 · 198.66 |
| q3_top_products | 21.55 · 117.76 | 0.30 · 1150.90 | 13.90 · 128.00 |
| q4_segment_discount_rollup | 22.40 · 145.41 | 0.34 · 8781.82 | 13.89 · 323.58 |
| q5_high_value_customers | 10.94 · 119.81 | 0.15 · 1941.02 | 7.14 · 109.57 |
| q6_store_category_mix | 45.20 · 113.66 | 0.54 · 573.64 | 28.43 · 97.28 |


