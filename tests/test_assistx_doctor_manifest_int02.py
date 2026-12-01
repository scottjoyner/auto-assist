"""Hermetic Compose label and manifest regression tests (INT-02)."""
import importlib.util
import json
from pathlib import Path

import pytest


@pytest.fixture
def doctor(monkeypatch):
    path = Path(__file__).resolve().parents[1] / "scripts" / "assistx_doctor.py"
    spec = importlib.util.spec_from_file_location("int02_doctor", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    monkeypatch.delenv(module.COMPOSE_MANIFEST_ENV, raising=False)
    return module


@pytest.mark.parametrize("separator", [",", ":"])
def test_compose_label_separators(doctor, separator):
    rows = [{"com.docker.compose.project": "p", "com.docker.compose.project.config_files": separator.join(["/a.yml", "/b.yml"])}]
    assert doctor.compose_projects_from_labels(rows) == {"p": ["/a.yml", "/b.yml"]}


@pytest.mark.parametrize("payload", [[], 4, {}, {"projects": {}}, {"projects": []}, {"projects": {"p": 7}}, {"projects": {"p": "/a.yml"}}, {"projects": {"p": [7]}}, {"projects": {"p": ["relative.yml"]}}, {"projects": {"p": [""]}}, {"projects": {" ": ["/a.yml"]}}])
def test_configured_invalid_manifest_fails_closed(doctor, tmp_path, payload):
    path = tmp_path / "manifest.json"
    path.write_text(json.dumps(payload))
    projects, error = doctor.load_compose_projects(path)
    assert projects == {} and error


def test_invalid_utf8_fails_closed(doctor, tmp_path):
    path = tmp_path / "manifest.json"
    path.write_bytes(b"\xff")
    projects, error = doctor.load_compose_projects(path)
    assert projects == {} and error


def test_valid_manifest_and_missing_config(doctor, tmp_path):
    path = tmp_path / "manifest.json"
    config = tmp_path / "compose.yml"
    path.write_text(json.dumps({"projects": {"p": [str(config)]}}))
    projects, error = doctor.load_compose_projects(path)
    assert not error
    assert doctor.compose_findings(projects)[0]["status"] == "fail"
    config.write_text("services: {}\n")
    assert doctor.compose_findings(projects)[0]["status"] == "healthy"


def test_unconfigured_manifest_is_optional(doctor):
    assert doctor.load_compose_projects() == ({}, "")


def test_explicit_project_with_no_files_fails(doctor, tmp_path):
    path = tmp_path / "manifest.json"
    path.write_text(json.dumps({"projects": {"p": []}}))
    projects, error = doctor.load_compose_projects(path)
    assert not error
    assert doctor.compose_findings(projects)[0]["status"] == "fail"
