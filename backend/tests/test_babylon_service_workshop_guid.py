"""Unit tests for Workshop GUID resolution when the Workshop has no instances yet.

A *scheduled* Babylon Workshop exists as a CRD (labelled ``workshop-id``) long
before it provisions anything: ``status.resourceClaims`` is absent and the
provision/user counts are all zero. Resolution used to skip such a Workshop
silently, which made it indistinguishable from "no Workshop with that GUID" and
surfaced the misleading "Workshop not found ... on any configured cluster".

It is now reported as a ``provisioning`` placeholder carrying an explanatory
note, so the session verdict is ``failed`` / ``not_ready`` (retryable) rather
than ``unresolved``. These tests pin that, and that genuinely missing Workshops
and Workshops that do have ResourceClaims behave as before.

Follows test_workshop_service_terminating.py: ``monkeypatch.setattr`` on
``babylon_client`` in place of a K8s round-trip, tests grouped in classes.
"""

from datetime import UTC, datetime, timedelta

import pytest

from soundcheck.services import babylon_client
from soundcheck.services.babylon_service import (
    BABYLON_GROUP,
    SPL_PLURAL,
    WS_PLURAL,
    resolve_workshop_guids,
)
from soundcheck.services.session_service import (
    _resolved_target,
    _status_for_resolution_entry,
    derive_session_verdict,
)

GUID = "45b396"
CLUSTER = "integration"


def _iso(dt: datetime) -> str:
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


def make_workshop(
    *,
    start: datetime | None,
    resource_claims: dict | None = None,
    use_action_schedule: bool = False,
) -> dict:
    """A Workshop shaped like the scheduled one that triggered this fix."""
    spec: dict = {"displayName": "Showroom collection demo on VM"}
    if start is not None:
        key = "actionSchedule" if use_action_schedule else "lifespan"
        spec[key] = {"start": _iso(start)}
    status: dict = {
        "provisionCount": {"active": 0, "failed": 0, "ordered": 0, "retries": 0},
        "userCount": {"assigned": 0, "available": 0, "total": 0},
        "workshopProvisions": {"tests.showroom-vm.dev-zfqdb": {"uid": "a77bc3b8"}},
    }
    if resource_claims is not None:
        status["resourceClaims"] = resource_claims
    return {
        "metadata": {
            "name": "tests.showroom-vm.dev-zfqdb",
            "namespace": "user-andrjone-redhat-com",
            "labels": {f"{BABYLON_GROUP}/workshop-id": GUID},
        },
        "spec": spec,
        "status": status,
    }


@pytest.fixture
def cluster_items(monkeypatch: pytest.MonkeyPatch) -> dict[str, list[dict]]:
    """Patch the K8s layer; tests fill ``items`` keyed by plural."""
    items: dict[str, list[dict]] = {}
    calls: list[str] = []

    async def fake_list(cluster, group, version, plural, label_selector="", limit=0):
        calls.append(plural)
        return {"items": items.get(plural, [])}

    monkeypatch.setattr(babylon_client, "k8s_list_cluster_wide", fake_list)
    monkeypatch.setattr(babylon_client, "get_configured_clusters", lambda: [CLUSTER])
    items["_calls"] = calls  # type: ignore[assignment]
    return items


class TestScheduledWorkshopResolution:
    async def test_future_start_yields_scheduled_placeholder(self, cluster_items) -> None:
        start = datetime.now(UTC) + timedelta(days=2)
        cluster_items[WS_PLURAL] = [make_workshop(start=start)]

        result = await resolve_workshop_guids([GUID])

        (entry,) = result[GUID]
        assert entry["url"] == ""
        assert entry["provision_status"] == "scheduled"
        assert entry["label"] == f"Workshop found: Showroom collection demo on VM ({GUID})"
        assert "scheduled to start" in entry["resolution_note"]
        assert start.strftime("%Y-%m-%d %H:%M UTC") in entry["resolution_note"]
        assert "resolution_error" not in entry

    async def test_start_falls_back_to_action_schedule(self, cluster_items) -> None:
        """Some Workshops only carry ``actionSchedule.start`` (same fallback as
        the dashboard's ``extract_workshop_item``)."""
        start = datetime.now(UTC) + timedelta(days=1)
        cluster_items[WS_PLURAL] = [make_workshop(start=start, use_action_schedule=True)]

        (entry,) = (await resolve_workshop_guids([GUID]))[GUID]

        assert entry["provision_status"] == "scheduled"

    async def test_past_start_gets_generic_note(self, cluster_items) -> None:
        start = datetime.now(UTC) - timedelta(days=1)
        cluster_items[WS_PLURAL] = [make_workshop(start=start)]

        (entry,) = (await resolve_workshop_guids([GUID]))[GUID]

        assert entry["provision_status"] == "no-instances"
        assert "no provisioned environments yet" in entry["resolution_note"]
        assert "scheduled to start" not in entry["resolution_note"]

    async def test_no_start_gets_generic_note(self, cluster_items) -> None:
        cluster_items[WS_PLURAL] = [make_workshop(start=None)]

        (entry,) = (await resolve_workshop_guids([GUID]))[GUID]

        assert entry["provision_status"] == "no-instances"

    async def test_does_not_fall_through_to_selfpacedlab(self, cluster_items) -> None:
        """A non-empty result from the Workshop search must short-circuit the
        SelfPacedLab fallback, or a placeholder could be doubled by an SPL
        lookup for the same GUID."""
        cluster_items[WS_PLURAL] = [make_workshop(start=datetime.now(UTC) + timedelta(days=1))]

        await resolve_workshop_guids([GUID])

        assert SPL_PLURAL not in cluster_items["_calls"]  # type: ignore[operator]


