# Find and quotation badges

Restart updated Focus. Older live and saved answers get the same tolerant phrase matcher as Find without upgrading their bundle. For administrative headers and footers, use **RecordPrep → Record Context → Identify page furniture → Run this step** and reload the bundle or run a new search. **View review** in RecordPrep shows the original edges and allows disabling an automatic join. No Focus model call, saved-answer migration or research change is involved. See [what a match means](research-method.md#quotation-badges).

`phrase_search.py` compiles the existing `focus-phrase-search-2` regex once per distinct cleaned link. Manual Find keeps its entry rules. Pages use their own gutter projection before NFKC and typographic normalization. Pair searches use a synthetic newline and require both pages to contribute. The single regex occurrence maps back through each page separately. Badges group physical documents and retain their earliest eligible destination. Clicking re-runs the same search against current bytes and exact locations; stale results require a fresh search. An ASCII-only necessary-letter filter can reject work but cannot create matches. The exact occurrence ledger is a separate navigation contract.

`page_furniture_contract.py` is vendored with RecordPrep. The canonical optional `artifacts/page_furniture.json` uses schema 1, contract `recordprep-page-furniture-1`. Raw UTF-8 byte digests bind end-exclusive original Unicode spans. The reader recomputes physical ownership, line membership and exclusions. A page decision alone never permits a join. Only the trailing block on the left and leading block on the right can be excluded for an approved pair. An uncertain, blocked or vetoed decision cannot be bypassed by legacy joining. An unreadable sidecar can prevent paired search; single pages stay searchable. Without furniture, the existing physical-document and citation-label rules apply. No three-page, cross-paper or cross-hearing search is added. Original and readable modes keep the original body and the furniture; exclusions affect only the search view.

For reports, `generation.report_counters: true` enables reconstruction of a repeated footer followed by a separate internal page number. The number must belong to a consistently formatted run of at least three consecutive pages, advancing by one immediately under the same repeated text. Both lines need linked administrative decisions, independent safety approval and the normal structural checks. With `generation.wrapped_blocks: true`, a report header or footer may occupy different numbers of lines on consecutive pages. Within the first or last six nonblank lines the block must match across at least three consecutive pages after collapsing whitespace only. Safety still applies to each original line. A retained component prevents approval of a partial block. Earlier sidecars use the earlier candidate rules. Rerun the RecordPrep step to assess new candidates; Focus never promotes a number on its own.

## Local measurement

One synthetic 1,000-page inventory, ten-page reports, about 1,750 ASCII characters per page, no sidecar. Milliseconds for the initial run / median of three repeats. The first query hit 50 pages; additional queries shared an absent long letter run. This favors caching rejections. The old badge implementation was strict; matching results coincided on this workload only.

| Scan | Before | Shared matcher | Unfiltered tolerant reference |
|---|---:|---:|---:|
| Find | 66.7 / 65.0 | 73.5 / 72.5 | 87.6 / 86.5 |
| Badges, 1 | 102.2 / 91.5 | 74.9 / 73.6 | 89.6 / 92.0 |
| Badges, 24 | 109.5 / 109.3 | 90.6 / 84.0 | 805.6 / 804.6 |
| Badges, 512 | 537.0 / 536.7 | 400.0 / 403.9 | 15,940.2 / 15,949.7 |

Repeat Find was 11.5% slower (+7.5 ms); badge repeats were faster here. Peak process RSS for the new synthetic run was about 82 MiB including GTK imports. This does not establish the performance target for mixed Unicode, many distinct anchors, large sidecars or different storage. No persistent index or global record cache was added.

In a local in-memory check, 1,244 independently cut eight-token hearing probes with consecutive printed Page labels and identical print timestamps produced 1,244 exact source fragment pairs and zero filtered/unfiltered disagreements. The supplied cuts did not test automatic decisions. This was a new selection, not a replay of the original 633 or 41 cases. No independent 75-break labeled holdout or provider run was completed. Production recovery, safety and false-join targets are unproven.

Synthetic GTK checks covered live and saved badge activation, both page highlights, retained numbers, veto invalidation, table cells and stale clicks. The separate 320-transition answer-switching stress harness did not pass reliably: lost scroll position and an intermittent GTK signal-disconnect critical were also observed on the unmodified baseline. The standalone transcript-reading workflow also failed at its pre-search text-selection assertion (`acceptance_transcript_reading.py:128`) on both versions. Do not infer full desktop acceptance from the focused checks.
