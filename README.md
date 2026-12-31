# Stock Scorer

**Peer-relative fundamental scoring for US equities.** Enter a ticker and the
engine pulls its fundamentals, benchmarks every metric against a live,
sector-aware peer set, and returns a transparent **0–100 investment score**
across four weighted categories — with every underlying metric, percentile, and
contextual adjustment shown.

It is built around one principle: **a P/E of 28 means nothing in isolation.** It
only matters relative to the right peers. So instead of hard-coded thresholds,
Stock Scorer scores each metric by its *percentile rank within a computed peer
group*, then aggregates bottom-up into a single, explainable number.

```
 ┌──────────┐   ┌───────────────┐   ┌──────────────┐   ┌───────────────┐
 │  ticker  │ → │ peer discovery │ → │  percentile   │ → │ metric scoring │
 └──────────┘   │ + fundamentals │   │   ranking     │   │ (+ direction)  │
                └───────────────┘   └──────────────┘   └───────┬───────┘
                                                                │
 ┌──────────┐   ┌───────────────┐   ┌──────────────┐   ┌───────▼───────┐
 │ 0–100 +  │ ← │ final weighted │ ← │  contextual   │ ← │   category    │
 │ verdict  │   │     score      │   │ adjustments   │   │ aggregation   │
 └──────────┘   └───────────────┘   └──────────────┘   └───────────────┘
```

**Scope.** This is a current screening tool. No point-in-time fundamentals
archive or validated historical performance result ships with this project.
Discard earlier backtest output that paired current scores with past prices.

## Scoring methodology

**11 metrics → 4 categories → 1 score.**

| Category | Weight | Metrics |
|---|---|---|
| **Valuation** | 30% | P/E, PEG, Price/FCF |
| **Growth** | 25% | Revenue growth, EPS growth |
| **Profitability** | 25% | ROE, Operating margin, Net margin |
| **Risk** | 20% | Debt/Equity, Current ratio, Beta |

1. **Peer discovery** — for the target ticker, a sector/industry-aware peer set
   is assembled (cached in a local SQLite store) so comparisons are
   apples-to-apples.
2. **Percentile ranking** — each raw metric is converted to a percentile within
   the peer distribution (`scipy.stats.percentileofscore`).
3. **Direction-aware scoring** — "lower is better" metrics (P/E, debt, beta) are
   inverted so that *cheaper / safer = higher score*.
4. **Category aggregation** — metric scores roll up by intra-category weights.
5. **Contextual adjustments** — e.g. a high valuation is forgiven when growth
   justifies it; thin liquidity penalizes the risk score. Every adjustment is
   surfaced as a flag, never applied silently.
6. **Final weighted score** — categories combine into the 0–100 result with a
   plain-English rating and suggested action.

The whole pipeline is **glass-box**: the API and UI return every percentile and
per-metric score, so a number can always be traced back to its inputs.

## Quickstart

```bash
# 1. Install
python -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt

# 2. Run the API + web UI
uvicorn api.main:app --reload      # http://localhost:8000
```

Open <http://localhost:8000>, type a ticker (e.g. `AAPL`), and read the report.

## API

| Endpoint | Description |
|---|---|
| `GET /api/score/{ticker}` | Full scored report as JSON. `?refresh=true` bypasses the cache. |
| `GET /api/health` | Liveness check. |
| `GET /` | Single-page research frontend. |

```bash
curl http://localhost:8000/api/score/NVDA
```

The response includes the ticker, final score, categories, metric values and
percentile ranks, adjustments, and peer count.

Results are cached in-memory for one hour per ticker to avoid re-hitting the
upstream data provider. The API now uses a separate leaderboard cache
(`data/universe_scores_v2.json`). Legacy scores reversed the lower-is-better
metrics twice and omitted net margin. The shared scorer now keeps raw
percentiles and applies direction once, in `MetricScorer`.

## Offline historical replay

The old relative-month interface has been retired. The backtester has no live
client or peer lookup. It requires a dated cohort and explicit price observations.
For an archive stored as a JSON array of snapshots and a JSON object of price
windows keyed by uppercase ticker, use the following from Python.

```python
import json
from datetime import datetime
from pathlib import Path
from src.backtesting.backtester import Backtester, PeerSnapshot, PriceWindow

def replay(archive_path, prices_path, tickers, score_date: datetime):
    snapshots = [PeerSnapshot(**s) for s in json.loads(Path(archive_path).read_text())]
    prices = {t: PriceWindow(**p) for t, p in json.loads(Path(prices_path).read_text()).items()}
    return Backtester().backtest_stocks(
        tickers, score_date=score_date, archive=snapshots, prices=prices
    )
```

- Each snapshot contains `ticker`, `archive_id`, `available_at` and `members`.
  Include the target and its peers as they were known then. Each member is a
  [StockMetrics](src/utils/models.py) record with an explicit `last_updated`
  marking when its latest input became public, including revisions. A fiscal
  period end alone is insufficient. Keep the filing references, market inputs
  and membership history under the archive ID.
- Use timezone-aware timestamps throughout. The latest snapshot available at
  or before `score_date` wins. A later revision cannot change an earlier replay.
  The run fails if any selected member postdates its snapshot, any selected
  target lacks a scored category, or any requested ticker lacks evidence.
- Supply `source_id`, `entry_at`, `exit_at`, `entry_price` and `exit_price` for
  each ticker. Use the same two observed times for the entire cohort, both
  strictly after the cutoff, with entry before exit and no future observations.
  Return is exit price divided by entry price minus one. Use a consistent
  adjustment basis and preserve delistings and corporate actions in the source.

The caller must verify source dates, historical universe membership, prices
and adjustment conventions. The code checks the supplied metadata and cannot
authenticate it or correct survivorship bias. No transaction costs or execution
model are included. The [regressions](tests/test_backtesting.py) use synthetic
inputs solely to check behavior.

## Testing

The pure-math core (percentiles, direction handling, aggregation, weighting,
interpretation) is covered by a fast, network-free suite:

```bash
python -m pytest -q       # offline scoring and historical replay
pytest --cov=src          # with coverage
```

## Project structure

```
api/                 FastAPI service (score endpoint + static frontend)
frontend/            Single-page research UI (vanilla HTML/CSS/JS)
src/
  data/              yfinance client, peer manager, industry database
  scoring/           percentile → metric → category → adjustments → final
  scanning/          multi-ticker universe scanner
  backtesting/       offline replay requiring archived inputs
  explanation/       natural-language report generation
  utils/             config (weights/metrics) + Pydantic models
tests/               unit tests for the scoring pipeline
```

## Tech

Python · FastAPI · pandas / numpy / scipy · yfinance · Pydantic · vanilla JS

## Disclaimer

For research and educational purposes only. **Not investment advice.** Scores
are relative to a computed peer set and depend on data availability from the
upstream provider.

## License

[MIT](LICENSE)
