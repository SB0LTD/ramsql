# Advantage gate failed — do not merge or claim a win

## Live size-scaling-100000 — qualification

Evidence: https://github.com/benor1470/dbMeter/actions/runs/46277002165/attempts/1

**NOT QUALIFIED — keep the PR unmerged; no README performance claim.**

Original correctness and capacity evidence: **passed**.

All rates are queries/transactions per second at the original JDBC boundary. Bold ratios highlight at least 2× measured leads, including limited leads that do not pass the full gate.

| Workload / clients | RAMSQL | PostgreSQL | IRDB | RAMSQL / fastest reference |
| --- | ---: | ---: | ---: | ---: |
| s100000_filter/1 | 5,943.92 | 329.64 | 1,797.45 | **3.31×** |
| s100000_filter/8 | 16,499.90 | 720.26 | 3,673.44 | **4.49×** |
| s100000_pk/1 | 24,990.37 | 20,849.10 | 1,813.65 | 1.20× |
| s100000_pk/8 | 182,334.71 | 131,401.56 | 3,537.99 | 1.39× |
| s100000_topn/1 | 3,501.15 | 119.46 | 129.57 | **27.02×** |
| s100000_topn/8 | 9,602.86 | 275.01 | 338.69 | **28.35×** |

Gate: all original checks, all declared cases, all three engines, three 60-second trials; at least 2× the faster reference in each case, separated trial ranges, and median p99 no more than 10% worse than either reference. Smoke results never qualify.


## Live size-scaling-1000000 — qualification

Evidence: https://github.com/benor1470/dbMeter/actions/runs/46277002165/attempts/1

**NOT QUALIFIED — keep the PR unmerged; no README performance claim.**

Original correctness and capacity evidence: **passed**.

All rates are queries/transactions per second at the original JDBC boundary. Bold ratios highlight at least 2× measured leads, including limited leads that do not pass the full gate.

| Workload / clients | RAMSQL | PostgreSQL | IRDB | RAMSQL / fastest reference |
| --- | ---: | ---: | ---: | ---: |
| s1000000_filter/1 | 920.13 | 51.48 | 506.47 | 1.82× |
| s1000000_filter/8 | 2,300.71 | 69.50 | 692.98 | **3.32×** |
| s1000000_pk/1 | 27,928.22 | 19,777.38 | 933.53 | 1.41× |
| s1000000_pk/8 | 221,929.00 | 159,844.92 | 1,412.44 | 1.39× |
| s1000000_topn/1 | 646.20 | 26.55 | 14.15 | **24.34×** |
| s1000000_topn/8 | 1,333.79 | 32.76 | 37.25 | **35.81×** |

Gate: all original checks, all declared cases, all three engines, three 60-second trials; at least 2× the faster reference in each case, separated trial ranges, and median p99 no more than 10% worse than either reference. Smoke results never qualify.


## Live sales-subset — qualification

Evidence: https://github.com/benor1470/dbMeter/actions/runs/46277002165/attempts/1

**NOT QUALIFIED — keep the PR unmerged; no README performance claim.**

Original correctness and capacity evidence: **passed**.

All rates are queries/transactions per second at the original JDBC boundary. Bold ratios highlight at least 2× measured leads, including limited leads that do not pass the full gate.

| Workload / clients | RAMSQL | PostgreSQL | IRDB | RAMSQL / fastest reference |
| --- | ---: | ---: | ---: | ---: |
| mixed/1 | 203.79 | 6.18 | 345.38 | 0.59× |
| mixed/8 | 578.74 | 10.10 | 506.18 | 1.14× |

Gate: all original checks, all declared cases, all three engines, three 60-second trials; at least 2× the faster reference in each case, separated trial ranges, and median p99 no more than 10% worse than either reference. Smoke results never qualify.

### Query timings within mixed/1

