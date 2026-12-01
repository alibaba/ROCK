"""
Unit tests for SandboxStateMachine.

Covers:
- State transitions (valid and invalid)
- State.active properties for querying state
- State restoration via from_state_value()
- Async action callbacks: on_stop
"""

import pickle
from unittest.mock import AsyncMock, patch

import pytest
from statemachine.exceptions import TransitionNotAllowed

from rock.actions.sandbox.response import State
from rock.common.constants import StopReason
from rock.config import AutoTransitionConfig
from rock.sandbox.operator.snapd import (
    OperatorLifecycleError,
    OperatorResultCode,
    OperatorSandboxResult,
    SnapdOperator,
    sandbox_info_from_result,
)
from rock.sandbox.sandbox_statemachine import SandboxLifecycleHelper, SandboxStateMachine


class TestLifecyclePolicyResolution:
    def test_missing_metadata_field_falls_back_to_spec(self):
        info = {"spec": {"auto_archive_seconds": 600, "auto_delete_seconds": 1200}}

        assert SandboxLifecycleHelper.resolve_auto_archive_seconds(info) == 600
        assert SandboxLifecycleHelper.resolve_auto_delete_seconds(info) == 1200

    def test_explicit_none_disables_spec_policy(self):
        info = {
            "auto_archive_seconds": None,
            "auto_delete_seconds": None,
            "spec": {"auto_archive_seconds": 600, "auto_delete_seconds": 1200},
        }

        assert SandboxLifecycleHelper.resolve_auto_archive_seconds(info) is None
        assert SandboxLifecycleHelper.resolve_auto_delete_seconds(info) is None


# ---------------------------------------------------------------------------
# Transitions
# ---------------------------------------------------------------------------


class TestTransitions:
    @pytest.mark.asyncio
    async def test_initial_state_is_pending(self):
        sm = SandboxStateMachine()
        await sm.activate_initial_state()
        assert sm.pending.is_active
        assert not sm.running.is_active
        assert not sm.stopped.is_active

    @pytest.mark.asyncio
    async def test_alive_goes_to_running(self):
        sm = SandboxStateMachine()
        await sm.activate_initial_state()
        await sm.send("alive", sandbox_id="sb", meta_store=AsyncMock(), sandbox_info={})
        assert sm.running.is_active

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("completed_at", "corrects_start_time"),
        [
            ("2026-11-25T11:59:59+10:00", True),
            ("2026-11-25T12:00:00+10:00", False),
            ("2026-11-25T01:00:01-01:00", False),
        ],
        ids=["earlier", "equal", "later"],
    )
    async def test_alive_corrects_start_time_for_early_docker_completion(self, completed_at, corrects_start_time):
        create_time = "2026-11-25T10:00:00+08:00"
        now = "2026-11-25T10:01:00+08:00"
        meta_store = AsyncMock()
        sm = await SandboxStateMachine.from_state_value(State.PENDING, sandbox_info={"create_time": create_time})

        with (
            patch("rock.sandbox.sandbox_statemachine.get_iso8601_timestamp", return_value=now),
            patch("rock.sandbox.sandbox_statemachine.logger.error") as log_error,
        ):
            await sm.send(
                "alive",
                sandbox_id="sb",
                meta_store=meta_store,
                sandbox_info={"phases": {"docker_run": {"completed_at": completed_at}}},
            )

        updated = meta_store.update.await_args.args[1]
        assert "create_time" not in updated
        assert updated["start_time"] == (now if corrects_start_time else completed_at)
        if corrects_start_time:
            log_error.assert_called_once()
            assert log_error.call_args.args[1:] == ("sb", completed_at, create_time)
        else:
            log_error.assert_not_called()

    @pytest.mark.asyncio
    async def test_alive_preserves_effective_auto_transition_policy(self):
        meta_store = AsyncMock()
        sm = await SandboxStateMachine.from_state_value(
            State.PENDING,
            sandbox_info={"auto_delete_seconds": 3600, "spec": {"auto_delete_seconds": 7200}},
        )

        await sm.send("alive", sandbox_id="sb", meta_store=meta_store, sandbox_info={})

        updated = meta_store.update.await_args.args[1]
        assert updated["auto_delete_seconds"] == 3600

    @pytest.mark.asyncio
    async def test_stop_from_pending(self):
        sm = SandboxStateMachine()
        await sm.activate_initial_state()
        await sm.send("stop", sandbox_id="sb", operator=AsyncMock(), meta_store=AsyncMock())
        assert sm.stopped.is_active

    @pytest.mark.asyncio
    async def test_stop_from_running(self):
        sm = SandboxStateMachine()
        await sm.activate_initial_state()
        await sm.send("alive", sandbox_id="sb", meta_store=AsyncMock(), sandbox_info={})
        await sm.send("stop", sandbox_id="sb", operator=AsyncMock(), meta_store=AsyncMock())
        assert sm.stopped.is_active

    @pytest.mark.asyncio
    async def test_stop_noop_from_stopped(self):
        sm = SandboxStateMachine()
        await sm.activate_initial_state()
        await sm.send("stop", sandbox_id="sb", operator=AsyncMock(), meta_store=AsyncMock())
        await sm.send("stop_noop", sandbox_id="sb")
        assert sm.stopped.is_active

    @pytest.mark.asyncio
    async def test_full_lifecycle(self):
        sm = SandboxStateMachine()
        await sm.activate_initial_state()
        assert sm.pending.is_active
        await sm.send("alive", sandbox_id="sb", meta_store=AsyncMock(), sandbox_info={})
        assert sm.running.is_active
        await sm.send("stop", sandbox_id="sb", operator=AsyncMock(), meta_store=AsyncMock())
        assert sm.stopped.is_active

    @pytest.mark.asyncio
    async def test_multiple_instances_are_independent(self):
        sm1, sm2 = SandboxStateMachine(), SandboxStateMachine()
        await sm1.activate_initial_state()
        await sm2.activate_initial_state()
        await sm1.send("alive", sandbox_id="sb", meta_store=AsyncMock(), sandbox_info={})
        assert sm1.running.is_active
        assert sm2.pending.is_active


