"""Unit tests for session verdict derivation (session_service.derive_session_verdict).

`status` alone is too coarse for machine consumers: "failed" covers genuinely
unhealthy showrooms, unresolvable GUIDs, environments that aren't built yet,
and runs abandoned server-side. `reason` splits those, and a CI gate is
expected to treat them differently -- so these tests pin each cause, not just
the pass/fail outcome.

Follows test_check_service_qa.py: classes per behaviour, and docstrings that
record *why* a result is expected rather than restating the assertion.
derive_session_verdict is pure, so no DB or fixtures are needed.
"""

import itertools

import pytest

from soundcheck.services.session_service import TERMINAL_TARGET_STATUSES, derive_session_verdict


class TestHealthyVerdict:
    def test_all_healthy_is_completed_ok(self) -> None:
        assert derive_session_verdict(["healthy", "healthy", "healthy"]) == ("completed", "ok")

    def test_single_healthy_target(self) -> None:
        assert derive_session_verdict(["healthy"]) == ("completed", "ok")


class TestUnhealthyVerdict:
    @pytest.mark.parametrize("bad", ["unhealthy", "degraded"])
    def test_any_unhealthy_or_degraded_fails(self, bad: str) -> None:
        """A showroom that answered but is not serving correctly is the
        signal a CI gate exists to catch."""
        assert derive_session_verdict(["healthy", bad]) == ("failed", "unhealthy")

    def test_unhealthy_outranks_error(self) -> None:
        """When both appear, report the reachable-but-broken showroom: it's
        the more actionable of the two, and an unresolved target may just be
        a typo'd input."""
        assert derive_session_verdict(["unhealthy", "error"]) == ("failed", "unhealthy")


class TestTimedOutVerdict:
    """The sweep sets `timed_out` after failing targets whose check job was lost."""

    def test_error_target_from_a_lost_job_is_timed_out_not_unresolved(self) -> None:
        """Its `error` means "no verdict was produced", which a CI gate may
        retry; `unresolved` would say the input never resolved."""
        assert derive_session_verdict(["healthy", "error"], timed_out=True) == ("failed", "timed_out")

    def test_a_real_unhealthy_result_still_wins(self) -> None:
        assert derive_session_verdict(["unhealthy", "error"], timed_out=True) == ("failed", "unhealthy")

    def test_not_ready_still_wins(self) -> None:
        assert derive_session_verdict(["provisioning", "error"], timed_out=True) == ("failed", "not_ready")

    def test_default_is_unchanged(self) -> None:
        assert derive_session_verdict(["healthy", "error"]) == ("failed", "unresolved")


class TestUnresolvedVerdict:
    def test_error_target_is_unresolved(self) -> None:
        """`error` covers a GUID that matched nothing and a URL that didn't
        resolve -- neither is evidence a showroom is unhealthy."""
        assert derive_session_verdict(["healthy", "error"]) == ("failed", "unresolved")

    def test_no_targets_at_all_is_unresolved(self) -> None:
        """Resolution produced nothing to check. Distinct from not_ready:
        there is no environment pending, so waiting won't help."""
        assert derive_session_verdict([]) == ("failed", "unresolved")


class TestNotReadyVerdict:
    def test_all_provisioning_is_not_ready(self) -> None:
        """The case this whole field exists for. Nothing was checked, so the
        run proves nothing -- but the old logic reported plain "failed",
        indistinguishable from an outage. A workshop mid-provision would
        have blocked a release."""
        assert derive_session_verdict(["provisioning", "provisioning"]) == ("failed", "not_ready")

    def test_partial_provisioning_is_not_ready(self) -> None:
        """Some targets passed but others aren't built, so the environment
        as a whole can't be certified -- and it isn't broken either."""
        assert derive_session_verdict(["healthy", "provisioning"]) == ("failed", "not_ready")

    def test_not_ready_takes_precedence_over_unhealthy(self) -> None:
        """A half-provisioned environment is reported as incomplete rather
        than broken: the unhealthy target may simply not have finished
        coming up."""
        assert derive_session_verdict(["unhealthy", "provisioning"]) == ("failed", "not_ready")


class TestUrlOnlySessions:
    """URL-only sessions (the Tekton/CI path) can never produce
    `provisioning` -- that status is only set by the GUID/workshop/pool
    resolution path, since URL targets are created directly. So the verdict
    collapses to clean binary semantics, which is what lets a CI client map
    it straight onto an exit code."""

    @pytest.mark.parametrize(
        ("statuses", "expected"),
        [
            (["healthy", "healthy"], ("completed", "ok")),
            (["healthy", "unhealthy"], ("failed", "unhealthy")),
            (["healthy", "degraded"], ("failed", "unhealthy")),
            (["healthy", "error"], ("failed", "unresolved")),
        ],
    )
    def test_binary_outcome(self, statuses: list[str], expected: tuple[str, str]) -> None:
        assert derive_session_verdict(statuses) == expected

    def test_never_not_ready(self) -> None:
        for r in range(1, 4):
            for combo in itertools.product(["healthy", "unhealthy", "degraded", "error"], repeat=r):
                assert derive_session_verdict(list(combo))[1] != "not_ready"


class TestStatusIsUnchanged:
    def test_matches_previous_inline_logic(self) -> None:
        """Adding `reason` must not change any existing pass/fail outcome --
        the UI, group rollups and the stale sweep all key off `status`.

        Replicates the logic this replaced and compares across every
        combination of target statuses up to length 3.
        """

        def previous(statuses: list[str]) -> str:
            checkable = [s for s in statuses if s != "provisioning"]
            has_provisioning = any(s == "provisioning" for s in statuses)
            all_healthy = not has_provisioning and bool(checkable) and all(s == "healthy" for s in checkable)
            return "completed" if all_healthy else "failed"

        pool = ["healthy", "unhealthy", "degraded", "error", "provisioning"]
        for r in range(0, 4):
            for combo in itertools.product(pool, repeat=r):
                statuses = list(combo)
                assert derive_session_verdict(statuses)[0] == previous(statuses), statuses


class TestReasonIsAlwaysSet:
    def test_every_terminal_combination_yields_a_reason(self) -> None:
        """A terminal session must never carry a NULL reason, or clients get
        back the ambiguity this field was added to remove."""
        pool = [*sorted(TERMINAL_TARGET_STATUSES), "provisioning"]
        valid = {"ok", "unhealthy", "unresolved", "not_ready", "timed_out"}
        for r in range(0, 4):
            for combo in itertools.product(pool, repeat=r):
                status, reason = derive_session_verdict(list(combo))
                assert reason in valid, (combo, reason)
                assert (reason == "ok") == (status == "completed"), combo
