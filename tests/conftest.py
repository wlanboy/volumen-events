"""Builders for Kubernetes objects and a fake kubectl for the tests."""

from __future__ import annotations

import json
import subprocess
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from volumen_events import kube

Obj = dict[str, Any]

NOW = datetime(2026, 1, 1, 12, 0, 0, tzinfo=UTC)
NS = "app"


def ts(ago: timedelta) -> str:
    return (NOW - ago).isoformat().replace("+00:00", "Z")


def meta(name: str, ns: str | None = NS, uid: str | None = None, created: timedelta = timedelta(hours=1)) -> Obj:
    m: Obj = {"name": name, "uid": uid or f"uid-{name}", "creationTimestamp": ts(created)}
    if ns:
        m["namespace"] = ns
    return m


def pvc(
    name: str,
    phase: str = "Bound",
    sc: str | None = "standard",
    volume: str | None = None,
    request: str = "1Gi",
    capacity: str | None = "1Gi",
    created: timedelta = timedelta(hours=1),
    conditions: list[Obj] | None = None,
    ns: str = NS,
    **meta_extra: Any,
) -> Obj:
    spec: Obj = {"accessModes": ["ReadWriteOnce"], "resources": {"requests": {"storage": request}}}
    if sc is not None:
        spec["storageClassName"] = sc
    if phase == "Bound" or volume:
        spec["volumeName"] = volume or f"pv-{name}"
    status: Obj = {"phase": phase}
    if phase == "Bound" and capacity:
        status["capacity"] = {"storage": capacity}
    if conditions:
        status["conditions"] = conditions
    return {
        "kind": "PersistentVolumeClaim",
        "metadata": {**meta(name, ns, created=created), **meta_extra},
        "spec": spec,
        "status": status,
    }


def pv(name: str, claim: str, phase: str = "Bound", ns: str = NS, **status_extra: Any) -> Obj:
    return {
        "kind": "PersistentVolume",
        "metadata": meta(name, ns=None),
        "spec": {
            "claimRef": {"name": claim, "namespace": ns},
            "persistentVolumeReclaimPolicy": "Retain",
        },
        "status": {"phase": phase, **status_extra},
    }


def pod(
    name: str,
    claims: list[str],
    phase: str = "Running",
    started: timedelta | None = timedelta(minutes=10),
    ns: str = NS,
) -> Obj:
    if started is None:
        state: Obj = {"waiting": {"reason": "ContainerCreating"}}
    else:
        state = {"running": {"startedAt": ts(started)}}
    return {
        "kind": "Pod",
        "metadata": meta(name, ns),
        "spec": {
            "volumes": [{"name": f"v{i}", "persistentVolumeClaim": {"claimName": c}} for i, c in enumerate(claims)]
        },
        "status": {"phase": phase, "containerStatuses": [{"name": "c", "state": state}]},
    }


def storageclass(name: str, default: bool = False, binding: str = "Immediate") -> Obj:
    m = meta(name, ns=None)
    if default:
        m["annotations"] = {"storageclass.kubernetes.io/is-default-class": "true"}
    return {"kind": "StorageClass", "metadata": m, "volumeBindingMode": binding}


def event(
    kind: str,
    name: str,
    reason: str,
    message: str = "",
    type_: str = "Warning",
    ago: timedelta = timedelta(minutes=1),
    count: int = 1,
    uid: str | None = None,
    ns: str = NS,
) -> Obj:
    return {
        "kind": "Event",
        "metadata": meta(f"{name}.{reason}.{ago.total_seconds():g}", ns),
        "involvedObject": {"kind": kind, "name": name, "uid": uid or f"uid-{name}"},
        "type": type_,
        "reason": reason,
        "message": message,
        "count": count,
        "lastTimestamp": ts(ago),
    }


class FakeCluster:
    """Stands in for subprocess.run: answers kubectl calls from a table of responses.

    Keys are (resources, namespace) with namespace "*" for --all-namespaces and None for
    cluster-scoped calls. A response is a list of objects, a single object, or an exception
    message, which makes the fake kubectl exit with code 1.
    """

    def __init__(self) -> None:
        self.responses: dict[tuple[str, str | None], list[Obj] | Obj | str] = {}
        self.calls: list[list[str]] = []
        self.current_namespace = ""

    def __call__(self, cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        self.calls.append(cmd)
        if cmd[1:3] == ["config", "view"]:
            return subprocess.CompletedProcess(cmd, 0, self.current_namespace, "")
        resources = cmd[cmd.index("get") + 1]
        if "--all-namespaces" in cmd:
            ns: str | None = "*"
        elif "-n" in cmd:
            ns = cmd[cmd.index("-n") + 1]
        else:
            ns = None
        resp = self.responses.get((resources, ns))
        if resp is None:
            return subprocess.CompletedProcess(cmd, 1, "", f'Error from server (NotFound): "{resources}" not found')
        if isinstance(resp, str):
            return subprocess.CompletedProcess(cmd, 1, "", resp)
        data = resp if isinstance(resp, dict) else {"items": resp}
        return subprocess.CompletedProcess(cmd, 0, json.dumps(data), "")


@pytest.fixture
def cluster(monkeypatch: pytest.MonkeyPatch) -> FakeCluster:
    fake = FakeCluster()
    run: Callable[..., subprocess.CompletedProcess[str]] = fake
    monkeypatch.setattr(kube.subprocess, "run", run)
    return fake