# ---------------------------------------------------------------------------
# State query helpers
# ---------------------------------------------------------------------------


class TestStateHelpers:
    @pytest.mark.asyncio
    async def test_state_active_properties_track_state(self):
        sm = SandboxStateMachine()
        await sm.activate_initial_state()
        assert sm.pending.is_active and not sm.running.is_active

        await sm.send("alive", sandbox_id="sb", meta_store=AsyncMock(), sandbox_info={})
        assert sm.running.is_active

        await sm.send("stop", sandbox_id="sb", operator=AsyncMock(), meta_store=AsyncMock())
        assert sm.stopped.is_active

    @pytest.mark.asyncio
    async def test_repr(self):
        sm = SandboxStateMachine()
        await sm.activate_initial_state()
        assert "pending" in repr(sm)
        await sm.send("alive", sandbox_id="sb", meta_store=AsyncMock(), sandbox_info={})
        assert "running" in repr(sm)


# ---------------------------------------------------------------------------
# State restoration
# ---------------------------------------------------------------------------


class TestFromStateValue:
    @pytest.mark.asyncio
    async def test_none_starts_in_pending(self):
        sm = await SandboxStateMachine.from_state_value(None, sandbox_info={})
        assert sm.pending.is_active

    @pytest.mark.asyncio
    async def test_restores_pending(self):
        sm = await SandboxStateMachine.from_state_value(State.PENDING, sandbox_info={})
        assert sm.pending.is_active

    @pytest.mark.asyncio
    async def test_restores_running(self):
        sm = await SandboxStateMachine.from_state_value(State.RUNNING, sandbox_info={})
        assert sm.running.is_active

    @pytest.mark.asyncio
    async def test_restores_stopped(self):
        sm = await SandboxStateMachine.from_state_value(State.STOPPED, sandbox_info={})
        assert sm.stopped.is_active

    @pytest.mark.asyncio
    async def test_unknown_value_defaults_to_pending(self):
        sm = await SandboxStateMachine.from_state_value("bogus", sandbox_info={})
        assert sm.pending.is_active


# ---------------------------------------------------------------------------
# on_stop callback
# ---------------------------------------------------------------------------


