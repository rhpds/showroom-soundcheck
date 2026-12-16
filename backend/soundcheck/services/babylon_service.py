"""Babylon GUID resolution service.

Stateless functions that resolve Babylon GUIDs to showroom URLs by querying
Kubernetes API servers.  Searches across all configured clusters for
ResourceClaims, Workshops, ResourcePools, and MultiWorkshops matching the
given GUID or resource name.
"""

import asyncio
import json
import logging
from datetime import UTC, datetime
from typing import Any, TypedDict

from . import babylon_client  # noqa: I001 - relative within services/

logger = logging.getLogger(__name__)

RC_GROUP = "poolboy.gpte.redhat.com"
RC_VERSION = "v1"
RC_PLURAL = "resourceclaims"
RP_PLURAL = "resourcepools"
RH_PLURAL = "resourcehandles"
POOLBOY_NAMESPACE = "poolboy"

BABYLON_GROUP = "babylon.gpte.redhat.com"
BABYLON_VERSION = "v1"
WS_PLURAL = "workshops"
MWS_PLURAL = "multiworkshops"
SPL_PLURAL = "selfpacedlabs"

LAB_UI_URL_KEYS = (
    "showroom_primary_view_url",
    "bookbag_url",
    "lab_ui_url",
    "labUserInterfaceUrl",
)
LAB_UI_URL_ANNOTATION = f"{BABYLON_GROUP}/labUserInterfaceUrl"
LAB_UI_URLS_ANNOTATION = f"{BABYLON_GROUP}/labUserInterfaceUrls"


class ResolvedEntry(TypedDict, total=False):
    """A single resolved showroom URL entry from GUID/Workshop/Pool resolution.

    Required keys are always present; optional keys depend on the source type
    and resolution outcome.
    """

    url: str
    label: str
    rc_name: str
    rc_namespace: str
    rc_guid: str
    handle_name: str
    provision_status: str
    resolved_cluster: str
    resolution_error: str
    # Informational, not a failure: the parent object was found but has nothing
    # to check yet (e.g. a scheduled Workshop). Kept apart from
    # ``resolution_error`` so it never gets the "resolution failed" prefix.
    resolution_note: str


class ResolutionContext:
    """Per-session cache for cluster-wide K8s list results.

    Created once at the start of GUID resolution and discarded when done.
    Avoids repeating the same expensive cluster-wide list calls when
    resolving many GUIDs within a single check session.
    """

    def __init__(self) -> None:
        self._rc_cache: dict[str, dict] = {}
        self._ws_cache: dict[str, dict] = {}
        self._spl_cache: dict[str, dict] = {}

    async def get_rc_list(self, cluster: str) -> dict:
        if cluster not in self._rc_cache:
            self._rc_cache[cluster] = await babylon_client.k8s_list_cluster_wide(
                cluster,
                RC_GROUP,
                RC_VERSION,
                RC_PLURAL,
            )
        return self._rc_cache[cluster]

    async def get_ws_list(self, cluster: str, label_selector: str = "") -> dict:
        key = f"{cluster}|{label_selector}"
        if key not in self._ws_cache:
            self._ws_cache[key] = await babylon_client.k8s_list_cluster_wide(
                cluster,
                BABYLON_GROUP,
                BABYLON_VERSION,
                WS_PLURAL,
                label_selector=label_selector,
            )
        return self._ws_cache[key]

    async def get_spl_list(self, cluster: str, label_selector: str = "") -> dict:
        key = f"{cluster}|{label_selector}"
        if key not in self._spl_cache:
            self._spl_cache[key] = await babylon_client.k8s_list_cluster_wide(
                cluster,
                BABYLON_GROUP,
                BABYLON_VERSION,
                SPL_PLURAL,
                label_selector=label_selector,
            )
        return self._spl_cache[key]


