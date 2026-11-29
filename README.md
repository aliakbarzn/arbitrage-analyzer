# arbitrage-analyzer

Feasibility study for a Nobitex ↔ Wallex inventory arbitrage bot on `TRXUSDT`.
Measure the market before writing any order code. Read `ROADMAP.md` first.

## Layout

```
record_books.py                # v2 recorder: event-driven, 10-level depth, depth-aware profit
start_recorder.cmd [SYMBOL]    # Windows: start one symbol detached (default TRXUSDT)
start_all_recorders.cmd        # Windows: TRXUSDT and BTCUSDT side by side
ROADMAP.md                     # plan, rules, and the go/no-go decision
legacy/record_books_v1.py      # v1 recorder (0.5 s top-of-book snapshots), frozen
data/v2/<SYMBOL>/              # new recordings, one CSV per UTC day (git-ignored)
data/legacy/                   # v1 dataset + findings + schema
```

## Run

```
pip install -r requirements.txt
python record_books.py                     # TRXUSDT -> data/v2/TRXUSDT/
python record_books.py --symbol BTCUSDT    # BTCUSDT -> data/v2/BTCUSDT/
python record_books.py --duration 30       # smoke test
```

The recorder is symbol-agnostic and the two symbols run as separate processes.
Output goes to `data/v2/<SYMBOL>/`. See the step 1 section of `ROADMAP.md` for
the column definitions, the storage cost, and the decision rule that the run is
judged by.

No API keys, no orders. Public market data only.
