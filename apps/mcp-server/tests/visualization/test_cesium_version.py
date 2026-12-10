"""Keep the installed Cesium packages and viewer URLs on the same version."""

import json
import re
from pathlib import Path

from src.visualization.coverage_view import CESIUM_PATH

SERVER = Path(__file__).resolve().parents[2]


def test_cesium_versions_and_urls_match():
    versions = []
    for directory, section in ((SERVER / "viewer-assets", "dependencies"),
                               (SERVER / "tests/ui", "devDependencies")):
        manifest = json.loads((directory / "package.json").read_text())
        lock = json.loads((directory / "package-lock.json").read_text())
        version = manifest[section]["cesium"]
        assert re.fullmatch(r"\d+\.\d+\.\d+", version)
        assert lock["packages"][""][section]["cesium"] == version
        assert lock["packages"]["node_modules/cesium"]["version"] == version
        versions.append(version)
    assert versions[0] == versions[1]
    major_minor = ".".join(versions[0].split(".")[:2])
    assert CESIUM_PATH == f"/visualization/cesium/{major_minor}/"
    viewer = (SERVER / "src/visualization/assets/coverage_view.js").read_text()
    assert f'"../cesium/{major_minor}/"' in viewer
