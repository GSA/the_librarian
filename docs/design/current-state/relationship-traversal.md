## 7. Relationship traversal

No graph capability exists (the earlier ontology and entity graph were removed,
Kata 7eme). If traversal is ever wanted, the evaluation to date favors a
rebuildable, freshness-bound SQLite projection over a graph server: it keeps the
file-based, single-writer, offline shape and cannot become an authority. The one
installation that had such a prototype measured its limit as interface
expressiveness, not storage engine, and found its candidate path queries were
hypothetical rather than failed real questions. Embedded graph engines checked in
October 2026 (Kuzu: archived upstream; Apache AGE: server extension, release
candidates only) were not adoptable then; that table dates quickly, so re-check
before relying on it. This is a weakly evidenced preference (small scale, no real
failed question), not a prohibition.
