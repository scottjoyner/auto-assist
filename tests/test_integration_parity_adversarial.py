"""Additional synthetic fail-closed coverage; no live services."""
import pytest
from test_integration_parity import checker, _valid_files, _write_repo

@pytest.mark.parametrize(('relative','text'), [
    ('.github/workflows/ci.yml', 'name: ci\n# pytest -q -m "not integration" --ignore=tests/integration\n'),
    ('.github/workflows/ci.yml', 'run: echo pytest -q -m "not integration" --ignore=tests/integration\n'),
    ('.github/workflows/ci.yml', 'run: pytest -q # -m "not integration" --ignore=tests/integration\n'),
    ('.github/workflows/ci.yml', 'description: |\n  pytest -q -m "not integration" --ignore=tests/integration\n'),
    ('.github/workflows/ci.yml', 'run: pytest -q; echo -m "not integration" --ignore=tests/integration\n'),
    ('pytest.ini', '[DEFAULT]\nmarkers = integration: misleading\n[pytest]\n'),
    ('pytest.ini', '[other]\nintegration: misleading\n'),
    ('pytest.ini', '[pytest]\nmarkers = unrelated: a\n[other]\nintegration: misleading\n'),
    ('requirements-dev.txt', 'pytest-httpx==0.34.0\npytest-httpx==0.36.2\n'),
    ('requirements.txt', 'langgraph==0.2.0\nlanggraph==0.0.1\n'),
])
def test_false_positive_is_rejected(tmp_path, checker, relative, text):
    files = _valid_files()
    files[relative] = text
    assert checker.check_repo(_write_repo(tmp_path, files)).exit_code == 1


def test_invalid_utf8_is_missing_input(tmp_path, checker):
    root = _write_repo(tmp_path, _valid_files())
    (root / checker.REQ_DEV).write_bytes(b'\xff\xfe')
    report = checker.check_repo(root)
    assert report.exit_code == 2
    assert any(checker.REQ_DEV in x for x in report.missing)


def test_block_run_command_accepted(tmp_path, checker):
    files = _valid_files()
    files[checker.CI] = 'steps:\n  - run: |\n      pytest -q -m "not integration" --ignore=tests/integration\n'
    assert checker.check_repo(_write_repo(tmp_path, files)).exit_code == 0