class TestOnStop:
    @pytest.fixture
    def mock_operator(self):
        return AsyncMock()

    @pytest.fixture
    def mock_meta_store(self):
        store = AsyncMock()
        store.get = AsyncMock(return_value={"state": State.RUNNING})
        return store

    @pytest.mark.parametrize("code", [OperatorResultCode.FAILED, OperatorResultCode.RESULT_UNKNOWN])
    def test_actor_lifecycle_error_preserves_observation_after_pickle(self, code):
        result = OperatorSandboxResult(
            sandbox_id="sb-1",
            code=code,
            state="FAILED" if code is OperatorResultCode.FAILED else "RUNNING",

            last_error="stop outcome is not confirmed",
        )
        error = OperatorLifecycleError(sandbox_info_from_result(result))

        restored = pickle.loads(pickle.dumps(error))

        assert type(restored) is OperatorLifecycleError
        assert str(restored) == str(error)
        assert restored.sandbox_info == error.sandbox_info
        assert restored.sandbox_info.operator_observation == result

    @pytest.mark.asyncio
    async def test_stops_operator_and_archives(self, mock_operator, mock_meta_store):
        sm = await SandboxStateMachine.from_state_value(State.RUNNING, sandbox_info={})
        await sm.send("stop", sandbox_id="sb-1", operator=mock_operator, meta_store=mock_meta_store)
        mock_operator.stop.assert_awaited_once_with("sb-1", reason=StopReason.MANUAL)
        mock_meta_store.archive.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_propagates_reason_to_operator(self, mock_operator, mock_meta_store):
        sm = await SandboxStateMachine.from_state_value(State.RUNNING, sandbox_info={})
        await sm.send(
            "stop",
            sandbox_id="sb-1",
            operator=mock_operator,
            meta_store=mock_meta_store,
            reason=StopReason.EXPIRED,
        )
        mock_operator.stop.assert_awaited_once_with("sb-1", reason=StopReason.EXPIRED)

    @pytest.mark.asyncio
    async def test_archives_stopped_state(self, mock_operator, mock_meta_store):
        sm = await SandboxStateMachine.from_state_value(State.RUNNING, sandbox_info={})
        await sm.send("stop", sandbox_id="sb-1", operator=mock_operator, meta_store=mock_meta_store)
        archived_info = mock_meta_store.archive.call_args[0][1]
        assert archived_info["state"] == State.STOPPED

    @pytest.mark.asyncio
    async def test_actor_not_found_still_archives(self, mock_meta_store):
        op = AsyncMock()
        op.stop = AsyncMock(side_effect=ValueError("not found"))
        sm = await SandboxStateMachine.from_state_value(State.RUNNING, sandbox_info={})
        await sm.send("stop", sandbox_id="sb-1", operator=op, meta_store=mock_meta_store)
        mock_meta_store.archive.assert_awaited_once()

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "code",
        [OperatorResultCode.FAILED, OperatorResultCode.RESULT_UNKNOWN, OperatorResultCode.IDENTITY_CONFLICT],
    )
    async def test_stop_failure_does_not_publish_stopped_state(self, mock_meta_store, code):
        result = OperatorSandboxResult(
            sandbox_id="sb-1",
            code=code,
            state="FAILED" if code is OperatorResultCode.FAILED else "RUNNING",
            last_error="stop outcome is not confirmed",
        )
        error = OperatorLifecycleError(sandbox_info_from_result(result))
        op = AsyncMock()
        op.stop = AsyncMock(side_effect=error)
        sm = await SandboxStateMachine.from_state_value(State.RUNNING, sandbox_info={})

        with pytest.raises(OperatorLifecycleError, match="stop outcome is not confirmed") as exc:
            await sm.send(
                "stop",
                sandbox_id="sb-1",
                operator=op,
                meta_store=mock_meta_store,
            )

        assert exc.value is error
        op.stop.assert_awaited_once_with("sb-1", reason=StopReason.MANUAL)
        mock_meta_store.archive.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_snapshot_stop_releases_guest_endpoint_after_operator_success(self, mock_meta_store):
        info = {
            "state": State.RUNNING,
            "source_snapshot_id": "snapshot-1",
            "port_mapping": {22555: 32123, 8080: 31080},
        }
        operator = AsyncMock()
        sm = await SandboxStateMachine.from_state_value(State.RUNNING, sandbox_info=info)

        await sm.send(
            "stop",
            sandbox_id="sb-1",
            operator=operator,
            meta_store=mock_meta_store,
        )

        operator.stop.assert_awaited_once_with("sb-1", reason=StopReason.MANUAL)
        archived = mock_meta_store.archive.call_args.args[1]
        assert "snapshot_runtime" not in archived
        assert archived["port_mapping"] == {8080: 31080}

    @pytest.mark.asyncio
    async def test_logs_billing_when_start_time_present(self, mock_operator, mock_meta_store):
        sm = await SandboxStateMachine.from_state_value(
            State.RUNNING, sandbox_info={"state": State.RUNNING, "start_time": "2024-01-01T00:00:00"}
        )
        with patch("rock.sandbox.sandbox_statemachine.log_billing_info") as mock_billing:
            await sm.send("stop", sandbox_id="sb-1", operator=mock_operator, meta_store=mock_meta_store)
            mock_billing.assert_called_once()

    @pytest.mark.asyncio
    async def test_meta_store_none_still_archives(self, mock_operator):
        store = AsyncMock()
        sm = await SandboxStateMachine.from_state_value(State.RUNNING, sandbox_info={})
        await sm.send("stop", sandbox_id="sb-1", operator=mock_operator, meta_store=store)
        store.archive.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_stop_time_always_written_even_when_start_failed(self, mock_operator, mock_meta_store):
        """REGRESSION: sandboxes that fail before sandbox_actor writes start_time
        (image pull / docker run errors) still get stop_time. Without this,
        SandboxLogArchiveTask can't age them and their log dirs leak forever.
        Billing stays gated on start_time (billing only meaningful for started)."""
        sm = await SandboxStateMachine.from_state_value(State.RUNNING, sandbox_info={})  # no start_time
        with patch("rock.sandbox.sandbox_statemachine.log_billing_info") as mock_billing:
            await sm.send("stop", sandbox_id="sb-failed", operator=mock_operator, meta_store=mock_meta_store)

        archived = mock_meta_store.archive.call_args[0][1]
        assert archived["state"] == State.STOPPED
        assert archived.get("stop_time"), "stop_time must be set even when start_time absent"
        mock_billing.assert_not_called()  # no billing when start_time absent

    @pytest.mark.asyncio
    async def test_stop_with_auto_archive_defers_auto_delete_until_archive_result(self, mock_operator, mock_meta_store):
        sm = await SandboxStateMachine.from_state_value(
            State.RUNNING,
            sandbox_info={
                "state": State.RUNNING,
                "spec": {"auto_archive_seconds": 600, "auto_delete_seconds": 1200},
            },
        )
        await sm.send(
            "stop",
            sandbox_id="sb-1",
            operator=mock_operator,
            meta_store=mock_meta_store,
            auto_transition=AutoTransitionConfig(auto_delete_seconds=7200),
        )

        archived = mock_meta_store.archive.call_args[0][1]
        stop_time = SandboxLifecycleHelper.parse_iso8601_timestamp(archived["stop_time"])
        auto_archive_time = SandboxLifecycleHelper.parse_iso8601_timestamp(archived["auto_transition_time"])
        assert archived["stop_time"].endswith("+08:00")
        assert archived["auto_transition_state"] == State.ARCHIVED
        assert archived["auto_transition_time"].endswith("+08:00")
        assert (auto_archive_time - stop_time).total_seconds() == 600

    @pytest.mark.asyncio
    async def test_stop_without_user_policy_sets_no_transition_deadline(self, mock_operator, mock_meta_store):
        sm = await SandboxStateMachine.from_state_value(State.RUNNING, sandbox_info={"state": State.RUNNING})
        await sm.send(
            "stop",
            sandbox_id="sb-1",
            operator=mock_operator,
            meta_store=mock_meta_store,
            auto_transition=AutoTransitionConfig(auto_delete_seconds=900),
        )

        archived = mock_meta_store.archive.call_args[0][1]
        assert archived["auto_transition_state"] is None
        assert archived["auto_transition_time"] is None

    @pytest.mark.asyncio
    async def test_stop_sets_auto_delete_time_when_auto_archive_is_not_configured(self, mock_operator, mock_meta_store):
        sm = await SandboxStateMachine.from_state_value(
            State.RUNNING,
            sandbox_info={
                "state": State.RUNNING,
                "auto_delete_seconds": 1200,
            },
        )
        await sm.send(
            "stop",
            sandbox_id="sb-1",
            operator=mock_operator,
            meta_store=mock_meta_store,
            auto_transition=AutoTransitionConfig(auto_delete_seconds=7200),
        )

        archived = mock_meta_store.archive.call_args[0][1]
        stop_time = SandboxLifecycleHelper.parse_iso8601_timestamp(archived["stop_time"])
        auto_delete_time = SandboxLifecycleHelper.parse_iso8601_timestamp(archived["auto_transition_time"])
        assert archived["auto_transition_state"] == State.DELETED
        assert archived["auto_transition_time"].endswith("+08:00")
        assert (auto_delete_time - stop_time).total_seconds() == 1200

    @pytest.mark.asyncio
    async def test_stop_prefers_effective_status_policy_over_requested_spec(self, mock_operator, mock_meta_store):
        sm = await SandboxStateMachine.from_state_value(
            State.RUNNING,
            sandbox_info={
                "state": State.RUNNING,
                "auto_delete_seconds": 3600,
                "spec": {"auto_delete_seconds": 7200},
            },
        )

        await sm.send(
            "stop",
            sandbox_id="sb-1",
            operator=mock_operator,
            meta_store=mock_meta_store,
            auto_transition=AutoTransitionConfig(auto_delete_seconds=3600),
        )

        archived = mock_meta_store.archive.call_args.args[1]
        stop_time = SandboxLifecycleHelper.parse_iso8601_timestamp(archived["stop_time"])
        auto_delete_time = SandboxLifecycleHelper.parse_iso8601_timestamp(archived["auto_transition_time"])
        assert (auto_delete_time - stop_time).total_seconds() == 3600

    @pytest.mark.asyncio
    async def test_stop_sets_immediate_auto_archive_time_for_zero(self, mock_operator, mock_meta_store):
        sm = await SandboxStateMachine.from_state_value(
            State.RUNNING,
            sandbox_info={
                "state": State.RUNNING,
                "auto_archive_seconds": 0,
                "auto_delete_seconds": 0,
            },
        )
        await sm.send(
            "stop",
            sandbox_id="sb-1",
            operator=mock_operator,
            meta_store=mock_meta_store,
            auto_transition=AutoTransitionConfig(auto_delete_seconds=7200),
        )

        archived = mock_meta_store.archive.call_args[0][1]
        stop_time = SandboxLifecycleHelper.parse_iso8601_timestamp(archived["stop_time"])
        auto_archive_time = SandboxLifecycleHelper.parse_iso8601_timestamp(archived["auto_transition_time"])
        assert archived["auto_transition_state"] == State.ARCHIVED
        assert auto_archive_time == stop_time


