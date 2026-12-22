# Small cohort updates: publication cost (Kata 09np)

A five-minute freshness cycle that adds one or two files still paid for publishing the whole
selection: a live two-file `qualify` took 2,622 s, of which `publish` was 2,506 s (95.6%), 54 s before
it and 62 s after. This file records where publication spends its time and what changed. Ledger,
model-wait and extraction costs are unchanged.

## Where a publication spent its time

Profiled on synthetic instances from `tools/diagnostics/publish_benchmark.py` (1,000 to 2,000
selections, a shared 14-core host under load; shapes, not absolutes). A cold `cohort.publish` is one
`standing-publish` stage that, besides the build, ran the same checks around it:

| Step | Before | What it reads |
| --- | --- | --- |
| Intent (`prepare`) | 1 | every selected extraction and original, re-hashed; the full review history replayed |
| Guards (`standing_publish_guard`) | 4 | the full review history replayed; every selected extraction opened and parsed for its audience |
| Build | 1 | every selected file, once more, to write the index rows; index checks |
| Pre-publish, post-build and availability freshness checks | 3 | every selected file re-hashed again |

That is seven full verifications (12 opens of every extraction and 7 of every original per
publication) for one build. The index build itself (row inserts, `commit`, `integrity_check`,
`foreign_key_check`) grows with bytes indexed, not with the number of changes; at 1,000 selections of
about 28 KiB it was about 18 s of a 25 s publish, and `integrity_check` plus `foreign_key_check` of
the 888 MB result took 1.6 s.

## What changed

* **One full verification is kept, not repeated.** `renditions.inputs` stamps each file it reads with
  its device, inode, size, mtime and ctime (`proof_cache.Stamps`). A later check in the same process
  reuses the verified identity while the toolkit code, runtime, policy, selections and both stores
  are as they were and every stamped file still has its stamp and was not racily new (the rule of
  `proof_cache`: a write always moves ctime, which cannot be set). Any doubt, a changed or unstamped
  file, or a new process verifies in full as before. The post-build "did anything change while the
  index built" check uses it (its other inputs, including the catalog pins and review state, are
  still re-read). A reader's freshness path still never opens a file.
* **The directories above each file are part of the stamp.** A directory renamed away and replaced by a
  symlink to it leaves every file in it exactly as stamped, so each stamp also records the device and
  inode of every directory walked to reach the file, and a symlinked or replaced directory misses.
* **A guard's per-file audience read is kept the same way** (`standing_publication._audience`), keyed
  by the file's stat identity and never kept for a racily new file.

Not changed: the full rebuild is still the only way to publish (no incremental or per-section index
writer: reusing rows of unchanged documents would need the same stamps plus a copy of the previous
index and was not needed to remove the repeated verifications); the full review-history replay that
publication performs; atomic replace, `fsync`, the publication lock and the preserved last good index.

Evidence: `tests/test_publish_scale.py` (a publication verifies the selected files twice, not seven
times; an unchanged re-publish verifies once; a file appended to, or rewritten in place with its mtime
restored, or a directory swapped for a symlink to itself, refuses the next publication and leaves the published index byte-identical; a file changed
while the index builds leaves no index and no partial file).

## Measurements

See the Kata for before and after numbers, scale and load assumptions, and the residual gap.
