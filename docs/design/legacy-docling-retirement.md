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
`retired_operation`. A ledger is verified as a whole (`audit`, `progress`, `run`), so one such saved
request makes those commands fail with `retired_operation` until it is dealt with. History is never
rewritten: this change does not edit a ledger or delete a request.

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
- Rows only with `succeeded` status: the work is finished, but the saved request still fails
  verification after the upgrade. Keep the old release for that ledger, or archive the ledger with
  the operator's usual backup before the upgrade and start a fresh one.
- Rows with open statuses (`staged`, `running`, `retryable`, `blocked`): finish them on the old
  release first, or re-stage the receipt with `extract-prepare` and `extract-register`
  (`--format pdf` or `image`) as a correction on the new one.

The owner's check of the local deployed ledger found no `docling-*` stage IDs on 2026-12-17.
