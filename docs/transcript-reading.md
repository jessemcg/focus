# Reporter transcript reading view

Focus defaults eligible reporter hearing/body pages to **Readable**. To see
unformatted source text, open **Settings → Display → Reporter’s transcript
view**, select **Original**, and click **Save**. The change applies immediately
without closing Settings, and the saved choice carries across cases and restarts.
Closing Settings and discarding an unsaved draft leaves the reader unchanged.
Original text and page images remain authoritative and available.

Focus stores `transcript_view` (`readable` or `original`) in its existing settings.
A missing or invalid value defaults to Readable without writing that default on
read. The `app.transcript-view` action remains a session-only override; it does
not change the saved choice or the Settings draft.

## Structural formatting, not rewriting

Readable has one contract for uppercase, lowercase and mixed-case source pages:

- **Keep source capitalization verbatim.** There is no sentence casing, name
  correction, acronym/month dictionary, Unicode case expansion or model call.
- Remove only positively corroborated pleading gutters and associated rules.
  Ambiguous numbers remain. Gutter uncertainty does not disable speaker styling
  or paragraph spacing on an otherwise supported page.
- Bold recognized explicit speaker labels and start each turn in a new paragraph.
  This includes standard `THE COURT:` / `THE WITNESS:` roles, named counsel such
  as `MS. SAMPLE:`, and clearly marked Q/A labels. Labels retain their exact
  spelling and capitalization. The formatter does not infer who is speaking.
- Recognize labels at saved or confirmed recovered line starts. Within flattened
  prose, require an explicit label at a statement boundary or after a retained
  possible line number. Inline Q/A needs both sides of that convention. Obvious
  quoted labels, addressed names without a label, and honorific/initial sequences
  are not new turns. Unsupported or ambiguous labels remain literal text.
- Join physical wrapping within a statement and let the window wrap the result.
  Keep the viewer font and margins, use 1.17 line height and separate structural
  blocks with a blank line. Bold examination headings, italicize standalone
  directions and subdue page markers and timestamps.
- Inside a statement, show a smaller visual gap at probable sentence endings
  on unusually short wrapped rows or after about 400 characters. Avoid common
  abbreviations, initials, decimal points and tiny trailing fragments. No hard
  length cutoff forces a split. These are reading cues, not a reconstruction
  of the reporter's paragraphs. Each break replaces one space with a newline
  without changing offsets. Search never runs this step.
- Preserve clear saved paragraphs, examination headings, standalone parenthetical
  directions, page identifiers and timestamp footers. Caption/field rules are
  restricted to front matter; a continuation beginning `IN THE ...` or
  `STATE OF ...` must not become a heading midway through speech.

This is a conservative display formatter, not a guarantee that every flattened
page's original geometry can be recovered. Preparation sometimes makes a line
number indistinguishable from a substantive quantity. Retaining uncertain content
is preferable to deleting testimony or assigning a speaker from context.

## Eligibility and scope

`focus/transcript_reading.py` is GTK-independent and uses no third-party runtime
dependencies. Formatting is current-page only, with a 256 KiB ceiling; the app
keeps only the current presentation. Structured tables and exhibit/numbered lists,
oversized pages, or unsupported mappings retain complete Original text with a
visible fallback status. Unsupported pages are not forced into prose.

Eligibility uses `load_category_index` with `require_nonconflicting_body=True`
and `generic_identity_only=True`. Legacy `rt_page` and `ct_page` identify the
record type but cannot establish a body page on their own. Conflicting RT/CT evidence or any explicit
non-body/unknown type vetoes conversion across tiers. Accepted hearing/body
boundaries may establish RT pages, but TOC titles alone cannot. Covers, indexes,
certificates, CT material, summaries, Agent content and saved answers do not use
this formatter. Ordinary sidebar classification precedence is unchanged. No
transcript-content scan is added at startup; the immutable eligible-page set is
passed to viewer search workers.

No participant hints, persistent reading copies, caches/databases, case artifacts,
model calls, services or preparation changes are involved. Prepared bundles,
source text and research inputs are never rewritten.

## Layout evidence and mappings

The reader and viewer search share conservative gutter analysis. Supported forms
include aligned physical prefixes, detached alternating number/text rows, and
corroborated ascending inline chains left by flattened preparation. Ordinary
numbered/exhibit lists, sparse chains, irregular quantities and ambiguous short
sequences are not treated as gutters.

A nearly complete ordered column can include short answers and empty numbered
rows only with additional long-line, turn/blank-row and page-coverage evidence.
Individual confirmed inline boundaries are retained before adjacent deletion
spans merge. The display uses those boundaries to recover physical starts and
blank rows; it does not insert paragraph breaks into the search projection.
Substantive numbers interrupting the sequence veto this short-row relaxation.

