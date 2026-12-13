from __future__ import annotations

import argparse
import json
from datetime import timedelta

import pytest
from conftest import FakeCluster, pod, pvc, storageclass

from volumen_events.cli import EXIT_FAILURE, EXIT_OK, EXIT_PROBLEMS, main, non_negative_int, parse_duration

NAMESPACED = "persistentvolumeclaims,pods,statefulsets,events"


@pytest.mark.parametrize(
    ("value", "expected"),
    [("30", 30), ("30s", 30), ("15m", 900), ("2h", 7200), ("1d", 86400), (" 5m ", 300)],
)
def test_parse_duration(value: str, expected: int) -> None:
    assert parse_duration(value) == timedelta(seconds=expected)


@pytest.mark.parametrize("value", ["", "1w", "-5m", "1.5h", "m"])
def test_parse_duration_rejects(value: str) -> None:
    with pytest.raises(argparse.ArgumentTypeError):
        parse_duration(value)


def test_non_negative_int() -> None:
    assert non_negative_int("0") == 0
    with pytest.raises(argparse.ArgumentTypeError):
        non_negative_int("-1")


def run_main(args: list[str]) -> int:
    with pytest.raises(SystemExit) as exc:
        main(["--cli", "kubectl", *args])
    code = exc.value.code
    assert isinstance(code, int)
    return code


@pytest.fixture
def healthy(cluster: FakeCluster) -> FakeCluster:
    for ns in ("app", "team"):
        cluster.responses[(f"namespace/{ns}", None)] = {"kind": "Namespace", "metadata": {"name": ns}}
        cluster.responses[(NAMESPACED, ns)] = []
    cluster.responses[("storageclasses", None)] = [storageclass("standard", default=True)]
    cluster.responses[("persistentvolumes", None)] = []
    return cluster


def test_ok_exit_code(healthy: FakeCluster, capsys: pytest.CaptureFixture[str]) -> None:
    assert run_main(["-n", "app"]) == EXIT_OK
    assert capsys.readouterr().out.strip() == "OK - all volumes in namespace 'app' are fine"


def test_problem_exit_code(healthy: FakeCluster, capsys: pytest.CaptureFixture[str]) -> None:
    healthy.responses[(NAMESPACED, "app")] = [pvc("data", phase="Lost", volume="gone")]
    assert run_main(["-n", "app"]) == EXIT_PROBLEMS
    assert "FAIL - 1 object(s)" in capsys.readouterr().out


def test_failure_exit_code(cluster: FakeCluster, capsys: pytest.CaptureFixture[str]) -> None:
    assert run_main(["-n", "missing"]) == EXIT_FAILURE
    assert capsys.readouterr().err.startswith("error: Error from server (NotFound)")


def test_default_namespace_from_context(healthy: FakeCluster, capsys: pytest.CaptureFixture[str]) -> None:
    healthy.current_namespace = "team"
    assert run_main([]) == EXIT_OK
    assert "'team'" in capsys.readouterr().out


def test_several_namespaces_json(healthy: FakeCluster, capsys: pytest.CaptureFixture[str]) -> None:
    healthy.responses[(NAMESPACED, "team")] = [pod("web", ["gone"], phase="Pending", started=None, ns="team")]
    assert run_main(["-n", "app", "-n", "team", "-n", "app", "-o", "json"]) == EXIT_PROBLEMS
    data = json.loads(capsys.readouterr().out)
    assert data["ok"] is False
    assert [n["namespace"] for n in data["namespaces"]] == ["app", "team"]


def test_all_namespaces(healthy: FakeCluster, capsys: pytest.CaptureFixture[str]) -> None:
    healthy.responses[(NAMESPACED, "*")] = [pvc("data", phase="Pending", sc="gone", ns="x")]
    assert run_main(["-A", "-q"]) == EXIT_PROBLEMS
    out = capsys.readouterr().out
    assert "== namespace x ==" in out
    assert out.strip().endswith("in 1 namespace(s)")


def test_namespace_and_all_are_exclusive(capsys: pytest.CaptureFixture[str]) -> None:
    assert run_main(["-A", "-n", "app"]) == 2
    assert "not allowed with argument" in capsys.readouterr().err


def test_version(capsys: pytest.CaptureFixture[str]) -> None:
    assert run_main(["--version"]) == 0
    assert capsys.readouterr().out.startswith("volumen-events ")


def test_timeout_is_passed_to_kubectl(healthy: FakeCluster) -> None:
    run_main(["-n", "app", "--timeout", "1m"])
    assert all("--request-timeout=60s" in c for c in healthy.calls if "get" in c)


def test_timeout_must_be_positive(capsys: pytest.CaptureFixture[str]) -> None:
    assert run_main(["--timeout", "0"]) == 2
