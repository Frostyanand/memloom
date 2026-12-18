import pytest

from memfab.ledgers import extractors as x

pytestmark = pytest.mark.unit


@pytest.mark.parametrize("cmd,sig", [
    ("pytest tests/test_ingest.py -k spool", "pytest test_ingest.py"),
    ("python -m pytest tests/unit/test_a.py -x -q", "pytest test_a.py"),
    ("uv run pytest -q", "pytest"),
    ("npm run test", "npm run test"),
    ("npm test -- --watch=false", "npm test"),
    ("dotnet test -c Release", "dotnet test"),
    ("git commit -m \"fix: a b c\"", "git commit"),
    ("FOO=1 cargo test --release 12", "cargo test"),
    ("cargo test 12", "cargo test #"),
    ("C:\\tools\\Rg.exe -n foo src\\a.py", "rg a.py"),
    ("ls -la && echo hi", "ls"),
    ("", ""),
])
def test_cmd_sig(cmd, sig):
    assert x.cmd_sig(cmd) == sig


@pytest.mark.parametrize("cmd,yes", [
    ("pytest", True), ("python -m pytest tests", True), ("npm test", True), ("npm run test", True),
    ("pnpm test", True), ("yarn test", True), ("dotnet test", True), ("cargo test", True), ("go test ./...", True),
    ("jest --ci", True), ("vitest run", True), ("mvn test", True), ("gradle test", True),
    ("qa-api suite smoke", True), ("ctest -j4", True), ("npm install", False), ("git status", False),
    ("pytest_helper.sh", False), ("dotnet build", False)])
def test_is_test(cmd, yes):
    assert x.is_test_cmd(cmd) is yes


def test_error_signature_normalization():
    a = x.error_signature('File "C:\\proj\\memfab\\taps\\cli_bridge.py", line 88, in tail: KeyError 0xDEADBEEF')
    b = x.error_signature('File "D:\\other\\cli_bridge.py", line 91, in tail: KeyError 0x1234ab')
    assert a == b == 'File "cli_bridge.py", line #, in tail: KeyError 0x#'


def test_first_error_line_python_traceback_uses_final_exception():
    tb = "Traceback (most recent call last):\n  File \"a.py\", line 1, in <module>\n    x()\nValueError: bad thing\n"
    assert x.first_error_line(tb) == "ValueError: bad thing"
    assert x.first_error_line("ok\nERROR: cannot open file\nmore") == "ERROR: cannot open file"
    assert x.first_error_line("all good") is None
    assert x.has_strong_error(tb) and not x.has_strong_error("error handling docs")


def test_command_of():
    assert x.command_of("shell", {"command": "pytest -q"}, "", {}) == "pytest -q"
    assert x.command_of("Bash", {"cmd": ["git", "status"]}, "", {}) == "git status"
    assert x.command_of("shell", None, "ls -la", {}) == "ls -la"
    assert x.command_of("read", {"path": "a"}, "", {}) is None
    assert x.command_of("shell", None, "", {"command": "dir"}) == "dir"


def test_artifacts_by_tool():
    assert x.extract_artifacts("Edit", {"file_path": "C:\\r\\a.py"}, {}, "") == [("C:/r/a.py", "modified", None)]
    assert x.extract_artifacts("write", {"path": "n.py"}, {"existed": False}, "") == [("n.py", "created?", None)] \
        or x.extract_artifacts("write", {"path": "n.py"}, {"existed": False}, "")[0][1] in ("created", "created?")
    assert x.extract_artifacts("read", {"path": "r.py"}, {}, "") == [("r.py", "read", None)]
    assert x.extract_artifacts("apply_patch", {"patch": "+++ b/src/a.py\n+++ b/src/b.py\n"}, {}, "") == \
        [("src/a.py", "modified", None), ("src/b.py", "modified", None)]
    assert x.extract_artifacts("shell", {"command": "rm old.txt"}, {}, "") == [("old.txt", "deleted", None)]
    assert x.extract_artifacts("shell", {"command": "git mv a.py b.py"}, {}, "") == [("a.py", "renamed", "b.py")]
    assert x.extract_artifacts("shell", {"command": "cat README.md"}, {}, "") == [("README.md", "read", None)]
    assert x.extract_artifacts("shell", {"command": "pytest"}, {}, "") == []
    assert x.extract_artifacts("custom", None, {"paths": ["a/b.c"]}, "") == [("a/b.c", "modified", None)]
    assert x.extract_artifacts("custom", None, {"paths": ["a"], "path_action": "deleted"}, "") == [("a", "deleted", None)]
    assert x.extract_artifacts("web_fetch", {"url": "http://x"}, {}, "") == []
