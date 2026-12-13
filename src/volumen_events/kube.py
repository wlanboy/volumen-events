"""Thin wrapper around kubectl (or OpenShift's oc), returning parsed JSON."""

from __future__ import annotations

import json
import shutil
import subprocess
from dataclasses import dataclass, field
from typing import Any

Obj = dict[str, Any]


class KubectlError(Exception):
    pass


CLIS = ("kubectl", "oc")
DEFAULT_TIMEOUT = 30.0
# kubectl may need several requests per call (chunked lists, auth plugins), so the whole
# process gets more time than a single request.
PROCESS_TIMEOUT_FACTOR = 4


def detect_cli() -> str:
    """Prefer kubectl, fall back to oc if only that is installed."""
    for cli in CLIS:
        if shutil.which(cli):
            return cli
    raise KubectlError("neither kubectl nor oc found in PATH")


@dataclass(frozen=True)
class Kubectl:
    context: str | None = None
    kubeconfig: str | None = None
    cli: str = "kubectl"
    timeout: float = DEFAULT_TIMEOUT

    def _base(self) -> list[str]:
        cmd = [self.cli]
        if self.kubeconfig:
            cmd += ["--kubeconfig", self.kubeconfig]
        if self.context:
            cmd += ["--context", self.context]
        return cmd

    def run(self, *args: str) -> str:
        cmd = [*self._base(), *args]
        try:
            proc = subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                check=False,
                timeout=self.timeout * PROCESS_TIMEOUT_FACTOR,
            )
        except FileNotFoundError as e:
            raise KubectlError(f"{self.cli} not found in PATH") from e
        except subprocess.TimeoutExpired as e:
            raise KubectlError(f"{' '.join(cmd)} timed out after {e.timeout:.0f}s") from e
        if proc.returncode != 0:
            raise KubectlError(proc.stderr.strip() or f"{' '.join(cmd)} failed")
        return proc.stdout

    def get(
        self,
        resources: str,
        namespace: str | None = None,
        field_selector: str | None = None,
        all_namespaces: bool = False,
    ) -> list[Obj]:
        args = ["get", resources, "-o", "json", f"--request-timeout={self.timeout:g}s"]
        if all_namespaces:
            args.append("--all-namespaces")
        elif namespace:
            args += ["-n", namespace]
        if field_selector:
            args += ["--field-selector", field_selector]
        out = self.run(*args)
        try:
            data = json.loads(out)
        except json.JSONDecodeError as e:
            raise KubectlError(f"{self.cli} get {resources}: invalid JSON output ({e})") from e
        if not isinstance(data, dict):
            raise KubectlError(f"{self.cli} get {resources}: unexpected output")
        # A single named object is returned directly, a list as {"items": [...]}.
        if "items" in data:
            return list(data["items"] or [])
        return [data]

    def current_namespace(self) -> str:
        """Namespace of the current kubeconfig context, "default" if none is set."""
        out = self.run("config", "view", "--minify", "-o", "jsonpath={..namespace}")
        return out.strip() or "default"


@dataclass
class Snapshot:
    """Everything needed to judge the volumes of one namespace."""

    namespace: str
    pvcs: list[Obj] = field(default_factory=list)
    pods: list[Obj] = field(default_factory=list)
    statefulsets: list[Obj] = field(default_factory=list)
    events: list[Obj] = field(default_factory=list)
    pvs: list[Obj] = field(default_factory=list)
    storageclasses: list[Obj] = field(default_factory=list)
    pvs_loaded: bool = False
    storageclasses_loaded: bool = False
    warnings: list[str] = field(default_factory=list)


def check_namespace(kubectl: Kubectl, namespace: str) -> None:
    """Fail fast if the namespace is missing.

    OpenShift project members may not read the namespace object itself,
    but always their project, so that is tried as a fallback.
    """
    try:
        kubectl.get(f"namespace/{namespace}")
    except KubectlError as e:
        if "forbidden" not in str(e).lower():
            raise
        try:
            kubectl.get(f"project/{namespace}")
        except KubectlError:
            raise e from None