# ---------------------------------------------------------------------------
# restart transitions
# ---------------------------------------------------------------------------


_VALID_RESTART_INFO = {
    "host_ip": "1.2.3.4",
    "spec": {
        "container_name": "sb",
        "image": "python:3.11",
        "memory": "2g",
        "cpus": 1,
        "auto_clear_time_minutes": 30,
    },
}


class TestRestartTransitions:
    def _restart_kwargs(self, meta_store=None):
        return dict(
            sandbox_id="sb",
            operator=AsyncMock(),
            meta_store=meta_store or AsyncMock(),
        )

    @pytest.mark.asyncio
    async def test_restart_from_stopped_transitions_to_pending(self):
        sm = await SandboxStateMachine.from_state_value(State.STOPPED, sandbox_info=dict(_VALID_RESTART_INFO))
        await sm.send("restart", **self._restart_kwargs())
        assert sm.pending.is_active

    @pytest.mark.asyncio
    async def test_restart_from_running_raises(self):
        sm = await SandboxStateMachine.from_state_value(State.RUNNING, sandbox_info={})
        with pytest.raises(TransitionNotAllowed):
            await sm.send("restart", **self._restart_kwargs())

    @pytest.mark.asyncio
    async def test_restart_from_pending_raises(self):
        sm = await SandboxStateMachine.from_state_value(State.PENDING, sandbox_info={})
        with pytest.raises(TransitionNotAllowed):
            await sm.send("restart", **self._restart_kwargs())


