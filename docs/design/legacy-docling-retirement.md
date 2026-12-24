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

A ledger that still holds such a request fails `audit` and `progress` whatever happens to the work. Back up
and archive that ledger and initialize a fresh one; re-stage open work with `extract-prepare` and
`extract-register` (`--format pdf` or `image`) as a new request, and do not set `correction_of` to a request the
fresh ledger does not hold.