def _extract_showroom_urls(rc_def: dict[str, Any]) -> list[ResolvedEntry]:
    """Extract showroom/lab UI URLs from a ResourceClaim definition.

    Each returned entry includes ``rc_name`` and ``rc_namespace`` so callers
    can build catalog links back to the source ResourceClaim.
    """
    urls: list[ResolvedEntry] = []
    seen: set[str] = set()
    meta = rc_def.get("metadata", {})
    annotations = meta.get("annotations", {})
    rc_name = meta.get("name", "unknown")
    rc_namespace = meta.get("namespace", "")

    base: ResolvedEntry = {"url": "", "label": "", "rc_name": rc_name, "rc_namespace": rc_namespace}

    for resource in rc_def.get("status", {}).get("resources", []):
        state = resource.get("state")
        if not state or state.get("kind") != "AnarchySubject":
            continue

        provision_data = state.get("spec", {}).get("vars", {}).get("provision_data", {})

        for key in LAB_UI_URL_KEYS:
            url = provision_data.get(key)
            if url and url not in seen:
                seen.add(url)
                urls.append({**base, "url": url, "label": f"{rc_name}"})
                break

        users = provision_data.get("users", {})
        if isinstance(users, dict):
            for username, user_data in users.items():
                if not isinstance(user_data, dict):
                    continue
                for key in LAB_UI_URL_KEYS:
                    url = user_data.get(key)
                    if url and url not in seen:
                        seen.add(url)
                        urls.append({**base, "url": url, "label": f"{rc_name}/{username}"})
                        break

    ann_url = annotations.get(LAB_UI_URL_ANNOTATION)
    if ann_url and ann_url not in seen:
        seen.add(ann_url)
        urls.append({**base, "url": ann_url, "label": f"{rc_name} (annotation)"})

    ann_urls_raw = annotations.get(LAB_UI_URLS_ANNOTATION)
    if ann_urls_raw:
        try:
            ann_urls = json.loads(ann_urls_raw)
            if isinstance(ann_urls, dict):
                for username, url in ann_urls.items():
                    if url and url not in seen:
                        seen.add(url)
                        urls.append({**base, "url": url, "label": f"{rc_name}/{username} (annotation)"})
        except (json.JSONDecodeError, TypeError):
            logger.warning("Failed to parse %s annotation on RC %s", LAB_UI_URLS_ANNOTATION, rc_name)

    return urls


def _extract_rc_guid(rc_def: dict[str, Any]) -> str:
    """Extract the provision GUID from a ResourceClaim, or return empty string."""
    for resource in rc_def.get("status", {}).get("resources", []):
        state = resource.get("state")
        if not state:
            continue
        spec_vars = state.get("spec", {}).get("vars", {})
        guid = spec_vars.get("job_vars", {}).get("guid") or spec_vars.get("provision_data", {}).get("guid")
        if guid:
            return guid
    return ""


def _get_rc_provision_status(rc_def: dict[str, Any]) -> str:
    """Derive a human-readable provision status from a ResourceClaim's status fields.

    Poolboy ResourceClaims don't have a single phase string. Instead we inspect
    ``status.resourceHandle``, ``status.ready``, ``status.healthy``,
    ``status.lifespan``, and AnarchySubject ``current_state`` to infer a
    lifecycle stage.
    """
    status = rc_def.get("status", {})

    # Check AnarchySubject current_state for failure indicators
    for resource in status.get("resources", []):
        state = resource.get("state")
        if not state:
            continue
        current_state = state.get("spec", {}).get("vars", {}).get("current_state", "")
        if "failed" in current_state.lower() or "error" in current_state.lower():
            return "provision-failed"

    # Check summary state if present
    summary_state = status.get("summary", {}).get("state", "")
    if "failed" in summary_state.lower() or "error" in summary_state.lower():
        return "provision-failed"

    handle = status.get("resourceHandle")
    if handle and handle.get("detached"):
        return "destroying"

    lifespan = status.get("lifespan", {})
    end_raw = lifespan.get("end")
    if end_raw:
        try:
            end_dt = datetime.fromisoformat(end_raw)
            if end_dt < datetime.now(UTC):
                return "destroying"
        except (ValueError, TypeError):
            pass

    if not handle:
        return "provisioning"

    if status.get("ready") is True:
        return "ready"

    return "provisioning"


def _rc_matches_guid(rc_def: dict[str, Any], guid: str) -> bool:
    """Check if a ResourceClaim matches a GUID."""
    for resource in rc_def.get("status", {}).get("resources", []):
        state = resource.get("state")
        if not state:
            continue
        spec_vars = state.get("spec", {}).get("vars", {})
        job_vars = spec_vars.get("job_vars", {})
        provision_data = spec_vars.get("provision_data", {})

        if job_vars.get("guid") == guid:
            return True
        if provision_data.get("guid") == guid:
            return True

    return False


async def _search_cluster_for_rc_guid(
    cluster: str,
    guid: str,
    ctx: ResolutionContext | None = None,
) -> tuple[list[ResolvedEntry], list[str]]:
    """Search a single cluster for ResourceClaims matching a GUID.

    When a matching RC has no showroom URLs yet (e.g. still provisioning),
    a placeholder entry is returned with ``url=""`` and a ``provision_status``.
    """
    urls: list[ResolvedEntry] = []
    try:
        if ctx:
            result = await ctx.get_rc_list(cluster)
        else:
            result = await babylon_client.k8s_list_cluster_wide(
                cluster,
                RC_GROUP,
                RC_VERSION,
                RC_PLURAL,
            )
        for item in result.get("items", []):
            if _rc_matches_guid(item, guid):
                found = _extract_showroom_urls(item)
                if found:
                    urls.extend(found)
                else:
                    item_meta = item.get("metadata", {})
                    rc_name = item_meta.get("name", "unknown")
                    provision_status = _get_rc_provision_status(item)
                    urls.append(
                        {
                            "url": "",
                            "label": rc_name,
                            "rc_name": rc_name,
                            "rc_namespace": item_meta.get("namespace", ""),
                            "provision_status": provision_status,
                        }
                    )
    except Exception as e:
        msg = f"Cluster '{cluster}' ResourceClaim lookup failed for GUID '{guid}': {e}"
        logger.warning(msg)
        return [], [msg]
    return urls, []


