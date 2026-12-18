import asyncio
import os
import subprocess
from pathlib import Path

import psutil
import pytest

from rock.admin.proto.request import SandboxCommand
from rock.rocklet.exceptions import CommandTimeoutError
from rock.rocklet.rocklet import Rocklet


@pytest.mark.skipif(os.name != "posix", reason="Requires POSIX process groups")
@pytest.mark.parametrize("shell", [False, True], ids=["waiting-parent", "exited-parent"])
async def test_execute_timeout_stops_background_child(tmp_path: Path, shell: bool):
    # Even if the shell exits, the background child keeps the captured pipes open.
    script = "sleep 10 & echo $! > child.pid; " + ("exit 0" if shell else "wait")
    command = SandboxCommand(
        sandbox_id="test",
        command=script if shell else ["/bin/sh", "-c", script],
        shell=shell,
        cwd=str(tmp_path),
        timeout=0.5,
    )

    with pytest.raises(CommandTimeoutError) as exc:
        await Rocklet.create().execute(command)
    assert isinstance(exc.value.__cause__, subprocess.TimeoutExpired)

    child_pid = int((tmp_path / "child.pid").read_text())
    # A killed grandchild may briefly remain a zombie until its new parent reaps it.
    try:
        child = psutil.Process(child_pid)
        for _ in range(50):
            if not child.is_running() or child.status() == psutil.STATUS_ZOMBIE:
                return
            await asyncio.sleep(0.02)
        child.kill()
        pytest.fail(f"Background child {child_pid} survived the command timeout")
    except psutil.NoSuchProcess:
        pass
