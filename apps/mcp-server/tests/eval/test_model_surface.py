"""Pin the model-facing surface the eval sends to a model.

The committed fixture records the tool names, descriptions, input
schemas, and server instructions exactly as the eval presents them. A
model-facing change shows up as a fixture diff to review; regenerate it
in the same PR with

    cd apps/mcp-server
    .venv/bin/python -m eval.run_eval --write-snapshot

Volatile values (timestamps, absolute paths, package versions, generated
IDs) stay out of the snapshot; the eval clock is added around this
surface at run time.
"""

import re
from datetime import datetime, timezone

import pytest

from eval import run_eval
from eval.run_eval import model_surface

SNAPSHOT = run_eval.SNAPSHOT


def test_model_surface_matches_the_committed_snapshot():
    assert run_eval.snapshot_text(model_surface()) == SNAPSHOT.read_text()


CONICAL_ANCHOR = "For a conical scanner,"
POINTED_ANCHOR = "For a side-looking radar,"


def test_server_instructions_describe_the_claim_form():
    """Each workflow's guidance must name the claim form its schema requires."""
    import src.server as server_module
    from src.instruments.conical_config import ConicalConfiguration
    from src.instruments.pointed_config import PointedConfiguration

    for model in (ConicalConfiguration, PointedConfiguration):
        schema = model.model_json_schema()
        assert "source_claims" in schema.get("required", [])

    text = server_module.SERVER_INSTRUCTIONS
    conical_start = text.index(CONICAL_ANCHOR)
    pointed_start = text.index(POINTED_ANCHOR)
    assert conical_start < pointed_start
    for workflow in (text[conical_start:pointed_start], text[pointed_start:]):
        assert "source_claims" in workflow
        assert "document_id@revision#excerpt_id" in workflow


def test_harness_sends_the_pinned_surface(monkeypatch):
    import src.coverage.generic_coverage as gc
    import src.instruments.source_library as source_library

    # Harness.__init__ pins OMM freshness and the eval source-library
    # root by replacing module globals. Register the originals with
    # monkeypatch so teardown restores them for later tests.
    original = gc._validate_omm_freshness
    monkeypatch.setattr(gc, "_validate_omm_freshness", original)
    monkeypatch.setattr(source_library, "SOURCES_DIR", source_library.SOURCES_DIR)

    clock = run_eval.Clock(datetime(2026, 9, 18, 4, 0, tzinfo=timezone.utc))
    harness = run_eval.Harness("https://example.invalid", "test-key", [], clock)
    surface = model_surface()
    assert harness.tools == surface["tools"]
    assert harness.system == (
        "Current date and time: 2026-09-18 04:00 UTC.\n\n"
        + surface["server_instructions"]
    )
    assert source_library.SOURCES_DIR == harness.source_library_dir
    names = {
        path.name for path in source_library.SOURCES_DIR.rglob("*.json")
    }
    assert "eval-amsr2-claims-source.json" in names
    assert "tatc-amsr2-validation.3.6.0.json" in names
    harness.close()
    assert not harness.source_library_dir.exists()


def test_write_snapshot_rejects_hidden_tools(tmp_path, monkeypatch):
    monkeypatch.setattr(run_eval, "SNAPSHOT", tmp_path / "snapshot.json")
    with pytest.raises(SystemExit):
        run_eval.main(["--write-snapshot", "--hide", "visualize"])
    assert not (tmp_path / "snapshot.json").exists()


def test_snapshot_is_deterministic_and_free_of_run_specific_values():
    # Two builds in one process must agree: a timestamp, generated ID, or
    # path that leaked into the surface would differ between calls.
    first = run_eval.snapshot_text(model_surface())
    assert first == run_eval.snapshot_text(model_surface())
    assert "Current date and time" not in first  # the eval clock, not the surface
    assert not re.search(r'"/(?:home|tmp|Users|root|opt|usr|app)/', first), "absolute path"
    assert not re.search(r"\b[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}\b", first), "generated ID"