WORKSHOP_ID_LABEL = f"{BABYLON_GROUP}/workshop-id"
SELFPACEDLAB_ID_LABEL = f"{BABYLON_GROUP}/selfpacedlab-id"


def _resolution_error_entry(guid: str, errors: list[str]) -> ResolvedEntry:
    detail = "; ".join(errors)[:500]
    return {
        "url": "",
        "label": guid,
        "resolution_error": detail,
    }


async def _resolve_rc_map(
    cluster: str,
    rc_map: dict[str, Any],
    namespace: str,
) -> tuple[list[ResolvedEntry], list[str]]:
    """Fetch each ResourceClaim named in *rc_map* and extract showroom URLs.

    Shared by Workshop and SelfPacedLab GUID resolution — both expose an
    identically-shaped ``status.resourceClaims`` map of ``{rc_name: {uid}}``.
    """
    urls: list[ResolvedEntry] = []
    errors: list[str] = []

    rc_tasks = [
        babylon_client.k8s_get_resource(
            cluster,
            RC_GROUP,
            RC_VERSION,
            RC_PLURAL,
            namespace,
            rc_name,
        )
        for rc_name in rc_map
    ]
    rc_results = await asyncio.gather(*rc_tasks, return_exceptions=True)

    for rc_name, rc_result in zip(rc_map, rc_results, strict=True):
        if isinstance(rc_result, Exception):
            msg = f"Cluster '{cluster}' failed to fetch RC '{namespace}/{rc_name}': {rc_result}"
            logger.warning(msg)
            errors.append(msg)
            continue
        rc_guid = _extract_rc_guid(rc_result)
        found = _extract_showroom_urls(rc_result)
        if found:
            for entry in found:
                entry["rc_guid"] = rc_guid
            urls.extend(found)
        else:
            provision_status = _get_rc_provision_status(rc_result)
            urls.append(
                {
                    "url": "",
                    "label": rc_name,
                    "rc_name": rc_name,
                    "rc_namespace": namespace,
                    "rc_guid": rc_guid,
                    "provision_status": provision_status,
                }
            )

    return urls, errors


def _parse_iso(value: str) -> datetime | None:
    if not value:
        return None
    try:
        dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except (ValueError, TypeError):
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=UTC)


def _workshop_without_instances_entry(ws: dict[str, Any], guid: str) -> ResolvedEntry:
    """Build a placeholder for a Workshop that exists but has no ResourceClaims.

    A scheduled Workshop has no ``status.resourceClaims`` until its start time,
    so there is nothing to health-check yet. That is "too early", not "not
    found", and is reported as such. The start time is read the way
    ``workshop_service.extract_workshop_item`` does it: ``spec.lifespan.start``,
    falling back to ``spec.actionSchedule.start`` (not imported from there to
    avoid a circular import).
    """
    meta = ws.get("metadata", {})
    spec = ws.get("spec", {})
    ws_name = meta.get("name", "unknown")
    display = spec.get("displayName") or ws_name

    start_raw = spec.get("lifespan", {}).get("start") or spec.get("actionSchedule", {}).get("start") or ""
    start_dt = _parse_iso(start_raw)

    if start_dt and start_dt > datetime.now(UTC):
        provision_status = "scheduled"
        note = (
            f"Workshop '{ws_name}' exists and is scheduled to start "
            f"{start_dt.astimezone(UTC).strftime('%Y-%m-%d %H:%M UTC')}. "
            "No environments have been provisioned yet, so there is nothing to check."
        )
    else:
        provision_status = "no-instances"
        note = f"Workshop '{ws_name}' exists but has no provisioned environments yet."

    return {
        "url": "",
        "label": f"Workshop found: {display} ({guid})",
        "provision_status": provision_status,
        "resolution_note": note,
    }


