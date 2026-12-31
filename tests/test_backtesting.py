"""Synthetic fixtures only. No Yahoo client, peer database, or live prices."""

import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import Mock

import pandas as pd

from src.backtesting.backtester import ArchivedMetrics, Backtester, PeerSnapshot, PriceWindow
from src.scoring.engine import StockScoringEngine
from src.utils.models import StockMetrics


CUTOFF = datetime(2020, 1, 2, 21, tzinfo=timezone.utc)


def metrics(ticker, value):
    return StockMetrics(
        ticker=ticker, pe_ratio=value, peg_ratio=value, price_to_fcf=value,
        debt_to_equity=value, beta=value, current_ratio=2, net_margin=value,
        revenue_growth=0.1, eps_growth=0.1, roe=value, operating_margin=value,
        last_updated=CUTOFF,
    )


class RegressionTests(unittest.TestCase):
    def test_no_archive_refuses_before_scoring(self):
        tester = Backtester()
        tester.engine = Mock()
        tester.engine.score_stock.return_value = None
        with self.assertRaisesRegex(ValueError, "archive"):
            tester.backtest_stocks(["AAA"])
        tester.engine.score_stock.assert_not_called()

    def test_lower_is_better_is_applied_exactly_once(self):
        engine = StockScoringEngine(offline=True)
        peers = {"AAA": metrics("AAA", 1), "BBB": metrics("BBB", 2)}
        result = engine.score_snapshot("BBB", peers)
        scores = {
            m.metric_name: (m.percentile, m.score)
            for c in result.category_scores.values() for m in c.metric_scores
        }
        for name in ("pe_ratio", "peg_ratio", "price_to_fcf", "debt_to_equity", "beta"):
            with self.subTest(name=name):
                self.assertEqual(scores[name], (100, 0))
        self.assertEqual(scores["net_margin"], (100, 100))

    def test_screen_and_replay_use_same_math(self):
        engine = StockScoringEngine(offline=True)
        with self.assertRaises(RuntimeError):
            engine.score_stock("AAA")
        peers = {"AAA": metrics("AAA", 1), "BBB": metrics("BBB", 2)}
        engine.peer_manager = Mock()
        engine.peer_manager.get_peer_metrics.return_value = peers
        live = engine.score_stock("aaa")
        archived = engine.score_snapshot("AAA", peers)
        self.assertEqual(live.category_scores, archived.category_scores)
        self.assertEqual(live.final_score, archived.final_score)
        engine.peer_manager.get_peer_metrics.assert_called_once_with("AAA", force_refresh=False)

    def test_old_proxy_output_cannot_be_reported(self):
        frame = pd.DataFrame({
            "ticker": ["AAA", "BBB"], "final_score": [70, 40],
            "forward_return": [.2, -.1], "score_date": [CUTOFF] * 2,
        })
        with self.assertRaisesRegex(ValueError, "archive"):
            Backtester().generate_report(frame)


def snapshot(ticker="AAA", when=CUTOFF, value=1, archive_id="test-archive"):
    members = [metrics("AAA", value).model_dump(), metrics("BBB", 2).model_dump()]
    for member in members:
        member["last_updated"] = when
    return PeerSnapshot(
        ticker=ticker, archive_id=archive_id, available_at=when, members=members,
    )


def window(**overrides):
    data = dict(
        entry_at=CUTOFF + timedelta(days=1), exit_at=CUTOFF + timedelta(days=32),
        entry_price=100, exit_price=90, source_id="test-prices",
    )
    return PriceWindow(**{**data, **overrides})


