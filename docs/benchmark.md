# Reference catalog benchmark

Run `python -B scripts/benchmark_reference.py --runs 3` with Python 3.12. Each sample starts with fresh temporary state and a generated ranking served in process. The timer covers fixture seeding, the Complete Scan ranking integration, membership projection, a second process attempting to acquire the held state lock, lookup from the cached ranking, integrity checks, and SQLite backup and restore. Cleanup occurs after the timer.

The fixture should produce 137 pages, 13,700 recorded observations and 8,400 Steam-key reference members. Checks verify a blocked concurrent refresh, a reused ranking, unchanged seed ledger and supplier cache hashes, and equivalent restored reference views. The command reports individual sample times, median, Python, SQLite, OS, architecture and processor information. Compare like-for-like results. The exercise contains no network latency, measures no full scan pricing throughput and reports no memory result.

## Historical recovery measurement

An isolated Linux replay of an interrupted checkpoint finalized more than 25,000 evaluations in approximately 6.1 seconds, with a service cgroup peak of approximately 183 MiB. The measured phase finalized already collected evidence, preserved the prior ledger, and made zero provider requests. The historical run supplied operational evidence for recovery. The repository ships reproducible generated cases and aggregate figures.
