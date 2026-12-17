# Legacy Docling retirement (Kata y686)

The standalone Docling lifecycle was retired. PDF and image text still reach the
catalog through the `extract` lifecycle and cohort intake, which keep using
`tools/extraction/docling_bridge.py` (source policy, pinned reads), `docling_adapter.convert`
and `docling_worker.py`.

## Removed

- `python -m tools.extraction.docling_extract` (`inspect`, `prepare`, `verify`, `register`) and
  `docling_adapter.run`, `_bundle` and the installation binding it pinned. `docling_adapter.inspect`
  stays: `.github/scripts/provision-docling.sh` uses it to verify provisioned assets.
- The intake stage operations `docling-prepare`, `docling-verify` and `docling-register`.
  Nothing in this repository staged them since cohort intake moved to `extract-prepare` and
  `extract-register`.

## Retired requests are refused, not skipped

`tools/intake/contracts.py` rejects a request holding a retired operation with the code
`retired_operation`. `audit` and `progress` decode every saved request, finished or corrected ones
included, so one such request makes them fail with `retired_operation`; `run` and `inspect` refuse
only the request they select. Finishing or correcting the work does not remove the saved bytes, so
it does not clear that failure. History is never rewritten: this change does not edit a ledger or
delete a request.

## Pre-upgrade check for an installation

Run this read-only query against each intake ledger (`.local/intake/intake.sqlite3` under the
instance root) before upgrading:

```sh
sqlite3 -readonly .local/intake/intake.sqlite3 \
  "SELECT s.correlation_id, s.stage_id, s.status FROM stages s JOIN requests r USING(correlation_id)
   WHERE CAST(r.raw AS TEXT) LIKE '%docling-prepare%' OR CAST(r.raw AS TEXT) LIKE '%docling-verify%'
      OR CAST(r.raw AS TEXT) LIKE '%docling-register%'"
```

- No rows: upgrade.
- Any rows, finished or open: the ledger fails `audit` and `progress` after the upgrade whatever
  happens to those requests. Keep the old release for that ledger until its work is done, or back up
  and archive the ledger with the operator's usual backup and initialize a fresh one on the new
  release. Open work is re-staged there with `extract-prepare` and `extract-register`
  (`--format pdf` or `image`) as a new request; do not set `correction_of` to a request that the fresh
  ledger does not hold.

The owner's check of the local deployed ledger found no `docling-*` stage IDs on 2026-12-17.
