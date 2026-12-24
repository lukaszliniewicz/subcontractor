# pyright: reportPrivateUsage=false
"""Completion and cancellation across OpenCode's foreground and job APIs."""

from __future__ import annotations

from typing import TYPE_CHECKING
from unittest.mock import AsyncMock

import httpx
import pytest

from subcontractor.controller import OpenCodeController, RunState

if TYPE_CHECKING:
    from pathlib import Path

JOBS = "/api/experimental/job"


def _shell_job(owner: str, status: str = "running") -> dict[str, str]:
    return {
        "id": "sh_owned",
        "shellID": "sh_owned",
        "kind": "shell",
        "sessionID": owner,
        "status": status,
        "command": "PRIVATE_COMMAND",
    }


def _run(tmp_path: Path, name: str = "root") -> RunState:
    return RunState(f"run_{name}", f"ses_{name}", tmp_path, "build")


@pytest.mark.asyncio
async def test_job_and_its_notice_keep_only_the_owning_run_live(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    controller = OpenCodeController("opencode", "provider/model")
    run = _run(tmp_path)
    other = _run(tmp_path, "other")
    run.child_sessions.add("ses_child")
    # The outbox can retain a job even after its owning child record disappears.
    entries = [_shell_job("ses_child")]
    notice_turn_active = False
    wake_after_job_read = False

    async def request(method: str, path: str, **_kwargs: object) -> httpx.Response:
        nonlocal notice_turn_active
        assert method == "GET"
        if path == JOBS:
            notice_turn_active = wake_after_job_read
            return httpx.Response(200, json={"data": entries})
        if path == "/api/session/active":
            active = {run.session_id: "busy"} if notice_turn_active else {}
            return httpx.Response(200, json={"data": active})
        if path in {f"/api/session/{r.session_id}" for r in (run, other)}:
            return httpx.Response(200, json={"data": {"outcome": "succeeded"}})
        return httpx.Response(200, json={"data": []})

    monkeypatch.setattr(controller, "_request", request)

    await controller._poll(run)
    await controller._poll(other)
    assert run.phase == "running"
    assert controller._snapshot(run, 0)["background_jobs_pending"] == 1
    assert "PRIVATE_COMMAND" not in str(controller._snapshot(run, 0))
    assert other.phase == "completed"

    entries[:] = [_shell_job("ses_child", "completed")]
    await controller._poll(run)
    assert run.phase == "running"

    entries.clear()
    wake_after_job_read = True
    await controller._poll(run)
    assert run.phase == "running"
    notice_turn_active = False
    wake_after_job_read = False
    await controller._poll(run)
    assert run.phase == "completed"


@pytest.mark.parametrize(
    ("http_status", "data"),
    [(404, []), (503, []), (200, {}), (200, [{"kind": "shell"}])],
)
@pytest.mark.asyncio
async def test_unknown_outbox_does_not_complete_or_confirm_cancellation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    http_status: int,
    data: object,
) -> None:
    controller = OpenCodeController("opencode", "provider/model")
    run = _run(tmp_path)
    controller._runs[run.run_id] = run

    async def request(method: str, path: str, **_kwargs: object) -> httpx.Response:
        assert method == "GET"
        if path == JOBS:
            response = httpx.Response(
                http_status,
                json={"data": data},
                request=httpx.Request(method, f"http://localhost{path}"),
            )
            return response.raise_for_status()
        if path == f"/api/session/{run.session_id}":
            return httpx.Response(200, json={"data": {"outcome": "succeeded"}})
        return httpx.Response(
            200, json={"data": {} if path == "/api/session/active" else []}
        )

    monkeypatch.setattr(controller, "_request", request)
    monkeypatch.setattr(controller, "_interrupt_session", AsyncMock(return_value=True))

    await controller._poll(run)
    assert run.phase == "running"
    assert "background job status unavailable" in (run.warning or "")
    result = await controller.cancel(run.run_id)
    assert result["status"] == "cancel_unconfirmed"
    assert "background_jobs" in result["errors"]


@pytest.mark.parametrize(
    ("native_job_cancel", "shell_owner_matches"),
    [(True, True), (False, True), (False, False)],
)
@pytest.mark.asyncio
async def test_jobs_stop_by_native_handle_and_confirm_absence(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    native_job_cancel: bool,
    shell_owner_matches: bool,
) -> None:
    controller = OpenCodeController("opencode", "provider/model")
    run = _run(tmp_path)
    run.phase = "completed"  # A retained result from before job-aware completion.
    controller._runs[run.run_id] = run
    entries = [_shell_job(run.session_id)]
    deletes: list[str] = []

    async def request(  # noqa: PLR0911 - one response per backend route
        method: str, path: str, *, params: object = None, **_kwargs: object
    ) -> httpx.Response:
        if path == JOBS:
            assert params in (
                None,
                {"sessionID": run.session_id, "descendants": "true"},
            )
            return httpx.Response(200, json={"data": entries})
        if path == f"{JOBS}/sh_owned/cancel":
            assert method == "POST"
            if native_job_cancel:
                entries.clear()
                return httpx.Response(204)
            return httpx.Response(
                404, request=httpx.Request(method, f"http://localhost{path}")
            ).raise_for_status()
        if path == f"/api/session/{run.session_id}":
            return httpx.Response(
                200,
                json={
                    "data": {
                        "id": run.session_id,
                        "location": {"directory": str(tmp_path)},
                    }
                },
            )
        if path == "/api/shell/sh_owned":
            assert params == {"location[directory]": str(tmp_path)}
            if method == "DELETE":
                deletes.append(path)
                entries.clear()
                return httpx.Response(204)
            owner = run.session_id if shell_owner_matches else "ses_foreign"
            return httpx.Response(
                200,
                json={
                    "data": {
                        "id": "sh_owned",
                        "status": "running",
                        "metadata": {"sessionID": owner},
                    }
                },
            )
        assert method == "GET"
        return httpx.Response(
            200, json={"data": {} if path == "/api/session/active" else []}
        )

    monkeypatch.setattr(controller, "_request", request)
    monkeypatch.setattr(controller, "_interrupt_session", AsyncMock(return_value=True))

    result = await controller.cancel(run.run_id)
    if native_job_cancel:
        assert deletes == []
        assert result["status"] == "cancelled"
    elif shell_owner_matches:
        assert deletes == ["/api/shell/sh_owned"]
        assert result["status"] == "cancelled"
    else:
        assert deletes == []
        assert result["status"] == "cancel_unconfirmed"
