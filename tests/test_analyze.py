from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
from conftest import NOW, NS, event, pod, pv, pvc, storageclass

from volumen_events.analyze import Event, Finding, Report, Severity, analyze, fmt_age, parse_quantity, parse_time
from volumen_events.kube import Snapshot


def snapshot(**kwargs) -> Snapshot:
    kwargs.setdefault("storageclasses", [storageclass("standard", default=True)])
    kwargs.setdefault("storageclasses_loaded", True)
    kwargs.setdefault("pvs_loaded", True)
    return Snapshot(namespace=NS, **kwargs)


def run(snap: Snapshot, **kwargs) -> Report:
    return analyze(snap, now=NOW, **kwargs)


def by_name(report: Report) -> dict[str, Finding]:
    return {f"{f.kind}/{f.name}": f for f in report.findings}


# --- helpers ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("1Gi", 2**30),
        ("500Mi", 500 * 2**20),
        ("1G", 1e9),
        ("1.5Ki", 1536),
        ("100", 100),
        ("1e3", 1000),
        ("", None),
        (None, None),
        ("1Xi", None),
        ("abc", None),
    ],
)
def test_parse_quantity(value: str | None, expected: float | None) -> None:
    assert parse_quantity(value) == expected


def test_parse_time_accepts_kubernetes_timestamps() -> None:
    assert parse_time("2026-01-01T12:00:00Z") == NOW
    assert parse_time("2026-01-01T12:00:00.123456Z") == NOW.replace(microsecond=123456)
    assert parse_time("garbage") is None
    assert parse_time(None) is None


@pytest.mark.parametrize(
    ("seconds", "expected"),
    [(-5, "0s"), (0, "0s"), (59, "59s"), (60, "1m"), (3599, "59m"), (7200, "2h"), (90000, "1d")],
)
def test_fmt_age(seconds: int, expected: str) -> None:
    assert fmt_age(timedelta(seconds=seconds)) == expected


def test_event_from_obj_prefers_series() -> None:
    raw = event("Pod", "p", "FailedMount", ago=timedelta(hours=1), count=2)
    raw["series"] = {"count": 7, "lastObservedTime": "2026-01-01T11:59:00Z"}
    ev = Event.from_obj(raw)
    assert ev.count == 7
    assert ev.last_seen == NOW - timedelta(minutes=1)


# --- PVC status ------------------------------------------------------------------------


def test_healthy_namespace_is_ok() -> None:
    snap = snapshot(pvcs=[pvc("data")], pvs=[pv("pv-data", "data")], pods=[pod("web", ["data"])])
    report = run(snap)
    assert report.ok
    assert report.findings == []


def test_pending_with_missing_storageclass() -> None:
    report = run(snapshot(pvcs=[pvc("data", phase="Pending", sc="gone")]))
    f = by_name(report)["PersistentVolumeClaim/data"]
    assert f.severity == Severity.ERROR
    assert f.issues == ["StorageClass 'gone' does not exist"]


def test_missing_storageclass_not_claimed_when_classes_unreadable() -> None:
    snap = snapshot(pvcs=[pvc("data", phase="Pending", sc="gone")], storageclasses=[], storageclasses_loaded=False)
    f = by_name(run(snap))["PersistentVolumeClaim/data"]
    assert "does not exist" not in f.issues[0]
    assert f.issues[0].startswith("still pending after")


def test_missing_storageclass_detected_in_cluster_without_classes() -> None:
    snap = snapshot(pvcs=[pvc("data", phase="Pending", sc="gone")], storageclasses=[])
    f = by_name(run(snap))["PersistentVolumeClaim/data"]
    assert f.issues == ["StorageClass 'gone' does not exist"]


def test_pending_without_storageclass_respects_grace() -> None:
    young = pvc("young", phase="Pending", sc="", created=timedelta(seconds=10))
    old = pvc("old", phase="Pending", sc="", created=timedelta(minutes=5))
    found = by_name(run(snapshot(pvcs=[young, old])))
    assert found["PersistentVolumeClaim/young"].severity == Severity.INFO
    assert found["PersistentVolumeClaim/old"].severity == Severity.ERROR


