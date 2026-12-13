from __future__ import annotations

import subprocess

import pytest
from conftest import FakeCluster, event, pod, pv, pvc, storageclass

from volumen_events import kube
from volumen_events.kube import Kubectl, KubectlError, check_namespace, load_snapshot, load_snapshots

NAMESPACED = "persistentvolumeclaims,pods,statefulsets,events"
FORBIDDEN = 'Error from server (Forbidden): storageclasses is forbidden: User "dev" cannot list'


def ns_obj(name: str) -> dict:
    return {"kind": "Namespace", "metadata": {"name": name}}


def test_get_builds_command(cluster: FakeCluster) -> None:
    cluster.responses[("events", "default")] = []
    k = Kubectl(context="ctx", kubeconfig="/tmp/kc", cli="oc", timeout=5)
    assert k.get("events", "default", "involvedObject.kind=PersistentVolume") == []
    assert cluster.calls == [
        [
            "oc",
            "--kubeconfig",
            "/tmp/kc",
            "--context",
            "ctx",
            "get",
            "events",
            "-o",
            "json",
            "--request-timeout=5s",
            "-n",
            "default",
            "--field-selector",
            "involvedObject.kind=PersistentVolume",
        ]
    ]


def test_get_single_object_is_wrapped_in_list(cluster: FakeCluster) -> None:
    cluster.responses[("namespace/app", None)] = ns_obj("app")
    assert Kubectl().get("namespace/app") == [ns_obj("app")]


def test_get_reports_stderr(cluster: FakeCluster) -> None:
    cluster.responses[("pods", "app")] = "Error from server (Forbidden): nope"
    with pytest.raises(KubectlError, match="Forbidden"):
        Kubectl().get("pods", "app")