# ---------------------------------------------------------------------------
# on_restart callback
# ---------------------------------------------------------------------------


class TestOnRestart:
    @pytest.fixture
    def mock_meta_store(self):
        return AsyncMock()

    async def _send_restart(self, mock_meta_store, sandbox_info=None):
        info = sandbox_info if sandbox_info is not None else dict(_VALID_RESTART_INFO)
        sm = await SandboxStateMachine.from_state_value(State.STOPPED, sandbox_info=info)
        await sm.send(
            "restart",
            sandbox_id="sb-1",
            operator=AsyncMock(),
            meta_store=mock_meta_store,
        )

    @pytest.mark.asyncio
    async def test_calls_meta_store_update_not_create(self, mock_meta_store):
        await self._send_restart(mock_meta_store)
        mock_meta_store.update.assert_awaited_once()
        mock_meta_store.create.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_updates_state_to_pending(self, mock_meta_store):
        await self._send_restart(mock_meta_store)
        updated_info = mock_meta_store.update.call_args[0][1]
        assert updated_info["state"] == State.PENDING

    @pytest.mark.asyncio
    async def test_clears_stale_phases_on_restart(self, mock_meta_store):
        info = dict(_VALID_RESTART_INFO)
        info["phases"] = {"image_pull": {"status": "done", "message": "ok"}}
        info["stop_time"] = "2026-01-01T01:00:00+08:00"
        await self._send_restart(mock_meta_store, sandbox_info=info)
        updated_info = mock_meta_store.update.call_args[0][1]
        assert "phases" not in updated_info
        assert updated_info["stop_time"] is None
        assert updated_info["auto_transition_state"] is None
        assert updated_info["auto_transition_time"] is None

    @pytest.mark.asyncio
    async def test_writes_timeout_built_from_spec(self, mock_meta_store):
        # auto_clear_time_minutes=30 in spec → make_timeout_info uses 30
        await self._send_restart(mock_meta_store)
        mock_meta_store.update_timeout.assert_awaited_once()
        sandbox_id, timeout_info = mock_meta_store.update_timeout.call_args[0]
        assert sandbox_id == "sb-1"
        # SandboxTimeoutHelper.make_timeout_info stores auto_clear_time as the env-var key
        assert any("30" == str(v) for v in timeout_info.values())