def test_pending_unset_class_uses_default() -> None:
    claim = pvc("data", phase="Pending", sc=None, created=timedelta(minutes=5))
    f = by_name(run(snapshot(pvcs=[claim])))["PersistentVolumeClaim/data"]
    assert f.issues == ["still pending after 5m (StorageClass 'standard')"]


def test_wait_for_first_consumer_is_ok() -> None:
    snap = snapshot(
        pvcs=[pvc("data", phase="Pending", sc="wffc")],
        storageclasses=[storageclass("wffc", binding="WaitForFirstConsumer")],
    )
    report = run(snap)
    assert report.ok
    assert by_name(report)["PersistentVolumeClaim/data"].severity == Severity.INFO


def test_pending_with_consumer_is_error() -> None:
    snap = snapshot(
        pvcs=[pvc("data", phase="Pending", sc="wffc")],
        storageclasses=[storageclass("wffc", binding="WaitForFirstConsumer")],
        pods=[pod("web", ["data"], phase="Pending", started=None)],
    )
    f = by_name(run(snap))["PersistentVolumeClaim/data"]
    assert f.issues == ["still pending although used by pod(s): web"]


def test_lost_claim() -> None:
    f = by_name(run(snapshot(pvcs=[pvc("data", phase="Lost", volume="pv-x")])))["PersistentVolumeClaim/data"]
    assert f.severity == Severity.ERROR
    assert f.issues == ["bound PersistentVolume 'pv-x' no longer exists"]


def test_terminating_claim_still_in_use() -> None:
    claim = pvc("data", deletionTimestamp="2026-01-01T11:00:00Z", finalizers=["kubernetes.io/pvc-protection"])
    snap = snapshot(pvcs=[claim], pvs=[pv("pv-data", "data")], pods=[pod("web", ["data"])])
    f = by_name(run(snap))["PersistentVolumeClaim/data"]
    assert f.status == "Terminating"
    assert f.issues == ["deletion blocked, still used by pod(s): web"]


def test_terminating_claim_ignores_finished_pods() -> None:
    claim = pvc("data", deletionTimestamp="2026-01-01T11:00:00Z", finalizers=["kubernetes.io/pvc-protection"])
    snap = snapshot(pvcs=[claim], pvs=[pv("pv-data", "data")], pods=[pod("job", ["data"], phase="Succeeded")])
    f = by_name(run(snap))["PersistentVolumeClaim/data"]
    assert f.issues == ["deletion pending, finalizers: kubernetes.io/pvc-protection"]


def test_bound_claim_with_missing_pv() -> None:
    f = by_name(run(snapshot(pvcs=[pvc("data")])))["PersistentVolumeClaim/data"]
    assert f.issues == ["bound PersistentVolume 'pv-data' not found"]


def test_bound_claim_missing_pv_unknown_when_pvs_unreadable() -> None:
    assert run(snapshot(pvcs=[pvc("data")], pvs_loaded=False)).ok


def test_resize_pending_condition() -> None:
    claim = pvc("data", conditions=[{"type": "FileSystemResizePending", "status": "True"}])
    f = by_name(run(snapshot(pvcs=[claim], pvs=[pv("pv-data", "data")])))["PersistentVolumeClaim/data"]
    assert f.severity == Severity.WARNING
    assert f.issues == ["filesystem resize pending (pod restart needed)"]


def test_resize_error_condition() -> None:
    claim = pvc("data", conditions=[{"type": "ControllerResizeError", "status": "True", "message": "no space"}])
    claim["status"]["allocatedResourceStatuses"] = {"storage": "ControllerResizeInfeasible"}
    f = by_name(run(snapshot(pvcs=[claim], pvs=[pv("pv-data", "data")])))["PersistentVolumeClaim/data"]
    assert f.severity == Severity.ERROR
    assert f.issues == ["ControllerResizeError: no space"]


