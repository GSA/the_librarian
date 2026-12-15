# Answer checking (`check_answer`)

`check_answer(answer, citations, as_of?, max_output_chars?)` (CLI `check-answer --answer TEXT | --answer-file FILE|-
--citation LOCATOR[=SOURCE_HASH]...`) is a read-only, model-free check that a drafted answer's checkable claims
appear in the text it cites (Kata p0m0). `citations` holds at most 10 `{locator, source_hash?}` items; the answer
is at most 20,000 characters. A bare rendition path stands for all its records. It reads only the cited locators.

Two kinds of claim are checked:

- **Quotes**: double-quoted spans (straight or curly) of at least 8 characters in all; shorter ones are counted in
  `quotes_skipped_too_short`. A quote is supported when its words appear in one cited section after whitespace,
  typographic quote/dash and NFKC folding; `...` or `…` between segments requires every segment, short ones
  included, in order, in one section. A figure inside a quote belongs to the quote.
- **Figures**: the quantities `find_conflicts` extracts (money, percentages, durations, dates with a year),
  normalized the same way (`$5k` equals `5,000 dollars`; `90 days` and `3 months` are different dimensions). Bare
  numbers and other statements are not checked.

Each claim is `supported` (found, a cited sentence with the same value shares at least 65% of the answer
sentence's other words), `unsupported` (not in the cited text; `reason` is `not-in-cited-text`, or
`different-value-cited` with `cited_values`), `ambiguous` (the value appears only under different words, or cited
sources give different values) or `stale` (no usable citation supports it and a cited source changed, was
superseded, failed the integrity audit or is not in force on `as_of`; re-read it with `get`). `overall` is the
worst status (`unsupported`, then `stale`, then `ambiguous`) or `supported`, or `no-checkable-claims`.

`citations[]` repeats each locator's `evidence-check` state (`current`, `corrected`, `stale`, `superseded`,
`missing`, `integrity-changed`, or `expired-document` / `not-yet-effective` from declared validity windows) and
`usable`. Only `current` and `corrected` citations support a claim; an open correction is listed on the citation.
Pin `source_hash` to the hash you read so a later edit shows as `stale`. Quoted sentences arrive as
`{untrusted_text: ...}`. A result shows that wording and figures appear in the cited text; it is not a verdict on
whether the answer is true, complete or correctly scoped.


## Design notes

- `tools/context_index/answer_check.py` runs at read time and changes no index content, so it is not part of the
  engine fingerprint. It never writes, calls a model or judges truth.
- Each citation's state reuses `tools/context_index/evidence.py` (`pin_state`), plus declared validity.
- Evidence: `tests/test_answer_check.py` (`Figures`, `Quotes`, `Citations`, `Renditions`, `Cli`) and the MCP tool-list
  tests in `tests/test_mcp.py`.

## Agent use

Before using a drafted answer, run `check_answer` with its cited locators, pinned to the `source_hash` you read. Fix or
drop every `unsupported`, `ambiguous` or `stale` quote and figure, and re-read what changed.
