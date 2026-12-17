"""Opt-in Chromium check against a running MobileGym preview."""

import os

import httpx
import pytest

from bench_env.env import MobileGymEnv
from bench_env.env.device_client import DeviceClient, DeviceError
from service.api import create_app
from service.sessions import Sessions


@pytest.mark.asyncio
async def test_reset_rotates_device_session_and_release_deletes_it():
    url = os.getenv("MOBILEGYM_TEST_WEB_URL")
    if not url:
        pytest.skip("Set MOBILEGYM_TEST_WEB_URL to a local MobileGym preview")

    env = MobileGymEnv(url=url, headless=True, verbose=False)
    app = create_app(key="test", sessions=Sessions(1, lambda: env))
    async with app.router.lifespan_context(app), httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        lease = (await client.post(
            "/v1/sessions", json={}, headers={"Authorization": "Bearer test"}
        )).raise_for_status().json()
        path = "/v1/sessions/" + lease["id"]
        headers = {"Authorization": "Bearer " + lease["token"]}
        first = await DeviceClient.for_env(env)
        await env.set_state({"apps": {"notes": {"selectedFolderId": "test-folder"}}})
        saved = await client.get(path + "/state?require_commit=true", headers=headers)
        assert saved.raise_for_status().json()["apps"]["notes"]["selectedFolderId"] == "test-folder"
        assert first.state("notes")["selectedFolderId"] == "test-folder"

        reset = await client.post(path + "/reset", headers=headers, json={"app_ids": ["notes"]})
        assert reset.status_code == 204
        second = await DeviceClient.for_env(env)
        assert first.session_id != second.session_id
        with pytest.raises(DeviceError) as expired:
            first.state("notes")
        assert expired.value.status == 404
        fresh = await client.get(path + "/state?require_commit=true", headers=headers)
        assert fresh.raise_for_status().json()["apps"]["notes"]["selectedFolderId"] != "test-folder"

        assert (await client.delete(path, headers=headers)).status_code == 204
        with pytest.raises(DeviceError) as released:
            second.state("notes")
        assert released.value.status == 404