class ReplayTests(unittest.TestCase):
    def setUp(self):
        self.tester = Backtester()
        self.tester.engine.score_stock = Mock(side_effect=AssertionError("live scoring"))

    def replay(self, **overrides):
        request = dict(
            tickers=["AAA"], score_date=CUTOFF, archive=[snapshot()], prices={"AAA": window()},
        )
        return self.tester.backtest_stocks(**{**request, **overrides})

    def test_exact_cutoff_and_price_loss(self):
        self.assertIsNone(self.tester.engine.peer_manager)
        row = self.replay().iloc[0]
        self.assertEqual(row.available_at, CUTOFF)
        self.assertEqual(row.archive_id, "test-archive")
        self.assertEqual(row.price_source_id, "test-prices")
        self.assertAlmostEqual(row.forward_return, -0.1)
        self.tester.engine.score_stock.assert_not_called()

    def test_restatement_does_not_change_prior_score(self):
        before = snapshot(when=CUTOFF - timedelta(days=1), value=3, archive_id="older")
        after = snapshot(when=CUTOFF + timedelta(seconds=1), value=3, archive_id="revised")
        baseline = self.replay()
        updated = self.replay(archive=[after, snapshot(), before])
        pd.testing.assert_frame_equal(baseline, updated)
        later = self.replay(archive=[snapshot(), after], score_date=after.available_at)
        self.assertEqual(later.archive_id.iloc[0], "revised")
        self.assertNotEqual(baseline.final_score.iloc[0], later.final_score.iloc[0])

    def test_equal_instant_in_different_timezones(self):
        local_cutoff = CUTOFF.astimezone(timezone(timedelta(hours=-5)))
        pd.testing.assert_frame_equal(self.replay(), self.replay(score_date=local_cutoff))

    def test_late_member_invalidates_whole_peer_set(self):
        for index in (0, 1):
            vintage = snapshot()
            vintage.members[index].last_updated += timedelta(seconds=1)
            with self.subTest(index=index), self.assertRaisesRegex(ValueError, "postdates"):
                self.replay(archive=[vintage])

    def test_invalid_peer_sets(self):
        duplicate = snapshot()
        duplicate.members[1].ticker = "aaa"
        missing = snapshot()
        missing.members[0].ticker = "CCC"
        empty = snapshot()
        empty.members[0].revenue_growth = None
        empty.members[0].eps_growth = None
        for vintage in (duplicate, missing, empty):
            with self.subTest(vintage=vintage), self.assertRaises(ValueError):
                self.replay(archive=[vintage])

    def test_no_silent_drop_or_fallback(self):
        for kwargs in (
            {"archive": []}, {"prices": {}}, {"archive": [snapshot(), snapshot()]},
            {"archive": [snapshot(when=CUTOFF + timedelta(seconds=1))]},
            {"tickers": ["AAA", "BBB"]}, {"tickers": ["AAA", "aaa"]},
            {"tickers": []}, {"score_date": CUTOFF.replace(tzinfo=None)},
        ):
            with self.subTest(kwargs=kwargs), self.assertRaises(ValueError):
                self.replay(**kwargs)

    def test_undated_or_invalid_inputs(self):
        with self.assertRaises(ValueError):
            ArchivedMetrics(ticker="AAA")
        with self.assertRaises(ValueError):
            snapshot(when=CUTOFF.replace(tzinfo=None))
        with self.assertRaises(ValueError):
            snapshot(archive_id=" ")
        with self.assertRaises(ValueError):
            snapshot(value=float("inf"))
        for value in (0, -1, float("inf"), float("nan")):
            with self.subTest(value=value), self.assertRaises(ValueError):
                window(entry_price=value)

    def test_invalid_return_windows(self):
        for price in (
            window(entry_at=CUTOFF), window(exit_at=CUTOFF),
            window(exit_at=datetime.now(timezone.utc) + timedelta(days=1)),
        ):
            with self.subTest(price=price), self.assertRaisesRegex(ValueError, "entry_at"):
                self.replay(prices={"AAA": price})

    def test_two_targets_share_observation_dates(self):
        request = dict(tickers=["AAA", "BBB"], archive=[snapshot(), snapshot("BBB")])
        frame = self.replay(**request, prices={"AAA": window(), "BBB": window(exit_price=110)})
        analysis = self.tester.analyze_results(frame)
        self.assertAlmostEqual(frame.forward_return.iloc[1], .10)
        self.assertNotIn("final", analysis["category_correlations"])
        self.assertIn(CUTOFF.isoformat(), self.tester.generate_report(frame))
        with self.assertRaisesRegex(ValueError, "price window"):
            self.replay(**request, prices={
                "AAA": window(), "BBB": window(exit_at=CUTOFF + timedelta(days=33)),
            })

    def test_report_rechecks_provenance(self):
        frame = self.replay()
        for kwargs in (
            {"available_at": CUTOFF + timedelta(days=1)}, {"archive_id": ""},
            {"forward_return": float("nan")}, {"entry_at": CUTOFF},
        ):
            with self.subTest(kwargs=kwargs), self.assertRaises(ValueError):
                self.tester.generate_report(frame.assign(**kwargs))