def test_get_rejects_invalid_json(monkeypatch: pytest.MonkeyPatch) -> None:
    def fake_run(cmd: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(cmd, 0, "W1213 deprecated\n{", "")

    monkeypatch.setattr(kube.subprocess, "run", fake_run)
    with pytest.raises(KubectlError, match="invalid JSON"):
        Kubectl().get("pods", "app")


def test_get_times_out(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: dict[str, object] = {}

    def fake_run(cmd: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        seen.update(kwargs)
        raise subprocess.TimeoutExpired(cmd, float(kwargs["timeout"]))  # type: ignore[arg-type]

    monkeypatch.setattr(kube.subprocess, "run", fake_run)
    with pytest.raises(KubectlError, match="timed out after 20s"):
        Kubectl(timeout=5).get("pods", "app")
    assert seen["timeout"] == 20


def test_missing_binary(monkeypatch: pytest.MonkeyPatch) -> None:
    def fake_run(cmd: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        raise FileNotFoundError(cmd[0])

    monkeypatch.setattr(kube.subprocess, "run", fake_run)
    with pytest.raises(KubectlError, match="kubectl not found"):
        Kubectl().get("pods")


def test_current_namespace(cluster: FakeCluster) -> None:
    assert Kubectl().current_namespace() == "default"
    cluster.current_namespace = "team-a\n"
    assert Kubectl().current_namespace() == "team-a"


def test_check_namespace_falls_back_to_project(cluster: FakeCluster) -> None:
    cluster.responses[("namespace/app", None)] = 'Error from server (Forbidden): namespaces "app" is forbidden'
    cluster.responses[("project/app", None)] = ns_obj("app")
    check_namespace(Kubectl(cli="oc"), "app")


def test_check_namespace_missing(cluster: FakeCluster) -> None:
    with pytest.raises(KubectlError, match="NotFound"):
        check_namespace(Kubectl(), "app")


def test_check_namespace_forbidden_without_project(cluster: FakeCluster) -> None:
    cluster.responses[("namespace/app", None)] = 'Error from server (Forbidden): namespaces "app" is forbidden'
    with pytest.raises(KubectlError, match="Forbidden"):
        check_namespace(Kubectl(), "app")


def test_load_snapshot_sorts_objects_and_pv_events(cluster: FakeCluster) -> None:
    cluster.responses[("namespace/app", None)] = ns_obj("app")
    sts = {"kind": "StatefulSet", "metadata": {"name": "db", "namespace": "app"}}
    cluster.responses[(NAMESPACED, "app")] = [
        pvc("data"),
        pod("web", ["data"]),
        sts,
        event("Pod", "web", "FailedMount"),
    ]
    cluster.responses[("storageclasses", None)] = [storageclass("standard")]
    cluster.responses[("persistentvolumes", None)] = [pv("pv-data", "data"), pv("pv-other", "x", ns="other")]
    cluster.responses[("events", "default")] = [
        event("PersistentVolume", "pv-data", "VolumeFailedDelete", ns="default"),
        event("PersistentVolume", "pv-other", "VolumeFailedDelete", ns="default"),
    ]

    snap = load_snapshot(Kubectl(), "app")

    assert [o["metadata"]["name"] for o in snap.pvcs] == ["data"]
    assert [o["metadata"]["name"] for o in snap.pods] == ["web"]
    assert snap.statefulsets == [sts]
    assert [o["metadata"]["name"] for o in snap.pvs] == ["pv-data"]
    assert [e["involvedObject"]["name"] for e in snap.events] == ["web", "pv-data"]
    assert snap.pvs_loaded and snap.storageclasses_loaded
    assert snap.warnings == []


def test_load_snapshot_without_cluster_permissions(cluster: FakeCluster) -> None:
    cluster.responses[("namespace/app", None)] = ns_obj("app")
    cluster.responses[(NAMESPACED, "app")] = "Error from server (Forbidden): statefulsets.apps is forbidden"
    cluster.responses[("persistentvolumeclaims,pods,events", "app")] = [pvc("data")]
    cluster.responses[("storageclasses", None)] = FORBIDDEN
    cluster.responses[("persistentvolumes", None)] = FORBIDDEN

    snap = load_snapshot(Kubectl(), "app")

    assert [o["metadata"]["name"] for o in snap.pvcs] == ["data"]
    assert not snap.pvs_loaded
    assert not snap.storageclasses_loaded
    assert [w.split(":")[0] for w in snap.warnings] == [
        "cannot list statefulsets",
        "cannot list storageclasses",
        "cannot list persistentvolumes",
    ]


def test_load_snapshot_propagates_other_errors(cluster: FakeCluster) -> None:
    cluster.responses[("namespace/app", None)] = ns_obj("app")
    cluster.responses[(NAMESPACED, "app")] = "Unable to connect to the server"
    with pytest.raises(KubectlError, match="Unable to connect"):
        load_snapshot(Kubectl(), "app")


def test_load_all_namespaces(cluster: FakeCluster) -> None:
    cluster.responses[(NAMESPACED, "*")] = [
        pvc("a-data", ns="a"),
        pod("b-web", [], ns="b"),
        event("PersistentVolume", "pv-c", "VolumeFailedDelete", ns="default"),
        event("Pod", "x", "Scheduled", type_="Normal", ns="default"),
    ]
    cluster.responses[("storageclasses", None)] = []
    cluster.responses[("persistentvolumes", None)] = [pv("pv-a", "a-data", ns="a"), pv("pv-c", "gone", ns="c")]

    snaps = {s.namespace: s for s in load_snapshots(Kubectl(), None)}

    assert sorted(snaps) == ["a", "b", "c", "default"]
    assert [o["metadata"]["name"] for o in snaps["a"].pvs] == ["pv-a"]
    # A PV whose claim namespace has no objects left still shows up there, with its events.
    assert [o["metadata"]["name"] for o in snaps["c"].pvs] == ["pv-c"]
    assert [e["involvedObject"]["name"] for e in snaps["c"].events] == ["pv-c"]
    assert [e["involvedObject"]["name"] for e in snaps["default"].events] == ["x"]
    # No namespace checks and no extra event call with -A.
    assert not any("namespace/" in c[c.index("get") + 1] for c in cluster.calls)
    assert sum(c[c.index("get") + 1] == "events" for c in cluster.calls) == 0


def test_load_several_namespaces_keeps_empty_ones(cluster: FakeCluster) -> None:
    for ns in ("a", "b"):
        cluster.responses[(f"namespace/{ns}", None)] = ns_obj(ns)
    cluster.responses[(NAMESPACED, "a")] = [pvc("data", ns="a")]
    cluster.responses[(NAMESPACED, "b")] = []
    cluster.responses[("storageclasses", None)] = []
    cluster.responses[("persistentvolumes", None)] = []

    snaps = load_snapshots(Kubectl(), ["b", "a"])

    assert [s.namespace for s in snaps] == ["a", "b"]
    assert snaps[1].pvcs == []