# ---------------------------------------------------------------------------
# delete transitions
# ---------------------------------------------------------------------------


class TestDeleteTransitions:
    def _kwargs(self, operator=None, meta_store=None):
        return dict(
            sandbox_id="sb",
            operator=operator or AsyncMock(),
            meta_store=meta_store or AsyncMock(),
        )

    @pytest.mark.asyncio
    async def test_delete_from_stopped_transitions_to_deleted(self):
        sm = await SandboxStateMachine.from_state_value(State.STOPPED, sandbox_info={"host_ip": "1.2.3.4"})
        await sm.send("delete", **self._kwargs())
        assert sm.deleted.is_active

    @pytest.mark.asyncio
    async def test_delete_from_pending_raises(self):
        sm = await SandboxStateMachine.from_state_value(State.PENDING, sandbox_info={})
        with pytest.raises(TransitionNotAllowed):
            await sm.send("delete", **self._kwargs())

    @pytest.mark.asyncio
    async def test_delete_from_running_raises(self):
        sm = await SandboxStateMachine.from_state_value(State.RUNNING, sandbox_info={})
        with pytest.raises(TransitionNotAllowed):
            await sm.send("delete", **self._kwargs())

    @pytest.mark.asyncio
    async def test_delete_running_from_running_transitions_to_deleted(self):
        sm = await SandboxStateMachine.from_state_value(State.RUNNING, sandbox_info=dict(_VALID_DELETE_INFO))
        operator = AsyncMock()
        meta_store = AsyncMock()
        await sm.send("delete_running", **self._kwargs(operator=operator, meta_store=meta_store))
        assert sm.deleted.is_active
        operator.delete.assert_awaited_once()
        meta_store.archive.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_delete_running_failure_preserves_running(self):
        operator = AsyncMock()
        operator.delete.side_effect = RuntimeError("kill failed")
        meta_store = AsyncMock()
        sm = await SandboxStateMachine.from_state_value(State.RUNNING, sandbox_info=dict(_VALID_DELETE_INFO))

        with pytest.raises(RuntimeError, match="kill failed"):
            await sm.send("delete_running", **self._kwargs(operator=operator, meta_store=meta_store))

        assert sm.running.is_active
        meta_store.archive.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_deleted_is_final_no_transitions_allowed(self):
        sm = await SandboxStateMachine.from_state_value(State.DELETED, sandbox_info={})
        for event in ("stop", "stop_noop", "alive", "restart", "delete", "delete_running"):
            with pytest.raises(TransitionNotAllowed):
                await sm.send(event, **self._kwargs(), sandbox_info={})


_VALID_DELETE_INFO = {
    "host_ip": "10.0.0.1",
    "spec": {
        "container_name": "sb-1",
        "image": "python:3.11",
        "memory": "2g",
        "cpus": 1,
        "auto_clear_time_minutes": 30,
    },
}


