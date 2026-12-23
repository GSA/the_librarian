# Test suite value and cost (Kata tvc1)

Descriptive: what a retained test must prove, what the CI runner reports, and why a local run can be many times slower
than CI without a code problem. Audience: trusted maintainers and agents. Measurements live in the Kata and the PR, not here.

## What a test must justify

A test stays when its failure would show a user-visible outcome, an operational requirement (data loss, disclosure, a wrong
result, an unintended write, access or provenance, a pinned citation, tamper or crash recovery, durability) or a
machine-consumed contract (a field, code, hash or locator another program reads). These do not stay:

- assertions about prose: README, AGENTS or YAML wording, help text, product names, or a source file's text;
- checks that a CI step already enforces (`ruff`, `export_schemas --check`, `format_coverage docs --check`);
- mock call spies that only prove one internal function called another (assert what the command printed or wrote);
- structure checks (`hasattr`, module identity, source scans); test the behavior the structure serves instead.

Fixtures that need a documentation-shaped text use `tests/support.py` `SAMPLE_DOCUMENTS`, never this repository's own files.

## Reading a slow run

`.github/scripts/run_tests.py` prints "Slowest test durations" and, after the run, "Slowest test modules" with each
module's share of the total, so a slow stage is visible in the log without a profiler. A run shows no output for a module
until its first test finishes; per-test lines (`-v`) show progress.

Most Librarian tests commit through real SQLite durability (`synchronous=FULL`, directory fsync) and must keep doing so.
On a filesystem where fsync is expensive (a WSL ext4 volume, a busy network disk) the same module can take several
times longer than on a CI runner. A developer loop may point `TMPDIR` at a RAM-backed directory (for example
`TMPDIR=$(mktemp -d -p /dev/shm)`); that changes only where scratch files live, not the production sync settings, and
the required CI job keeps the runner's disk.
