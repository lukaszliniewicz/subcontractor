# pyright: reportPrivateUsage=false
"""Choosing the default model on the dashboard."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

import httpx
import pytest

from subcontractor.controller import OpenCodeController
from subcontractor.operations import RunOperations
from subcontractor.profile_store import ProfileStore
from tests.test_dashboard import _app, _client, _control_headers, _keeper, _login

if TYPE_CHECKING:
    from pathlib import Path

OLD = "shop/old"
FREE = "opencode/new-free"


def _record(model: str, price: float, **extra: object) -> dict[str, Any]:
    provider, _, identifier = model.partition("/")
    return {
        "providerID": provider,
        "id": identifier,
        "name": identifier.title(),
        "enabled": True,
        "capabilities": {"tools": True},
        "cost": [{"input": price, "output": price}],
        "variants": [{"id": "high"}],
        # What a provider's record may hold besides.
        "headers": {"authorization": "secret"},
        **extra,
    }


def _controller(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> OpenCodeController:
    controller = OpenCodeController(
        "opencode",
        OLD,
        allowed_models=[OLD, "shop/spare"],
        model_access="catalogue",
        state_path=tmp_path / "state" / "runs.db",
    )
    controller.model_policy.configure(fallback_models=["shop/spare"])
    models = [
        _record(OLD, 2),
        _record("shop/spare", 1),
        _record(FREE, 0),
        _record("shop/off", 1, enabled=False),
        _record("shop/chat", 1, capabilities={"tools": False}),
    ]

    async def request(_method: str, target: str, **_: Any) -> httpx.Response:  # noqa: ANN401
        assert target == "/api/model"
        return httpx.Response(
            200, json={"data": models}, request=httpx.Request("GET", "http://x")
        )

    monkeypatch.setattr(controller, "_request", request)
    return controller


@pytest.mark.asyncio
async def test_the_dashboard_lists_and_sets_models(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Only what a run could use is offered, and only a signed-in browser asks."""
    controller = _controller(tmp_path, monkeypatch)
    keeper = _keeper(tmp_path)
    app = _app(
        RunOperations(controller, ProfileStore(tmp_path / "agents")), keeper=keeper
    )
    url = "/api/service/model"
    headers = _control_headers()
    async with _client(app) as client:
        assert (await client.get("/api/models")).status_code == 401
        body = {"default_model": FREE}
        assert (await client.post(url, json=body, headers=headers)).status_code == 401
        await _login(client, keeper)
        listed = await client.get("/api/models")
        changed = await client.post(
            url, json={"default_model": f"{FREE}#high"}, headers=headers
        )
        refused = [
            await client.post(url, json={"default_model": bad}, headers=headers)
            for bad in ("shop/nope", f"{FREE}#max", "", None, 7)
        ]
    models = {entry["model"]: entry for entry in listed.json()["models"]}
    assert set(models) == {OLD, "shop/spare", FREE}
    assert models[FREE]["free"] is True
    assert models[OLD]["free"] is False
    assert models[FREE]["variants"] == ["high"]
    assert "secret" not in listed.text
    assert changed.json() == {"ok": True, "default_model": f"{FREE}#high"}
    assert [reply.status_code for reply in refused] == [400] * 5
    assert controller.model_policy.default == f"{FREE}#high"
    # Neither dropped nor joined by the old default, which nobody asked for.
    assert controller.model_policy.fallbacks == ("shop/spare",)


@pytest.mark.asyncio
async def test_the_dashboard_says_when_opencode_does_not_answer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A list that cannot be read is not an empty one."""
    controller = _controller(tmp_path, monkeypatch)

    async def unreachable(*_args: object, **_kwargs: object) -> httpx.Response:
        message = "connection refused"
        raise httpx.ConnectError(message)

    monkeypatch.setattr(controller, "_request", unreachable)
    keeper = _keeper(tmp_path)
    app = _app(
        RunOperations(controller, ProfileStore(tmp_path / "agents")), keeper=keeper
    )
    async with _client(app) as client:
        await _login(client, keeper)
        reply = await client.get("/api/models")
    assert reply.status_code == 502
    assert "did not answer" in reply.json()["error"]
