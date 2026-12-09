"""Background bash: the tool branch and the session job registry."""

from __future__ import annotations

import asyncio
import os
from pathlib import Path

from mycode import build_message, text_block
from mycode.messages import TextBlock
from mycode.tools import ToolContext
from mycode_cli.background import BackgroundJob, BackgroundJobs
from mycode_cli.config import WebConfig
from mycode_cli.tools import bash_tool
from mycode_cli.workspace import CliDeps


def _ctx(tmp_path: Path, jobs: BackgroundJobs | None, tool_call_id: str = "toolu_1") -> ToolContext[CliDeps]:
    deps = CliDeps(cwd=tmp_path, tool_output_dir=tmp_path / "tool-output", web=WebConfig(), jobs=jobs)
    return ToolContext(deps=deps, tool_call_id=tool_call_id)


async def _wait_for_file(path: Path, content: bytes | None = None) -> None:
    async with asyncio.timeout(5):
        while not path.exists() or (content is not None and path.read_bytes() != content):  # noqa: ASYNC110
            await asyncio.sleep(0.02)


async def _wait_for_pending(jobs: BackgroundJobs) -> None:
    async with asyncio.timeout(5):
        await asyncio.gather(*(job.task for job in jobs.jobs))


def _job_block(job_id: str, tool_use_id: str = "toolu_1") -> TextBlock:
    job = {"id": job_id, "tool_use_id": tool_use_id, "name": "bash", "label": "x", "exit_code": 0}
    return text_block("done", meta={"job": job})


class TestTool:
    async def test_refused_without_registry(self, tmp_path: Path) -> None:
        result = await _ctx(tmp_path, None).acall(bash_tool, {"command": "echo hi", "background": True})

        assert result.is_error is True
        assert result.output == "error: background commands are not available in this mode"

    async def test_start_returns_at_once_and_delivers_result(self, tmp_path: Path) -> None:
        jobs = BackgroundJobs()
        ctx = _ctx(tmp_path, jobs)
        go = tmp_path / "go"
        command = "echo first; until [ -f go ]; do sleep 0.01; done; echo second; exit 3"

        try:
            async with asyncio.timeout(5):
                result = await ctx.acall(bash_tool, {"command": command, "background": True})
                assert result.is_error is False
                assert result.output.startswith("Started in background (pid ")
                assert result.metadata is not None
                assert result.metadata["background"] is True
                job_id = result.metadata["job_id"]
                log = Path(result.metadata["log"])
                assert log == tmp_path / "tool-output" / f"bash-{job_id}.log"
                [job] = jobs.jobs
                assert job.info() == {
                    "id": job_id,
                    "tool_use_id": "toolu_1",
                    "name": "bash",
                    "label": command,
                    "started_at": job.started_at,
                    "pid": result.metadata["pid"],
                }

                await _wait_for_file(log, b"first\n")
                assert not jobs.pending
                go.touch()

                await _wait_for_pending(jobs)
                block = jobs.pending[0]
                assert block["type"] == "text"
                assert block["meta"]["job"] == {
                    "id": job_id,
                    "tool_use_id": "toolu_1",
                    "name": "bash",
                    "label": command,
                    "exit_code": 3,
                }
                assert block["text"].startswith("Background bash finished (pid ")
                assert f"exit code 3): {command}\n" in block["text"]
                assert block["text"].endswith(f"Log: {log}\n\nfirst\nsecond")
                assert log.read_bytes() == b"first\nsecond\n"
                assert jobs.jobs == []
        finally:
            go.touch()
            if jobs.jobs:
                await jobs.close()

    async def test_close_kills_the_process_group(self, tmp_path: Path) -> None:
        jobs = BackgroundJobs()
        marker = tmp_path / "child.pid"
        ctx = _ctx(tmp_path, jobs)
        await ctx.acall(
            bash_tool,
            {"command": "sleep 30 & echo $! > child.pid.tmp && mv child.pid.tmp child.pid; wait", "background": True},
        )
        await _wait_for_file(marker)
        child_pid = int(marker.read_text())

        await jobs.close()

        assert jobs.jobs == []
        assert jobs.pending == []
        async with asyncio.timeout(5):
            while True:  # noqa: ASYNC110
                try:
                    os.kill(child_pid, 0)
                except ProcessLookupError:
                    break
                await asyncio.sleep(0.02)

    async def test_kill_ends_the_command_and_still_delivers_its_result(self, tmp_path: Path) -> None:
        jobs = BackgroundJobs()
        result = await _ctx(tmp_path, jobs).acall(bash_tool, {"command": "sleep 30", "background": True})
        assert result.metadata is not None
        job_id = result.metadata["job_id"]

        assert jobs.kill(job_id) is True
        await _wait_for_pending(jobs)

        [block] = jobs.pending
        assert block["meta"]["job"]["id"] == job_id
        assert block["meta"]["job"]["exit_code"] < 0
        # The header tells the model who ended the command.
        assert block["text"].startswith("Background bash stopped by the user (pid ")
        assert jobs.jobs == []


class TestRegistry:
    async def test_close_kills_a_job_whose_drain_never_ran(self) -> None:
        jobs = BackgroundJobs()
        killed: list[str] = []
        started = asyncio.Event()

        async def drain() -> None:
            started.set()
            await asyncio.sleep(30)

        task = asyncio.create_task(drain())
        jobs.add(
            BackgroundJob(
                id="job_a",
                tool_use_id="a",
                name="bash",
                label="x",
                pid=1,
                started_at="",
                task=task,
                kill=lambda: killed.append("a"),
            )
        )

        await jobs.close()

        # Cancelled before its first step: the task's own cleanup never ran.
        assert not started.is_set()
        assert killed == ["a"]
        assert jobs.jobs == []

    def test_take_pending_and_reconcile_deliver_each_result_until_committed(self) -> None:
        jobs = BackgroundJobs()
        jobs.pending = [_job_block("a"), _job_block("b")]

        first = jobs.take_pending()
        jobs.pending.append(_job_block("c"))
        second = jobs.take_pending()

        assert [b["meta"]["job"]["id"] for b in first] == ["a", "b"]
        assert [b["meta"]["job"]["id"] for b in second] == ["c"]
        assert jobs.take_pending() == []

        jobs.reconcile([build_message("user", [first[0], text_block("hello")])])

        assert [b["meta"]["job"]["id"] for b in jobs.pending] == ["b", "c"]
        assert [b["meta"]["job"]["id"] for b in jobs.take_pending()] == ["b", "c"]
