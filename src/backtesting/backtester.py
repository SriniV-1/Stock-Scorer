"""Offline replay of archived peer fundamentals against later prices."""

from datetime import datetime, timezone
from math import isfinite
from typing import Iterable, Mapping, Optional

import pandas as pd
from pydantic import AwareDatetime, BaseModel, ConfigDict, Field

from src.scoring.engine import StockScoringEngine
from src.utils.config import CATEGORY_WEIGHTS
from src.utils.models import StockMetrics


class ArchivedMetrics(StockMetrics):
    """The time the last input became public, including any revisions."""

    model_config = ConfigDict(allow_inf_nan=False, extra="forbid", validate_assignment=True)
    last_updated: AwareDatetime = Field(...)


class PeerSnapshot(BaseModel):
    """An archived target and its contemporaneous peer membership."""

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True, frozen=True)
    ticker: str = Field(min_length=1)
    archive_id: str = Field(min_length=1)
    available_at: AwareDatetime
    members: tuple[ArchivedMetrics, ...] = Field(min_length=2)

    def peer_data(self) -> dict[str, ArchivedMetrics]:
        peers = {}
        for member in self.members:
            symbol = member.ticker.strip().upper()
            if not symbol or symbol in peers:
                raise ValueError("Blank or duplicate member in archived peer set")
            if member.last_updated > self.available_at:
                raise ValueError(f"{symbol} input postdates the archived snapshot")
            peers[symbol] = member
        if self.ticker.upper() not in peers:
            raise ValueError(f"{self.ticker} is missing from its archived peer set")
        return peers


class PriceWindow(BaseModel):
    """Two observed prices on a consistent adjustment basis."""

    model_config = ConfigDict(
        allow_inf_nan=False, extra="forbid", str_strip_whitespace=True, frozen=True,
    )
    source_id: str = Field(min_length=1)
    entry_at: AwareDatetime
    exit_at: AwareDatetime
    entry_price: float = Field(gt=0)
    exit_price: float = Field(gt=0)


def _utc(value: datetime) -> datetime:
    if not isinstance(value, datetime) or pd.isna(value) or value.utcoffset() is None:
        raise ValueError("Expected a timezone-aware timestamp")
    return value.astimezone(timezone.utc)


def _validate_window(cutoff: datetime, entry: datetime, exit_: datetime) -> None:
    if not cutoff < entry < exit_ <= datetime.now(timezone.utc):
        raise ValueError("Require score_date < entry_at < exit_at <= now")