class TestOnDelete:
    @pytest.fixture
    def mock_meta_store(self):
        return AsyncMock()

    @pytest.mark.asyncio
    async def test_calls_operator_delete_with_config_and_host_ip(self, mock_meta_store):
        op = AsyncMock()
        sm = await SandboxStateMachine.from_state_value(State.STOPPED, sandbox_info=dict(_VALID_DELETE_INFO))
        await sm.send("delete", sandbox_id="sb-1", operator=op, meta_store=mock_meta_store)
        op.delete.assert_awaited_once()
        args, kwargs = op.delete.call_args
        config = args[0]
        assert config.container_name == "sb-1"
        assert kwargs.get("host_ip") == "10.0.0.1"

    @pytest.mark.asyncio
    async def test_archives_with_state_deleted_and_delete_time(self, mock_meta_store):
        op = AsyncMock()
        sm = await SandboxStateMachine.from_state_value(State.STOPPED, sandbox_info=dict(_VALID_DELETE_INFO))
        await sm.send("delete", sandbox_id="sb-1", operator=op, meta_store=mock_meta_store)
        archived_info = mock_meta_store.archive.call_args[0][1]
        assert archived_info["state"] == State.DELETED
        assert archived_info["delete_time"]

    @pytest.mark.asyncio
    async def test_snapd_delete_failure_does_not_archive(self, mock_meta_store):
        op = AsyncMock(spec=SnapdOperator)
        op.delete = AsyncMock(side_effect=RuntimeError("worker unreachable"))
        sm = await SandboxStateMachine.from_state_value(State.STOPPED, sandbox_info=dict(_VALID_DELETE_INFO))
        with pytest.raises(RuntimeError, match="worker unreachable"):
            await sm.send("delete", sandbox_id="sb-1", operator=op, meta_store=mock_meta_store)
        mock_meta_store.archive.assert_not_awaited()

    @pytest.mark.asyncio
    @pytest.mark.parametrize("supports_running_delete", [False, True])
    @pytest.mark.parametrize("state", [State.STOPPED, State.ARCHIVED])
    async def test_non_snapd_delete_failure_still_archives(self, mock_meta_store, supports_running_delete, state):
        op = AsyncMock()
        op.supports_running_delete = supports_running_delete
        op.delete.side_effect = RuntimeError("worker unreachable")
        sm = await SandboxStateMachine.from_state_value(state, sandbox_info=dict(_VALID_DELETE_INFO))
        await sm.send("delete", sandbox_id="sb-1", operator=op, meta_store=mock_meta_store)
        op.delete.assert_awaited_once()
        mock_meta_store.archive.assert_awaited_once()
        assert mock_meta_store.archive.call_args[0][1]["state"] == State.DELETED

    @pytest.mark.asyncio
    @pytest.mark.parametrize("snapd", [False, True])
    async def test_invalid_delete_spec_preserves_backend_error_semantics(self, mock_meta_store, snapd):
        from pydantic import ValidationError

        op = AsyncMock(spec=SnapdOperator) if snapd else AsyncMock()
        info = {**_VALID_DELETE_INFO, "spec": {"cpus": "invalid"}}
        sm = await SandboxStateMachine.from_state_value(State.STOPPED, sandbox_info=info)
        if snapd:
            with pytest.raises(ValidationError):
                await sm.send("delete", sandbox_id="sb-1", operator=op, meta_store=mock_meta_store)
            mock_meta_store.archive.assert_not_awaited()
        else:
            await sm.send("delete", sandbox_id="sb-1", operator=op, meta_store=mock_meta_store)
            mock_meta_store.archive.assert_awaited_once()
            assert mock_meta_store.archive.call_args[0][1]["state"] == State.DELETED
        op.delete.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_missing_spec_skips_operator_but_still_archives(self, mock_meta_store):
        """No ``spec`` snapshot → cannot rebuild config → skip operator.delete,
        still soft-delete the record (ContainerCleanupTask becomes fallback)."""
        op = AsyncMock()
        sm = await SandboxStateMachine.from_state_value(State.STOPPED, sandbox_info={"host_ip": "10.0.0.1"})
        await sm.send("delete", sandbox_id="sb-1", operator=op, meta_store=mock_meta_store)
        op.delete.assert_not_called()
        mock_meta_store.archive.assert_awaited_once()
        archived_info = mock_meta_store.archive.call_args[0][1]
        assert archived_info["state"] == State.DELETED

    @pytest.mark.asyncio
    async def test_restores_deleted_from_state_value(self):
        sm = await SandboxStateMachine.from_state_value(State.DELETED, sandbox_info={})
        assert sm.deleted.is_active


# ---------------------------------------------------------------------------
# state_history recording
# ---------------------------------------------------------------------------