class TestUnchangedResolution:
    async def test_no_workshop_still_resolves_to_nothing(self, cluster_items) -> None:
        """Genuinely missing Workshops must stay empty so the caller still
        reports "Workshop not found"."""
        result = await resolve_workshop_guids([GUID])

        assert result[GUID] == []

    async def test_workshop_without_namespace_is_still_skipped(self, cluster_items) -> None:
        """A namespace-less object is malformed, not "scheduled"."""
        ws = make_workshop(start=datetime.now(UTC) + timedelta(days=1))
        ws["metadata"]["namespace"] = ""
        cluster_items[WS_PLURAL] = [ws]

        assert (await resolve_workshop_guids([GUID]))[GUID] == []

    async def test_workshop_with_resource_claims_still_resolves_them(
        self, cluster_items, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        cluster_items[WS_PLURAL] = [make_workshop(start=None, resource_claims={"rc-1": {"uid": "u"}})]

        async def fake_get_resource(*args, **kwargs):
            return {"metadata": {"name": "rc-1", "namespace": "user-andrjone-redhat-com"}, "status": {}}

        monkeypatch.setattr(babylon_client, "k8s_get_resource", fake_get_resource)

        (entry,) = (await resolve_workshop_guids([GUID]))[GUID]

        # The ResourceClaim path is untouched: a normal RC placeholder, no note.
        assert entry["rc_name"] == "rc-1"
        assert "resolution_note" not in entry


class TestTargetStatusMapping:
    ENTRY = {
        "url": "",
        "label": f"Workshop found: Showroom collection demo on VM ({GUID})",
        "provision_status": "scheduled",
        "resolution_note": "Workshop 'x' exists and is scheduled to start soon.",
    }

    def test_note_maps_to_provisioning_with_message_unprefixed(self) -> None:
        """Not an error, so it must not get the "resolution failed" prefix
        and must not be an `error` target."""
        status, message, prov = _status_for_resolution_entry(
            self.ENTRY,  # type: ignore[arg-type]
            fallback_label=GUID,
            resolution_error_prefix="Workshop GUID resolution failed: ",
        )

        assert status == "provisioning"
        assert message == self.ENTRY["resolution_note"]
        assert prov == "scheduled"

    def test_resolution_error_still_wins_over_note(self) -> None:
        entry = {**self.ENTRY, "resolution_error": "boom"}

        status, message, _ = _status_for_resolution_entry(
            entry,  # type: ignore[arg-type]
            fallback_label=GUID,
            resolution_error_prefix="Workshop GUID resolution failed: ",
        )

        assert status == "error"
        assert message == "Workshop GUID resolution failed: boom"

    def test_resolved_target_carries_label_guid_and_note(self) -> None:
        target = _resolved_target(
            "sid",
            self.ENTRY,  # type: ignore[arg-type]
            fallback_label=GUID,
            workshop_guid=GUID,
            resolution_error_prefix="Workshop GUID resolution failed: ",
        )

        assert target.status == "provisioning"
        assert target.workshop_guid == GUID
        assert target.label == self.ENTRY["label"]
        assert target.error_message == self.ENTRY["resolution_note"]
        assert target.url == ""

    def test_scheduled_workshop_verdict_is_not_ready(self) -> None:
        """The point of the change: a CI gate treats `not_ready` as retryable,
        whereas the old "not found" error produced a hard `unresolved`."""
        assert derive_session_verdict(["provisioning"]) == ("failed", "not_ready")
