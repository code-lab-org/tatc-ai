# Instrument data

The MCP server uses reviewed, source-backed instrument configurations for satellite observation studies.

- `instrument_configuration_registry.json`: Catalog of reviewed configurations, their instrument type (`conical` or `pointed`), file path, and source-check history.
- `configurations/`: Versioned instrument geometry, operating modes, assumptions, applicability, limitations, and validation results.
- `sources/`: Versioned scientific references and excerpts cited by configurations using `document_id@revision#excerpt_id`.

Keep configurations and sources separate so multiple instruments can cite the same document. Add a new revision when geometry or evidence changes; do not overwrite existing revisions. Reviewed entries are not automatic mission defaults, and study-specific configurations do not automatically enter the registry.

To check citations, run from `apps/mcp-server`:

```bash
python scripts/check_source_citations.py
```