def test_requested_larger_than_capacity() -> None:
    claim = pvc("data", request="2Gi", capacity="1Gi")
    f = by_name(run(snapshot(pvcs=[claim], pvs=[pv("pv-data", "data")])))["PersistentVolumeClaim/data"]
    assert f.issues == ["requested 2Gi but capacity is 1Gi (resize not completed)"]


# --- PVs and pods ----------------------------------------------------------------------


def test_failed_pv_is_reported_once() -> None:
    snap = snapshot(pvcs=[pvc("data")], pvs=[pv("pv-data", "data", phase="Failed", message="recycler failed")])
    report = run(snap)
    assert [f"{f.kind}/{f.name}" for f in report.findings] == ["PersistentVolume/pv-data"]
    f = report.findings[0]
    assert f.status == "Failed, claim: data"
    assert f.issues == ["recycler failed"]


def test_released_pv() -> None:
    f = by_name(run(snapshot(pvs=[pv("pv-old", "old", phase="Released")])))["PersistentVolume/pv-old"]
    assert f.severity == Severity.WARNING
    assert f.issues == ["claim 'old' was deleted, volume not reclaimed (policy Retain)"]


def test_pod_with_missing_claim() -> None:
    snap = snapshot(pods=[pod("web", ["gone"], phase="Pending", started=None), pod("job", ["gone"], phase="Failed")])
    report = run(snap)
    assert list(by_name(report)) == ["Pod/web"]
    f = report.findings[0]
    assert f.status == "Pending, pvc: gone"
    assert f.issues == ["references missing PersistentVolumeClaim(s): gone"]


def test_generic_ephemeral_volume_claim_name() -> None:
    p = pod("web", [])
    p["spec"]["volumes"] = [{"name": "scratch", "ephemeral": {"volumeClaimTemplate": {}}}]
    snap = snapshot(pvcs=[pvc("web-scratch")], pvs=[pv("pv-web-scratch", "web-scratch")], pods=[p])
    assert run(snap).ok


# --- events ----------------------------------------------------------------------------


def test_volume_warning_on_pod_is_shown() -> None:
    snap = snapshot(
        pvcs=[pvc("data")],
        pvs=[pv("pv-data", "data")],
        pods=[pod("web", ["data"], phase="Pending", started=None)],
        events=[event("Pod", "web", "FailedMount", "MountVolume.SetUp failed")],
    )
    f = by_name(run(snap))["Pod/web"]
    assert f.severity == Severity.WARNING
    assert f.status == "Pending, pvc: data"
    assert [e.reason for e in f.events] == ["FailedMount"]


def test_pod_events_before_start_are_history() -> None:
    snap = snapshot(
        pvcs=[pvc("data")],
        pvs=[pv("pv-data", "data")],
        pods=[pod("web", ["data"], started=timedelta(minutes=10))],
        events=[
            event("Pod", "web", "FailedMount", ago=timedelta(minutes=20)),
            event("Pod", "web", "FailedAttachVolume", ago=timedelta(minutes=5)),
        ],
    )
    f = by_name(run(snap))["Pod/web"]
    assert [e.reason for e in f.events] == ["FailedAttachVolume"]


def test_unrelated_pod_warnings_are_ignored() -> None:
    snap = snapshot(
        pods=[pod("web", [], phase="Pending", started=None)],
        events=[
            event("Pod", "web", "BackOff", "Back-off restarting failed container"),
            event("Pod", "web", "FailedScheduling", "0/3 nodes are available: insufficient cpu"),
        ],
    )
    assert run(snap).ok


def test_scheduling_warning_mentioning_claims_counts() -> None:
    snap = snapshot(
        pods=[pod("web", [], phase="Pending", started=None)],
        events=[event("Pod", "web", "FailedScheduling", 'persistentvolumeclaim "data" not found')],
    )
    assert not run(snap).ok


def test_events_of_deleted_or_recreated_objects_are_dropped() -> None:
    snap = snapshot(
        pods=[pod("web", [], phase="Pending", started=None)],
        events=[
            event("Pod", "gone", "FailedMount"),
            event("Pod", "web", "FailedMount", uid="uid-old-web"),
        ],
    )
    assert run(snap).ok


