# Architecture

The scanner keeps supplier structure, marketplace evidence, trading state, and publication state separate. The demo supplies in-memory fixtures at the same boundary used by the live Keybin and G2A clients.

```mermaid
flowchart LR
    S[Supplier pages and inventory] --> C[Structural cache]
    C --> Q[Native marketplace SKU matching]
    D[Ranked and filtered demand] --> Q
    D --> R[Independent reference catalog]
    Q --> E[Offer, tier and proceeds evaluation]
    P[Retail snapshots and simulation results] --> E
    E --> K[Resumable Complete Scan checkpoint]
    K --> L[SQLite ledger and tracked transitions]
    L --> A[JSON audits and HTML report]
    L --> O[Publication outbox and fixture workbook]
```

## Evidence and state

- `suppliers.py` requires an explicit native mapping and verifies title, edition, platform and key delivery. Inconsistent or ambiguous identity routes to review. Region wording is evidence, and actual activation eligibility needs independent verification.
- `engine.py` checks monthly and weekly demand before pricing. A response omission, explicit zero and failed request carry different states. Prices, fees and volume tiers use Decimal arithmetic. A single eligible offer can contribute stock only once.
- `complete_scan.py` checkpoints catalog pages and discovery evaluations in SQLite. It validates page boundaries after interruption and rewinds when they shift. Independent serialized supplier and marketplace reads overlap in a bounded product pool. Discovery and final recheck are distinct phases.
- `history.py` keeps runs, per-product evaluations, provider call records and tracked transitions. A definitive adverse fresh price can create a loss. An incomplete run can carry a prior quote with its original timestamp and no action eligibility.
- `reference_catalog.py` maintains immutable ranked observations and a versioned current view. It advances the view only after enough of the ranking is observed. Membership is independent of supplier mappings and trading eligibility.
- `publication.py` maintains a persisted outbox. `sheets.py` writes and verifies a Google Sheets snapshot through an explicit operator-selected authorization. Workbook fixtures exercise two-tab receipt checks, ambiguous responses, and superseded retries. The standalone HTML view uses saved reports and evaluations.
- `validated.py` reuses a paced G2A HTTPS connection and a streaming PowerShell supplier reader. The Windows client uses a fixed SSH job protocol. The optional systemd service shares the scanner lock and exposes sanitized receipts to the operator account.

## Directory guide

| Directory | Role |
| --- | --- |
| `app/` | Engine, scanner modes, checkpoint, ledger, reference data, publication and fixture logic |
| `app/deploy/` | Portable fixture seeding, state backup and reference benchmark exercise |
| `app/tests/` | Applicable scanner, persistence, report, retry and reference regressions |
| `desktop/` | Configurable Windows client and offline button fixtures |
| `deploy/systemd/` | Generic hardened service and operator policy examples |
| `scripts/` | Demo, synthetic seed generator, offline tests, HTML renderer and benchmark |
| `docs/` | Architecture and measurement method |
| `.github/workflows/` | Proposed Windows and Linux regression workflow |
