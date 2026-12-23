"""Run unittest discovery and fail when the set of skipped tests differs from the expected set.

``python -m unittest`` reports a skip as success, so a provisioned runtime that silently disappears (or a
new ``skipUnless`` nobody noticed) would keep CI green. This runner compares every skipped test id with
the lines of ``--expected-skips`` (blank lines and ``#`` comments ignored) and fails on any difference in
either direction. ``--allow-skip-reason`` exempts skips whose reason starts with a prefix (a leg that
runs on a deliberately different platform, such as a SQLite without ``sqlite_dbpage``). Standard library
only, so it also runs under the Docling interpreter.
"""
import argparse
import collections
from pathlib import Path
import sys
import time
import unittest


def expected(path):
    if path is None:
        return set()
    lines = (line.strip() for line in Path(path).read_text().splitlines())
    return {line for line in lines if line and not line.startswith("#")}


class TimedResult(unittest.TextTestResult):
    """Adds each test's wall time to its module's total, so a slow stage is visible in the log."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.module_seconds = collections.Counter()
        self.module_tests = collections.Counter()
        self._started = 0.0

    def startTest(self, test):
        self._started = time.perf_counter()
        super().startTest(test)

    def stopTest(self, test):
        module = test.id().rsplit(".", 2)[0]
        self.module_seconds[module] += time.perf_counter() - self._started
        self.module_tests[module] += 1
        super().stopTest(test)


def report_modules(result, count, stream):
    """Print the slowest modules with their share of the run (the total is what the CI job budget is spent on)."""
    total = sum(result.module_seconds.values()) or 1.0
    print(f"\nSlowest test modules (of {len(result.module_seconds)}; {total:.0f}s in tests)", file=stream)
    for module, seconds in result.module_seconds.most_common(count):
        print(f"{seconds:8.1f}s {seconds / total:5.1%} {result.module_tests[module]:4d} tests  {module}", file=stream)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--start", default="tests", help="discovery directory (default: tests)")
    parser.add_argument("--pattern", default="test*.py")
    parser.add_argument("--expected-skips", help="file of test ids that must be the exact skip set")
    parser.add_argument("--allow-skip-reason", action="append", metavar="PREFIX",
                        help="also accept (never require) skips whose reason starts with PREFIX; repeatable")
    parser.add_argument("--durations", type=int, default=15, help="report the N slowest tests")
    parser.add_argument("--module-durations", type=int, default=15, help="report the N slowest test modules")
    arguments = parser.parse_args(argv)

    sys.path.insert(0, str(Path.cwd()))
    suite = unittest.TestLoader().discover(arguments.start, pattern=arguments.pattern)
    runner = unittest.TextTestRunner(verbosity=2, durations=arguments.durations, resultclass=TimedResult)
    result = runner.run(suite)
    report_modules(result, arguments.module_durations, sys.stderr)
    if not result.wasSuccessful():
        return 1

    allowed_reasons = tuple(arguments.allow_skip_reason or ())
    skipped = {test.id() for test, reason in result.skipped if not reason.startswith(allowed_reasons)}
    allowed = expected(arguments.expected_skips)
    unexpected, missing = sorted(skipped - allowed), sorted(allowed - skipped)
    for name in unexpected:
        print(f"::error::unexpected skip: {name}")
    for name in missing:
        print(f"::error::expected skip did not happen (remove it from the list): {name}")
    if unexpected or missing:
        print(f"Skipped {len(skipped)} tests; expected {len(allowed)}.", file=sys.stderr)
        return 1
    print(f"Skip set matches the expected {len(allowed)} tests.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
