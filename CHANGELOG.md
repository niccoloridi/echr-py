# Changelog

All notable user-facing changes are recorded here. The project follows
semantic versioning during its alpha series.

## 0.2.7 – 2026-12-16

### Added

- Set `ECHR_PY_BROWSER=auto` to open visible Chromium on the last attempt
  after a persistent 403 or challenge. The client resumes automatically
  when HUDOC returns the requested resource. Complete any interactive
  verification in that window. See [setup](docs/acquisition-performance.md#browser-recovery).

### Fixed

- Cloudflare challenges now allow 5 and 10 seconds for recovery between
  attempts. The client respects `Retry-After` and stops when the server
  asks for more than a minute.

- HUDOC and HUDOC-EXEC reject Cloudflare challenge pages even when the
  server returns HTTP 200. The client retries temporary failures within
  its existing three-attempt limit and keeps challenge HTML out of cached
  judgments, DOCX files and PDFs.
- HUDOC-EXEC counts now use the same retry policy as search pages and raise
  on persistent failures, preventing a failed request from reporting zero
  matches. Searches and downloads release responses before waiting to retry.

## 0.2.6 – 2026-10-29

### Added

- `echr-py citations locate --catalog FILE` resolves text-discovered
  citations against a local metadata catalogue, as `citations resolve
  --catalog` already did for SCL mentions. Without it, offline inclusive
  location resolved about 18% fewer occurrences to a document in an
  external 50-judgment pilot.

### Fixed

- Name matching now transliterates letters that Unicode does not decompose
  (ł ø đ ð ı æ œ þ ß ħ ŧ), so "Kudła", "Öneryıldız" and "Đurović" match their
  ASCII spellings in occurrence location, docname normalisation, external
  citation folding and judge names alike.
- An encoding-damaged SCL name (for example "Kudÿa" for "Kudła") no longer
  hides the citation: when the printed name links to the same application
  number, the printed name is used and a `scl_name_encoding_damaged`
  diagnostic is recorded.
- Pre-1998 house-style citations resolve: applicant-only names with a
  Series A reference ("the Golder judgment of 21 February 1975, Series A
  no. 18") match the packaged historical reporter catalogue, and a judgment
  date printed before the case name ("its judgment of 8 June 1976 in the
  Engel and Others case") selects the dated judgment.
- `<br>` line breaks are normalised in the document spine as well as in
  plain text, so separate opinions glued to the preceding line are split.
- A repeated applicant name stays in the printed title ("Smirnova and
  Smirnova v. Russia" is one citation, not a second "Smirnova v. Russia").
- Paired Series A citations ("the Glasenapp and the Kosiek judgments …,
  Series A no. 104, §§ 49-50, and Series A no. 105, §§ 35-36") give each
  judgment its own span and pinpoints and no longer produce a duplicate
  occurrence of the second name.
- An English authority row and its French twin count as one row. Letter
  folding had let both pass the title check ("Blečić c. Croatie" for "Blecic
  v. Croatia"), which turned resolved citations ambiguous.
- Accented titles stored in a packaged or custom authority match folded
  printed names, and an applicant-only name must open the candidate's own
  title, not only the authority entry's.

### Benchmarks

- The Mumford full-inclusive audit was re-run on 29 October 2026 in two clean
  detached worktrees (byte-identical): 5,315/5,425 selected annotations
  aligned (98.0%), as with 0.2.5. Inputs came from a local HUDOC snapshot
  because HUDOC search returned Cloudflare 403; on the same inputs,
  exact-document coverage rose from 3,302 (0.2.5) to 4,452 of the aligned
  annotations and complete paragraph mapping from 2,678 to 3,640 of 4,542.
  See `docs/mumford-methodology-audit.md`.

## 0.2.5 – 2026-10-08

### Added

- Opt-in DOCX structure layer. HUDOC's HTML is generated from the Registry's
  Word files and keeps only hashed formatting classes; the DOCX keeps the
  template's named paragraph styles (`Ju_H_Head`, `Ju_Para`, `Ju_Quot`,
  `Ju_Judges`, `Opi_H_Head`, `Opi_Para`, and the 2013–2020 `ECHRPara` /
  `ECHRHeading` family), which label sections, numbered paragraphs,
  quotations, the bench and separate opinions directly. A survey of 27
  documents from Lawless v. Ireland (1961) to 2025 found the styles in every
  one. `fetch_case(..., docx_structure=True)`, `smart_fetch(...,
  docx_structure=True)`, `build_corpus(..., docx_structure=True)` and the
  matching `--docx-structure` flags read the DOCX and attach a
  `DocxStructure` (blocks with style, role, printed paragraph number, table
  flag and footnote references; sections; opinions with type, authors and
  joiners; footnotes; bench lines; style counts; diagnostics).
  `compare_docx_structure(case)` reports where it agrees with the HTML
  segmentation; `corpus build --docx-structure` writes `docx_structure.jsonl`
  with one record per case. `echr-py segment --in FILE.docx` reads a local file.
  HTML remains the canonical rendition for offsets, citation loci and
  benchmarks; the DOCX layer is advisory and changes no existing output.

### Fixed

- Send the versioned User-Agent on every HUDOC and HUDOC-EXEC download
  session. 0.2.4 covered the search clients and the bulk downloaders; the
  single-document, text-hydration and HUDOC-EXEC document sessions still used
  the static header set, which had lost its User-Agent in that release.

### Security

- DOCX parts are parsed with external entity resolution, DTD loading and
  network access disabled, so a crafted file given to `segment --in` cannot
  read local files through an XML entity on lxml 4.x.

## 0.2.4 – 2026-10-07

### Fixed

- Retry HTTP 403 within the bounded retry policy, alongside 429 and 5xx, in the
  HUDOC and HUDOC-EXEC search clients and document downloaders. The Cloudflare
  challenge in front of HUDOC answers an ordinary request with 403 and a page
  titled "Just a moment..."; the next request usually succeeds, so a single 403
  no longer aborts a search or records a document as failed. A 403 that
  persists through every attempt still fails closed as before.
- Send a User-Agent that names the package and its installed version with the
  project URL as the contact address on every HUDOC and HUDOC-EXEC request. The
  previous strings were frozen at "0.1" and the downloaders did not name the
  package first.

- Treat `<br>` as whitespace when HUDOC HTML is converted to text. HUDOC
  breaks some separate-opinion headings across lines inside one paragraph
  (`JOINT PARTLY DISSENTING OPINION<br>OF JUDGES ...`); the empty-separator
  text read glued the runs into `OPINIONOF` and the opinion splitter dropped
  the opinion. Öcalan v. Turkey [GC] now yields its three separate opinions
  again. The document spine still reads block text without this
  normalisation, because its source hash is pinned by the frozen Mumford
  audit; that change is staged separately and needs a benchmark refresh.

### Added

- `echr-py mcp --call-log PATH` appends one JSON line per tool call (tool name,
  arguments, item IDs and ECLIs in the response, package version, duration and
  time) so an assistant-driven analysis can be replayed through the Python API
  without the model. `build_server(call_log=...)` exposes the same option;
  `hudoc_py.mcp.calllog.read_call_log` reads it back.

## 0.2.3 – 2026-08-27

### Fixed

- Recover separate opinions whose heading is split across two lines with a
  lowercased names tail, a form legacy HUDOC conversions produce. Both the
  heading-tail predicate and the English continuation pattern required an
  uppercase tail, so those opinions were dropped while single-line headings in
  the same document were recovered.
- Stop rejecting long joint-opinion headings as prose. The length ceiling
  discarded genuine headings naming six or more judges, which are precisely the
  headings most likely to be long.
- Make French rescue fail closed across procedural documents. An application
  number identifies an application, not a document, so accepting the first
  non-placeholder French result for that number could pair an English merits
  placeholder with a French admissibility decision. Doctype, branch, date, ECLI
  and the application set must now agree wherever both records supply them.

Both opinion fixes accept a lowercased or over-long names tail only when every
parsed name resolves in the verified judge roster; prose and unknown names
still fail closed.

### Documentation

- Move the distribution/import/legacy-command note out of the introduction to
  the end of the installation options.

## 0.2.2 – 2026-08-21

### Documentation

- Replace the tool-comparison table with a plain see-also list. The table
  characterised other projects' scope and placed this one in the fullest-scope
  row; the list points to the same projects without ranking them.
- Move the measured benchmark figures off the front page. The README states the
  scope and limits of the comparison and links the methodology audit and the
  frozen benchmark manifest, where the numbers carry their denominators,
  hashes, and reproduction records.

No library behaviour, artifact schema, citation identity, or benchmark figure
changes in this release.

## 0.2.1 – 2026-08-21

### Documentation

- Replace the lineage figure with an equivalent table. The diagram's labels
  overflowed their borders at common rendering widths; the table states the same
  stage-by-stage contract and stays legible at any width.
- Record the King's Digital Futures Institute Fellowship in the funding
  statement, the Zenodo software metadata, and `CITATION.cff`.

### Release engineering

- Remove the live provider canaries from the release workflow. The published
  pipeline holds no provider credentials and calls no model provider; the
  minimum-version CI job already proves the advertised provider contract.
- Strip the content-provenance manifest embedded in the project logo.

No library behaviour, artifact schema, citation identity, or benchmark figure
changes in this release.

## 0.2.0 – 2026-08-21

### Acquisition and structure

- Typed synchronous and asynchronous clients for HUDOC and HUDOC-EXEC.
- Cap-safe HUDOC search, direct URL ingestion, multilingual rendition
  discovery, concurrent document acquisition, frozen selections, checksums,
  typed failures, and deterministic corpus packaging.
- Source-aware document spines with stable paragraph addresses, canonical
  sections, deciding benches, individual opinions, linked footnotes,
  represented-by metadata, and individual dispositive rulings.
- Physical block addresses remain distinct when HUDOC splits one numbered
  legal paragraph across adjacent HTML elements; citation and target-pinpoint
  outputs retain the shared legal paragraph identity and all constituent
  blocks.
- HUDOC-EXEC official case/document discovery, resumable source downloads,
  local text/Markdown conversion, opt-in OCR, browser fallback, and provenance
  manifests. Results remain unlabelled source records for downstream research.

### Citations and graphs

- Deterministic SCL resolution and a separately versioned full-text citation
  occurrence layer covering majority text, appendices, individual opinions,
  and linked footnotes.
- Exact printed spans, source paragraphs, procedural target documents,
  citation-owned pinpoints, and deterministic target-paragraph verification.
- `citation-occurrence/v3` separates resolution-independent printed loci from
  authority-specific rows while retaining v1/v2 readers.
- Grouped preliminary-objections/merits citations retain one shared locus,
  target ordinals, procedural identities, and independently owned pinpoints.
- Footnote citations retain structured multi-invocation paragraph/opinion
  addresses and expand into distinct paragraph-graph edges where required.
- Conservative discovery diagnostics for ambiguous, unresolved, external,
  self-referential, and rejected candidates without forced graph promotion.
- Historical text discovery covers parenthesised judgment dates, anonymised
  single-letter applicants, comma-separated multi-party case names,
  French and corporate party forms, accent-insensitive aliases, four-letter
  established short forms, and name/date/reporter forms.
- The citing case's own application numbers and bare party aliases are no
  longer promoted as citations; a genuinely earlier document in the same
  application requires a name-bearing envelope with date and phase evidence.
- Exact application-number, title, date, document-kind, and procedural-phase
  conflicts now fail closed before automatic document promotion.
- Cached HUDOC lookup metadata is now authoritative input to offline reruns,
  so paragraph hydration cannot demote otherwise identical document targets.
- English/French official-authority import support, with the current bilingual
  v2 authority packaged by default, plus a checksummed historical catalogue,
  reviewed overrides, and reproducible benchmark import/compare commands.
- `hudoc-graph/v1` JSON, GEXF, and fully offline D3 HTML for SCL, inclusive,
  paragraph-aware, and custom NetworkX graphs.

### Retrieval and optional studies

- Portable SQLite FTS5 paragraph search plus checksummed float32 embedding
  artifacts, exact cosine search, deterministic reciprocal-rank hybrid fusion,
  filters, and retrieval benchmarking.
- Bounded YAML studies with explicit providers/models, stable task and attempt
  identities, verified evidence quotations, budgets, resumable artifacts, and
  structured JSONL/Parquet outputs.
- Realtime Gemini, OpenAI-compatible, and Anthropic providers; persisted native
  batch stages for Gemini and official OpenAI; no implicit model selection.
- Optional citation-use starter schemas whose labels cannot modify
  deterministic citations, resolutions, or graph counts.

### Interfaces and release integrity

- Matching Python, CLI, and read-only-by-default MCP acquisition and research
  surfaces, with path-confined opt-in MCP study jobs.
- Documented direct Claude Code registration and Claude Desktop installation;
  the default local server needs no Anthropic API credential.
- Local paragraph search now requires an existing SQLite index opened in
  read-only mode, matching the default MCP tool's read-only contract.
- Native HUDOC `representedby` metadata remains available as
  `Case.represented_by` in models, exports, local search, and studies.
- Wheel and source-distribution gates enforce total archive-member allowlists,
  exact package discovery, checksummed non-Python payloads, and neutral
  adversarial installation tests.
- Corrected minimum dependency versions for Gemini, OpenAI batch, FastMCP,
  citation-PDF parsing, and the HTTP client, with an explicit minimum-version
  CI job.
- Both the software licence and the Court-data rights notice ship with the
  wheel; release actions are commit-pinned, and Dependabot, CodeQL, and a
  security-reporting policy are configured.
- Repository-only opinion regressions use compact synthetic English and French
  fixtures rather than complete Court documents.
- Supports Python 3.11–3.14 with Ruff, mypy, offline tests, isolated wheel
  installation, trusted-publishing workflow, and provenance attestations.
