# Recovering PDF pages lost to a since-fixed defect (Kata ajdk)

Descriptive: how an instance re-reads PDFs whose registered rendition has placeholder lines for pages that
failed because of a toolkit defect that has since been fixed. Audience: the operator of an instance.

## Problem

A PDF is read page by page (`tools/extraction/pdf_pages.py`). A page that fails is recorded with its code and a
`[Page N not extracted: ...]` placeholder line, and the document is still `extracted` and registered. Nothing is
blocked, so `recover-blocked-extractions` (which restages blocked `extract-prepare` stages) never sees it. After a
toolkit fix, a later `ingest` finds the document extracted and reads nothing again, so the placeholder stays in the
index. The one real case: `extract-mutation` pages from the model-asset copy defect fixed in #104.

## Command

    python -m tools.intake.cohort recover-failed-pages --root ROOT --code CODE           # dry run
    python -m tools.intake.cohort recover-failed-pages --root ROOT --code CODE --apply

It needs the derived `docs` table (`backfill-docs`). A candidate is an `extracted` PDF whose `pdf-pages`
rendition has a page that failed with `CODE`. The dry run prints body-free counts: `candidates` and `skipped`:

- `same-extractor`: the rendition was made by the extractor now in use, so a new read would publish the same
  rendition. Fix the cause first.
- `multi-stage`: the document's extraction or registration request has more than one stage; it is left alone.

`--apply` stages unrun corrections (`<root>-c<n>`) of the document's `extract-prepare` and `extract-register`
requests, with a fresh catalog pin on the registration, and runs nothing. The next `ingest` (or `qualify`)
follows `correction_of`, reads the PDF again with the other open extractions, registers the new rendition, and it
is reviewed and selected like any other. A source or toolkit that still fails reproduces the failure on the
correction. Repaired documents are no longer candidates. Run it while no ingest is writing.

Evidence: `tests/test_pdf_image.py::CohortTests::test_pdfs_with_failed_pages_are_read_again_after_a_toolkit_fix`.
