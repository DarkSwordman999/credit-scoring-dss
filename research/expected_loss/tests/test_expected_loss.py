from __future__ import annotations

import json
import subprocess
import sys
import unittest
from concurrent.futures import CancelledError, ThreadPoolExecutor
from decimal import Decimal, localcontext
from pathlib import Path
from threading import Barrier, Event

from research.expected_loss import (
    KeyConflict, QueueFull, ResearchRunner, Scenario, calculate, calculate_many, compare, sensitivity,
)

ROOT = Path(__file__).resolve().parents[3]


class ExpectedLossTests(unittest.TestCase):
    def test_exact_arithmetic(self):
        item = calculate(Scenario("base", "0.02", "0.45", "100000.00"))
        self.assertEqual(item.expected_loss, Decimal("900"))
        self.assertEqual(item.loss_rate, Decimal("0.009"))
        with localcontext() as ctx:
            ctx.prec = 2
            large = calculate(Scenario("large", "0.12345678", "0.87654321", "999999999999.99"))
        self.assertEqual(large.expected_loss, Decimal("108215202237.462717847977625362"))

    def test_zero_and_upper_bounds(self):
        for pd, lgd, ead in [("0", "1", "100"), ("1", "0", "100"), ("1", "1", "0")]:
            with self.subTest(pd=pd, lgd=lgd, ead=ead):
                item = calculate(Scenario("base", pd, lgd, ead))
                self.assertEqual(item.expected_loss, 0)
                if ead == "0":
                    self.assertIsNone(item.loss_rate)
        self.assertEqual(calculate(Scenario("max", 1, 1, "1000000000000")).expected_loss,
                         Decimal("1000000000000"))

    def test_validation(self):
        for value in (True, 0.1, "1.01", "-0.1", "nan", "inf", "1e-2", "0.123456789",
                      Decimal("sNaN"), Decimal("Infinity"), "9" * 100):
            with self.subTest(value=value), self.assertRaises(ValueError):
                Scenario("base", value, "0.5", "100")
        for value in ("1000000000000.01", "-1", "0.001", None):
            with self.subTest(value=value), self.assertRaises(ValueError):
                Scenario("base", "0.5", "0.5", value)
        with self.assertRaises(ValueError):
            Scenario("not a label", 1, 1, 1)
        with self.assertRaises(ValueError):
            Scenario("base", 0, "2", 100)
        with self.assertRaises(ValueError):
            calculate_many([Scenario("base", 1, 1, 1)], workers=True)
        with self.assertRaises(ValueError):
            calculate_many([], workers=1)

    def test_compare_and_grid(self):
        base = Scenario("base", "0.02", "0.4", 100_000)
        alternatives = compare([base, Scenario("condition-B", "0.03", "0.4", 80_000)])
        self.assertEqual([delta for _, delta in alternatives], [0, 160])
        self.assertEqual([row.scenario.name for row, _ in alternatives], ["base", "condition-B"])
        grid = sensitivity(base, ["0.3", "0.5"], ["90000", "110000"])
        self.assertEqual([row.expected_loss for row, _ in grid], [540, 660, 900, 1100])
        self.assertEqual([delta for _, delta in grid], [-260, -140, 100, 300])
        with self.assertRaises(ValueError):
            compare([base, base])
        with self.assertRaises(ValueError):
            sensitivity(base, ["0.1"] * 32, ["1"] * 32)

    def test_exact_order_and_equality_process_pool(self):
        scenarios = [Scenario(f"case-{i}", "0.02", "0.4", i) for i in range(31)]
        seq = calculate_many(scenarios)
        self.assertEqual(calculate_many(scenarios, workers=3), seq)
        self.assertEqual(compare(scenarios, 2), compare(scenarios))

    def test_cli_json_and_rejection(self):
        command = [sys.executable, "-m", "research.expected_loss", "calculate",
                   "--pd", "0.02", "--lgd", "0.45", "--ead", "100000", "--currency", "RUB"]
        process = subprocess.run(command, cwd=ROOT, capture_output=True, text=True, check=True, timeout=30)
        payload = json.loads(process.stdout)
        self.assertEqual(Decimal(payload["baseline"]["expected_loss"]), 900)
        self.assertIn("не рекомендация", payload["disclaimer"])
        invalid = command[:]
        invalid[invalid.index("0.02")] = "2"
        result = subprocess.run(invalid, cwd=ROOT, capture_output=True, text=True, timeout=10)
        self.assertEqual(result.returncode, 2)
        self.assertNotIn("Traceback", result.stderr)


