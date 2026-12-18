import sys

import pytest

from rock.admin.proto.request import SandboxCommand
from rock.rocklet.rocklet import Rocklet


@pytest.mark.parametrize("timeout", [None, 10])
async def test_execute_merges_request_environment_over_rocklet_environment(monkeypatch, timeout):
    monkeypatch.setenv("BASE_ONLY", "base")
    monkeypatch.setenv("SHARED", "base")
    command = SandboxCommand(
        sandbox_id="sandbox-123",
        command=[
            sys.executable,
            "-c",
            "import os; print(os.environ['BASE_ONLY'], os.environ['SHARED'], os.environ['COMMAND_ONLY'])",
        ],
        env={"SHARED": "request", "COMMAND_ONLY": "value"},
        timeout=timeout,
    )

    result = await Rocklet.create().execute(command)
    assert result.exit_code == 0
    assert result.stdout.strip() == "base request value"