def test_events_of_untracked_kinds_are_kept() -> None:
    snap = snapshot(events=[event("ReplicaSet", "web-123", "FailedCreate", "exceeded quota: volume claims")])
    assert list(by_name(run(snap))) == ["ReplicaSet/web-123"]


def test_since_filters_old_events() -> None:
    snap = snapshot(
        pods=[pod("web", [], phase="Pending", started=None)],
        events=[event("Pod", "web", "FailedMount", ago=timedelta(hours=2))],
    )
    assert not run(snap).ok
    assert run(snap, since=timedelta(hours=1)).ok


def test_provisioning_events_of_bound_claim_are_history() -> None:
    snap = snapshot(
        pvcs=[pvc("data")],
        pvs=[pv("pv-data", "data")],
        events=[
            event("PersistentVolumeClaim", "data", "ProvisioningFailed"),
            event("PersistentVolumeClaim", "data", "ExternalProvisioning", type_="Normal"),
        ],
    )
    assert run(snap).ok


def test_suspicious_normal_event_on_pending_claim() -> None:
    snap = snapshot(
        pvcs=[pvc("data", phase="Pending", created=timedelta(seconds=5))],
        events=[event("PersistentVolumeClaim", "data", "ExternalProvisioning", type_="Normal")],
    )
    f = by_name(run(snap))["PersistentVolumeClaim/data"]
    assert f.severity == Severity.WARNING
    assert [e.reason for e in f.events] == ["ExternalProvisioning"]


def test_resize_events_stay_while_resize_is_open() -> None:
    claim = pvc("data", conditions=[{"type": "FileSystemResizePending", "status": "True"}])
    snap = snapshot(
        pvcs=[claim],
        pvs=[pv("pv-data", "data")],
        events=[event("PersistentVolumeClaim", "data", "VolumeResizeFailed")],
    )
    assert [e.reason for e in by_name(run(snap))["PersistentVolumeClaim/data"].events] == ["VolumeResizeFailed"]
    snap.pvcs = [pvc("data")]
    assert run(snap).ok


def test_ready_statefulset_events_are_history() -> None:
    sts = {
        "kind": "StatefulSet",
        "metadata": {"name": "db", "uid": "uid-db"},
        "spec": {"replicas": 2},
        "status": {"readyReplicas": 2},
    }
    snap = snapshot(statefulsets=[sts], events=[event("StatefulSet", "db", "FailedCreate", "exceeded quota: pvc")])
    assert run(snap).ok
    sts["status"]["readyReplicas"] = 1
    assert not run(snap).ok


def test_pv_event_gets_claim_in_status() -> None:
    snap = snapshot(
        pvcs=[pvc("data")],
        pvs=[pv("pv-data", "data")],
        events=[event("PersistentVolume", "pv-data", "VolumeConditionAbnormal", ns="default")],
    )
    f = by_name(run(snap))["PersistentVolume/pv-data"]
    assert f.status == "Bound, claim: data"


def test_events_newest_first_and_findings_sorted() -> None:
    snap = snapshot(
        pvcs=[pvc("broken", phase="Lost", volume="x")],
        pods=[pod("web", [], phase="Pending", started=None)],
        events=[
            event("Pod", "web", "FailedMount", ago=timedelta(minutes=30)),
            event("Pod", "web", "FailedAttachVolume", ago=timedelta(minutes=1)),
        ],
    )
    report = run(snap)
    assert [f.name for f in report.findings] == ["broken", "web"]
    assert [e.reason for e in report.findings[1].events] == ["FailedAttachVolume", "FailedMount"]


def test_analyze_defaults_to_current_time() -> None:
    claim = pvc("data", phase="Pending", sc="", created=timedelta(0))
    claim["metadata"]["creationTimestamp"] = datetime.now(UTC).isoformat()
    report = analyze(snapshot(pvcs=[claim]))
    assert report.findings[0].severity == Severity.INFO
