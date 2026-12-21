# SPDX-License-Identifier: GPL-3.0-only
# Part of LEM. See the accompanying LICENSE for license terms and warranty disclaimer.

"""A client release must be admitted by its accompanying deployment defaults."""
import re
import os
import pytest
from pathlib import Path
from app.compatibility import ClientPolicy, VERSION, MINIMUM_CLIENT


def test_app_and_server_release_are_aligned(monkeypatch):
    root = Path(__file__).resolve().parents[2]
    app_root = Path(os.environ.get("LEM_APP_REPO", str(root.parent / "App")))
    if not (app_root / "app/CMakeLists.txt").exists():
        pytest.skip("Release alignment requires sibling App repo or LEM_APP_REPO")
    cmake = (app_root / "app/CMakeLists.txt").read_text()
    version = re.search(r"project\(Lem VERSION ([0-9.]+)", cmake)[1]
    assert VERSION == version
    assert f"image: lem-api:{version}" in (root / "deploy/compose.yml").read_text()
    assert 'setApplicationVersion(LEM_VERSION_NAME)' in (app_root / "app/src/main.cpp").read_text()
    assert 'set(LEM_VERSION_NAME "${PROJECT_VERSION}")' in cmake
    assert 'QT_ANDROID_VERSION_NAME "${LEM_VERSION_NAME}"' in cmake
    assert 'set(LEM_VERSION_CODE 229 CACHE' in cmake
    assert 'QT_ANDROID_VERSION_CODE ${LEM_VERSION_CODE}' in cmake
    for name in [".env.example", "install-ubuntu.sh"]:
        assert f"LEM_LATEST_CLIENT_VERSION={version}" in (root / "deploy" / name).read_text()
        assert f"LEM_MIN_CLIENT_VERSION={MINIMUM_CLIENT}" in (root / "deploy" / name).read_text()
    assert f"LEM_LATEST_CLIENT_VERSION:-{version}" in (root / "deploy/compose.yml").read_text()
    assert f"LEM_MIN_CLIENT_VERSION:-{MINIMUM_CLIENT}" in (root / "deploy/compose.yml").read_text()
    monkeypatch.delenv("LEM_MIN_CLIENT_VERSION", raising=False)
    monkeypatch.delenv("LEM_LATEST_CLIENT_VERSION", raising=False)
    monkeypatch.delenv("LEM_UPDATE_URL", raising=False)
    result = ClientPolicy().evaluate(version)
    assert result["compatible"] and not result["update_available"]


def test_entra_release_requires_v11_migration(monkeypatch):
    for variable in ("LEM_MIN_CLIENT_VERSION", "LEM_LATEST_CLIENT_VERSION"):
        monkeypatch.delenv(variable, raising=False)
    policy = ClientPolicy("entra")
    compose = (Path(__file__).resolve().parents[2] / "deploy/compose.entra.yml").read_text(encoding="utf-8")
    assert policy.minimum == MINIMUM_CLIENT
    assert f"LEM_MIN_CLIENT_VERSION: {policy.minimum}\n" in compose
    assert f"LEM_LATEST_CLIENT_VERSION: {VERSION}\n" in compose
    for prior in ("0.12.1", "0.15.0", "0.15.1", "0.15.2", "0.15.3", "0.16.0", "0.16.1", "0.19.1"):
        assert not policy.evaluate(prior)["compatible"]
    for previous in ("0.19.2", "0.20.0"):
        assert not policy.evaluate(previous)["compatible"]
    for previous in ("0.20.1", "0.20.2", "0.21.0"):
        prior_patch = policy.evaluate(previous)
        assert prior_patch["compatible"] and prior_patch["update_available"]
    current = policy.evaluate(VERSION)
    assert current["compatible"] and not current["update_available"]