async def _search_workshops_for_guid(
    cluster: str,
    guid: str,
    ctx: ResolutionContext | None = None,
) -> tuple[list[ResolvedEntry], list[str]]:
    """Search a cluster for Workshops whose workshop-id label matches the GUID.

    When a Workshop is found, fetches each ResourceClaim listed in
    ``status.resourceClaims`` and extracts showroom URLs from them.
    """
    urls: list[ResolvedEntry] = []
    errors: list[str] = []
    try:
        if ctx:
            result = await ctx.get_ws_list(
                cluster,
                label_selector=f"{WORKSHOP_ID_LABEL}={guid}",
            )
        else:
            result = await babylon_client.k8s_list_cluster_wide(
                cluster,
                BABYLON_GROUP,
                BABYLON_VERSION,
                WS_PLURAL,
                label_selector=f"{WORKSHOP_ID_LABEL}={guid}",
            )
        workshops = result.get("items", [])
        if not workshops:
            return [], []

        for ws in workshops:
            ws_name = ws.get("metadata", {}).get("name", "unknown")
            ws_ns = ws.get("metadata", {}).get("namespace", "")
            rc_map = ws.get("status", {}).get("resourceClaims", {})
            if not ws_ns:
                continue
            if not rc_map:
                urls.append(_workshop_without_instances_entry(ws, guid))
                continue

            logger.info(
                "Workshop '%s/%s' matched GUID '%s' with %d ResourceClaim(s)",
                ws_ns,
                ws_name,
                guid,
                len(rc_map),
            )
            rc_urls, rc_errors = await _resolve_rc_map(cluster, rc_map, ws_ns)
            urls.extend(rc_urls)
            errors.extend(rc_errors)

    except Exception as e:
        msg = f"Cluster '{cluster}' Workshop lookup failed for GUID '{guid}': {e}"
        logger.warning(msg)
        return [], [msg]
    if urls:
        return urls, []
    return [], errors


async def _search_cluster_for_selfpacedlab_guid(
    cluster: str,
    guid: str,
    ctx: ResolutionContext | None = None,
) -> tuple[list[ResolvedEntry], list[str]]:
    """Search a cluster for SelfPacedLabs whose selfpacedlab-id label matches the GUID.

    SelfPacedLab's ``status.resourceClaims`` map is identically shaped to a
    Workshop's (``{rc_name: {uid}}``), so resolution reuses :func:`_resolve_rc_map`.
    Because SelfPacedLab works like a ResourcePool (a replenished pool of
    pre-provisioned candidates, see :func:`extract_selfpacedlab_metadata`),
    this map may list several ResourceClaims that aren't ready/assigned yet
    alongside the one that is — ``_resolve_rc_map`` already tolerates that by
    returning a placeholder (no URL, ``provision_status`` only) for any
    candidate with nothing extractable yet. A point-in-time check may catch
    none of them ready; rerunning (a fresh session) picks up whichever
    candidate has become available since.
    """
    urls: list[ResolvedEntry] = []
    errors: list[str] = []
    try:
        if ctx:
            result = await ctx.get_spl_list(
                cluster,
                label_selector=f"{SELFPACEDLAB_ID_LABEL}={guid}",
            )
        else:
            result = await babylon_client.k8s_list_cluster_wide(
                cluster,
                BABYLON_GROUP,
                BABYLON_VERSION,
                SPL_PLURAL,
                label_selector=f"{SELFPACEDLAB_ID_LABEL}={guid}",
            )
        selfpacedlabs = result.get("items", [])
        if not selfpacedlabs:
            return [], []

        for spl in selfpacedlabs:
            spl_name = spl.get("metadata", {}).get("name", "unknown")
            spl_ns = spl.get("metadata", {}).get("namespace", "")
            rc_map = spl.get("status", {}).get("resourceClaims", {})
            if not rc_map or not spl_ns:
                continue

            logger.info(
                "SelfPacedLab '%s/%s' matched GUID '%s' with %d ResourceClaim(s)",
                spl_ns,
                spl_name,
                guid,
                len(rc_map),
            )
            rc_urls, rc_errors = await _resolve_rc_map(cluster, rc_map, spl_ns)
            urls.extend(rc_urls)
            errors.extend(rc_errors)

    except Exception as e:
        msg = f"Cluster '{cluster}' SelfPacedLab lookup failed for GUID '{guid}': {e}"
        logger.warning(msg)
        return [], [msg]
    if urls:
        return urls, []
    return [], errors


async def _search_cluster_for_workshop_guid(
    cluster: str,
    guid: str,
    ctx: ResolutionContext | None = None,
) -> tuple[list[ResolvedEntry], list[str]]:
    """Search a cluster for a Workshop matching the GUID, falling back to a
    SelfPacedLab (selfpacedlab-id label) if no Workshop matches.
    """
    ws_urls, ws_errors = await _search_workshops_for_guid(cluster, guid, ctx)
    if ws_urls:
        return ws_urls, []
    spl_urls, spl_errors = await _search_cluster_for_selfpacedlab_guid(cluster, guid, ctx)
    if spl_urls:
        return spl_urls, []
    return [], ws_errors + spl_errors


async def _search_cluster_for_guid(
    cluster: str,
    guid: str,
    ctx: ResolutionContext | None = None,
) -> tuple[list[ResolvedEntry], list[str]]:
    """Search a single cluster for a GUID, trying ResourceClaims first, then Workshops."""
    rc_urls, rc_errors = await _search_cluster_for_rc_guid(cluster, guid, ctx)
    if rc_urls:
        return rc_urls, []
    ws_urls, ws_errors = await _search_cluster_for_workshop_guid(cluster, guid, ctx)
    if ws_urls:
        return ws_urls, []
    return [], rc_errors + ws_errors