class Backtester:
    def __init__(self):
        self.engine = StockScoringEngine(offline=True)

    def backtest_stocks(
        self,
        tickers: list[str],
        *,
        score_date: Optional[datetime] = None,
        archive: Optional[Iterable[PeerSnapshot]] = None,
        prices: Optional[Mapping[str, PriceWindow]] = None,
    ) -> pd.DataFrame:
        """Replay one complete cohort. Missing evidence invalidates the whole run."""
        if archive is None or prices is None or score_date is None:
            raise ValueError("Historical scoring requires an archive, score_date and prices")
        cutoff = _utc(score_date)
        symbols = [ticker.strip().upper() for ticker in tickers]
        if not symbols or "" in symbols or len(set(symbols)) != len(symbols):
            raise ValueError("Supply distinct, nonempty tickers")

        # Select the latest eligible vintage without incorporating later restatements.
        eligible = {symbol: {} for symbol in symbols}
        for snapshot in archive:
            symbol = snapshot.ticker.upper()
            available = _utc(snapshot.available_at)
            if symbol not in eligible or available > cutoff:
                continue
            if available in eligible[symbol]:
                raise ValueError(f"Ambiguous archive vintage for {symbol}")
            eligible[symbol][available] = snapshot

        results = []
        for ticker in symbols:
            vintages = eligible[ticker]
            if not vintages or ticker not in prices:
                raise ValueError(f"Missing eligible archive or prices for {ticker}")
            available = max(vintages)
            snapshot = vintages[available]
            price = prices[ticker]
            entry, exit_ = _utc(price.entry_at), _utc(price.exit_at)
            _validate_window(cutoff, entry, exit_)
            scoring = self.engine.score_snapshot(ticker, snapshot.peer_data())
            # Live scoring can substitute neutral scores for wholly missing categories.
            if any(not category.metric_scores for category in scoring.category_scores.values()):
                raise ValueError(f"Insufficient archived category coverage for {ticker}")

            results.append({
                "ticker": ticker,
                "score_date": cutoff,
                "archive_id": snapshot.archive_id,
                "available_at": available,
                "price_source_id": price.source_id,
                "entry_at": entry,
                "exit_at": exit_,
                "forward_return": price.exit_price / price.entry_price - 1,
                "final_score": scoring.final_score,
                **{f"{name}_score": category.score
                   for name, category in scoring.category_scores.items()},
            })

        frame = pd.DataFrame(results)
        self._validate_results(frame)
        return frame

    @staticmethod
    def _validate_results(frame: pd.DataFrame) -> None:
        """Reject legacy current-score proxies and mixed or invalid time windows."""
        required = {
            "ticker", "archive_id", "available_at", "score_date", "price_source_id",
            "entry_at", "exit_at", "forward_return", "final_score",
        }
        if frame.empty or not required.issubset(frame) or frame[list(required)].isna().any().any():
            raise ValueError("Results require archive provenance and dated price windows")
        for name in ("ticker", "archive_id", "price_source_id"):
            if not all(isinstance(val, str) and val.strip() for val in frame[name]):
                raise ValueError(f"Missing {name}")
        if frame.ticker.str.strip().str.upper().duplicated().any():
            raise ValueError("Duplicate ticker in results")
        dates = ["score_date", "entry_at", "exit_at"]
        if any(frame[name].nunique() != 1 for name in dates):
            raise ValueError("All tickers must share one score date and price window")
        cutoff, entry, exit_ = (_utc(frame[name].iloc[0]) for name in dates)
        _validate_window(cutoff, entry, exit_)
        if any(_utc(at) > cutoff for at in frame.available_at):
            raise ValueError("Archive postdates the score date")
        if not frame.final_score.between(0, 100).all() or not all(map(isfinite, frame.forward_return)):
            raise ValueError("Invalid scores or returns")

    def analyze_results(self, backtest_df: pd.DataFrame) -> dict:
        """Describe an archived cohort. Correlations require variation in both series."""
        self._validate_results(backtest_df)
        returns = backtest_df.forward_return
        scores = backtest_df.final_score

        def correlation(values):
            if values.nunique() < 2 or returns.nunique() < 2:
                return None
            return values.corr(returns)

        high = returns[scores >= 65]
        top = returns[scores >= scores.quantile(.75)].mean()
        bottom = returns[scores <= scores.quantile(.25)].mean()
        return {
            "score_return_correlation": correlation(scores),
            "top_quartile_avg_return": top,
            "bottom_quartile_avg_return": bottom,
            "top_vs_bottom_spread": top - bottom,
            "high_score_hit_rate": (high > 0).mean() if len(high) else None,
            "category_correlations": {
                name: correlation(backtest_df[f"{name}_score"])
                for name in CATEGORY_WEIGHTS if f"{name}_score" in backtest_df
            },
        }

    def generate_report(self, backtest_df: pd.DataFrame) -> str:
        """Summarize a single window without claiming predictive performance."""
        analysis = self.analyze_results(backtest_df)
        row = backtest_df.iloc[0]
        report = [
            "Archived peer snapshots · descriptive replay only",
            f"Cutoff {row.score_date.isoformat()}",
            f"Price window {row.entry_at.isoformat()} to {row.exit_at.isoformat()}",
            f"Stocks analyzed: {len(backtest_df)}",
        ]
        corr = analysis["score_return_correlation"]
        if corr is not None:
            report.append(f"Score vs return correlation: {corr:.3f}")
        if len(backtest_df) >= 4 and backtest_df.final_score.nunique() >= 4:
            report.extend([
                f"Top quartile avg return: {analysis['top_quartile_avg_return']:.2%}",
                f"Bottom quartile avg return: {analysis['bottom_quartile_avg_return']:.2%}",
            ])
        if analysis["high_score_hit_rate"] is not None:
            report.append(
                f"Scores ≥65 with positive returns: {analysis['high_score_hit_rate']:.1%}"
            )
        return "\n".join(report)