class TestStateHistory:
    @pytest.mark.asyncio
    async def test_alive_records_history(self):
        sm = SandboxStateMachine(sandbox_info={"sandbox_id": "sb-1"})
        await sm.activate_initial_state()
        await sm.send("alive", sandbox_id="sb-1", meta_store=AsyncMock(), sandbox_info={})
        history = sm.sandbox_info["state_history"]
        assert len(history) == 1
        assert history[0]["from_state"] == "pending"
        assert history[0]["to_state"] == "running"
        assert history[0]["event"] == "alive"
        assert "timestamp" in history[0]

    @pytest.mark.asyncio
    async def test_stop_records_history(self):
        sm = await SandboxStateMachine.from_state_value(State.RUNNING, sandbox_info={"sandbox_id": "sb-1"})
        await sm.send("stop", sandbox_id="sb-1", operator=AsyncMock(), meta_store=AsyncMock())
        history = sm.sandbox_info["state_history"]
        assert len(history) == 1
        assert history[0]["from_state"] == "running"
        assert history[0]["to_state"] == "stopped"
        assert history[0]["event"] == "stop"

    @pytest.mark.asyncio
    async def test_full_lifecycle_accumulates_history(self):
        sm = SandboxStateMachine(sandbox_info={"sandbox_id": "sb-1"})
        await sm.activate_initial_state()
        await sm.send("alive", sandbox_id="sb-1", meta_store=AsyncMock(), sandbox_info={})
        await sm.send("stop", sandbox_id="sb-1", operator=AsyncMock(), meta_store=AsyncMock())
        history = sm.sandbox_info["state_history"]
        assert len(history) == 2
        assert history[0]["from_state"] == "pending"
        assert history[0]["to_state"] == "running"
        assert history[1]["from_state"] == "running"
        assert history[1]["to_state"] == "stopped"

    @pytest.mark.asyncio
    async def test_stop_noop_skips_history(self):
        sm = await SandboxStateMachine.from_state_value(State.STOPPED, sandbox_info={"sandbox_id": "sb-1"})
        await sm.send("stop_noop", sandbox_id="sb-1")
        history = sm.sandbox_info.get("state_history", [])
        assert len(history) == 0

    @pytest.mark.asyncio
    async def test_restart_records_history(self):
        sm = await SandboxStateMachine.from_state_value(State.STOPPED, sandbox_info=dict(_VALID_RESTART_INFO))
        await sm.send("restart", sandbox_id="sb-1", operator=AsyncMock(), meta_store=AsyncMock())
        history = sm.sandbox_info["state_history"]
        assert len(history) == 1
        assert history[0]["from_state"] == "stopped"
        assert history[0]["to_state"] == "pending"
        assert history[0]["event"] == "restart"

    @pytest.mark.asyncio
    async def test_delete_records_history(self):
        sm = await SandboxStateMachine.from_state_value(State.STOPPED, sandbox_info=dict(_VALID_DELETE_INFO))
        await sm.send("delete", sandbox_id="sb-1", operator=AsyncMock(), meta_store=AsyncMock())
        history = sm.sandbox_info["state_history"]
        assert len(history) == 1
        assert history[0]["from_state"] == "stopped"
        assert history[0]["to_state"] == "deleted"
        assert history[0]["event"] == "delete"

    @pytest.mark.asyncio
    async def test_history_preserved_from_state_value(self):
        existing_history = [
            {"from_state": "pending", "to_state": "running", "event": "alive", "timestamp": "2026-01-01T00:00:00+08:00"}
        ]
        sm = await SandboxStateMachine.from_state_value(
            State.RUNNING, sandbox_info={"sandbox_id": "sb-1", "state_history": existing_history}
        )
        await sm.send("stop", sandbox_id="sb-1", operator=AsyncMock(), meta_store=AsyncMock())
        history = sm.sandbox_info["state_history"]
        assert len(history) == 2
        assert history[0]["event"] == "alive"
        assert history[1]["event"] == "stop"

    @pytest.mark.asyncio
    async def test_alive_copies_history_to_operator_sandbox_info(self):
        sm = SandboxStateMachine(sandbox_info={"sandbox_id": "sb-1"})
        await sm.activate_initial_state()
        operator_info = {"sandbox_id": "sb-1"}
        mock_meta_store = AsyncMock()
        await sm.send("alive", sandbox_id="sb-1", meta_store=mock_meta_store, sandbox_info=operator_info)
        updated_info = mock_meta_store.update.call_args[0][1]
        assert "state_history" in updated_info
        assert len(updated_info["state_history"]) == 1
        assert updated_info["state_history"][0]["event"] == "alive"