async def _resolve_guid(
    guid: str,
    cluster: str = "",
    ctx: ResolutionContext | None = None,
) -> list[ResolvedEntry]:
    """Resolve a GUID to showroom URLs by searching configured clusters.

    When *cluster* is specified, only that cluster is searched.  Otherwise all
    configured clusters are tried sequentially until a match is found.

    Each returned entry includes ``resolved_cluster`` indicating which cluster
    produced the match.
    """
    if cluster:
        urls, errors = await _search_cluster_for_guid(cluster, guid, ctx)
        if urls:
            for u in urls:
                u.setdefault("resolved_cluster", cluster)
            return urls
        if errors:
            return [_resolution_error_entry(guid, errors)]
        return []

    clusters = babylon_client.get_configured_clusters()
    if not clusters:
        logger.warning("No Babylon clusters configured for GUID resolution")
        return []

    all_errors: list[str] = []
    for c in clusters:
        urls, errors = await _search_cluster_for_guid(c, guid, ctx)
        if urls:
            for u in urls:
                u.setdefault("resolved_cluster", c)
            return urls
        all_errors.extend(errors)

    if all_errors:
        return [_resolution_error_entry(guid, all_errors)]
    return []


async def resolve_guids(
    guids: list[str],
    cluster: str = "",
    ctx: ResolutionContext | None = None,
) -> dict[str, list[ResolvedEntry]]:
    """Resolve multiple GUIDs concurrently. Returns {guid: [{url, label}, ...]}."""
    if ctx is None:
        ctx = ResolutionContext()
    resolved = await asyncio.gather(*[_resolve_guid(g, cluster=cluster, ctx=ctx) for g in guids])
    return dict(zip(guids, resolved, strict=True))


async def _resolve_workshop_guid(
    guid: str,
    cluster: str = "",
    ctx: ResolutionContext | None = None,
) -> list[ResolvedEntry]:
    """Resolve a Workshop GUID (workshop-id label) to showroom URLs.

    Searches only for Workshop CRs — skips the ResourceClaim scan.
    Each returned entry includes ``resolved_cluster``.
    """
    if cluster:
        urls, errors = await _search_cluster_for_workshop_guid(cluster, guid, ctx)
        if urls:
            for u in urls:
                u.setdefault("resolved_cluster", cluster)
            return urls
        if errors:
            return [_resolution_error_entry(guid, errors)]
        return []

    clusters = babylon_client.get_configured_clusters()
    if not clusters:
        logger.warning("No Babylon clusters configured for Workshop GUID resolution")
        return []

    all_errors: list[str] = []
    for c in clusters:
        urls, errors = await _search_cluster_for_workshop_guid(c, guid, ctx)
        if urls:
            for u in urls:
                u.setdefault("resolved_cluster", c)
            return urls
        all_errors.extend(errors)

    if all_errors:
        return [_resolution_error_entry(guid, all_errors)]
    return []


async def resolve_workshop_guids(
    guids: list[str],
    cluster: str = "",
    ctx: ResolutionContext | None = None,
) -> dict[str, list[ResolvedEntry]]:
    """Resolve multiple Workshop GUIDs concurrently. Returns {guid: [{url, label}, ...]}."""
    if ctx is None:
        ctx = ResolutionContext()
    resolved = await asyncio.gather(
        *[_resolve_workshop_guid(g, cluster=cluster, ctx=ctx) for g in guids],
    )
    return dict(zip(guids, resolved, strict=True))


# ---------------------------------------------------------------------------
# ResourcePool / ResourceHandle resolution
# ---------------------------------------------------------------------------


def _extract_showroom_urls_from_handle(rh_def: dict[str, Any]) -> ResolvedEntry:
    """Extract a showroom URL entry from a ResourceHandle's provision_data.

    Returns a single dict with ``url``, ``label``, and handle metadata.
    Unlike ResourceClaims (where URLs live inside AnarchySubject state),
    ResourceHandle provision_data is at ``status.summary.provision_data``.
    """
    meta = rh_def.get("metadata", {})
    status = rh_def.get("status", {})
    handle_name = meta.get("name", "unknown")
    provision_data = status.get("summary", {}).get("provision_data", {})

    url = ""
    for key in LAB_UI_URL_KEYS:
        candidate = provision_data.get(key)
        if candidate:
            url = candidate
            break

    healthy = status.get("healthy")
    ready = status.get("ready")

    if healthy is False:
        provision_status = "unhealthy"
    elif ready is True:
        provision_status = "ready"
    elif ready is False:
        provision_status = "provisioning"
    else:
        provision_status = None

    entry: ResolvedEntry = {
        "url": url,
        "label": handle_name,
        "handle_name": handle_name,
    }
    if provision_status:
        entry["provision_status"] = provision_status
    return entry


