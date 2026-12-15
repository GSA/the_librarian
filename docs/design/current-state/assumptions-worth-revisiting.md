## 8. Assumptions worth revisiting

Items below were held as constraints in earlier documents and are reasoning or
owner preference rather than measured or test-enforced facts.

- One full clone per instance is the right topology (isolation without new code;
  N upgrades). Nothing measures N or the upgrade burden.
- Not building a full runtime pin or lock file, a per-instance version record or a
  per-release compatibility statement (Kata 7jkt). Drift between instances was
  measured (transitive patch versions differ) without any recorded harm; store
  contract mismatches are refused by the stores, not by a note. Reasoning plus a
  small measurement, not a guarantee.
- Daily snapshots with seven-day retention; seven is a default, not a derived
  number.
- Declining agent memory and the dead-weight pruning signal (sections 6): reasoned,
  not measured.
- The 75,000-entry manifest cap is an implementation limit, a runaway guard, not a design
  goal. It replaced 50,000 (Kata qzya, when the live instance held 49,864 of 50,000
  selections), which had replaced 20,000 (Kata q4ks, when about 11,600 reviewed selections
  sat staged behind a full manifest), which had replaced 5,000 (Kata jysk) once publishing
  was linear in selections (see "Publishing a cohort-sized manifest" in section 3). Measured
  at 50,000 and 75,000: see that section. Not measured above 75,000.
  Before Kata m0tg each select rewrote and revalidated the whole manifest (20 ms
  at 1,000 entries, 93 ms at 5,000, 274 ms at 20,000, so filling a manifest was
  quadratic); the append is flat.
- A single linear catalog hash chain (revisit triggers were: commit utilization
  above about a third of the ceiling with writers losing waits, multi-host
  writers, or a first-of-day hold above the 10 s wait even after the speedups).
  At 10.6k registrations on one production catalog the first of those had not been
  met.
