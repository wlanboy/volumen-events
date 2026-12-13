from __future__ import annotations

import json
from datetime import timedelta

from conftest import NOW

from volumen_events.analyze import Event, Finding, Report, Severity
from volumen_events.render import render_json, render_text


def ev(reason: str, minutes: int, count: int = 1) -> Event:
    return Event("Warning", reason, f"{reason} message", count, NOW - timedelta(minutes=minutes))


def report(ns: str = "app") -> Report:
    broken = Finding("Pod", "web", Severity.WARNING, "Pending, pvc: data")
    broken.events = [ev("FailedMount", 1, count=4), ev("FailedMount", 5), ev("FailedAttachVolume", 10)]
    waiting = Finding("PersistentVolumeClaim", "cache", status="Pending")
    waiting.add(Severity.INFO, "waiting for first consumer (no pod uses this claim yet)")
    return Report(ns, [broken, waiting], ["cannot list storageclasses: forbidden"])


def ok_report(ns: str) -> Report:
    return Report(ns, [], [])


def test_text_single_namespace() -> None:
    text = render_text([report()], max_events=2, quiet=False, now=NOW)
    assert text == (
        "note: cannot list storageclasses: forbidden\n"
        "[WARNING] Pod/web (Pending, pvc: data)\n"
        "    Warning FailedMount x4, 1m ago: FailedMount message\n"
        "    Warning FailedMount, 5m ago: FailedMount message\n"
        "    ... 1 older event(s), show with -e 0\n"
        "\n"
        "[INFO] PersistentVolumeClaim/cache (Pending)\n"
        "    - waiting for first consumer (no pod uses this claim yet)\n"
        "\n"
        "FAIL - 1 object(s) with volume problems in namespace 'app'"
    )


def test_text_quiet_and_all_events() -> None:
    text = render_text([report()], max_events=0, quiet=True, now=NOW)
    assert "cache" not in text
    assert "FailedAttachVolume" in text
    assert "older event" not in text


def test_text_ok() -> None:
    assert render_text([ok_report("app")], 3, False, now=NOW) == "OK - all volumes in namespace 'app' are fine"


def test_text_several_namespaces() -> None:
    text = render_text([report("a"), ok_report("b"), report("c")], 3, quiet=True, now=NOW)
    assert text.count("note: cannot list storageclasses") == 1
    assert "== namespace a ==" in text
    assert "== namespace b ==" not in text
    assert text.endswith("FAIL - 2 object(s) with volume problems in 2 namespace(s)")


def test_text_all_namespaces_ok() -> None:
    text = render_text([ok_report("a")], 3, False, multi=True, now=NOW)
    assert text == "OK - all volumes in 1 namespace(s) are fine"


def test_json_single_namespace() -> None:
    data = json.loads(render_json([report()], max_events=2))
    assert data["namespace"] == "app"
    assert data["ok"] is False
    assert data["maxEvents"] == 2
    web = data["objects"][0]
    assert web["severity"] == "WARNING"
    assert len(web["events"]) == 2
    assert web["eventsTotal"] == 3
    assert web["eventsOmitted"] == 1
    assert web["events"][0]["lastSeen"] == "2026-01-01T11:59:00+00:00"


def test_json_all_events() -> None:
    data = json.loads(render_json([report()], max_events=0))
    assert data["maxEvents"] is None
    assert data["objects"][0]["eventsOmitted"] == 0
    assert len(data["objects"][0]["events"]) == 3


def test_json_several_namespaces() -> None:
    data = json.loads(render_json([ok_report("a"), report("b")], 3, multi=True))
    assert data["ok"] is False
    assert [n["namespace"] for n in data["namespaces"]] == ["a", "b"]