async def resolve_resource_pool(
    pool_name: str,
    cluster: str = "",
) -> tuple[list[ResolvedEntry], list[str], str | None]:
    """Resolve a ResourcePool name to showroom URLs via its ResourceHandles.

    Fetches the ResourcePool from the ``poolboy`` namespace, reads
    ``status.resourceHandles`` for handle names, then fetches each
    ResourceHandle concurrently and extracts showroom URLs.

    Returns ``(url_entries, errors, resolved_cluster)``.
    """
    clusters = [cluster] if cluster else babylon_client.get_configured_clusters()
    if not clusters:
        return [], ["No Babylon clusters configured for ResourcePool resolution"], None

    for c in clusters:
        try:
            pool_def = await babylon_client.k8s_get_resource(
                c,
                RC_GROUP,
                RC_VERSION,
                RP_PLURAL,
                POOLBOY_NAMESPACE,
                pool_name,
            )
        except Exception as e:
            logger.debug("ResourcePool '%s' not found on cluster '%s': %s", pool_name, c, e)
            continue

        handle_entries = pool_def.get("status", {}).get("resourceHandles") or []
        if not handle_entries:
            return [], [], c

        handle_names = [h["name"] for h in handle_entries if h.get("name")]
        logger.info(
            "ResourcePool '%s' on cluster '%s' has %d handle(s)",
            pool_name,
            c,
            len(handle_names),
        )

        tasks = [
            babylon_client.k8s_get_resource(
                c,
                RC_GROUP,
                RC_VERSION,
                RH_PLURAL,
                POOLBOY_NAMESPACE,
                name,
            )
            for name in handle_names
        ]
        results = await asyncio.gather(*tasks, return_exceptions=True)

        url_entries: list[ResolvedEntry] = []
        errors: list[str] = []
        for name, result in zip(handle_names, results, strict=True):
            if isinstance(result, Exception):
                msg = f"Failed to fetch ResourceHandle '{name}': {result}"
                logger.warning(msg)
                errors.append(msg)
                continue
            entry = _extract_showroom_urls_from_handle(result)
            entry["resolved_cluster"] = c
            url_entries.append(entry)

        return url_entries, errors, c

    return [], [f"ResourcePool '{pool_name}' not found on any configured cluster"], None


def extract_resource_pool_metadata(rp_def: dict[str, Any]) -> dict[str, Any]:
    """Extract display-worthy metadata from a ResourcePool CRD."""
    meta = rp_def.get("metadata", {})
    spec = rp_def.get("spec", {})
    status = rp_def.get("status", {})
    labels = meta.get("labels", {})
    lifespan = spec.get("lifespan", {})
    handle_count = status.get("resourceHandleCount", {})

    catalog_label = ""
    for label_key in labels:
        if label_key.startswith("catalog-item.demo.redhat.com/"):
            catalog_label = label_key.removeprefix("catalog-item.demo.redhat.com/")
            break

    result: dict[str, Any] = {
        "kind": "ResourcePool",
        "name": meta.get("name", ""),
        "namespace": meta.get("namespace", ""),
        "uid": meta.get("uid", ""),
        "created_at": meta.get("creationTimestamp", ""),
        "catalog_item": catalog_label,
        "min_available": spec.get("minAvailable", 0),
        "max_unready": spec.get("maxUnready", 0),
        "handles_available": handle_count.get("available", 0),
        "handles_ready": handle_count.get("ready", 0),
        "handles_total": len(status.get("resourceHandles") or []),
        "lifespan_default": lifespan.get("default", ""),
        "lifespan_maximum": lifespan.get("maximum", ""),
        "lifespan_unclaimed": lifespan.get("unclaimed", ""),
    }
    return {k: v for k, v in result.items() if v != "" and v != 0 and v is not False}


async def lookup_resource_pool(
    pool_name: str,
    cluster: str = "",
) -> tuple[dict[str, Any] | None, str]:
    """Fetch a ResourcePool by name from the poolboy namespace.

    Returns ``(pool_def, resolved_cluster)``.
    """
    clusters = [cluster] if cluster else babylon_client.get_configured_clusters()
    for c in clusters:
        try:
            pool_def = await babylon_client.k8s_get_resource(
                c,
                RC_GROUP,
                RC_VERSION,
                RP_PLURAL,
                POOLBOY_NAMESPACE,
                pool_name,
            )
            return pool_def, c
        except Exception as e:
            logger.debug("ResourcePool '%s' not on cluster '%s': %s", pool_name, c, e)
    return None, ""


# ---------------------------------------------------------------------------
# Resource metadata extraction (for session detail display)
# ---------------------------------------------------------------------------