| Original scenario | RAMSQL q/s · p99 ms | PostgreSQL q/s · p99 ms | IRDB q/s · p99 ms |
| --- | ---: | ---: | ---: |
| s1_region | 34.80 · 7.49 | 1.13 · 111.44 | 57.96 · 10.62 |
| s2_category | 16.88 · 11.13 | 0.46 · 1261.57 | 28.85 · 16.00 |
| s3_top_products | 34.12 · 3.04 | 1.23 · 58.88 | 58.33 · 5.44 |
| s4_segment_discount | 33.33 · 9.34 | 0.93 · 119.81 | 57.35 · 10.11 |
| s5_high_value_customers | 17.10 · 7.49 | 0.43 · 137.14 | 29.18 · 8.57 |
| s6_store_category_mix | 68.51 · 2.27 | 2.02 · 33.28 | 113.81 · 9.09 |

### Query timings within mixed/8

| Original scenario | RAMSQL q/s · p99 ms | PostgreSQL q/s · p99 ms | IRDB q/s · p99 ms |
| --- | ---: | ---: | ---: |
| s1_region | 95.38 · 29.95 | 1.73 · 729.09 | 83.87 · 40.45 |
| s2_category | 48.59 · 40.45 | 0.76 · 7405.57 | 43.30 · 52.73 |
| s3_top_products | 96.67 · 22.78 | 1.75 · 405.50 | 84.50 · 20.22 |
| s4_segment_discount | 96.07 · 34.30 | 1.83 · 1130.49 | 83.50 · 40.45 |
| s5_high_value_customers | 48.47 · 28.93 | 0.85 · 922.89 | 41.41 · 34.30 |
| s6_store_category_mix | 193.45 · 21.76 | 3.32 · 190.46 | 167.89 · 34.30 |


## Live sales-full — qualification

Evidence: https://github.com/benor1470/dbMeter/actions/runs/46277002165/attempts/1

**NOT QUALIFIED — keep the PR unmerged; no README performance claim.**

Original correctness and capacity evidence: **passed**.

All rates are queries/transactions per second at the original JDBC boundary. Bold ratios highlight at least 2× measured leads, including limited leads that do not pass the full gate.

| Workload / clients | RAMSQL | PostgreSQL | IRDB | RAMSQL / fastest reference |
| --- | ---: | ---: | ---: | ---: |
| mixed/1 | 44.40 | 0.55 | 43.01 | 1.03× |
| mixed/8 | 91.88 | 0.70 | 57.38 | 1.60× |

Gate: all original checks, all declared cases, all three engines, three 60-second trials; at least 2× the faster reference in each case, separated trial ranges, and median p99 no more than 10% worse than either reference. Smoke results never qualify.

### Query timings within mixed/1

| Original scenario | RAMSQL q/s · p99 ms | PostgreSQL q/s · p99 ms | IRDB q/s · p99 ms |
| --- | ---: | ---: | ---: |
| q1_region_month | 7.25 · 38.40 | 0.10 · 1687.55 | 7.32 · 32.51 |
| q2_category_rank | 3.91 · 76.80 | 0.05 · 8556.07 | 3.50 · 82.94 |
| q3_top_products | 7.36 · 12.93 | 0.08 · 397.31 | 6.91 · 22.27 |
| q4_segment_discount_rollup | 7.26 · 29.44 | 0.08 · 2129.22 | 7.23 · 56.83 |
| q5_high_value_customers | 3.76 · 18.18 | 0.08 · 599.45 | 3.57 · 7.36 |
| q6_store_category_mix | 14.88 · 9.86 | 0.13 · 181.54 | 14.43 · 11.90 |

### Query timings within mixed/8

| Original scenario | RAMSQL q/s · p99 ms | PostgreSQL q/s · p99 ms | IRDB q/s · p99 ms |
| --- | ---: | ---: | ---: |
| q1_region_month | 15.48 · 243.71 | 0.17 · 7218.09 | 9.93 · 202.75 |
| q2_category_rank | 7.30 · 299.01 | 0.08 · 50809.26 | 4.70 · 274.43 |
| q3_top_products | 15.16 · 169.98 | 0.11 · 1881.28 | 9.09 · 165.89 |
| q4_segment_discount_rollup | 15.33 · 219.13 | 0.12 · 13747.95 | 9.41 · 471.04 |
| q5_high_value_customers | 8.15 · 190.46 | 0.04 · 2910.89 | 4.76 · 137.22 |
| q6_store_category_mix | 30.83 · 178.18 | 0.17 · 794.62 | 19.49 · 133.12 |