All offsets are half-open Unicode **character** ranges into the saved source
text, not byte offsets. Every retained non-whitespace character is identical to
its source character. The display map handles removed layout and inserted
whitespace without casing substitutions or guessed deltas. Search uses an
interval-only gutter projection; expensive display formatting is not run on each
searched page. Per-scan layout reuse is transient, not a persistent record cache.

## Viewer integration

- Eligible RT pages use literal text buffers in both modes, so punctuation such
  as `**NO**` or `[NO](link)` never activates Markdown. Other views keep their
  existing rendering.
- Grep hit identity/counts, navigation and citations remain source-based.
  Highlights and active-hit scroll positions are mapped into the current view.
- Selections and reading anchors are mapped between Readable and Original.
  Copying and selection-search actions use the visible selected text; citation
  identity remains the source page. Inline speaker tags use actual bold weight.
- A source snapshot invalidates the current presentation when text changes,
  disappears, is rescanned, or the case changes. No stale map is reused for a
  different page or bundle.

## Detour to a minute order

On an RT hearing page with a matching date, **Minute order** appears beside the
complete date. It opens the first physical page of the order in text view. The
full-width **Back to hearing (citation)** button appears above the sidebar and
reader. It stays put while you page through the order or browse elsewhere;
Next, Previous and citations still act on the displayed page. **Ctrl+Shift+M**
opens the matching order or returns to the hearing, just like the two buttons.
Opening an order directly from the table of contents does not start a detour.

The return goes to the original physical page, not a potentially repeated
printed page number. If the hearing text is unchanged, Focus restores the visible
source position, even if the transcript view changed in the meantime. If the
text changed, Focus reopens the page without the saved offset. If the page is no
longer available, Focus stays where it is and explains why. The return point is
held only in memory and is cleared by inventory reload, case change or exit.

## Validation

`tests/test_transcript_reading.py` and `tests/transcript_reading_fixtures.py` use
synthetic data only. They cover verbatim character retention, monotonic maps,
substantive quantities, Unicode, literal punctuation, regular/detached/flattened
columns, partial gutters, short/empty rows, mixed-case labels, inline Q/A,
initials, quoted labels, addressed names and conservative rejection. The same
short-turn fixture is tested as flattened, physically prefixed and unnumbered
physical text, including continuation lines that resemble captions.

`tests/acceptance_transcript_reading.py` uses disposable HOME/XDG/config/bundles
and actual GTK buffers/tags. It covers the Display draft, save, discard, restart
and session-only action, including no-op/invalid choices, selection and active
grep preservation, mode retention through unsupported pages, and unchanged
fallback indications. `tests/test_unified_settings.py` also exercises a real
synthetic config write failure and retry.
It also checks real bold weights and line spacing, selection-search/citation,
cross-gutter and short-row mapped highlights/scrolling, Original round trips,
ambiguous-number independence, images, fonts, narrow/wide
layouts, RT/CT/table/summary/saved-answer transitions, source changes/missing
pages, rescans, case transitions, and bounded presentation retention over 240
visits. It makes no model calls. `tests/acceptance_reader_controls.py` verifies
the full-width minute-order return controls, focus, paging and citations, exact
viewport restoration, direct TOC navigation, repeated printed page numbers,
image mode, edited/missing sources, and return-point reset. Run it normally and
with `ADW_DEBUG_HIGH_CONTRAST=1` for light, dark and high-contrast layout checks.

On the local home desktop (2026-10-21), the disposable full suite passed **782
tests plus 11 subtests**, with 16 skipped. All three GTK workflows passed with
fatal criticals enabled; answer switching completed 320 transitions with zero
GTK criticals. A read-only 36-page / 12-bundle review passed exact retained-text,
label-map and reader/search-layout invariants. Protected source, metadata and app
files were checked without writing them.

`tests/benchmark_transcript_reading.py` reports current-page formatting and viewer
search baseline versus reading-aware search. Final structural-only measurements:

| Sample | Formatting median / p95 | Search baseline → readable-aware |
| --- | --- | --- |
| 36 real pages, 1,080 formats | 0.351 / 0.469 ms | 4.751 → 6.143 ms (+29.3%, about 1.39 ms) |
| 33 synthetic pages, 990 formats | 0.312 / 0.450 ms | 8.952 → 11.645 ms (+30.1%, about 2.69 ms) |

The synthetic sample includes physical-prefix, detached, partial-flattened and
short/empty-row flattened layouts. These search measurements remain above the
earlier 20% overhead target; that target is **not met**. They replace older
sentence-casing measurements and are not hidden by a record-wide cache.