def extract_workshop_metadata(ws_def: dict[str, Any]) -> dict[str, Any]:
    """Extract display-worthy metadata from a Workshop CRD."""
    meta = ws_def.get("metadata", {})
    spec = ws_def.get("spec", {})
    status = ws_def.get("status", {})
    annotations = meta.get("annotations", {})
    labels = meta.get("labels", {})

    provision_count = status.get("provisionCount", {})
    user_count = status.get("userCount", {})
    lifespan = spec.get("lifespan", {})

    result: dict[str, Any] = {
        "kind": "Workshop",
        "name": meta.get("name", ""),
        "namespace": meta.get("namespace", ""),
        "uid": meta.get("uid", ""),
        "display_name": spec.get("displayName", ""),
        "created_at": meta.get("creationTimestamp", ""),
        "workshop_id": labels.get(f"{BABYLON_GROUP}/workshop-id", ""),
        "workshop_url": status.get("workshopURL", ""),
        "catalog_item": labels.get(f"{BABYLON_GROUP}/catalogItemName", ""),
        "purpose": annotations.get("demo.redhat.com/purpose", ""),
        "requester": annotations.get("demo.redhat.com/requester", ""),
        "ordered_by": annotations.get("demo.redhat.com/orderedBy", ""),
        "lifespan_start": lifespan.get("start", ""),
        "lifespan_end": lifespan.get("end", ""),
        "provision_active": provision_count.get("active", 0),
        "provision_ordered": provision_count.get("ordered", 0),
        "provision_failed": provision_count.get("failed", 0),
        "users_assigned": user_count.get("assigned", 0),
        "users_available": user_count.get("available", 0),
        "users_total": user_count.get("total", 0),
        "open_registration": spec.get("openRegistration", False),
        "multiuser_services": spec.get("multiuserServices", False),
    }
    return {k: v for k, v in result.items() if v != "" and v != 0 and v is not False}


def extract_resource_claim_metadata(rc_def: dict[str, Any]) -> dict[str, Any]:
    """Extract display-worthy metadata from a ResourceClaim CRD."""
    meta = rc_def.get("metadata", {})
    status = rc_def.get("status", {})
    annotations = meta.get("annotations", {})
    labels = meta.get("labels", {})
    summary = status.get("summary", {})
    lifespan = status.get("lifespan", {})

    result: dict[str, Any] = {
        "kind": "ResourceClaim",
        "name": meta.get("name", ""),
        "namespace": meta.get("namespace", ""),
        "uid": meta.get("uid", ""),
        "display_name": annotations.get(f"{BABYLON_GROUP}/catalogItemDisplayName", ""),
        "created_at": meta.get("creationTimestamp", ""),
        "catalog_item": labels.get(f"{BABYLON_GROUP}/catalogItemName", ""),
        "workshop_name": labels.get(f"{BABYLON_GROUP}/workshop", ""),
        "workshop_id": labels.get(f"{BABYLON_GROUP}/workshop-id", ""),
        "purpose": annotations.get("demo.redhat.com/purpose", ""),
        "requester": annotations.get("demo.redhat.com/requester", ""),
        "ordered_by": annotations.get("demo.redhat.com/orderedBy", ""),
        "state": summary.get("state", ""),
        "healthy": status.get("healthy"),
        "ready": status.get("ready"),
        "lifespan_start": lifespan.get("start", ""),
        "lifespan_end": lifespan.get("end", ""),
        "provision_guid": _extract_rc_guid(rc_def),
    }
    return {k: v for k, v in result.items() if v != "" and v != 0 and v is not None}


def extract_selfpacedlab_metadata(spl_def: dict[str, Any]) -> dict[str, Any]:
    """Extract display-worthy metadata from a SelfPacedLab CRD.

    Mirrors :func:`extract_workshop_metadata`, but SelfPacedLab has no
    ``provisionCount``/``userCount`` — it works like a ResourcePool instead,
    keeping a minimum number of candidate ResourceClaims pre-provisioned and
    topping them back up whenever the available count drops below that
    minimum, reported via ``status.poolCount`` (assigned/provisioning/ready).
    """
    meta = spl_def.get("metadata", {})
    spec = spl_def.get("spec", {})
    status = spl_def.get("status", {})
    annotations = meta.get("annotations", {})
    labels = meta.get("labels", {})

    pool_count = status.get("poolCount", {})
    lifespan = spec.get("lifespan", {})

    result: dict[str, Any] = {
        "kind": "SelfPacedLab",
        "name": meta.get("name", ""),
        "namespace": meta.get("namespace", ""),
        "uid": meta.get("uid", ""),
        "display_name": spec.get("displayName", ""),
        "created_at": meta.get("creationTimestamp", ""),
        "workshop_id": labels.get(SELFPACEDLAB_ID_LABEL, ""),
        "workshop_url": status.get("selfPacedLabURL", ""),
        "catalog_item": labels.get(f"{BABYLON_GROUP}/catalogItemName", ""),
        "purpose": annotations.get("demo.redhat.com/purpose", ""),
        "requester": annotations.get("demo.redhat.com/requester", ""),
        "ordered_by": annotations.get("demo.redhat.com/orderedBy", ""),
        "lifespan_start": lifespan.get("start", ""),
        "lifespan_end": lifespan.get("end", ""),
        "pool_assigned": pool_count.get("assigned", 0),
        "pool_provisioning": pool_count.get("provisioning", 0),
        "pool_ready": pool_count.get("ready", 0),
        "open_registration": spec.get("openRegistration", False),
    }
    return {k: v for k, v in result.items() if v != "" and v != 0 and v is not False}


