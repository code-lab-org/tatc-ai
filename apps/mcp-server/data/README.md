# Instrument configurations and study fixtures

`instrument_configuration_registry.json` lists reviewed shared configurations
and their initial source-check records. Each path names one immutable ID and
revision under `configurations/`. A changed source or geometry adds a revision
through a repository change; the MCP refresh tool keeps supplied checks and
candidates in process memory only.

`sources/` is the shared source library: one immutable JSON file per document
revision, carrying the document metadata once and the excerpts taken from it.
A configuration cites an excerpt through `source_claims` as
`document_id@revision#excerpt_id` and keeps its own interpretation of what the
excerpt supports. Inline `evidence` is retired; a configuration that carries it,
or the old v1 schema version, fails to load and names the record and revision.
Study-specific configurations use the same claim form as reviewed records.

`configurations/amsr2-gcom-w1-conical-product-sector-2026-10-27.1.json` is the
first reviewed shared configuration. Its source claims resolve against the
immutable document revisions in `sources/`, and its reported geometry checks
are retained in the file. The independent TAT-C reference and mission
residual record are in `../tests/fixtures/amsr2_conical_reference.json`.

`configurations/sentinel-1c-c-sar-iw-fixed-view-2026-10-30.1.json` is the
reviewed pointed configuration. Its source claims resolve against the same
immutable document revisions in `sources/`, including the Sentinel-1 Product
Definition revision that later Sentinel-1A and 1B configurations can cite.

The conical-study tests and evaluation derive a study-specific example from the
shared file at runtime. They override the identity to
`amsr2-gcom-w1-conical-product-sector-study` at `2026-10-27.1-study` and remove
the shared check bindings so the legacy unbound path stays covered. This derived
example is not a shared registry entry, and accepting it in a study does not
promote it. Researchers can still supply a complete study-specific configuration
directly without a maintainer queue.

The configuration carries the exact normalized geometry, source claims with
their interpretations, source revision, source conflicts and chosen rationale,
reported geometry checks, applicability interval, approximation status, and
approximations. Each claim resolves to one document revision and excerpt
locator under `sources/`. A geometry check may declare `geometry_parameter` to
bind its reported value to that parameter; the value must match the configured
geometry within the check tolerance. Unbound checks remain independent
references. The server validates the structure and values but does not
authenticate the source text or turn this file into a mission default.

The fixed independent TAT-C reference and mission-residual record live in
`apps/mcp-server/tests/fixtures/amsr2_conical_reference.json`. The tool-calling
eval loads the study configuration above directly, so its settings and source
claims have one maintained copy. The independent reference stays separate.

## Citation check

Run the maintainer check from `apps/mcp-server`:

```bash
python scripts/check_source_citations.py
```

It lists every source-library document with the configurations and evidence IDs
that cite it. A claim that names a missing document revision or excerpt exits
nonzero with the configuration, revision, and reference. An uncited document is
reported under `UNCITED` but does not fail. Use `--data-dir` and `--sources-dir`
to check another tree, and repeat `--configuration path/to/study.json` to check
study-specific files that are not in the reviewed registry.