def _is_forbidden(e: KubectlError) -> bool:
    return "forbidden" in str(e).lower()


def _get_namespaced(kubectl: Kubectl, namespace: str | None, warnings: list[str]) -> list[Obj]:
    """PVCs, pods, events and (if readable) StatefulSets of one or all namespaces."""
    all_ns = namespace is None
    try:
        return kubectl.get("persistentvolumeclaims,pods,statefulsets,events", namespace, all_namespaces=all_ns)
    except KubectlError as e:
        if not _is_forbidden(e):
            raise
        # StatefulSets only help to judge events; users without access to apps/v1 still get a result.
        items = kubectl.get("persistentvolumeclaims,pods,events", namespace, all_namespaces=all_ns)
        warnings.append(f"cannot list statefulsets: {e}")
        return items


def _is_pv_event(ev: Obj) -> bool:
    return (ev.get("involvedObject") or {}).get("kind") == "PersistentVolume"


def load_snapshots(kubectl: Kubectl, namespaces: list[str] | None) -> list[Snapshot]:
    """Load one snapshot per namespace; None means all namespaces of the cluster."""
    warnings: list[str] = []
    if namespaces is not None:
        for ns in namespaces:
            check_namespace(kubectl, ns)
        items = [item for ns in namespaces for item in _get_namespaced(kubectl, ns, warnings)]
    else:
        items = _get_namespaced(kubectl, None, warnings)

    snaps: dict[str, Snapshot] = {ns: Snapshot(namespace=ns) for ns in namespaces or []}

    def snap(ns: str) -> Snapshot:
        return snaps.setdefault(ns, Snapshot(namespace=ns))

    # Events of cluster-scoped PVs are recorded in the "default" namespace; they are
    # assigned to the namespace of the PV's claim further down.
    pv_events: list[Obj] = []
    for item in items:
        ns = item.get("metadata", {}).get("namespace", "")
        kind = item.get("kind")
        if kind == "Event" and _is_pv_event(item):
            pv_events.append(item)
        elif kind == "PersistentVolumeClaim":
            snap(ns).pvcs.append(item)
        elif kind == "Pod":
            snap(ns).pods.append(item)
        elif kind == "StatefulSet":
            snap(ns).statefulsets.append(item)
        elif kind == "Event":
            snap(ns).events.append(item)

    # Cluster-scoped objects may be forbidden for namespace-scoped users.
    storageclasses: list[Obj] | None = None
    try:
        storageclasses = kubectl.get("storageclasses")
    except KubectlError as e:
        warnings.append(f"cannot list storageclasses: {e}")
    pvs: list[Obj] | None = None
    try:
        pvs = kubectl.get("persistentvolumes")
    except KubectlError as e:
        warnings.append(f"cannot list persistentvolumes: {e}")

    if pvs is not None:
        claimed = [
            pv
            for pv in pvs
            if (ns := (pv.get("spec", {}).get("claimRef") or {}).get("namespace"))
            and (namespaces is None or ns in snaps)
        ]
        default_loaded = namespaces is None or "default" in namespaces
        if claimed and not default_loaded:
            try:
                pv_events += kubectl.get("events", "default", "involvedObject.kind=PersistentVolume")
            except KubectlError as e:
                warnings.append(f"cannot list persistentvolume events: {e}")
        events_by_pv: dict[str, list[Obj]] = {}
        for ev in pv_events:
            events_by_pv.setdefault(ev["involvedObject"].get("name", ""), []).append(ev)
        for pv in claimed:
            s = snap(pv["spec"]["claimRef"]["namespace"])
            s.pvs.append(pv)
            s.events += events_by_pv.get(pv["metadata"]["name"], [])

    for s in snaps.values():
        s.warnings = list(warnings)
        if storageclasses is not None:
            s.storageclasses = storageclasses
            s.storageclasses_loaded = True
        s.pvs_loaded = pvs is not None
    return sorted(snaps.values(), key=lambda s: s.namespace)


def load_snapshot(kubectl: Kubectl, namespace: str) -> Snapshot:
    return load_snapshots(kubectl, [namespace])[0]