def extract_workshop_or_selfpacedlab_metadata(resource_def: dict[str, Any]) -> dict[str, Any]:
    """Dispatch to the right metadata extractor for a resource returned by
    :func:`lookup_workshop_by_guid`.

    That lookup transparently falls back from Workshop to SelfPacedLab, so
    callers need a kind-agnostic way to extract metadata. SelfPacedLab is
    distinguished by its pool-based ``status.poolCount`` (Workshops never
    have this field).
    """
    if "poolCount" in resource_def.get("status", {}):
        return extract_selfpacedlab_metadata(resource_def)
    return extract_workshop_metadata(resource_def)


async def lookup_workshop_by_guid(
    guid: str,
    cluster: str = "",
    ctx: ResolutionContext | None = None,
) -> tuple[dict[str, Any] | None, str]:
    """Find the Workshop CRD matching a workshop-id label, falling back to a
    SelfPacedLab (selfpacedlab-id label) if no Workshop matches.

    Returns ``(resource_def, resolved_cluster)`` — the cluster name that
    actually contained the match (useful when *cluster* is empty / auto).
    Use :func:`extract_workshop_or_selfpacedlab_metadata` to extract display
    metadata from the result, since it may be either kind.
    """
    clusters = [cluster] if cluster else babylon_client.get_configured_clusters()
    for c in clusters:
        try:
            if ctx:
                result = await ctx.get_ws_list(c, label_selector=f"{WORKSHOP_ID_LABEL}={guid}")
            else:
                result = await babylon_client.k8s_list_cluster_wide(
                    c,
                    BABYLON_GROUP,
                    BABYLON_VERSION,
                    WS_PLURAL,
                    label_selector=f"{WORKSHOP_ID_LABEL}={guid}",
                )
            items = result.get("items", [])
            if items:
                return items[0], c
        except Exception as e:
            logger.warning("Failed to look up Workshop GUID '%s' on cluster '%s': %s", guid, c, e)
    return await lookup_selfpacedlab_by_guid(guid, cluster=cluster, ctx=ctx)


async def lookup_selfpacedlab_by_guid(
    guid: str,
    cluster: str = "",
    ctx: ResolutionContext | None = None,
) -> tuple[dict[str, Any] | None, str]:
    """Find the SelfPacedLab CRD matching a selfpacedlab-id label.

    Returns ``(selfpacedlab_def, resolved_cluster)`` — the cluster name that
    actually contained the match (useful when *cluster* is empty / auto).
    """
    clusters = [cluster] if cluster else babylon_client.get_configured_clusters()
    for c in clusters:
        try:
            if ctx:
                result = await ctx.get_spl_list(c, label_selector=f"{SELFPACEDLAB_ID_LABEL}={guid}")
            else:
                result = await babylon_client.k8s_list_cluster_wide(
                    c,
                    BABYLON_GROUP,
                    BABYLON_VERSION,
                    SPL_PLURAL,
                    label_selector=f"{SELFPACEDLAB_ID_LABEL}={guid}",
                )
            items = result.get("items", [])
            if items:
                return items[0], c
        except Exception as e:
            logger.warning("Failed to look up SelfPacedLab GUID '%s' on cluster '%s': %s", guid, c, e)
    return None, ""


async def lookup_rc_by_guid(
    guid: str,
    cluster: str = "",
    ctx: ResolutionContext | None = None,
) -> tuple[dict[str, Any] | None, str]:
    """Find the ResourceClaim matching a provision GUID.

    Returns ``(rc_def, resolved_cluster)`` — the cluster name that
    actually contained the match (useful when *cluster* is empty / auto).
    """
    clusters = [cluster] if cluster else babylon_client.get_configured_clusters()
    for c in clusters:
        try:
            if ctx:
                result = await ctx.get_rc_list(c)
            else:
                result = await babylon_client.k8s_list_cluster_wide(
                    c,
                    RC_GROUP,
                    RC_VERSION,
                    RC_PLURAL,
                )
            for item in result.get("items", []):
                if _rc_matches_guid(item, guid):
                    return item, c
        except Exception as e:
            logger.warning("Failed to look up RC GUID '%s' on cluster '%s': %s", guid, c, e)
    return None, ""