class _BlockingRunner(ResearchRunner):
    def __init__(self, *args, **kwargs):
        self.entered, self.release = Event(), Event()
        super().__init__(*args, **kwargs)

    def _evaluate(self, payload):
        self.entered.set()
        if not self.release.wait(10):
            raise TimeoutError("test barrier not released")
        return super()._evaluate(payload)


class QueueTests(unittest.TestCase):
    def test_concurrent_duplicate_key_shares_task_and_result(self):
        runner = _BlockingRunner(workers=1, max_inflight=2, max_records=2)
        self.addCleanup(runner.close)
        self.addCleanup(runner.release.set)
        barrier = Barrier(8)
        inputs = [Scenario("base", "0.02", "0.4", 100)]

        def submit(index):
            barrier.wait(timeout=10)
            # Alternate Decimal-equivalent string representations.
            same = inputs if index % 2 else [Scenario("base", "0.020", "0.40", "100.00")]
            return runner.submit("one", same)

        with ThreadPoolExecutor(max_workers=8) as contenders:
            futures = list(contenders.map(submit, range(8)))
        self.assertTrue(runner.entered.wait(5))
        self.assertTrue(all(future is futures[0] for future in futures))
        with self.assertRaises(KeyConflict):
            runner.submit("one", [Scenario("base", 1, 1, 1)])
        runner.release.set()
        self.assertEqual(futures[0].result(timeout=5), tuple(calculate_many(inputs)))
        self.assertIs(runner.submit("one", inputs), futures[0])

    def test_distinct_jobs_run_concurrently(self):
        barrier = Barrier(3)

        class ConcurrentRunner(ResearchRunner):
            def _evaluate(self, payload):
                barrier.wait(timeout=5)
                return super()._evaluate(payload)

        with ConcurrentRunner(workers=2, max_inflight=2) as runner:
            payload = [Scenario("base", "0.02", "0.4", 100)]
            first = runner.submit("first", payload)
            second = runner.submit("second", payload)
            # Both distinct jobs must be running to pass this barrier.
            barrier.wait(timeout=5)
            self.assertEqual(first.result(timeout=5), second.result(timeout=5))

    def test_repeated_cancel_does_not_accumulate_physical_queue(self):
        runner = _BlockingRunner(workers=1, max_inflight=2, max_records=2)
        self.addCleanup(runner.close)
        self.addCleanup(runner.release.set)
        payload = [Scenario("base", "0.02", "0.4", 100)]
        first = runner.submit("running", payload)
        self.assertTrue(runner.entered.wait(5))
        for index in range(50):
            key = f"pending-{index}"
            future = runner.submit(key, payload)
            self.assertTrue(runner.cancel_pending(key))
            self.assertTrue(future.cancelled())
            self.assertEqual(len(runner._queue), 0)
            self.assertLessEqual(len(runner._records), 2)
        runner.release.set()
        self.assertEqual(first.result(timeout=5), tuple(calculate_many(payload)))

    def test_pending_cancel_capacity_and_eviction(self):
        runner = _BlockingRunner(workers=1, max_inflight=2, max_records=2)
        self.addCleanup(runner.close)
        self.addCleanup(runner.release.set)
        payload = [Scenario("base", "0.02", "0.4", 100)]
        first = runner.submit("running", payload)
        self.assertTrue(runner.entered.wait(5))
        second = runner.submit("pending", payload)
        with self.assertRaises(QueueFull):
            runner.submit("overflow", payload)
        self.assertFalse(runner.cancel_pending("running"))
        self.assertTrue(runner.cancel_pending("pending"))
        with self.assertRaises(CancelledError):
            second.result(timeout=5)
        self.assertIs(runner.submit("pending", payload), second)
        replacement = runner.submit("replacement", payload)
        runner.release.set()
        self.assertEqual(first.result(timeout=5), replacement.result(timeout=5))
        runner.close()
        with self.assertRaises(RuntimeError):
            runner.submit("late", payload)


if __name__ == "__main__":
    unittest.main()
