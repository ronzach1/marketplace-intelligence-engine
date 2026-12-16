# Reference catalog benchmark

Run `python -B scripts/benchmark_reference.py --runs 3` with Python 3.12. Each sample starts with fresh temporary state and a generated ranking served in process. The timer covers fixture seeding, the Complete Scan ranking integration, membership projection, a second process attempting to acquire the held state lock, lookup from the cached ranking, integrity checks, and SQLite backup and restore. Cleanup occurs after the timer.

The fixture should produce 137 pages, 13,700 recorded observations and 8,400 Steam-key reference members. Checks verify a blocked concurrent refresh, a reused ranking, unchanged seed ledger and supplier cache hashes, and equivalent restored reference views. The command reports individual sample times, median, Python, SQLite, OS, architecture and processor information. Compare like-for-like results. The exercise contains no network latency, measures no full scan pricing throughput and reports no memory result.

## Measured result

A five-sample run on Windows 11 (AMD64, Intel Family 6 Model 186, Python 3.12.10, SQLite 3.49.1) returned **1.029, 1.061, 1.185, 0.960, and 0.885 seconds**. The median was **1.029 seconds**. Each sample used new temporary local state. Hosted CI runs one sample on each platform as a functional smoke test without a wall-time threshold.

## Historical production recovery

An isolated Linux recovery finalized more than 25,000 saved evaluations from an interrupted production checkpoint in approximately 6.1 seconds. Peak memory was approximately 183 MiB at the service cgroup. The original scan had partial coverage. The recovery made zero marketplace requests and preserved the existing production ledger. Repeating recovery produced no further ledger changes.

These historical observations cover saved-evidence finalization. Live catalog collection, provider latency and end-to-end scan throughput were outside the measured phase. The fixture benchmark above is independently reproducible without production inputs.
