"""Tests for what this package changes on top of upstream OpenChamber.

- Owner SSO: OpenChamber's own login is disabled, so the owner lands in the app with no password prompt.
- In-container gate: nginx refuses any request without the router-stamped X-OpenHost-Is-Owner: true header.
- Storage: HOME is moved under the app data dir, so OpenChamber/OpenCode state persists.
- Secrets: ANTHROPIC_API_KEY is fetched from the secrets service at boot and reaches the OpenCode agent.
- Private relay off: the relay is pinned to a dead loopback endpoint and turning it on is refused.
"""

import json
import subprocess
import time
from typing import Any

import requests
from openhost_test_harness import OpenhostStack
from playwright.sync_api import Page

COLD_START_MARKER = "OpenChamber is starting"


def _logs(stack: OpenhostStack) -> str:
    return f"\n\napp logs:\n{stack.app_logs()[-5000:]}"


def _get_json_when_ready(stack: OpenhostStack, path: str, timeout: float = 180) -> Any:
    """GET an OpenChamber API path as the owner, waiting out the cold start (nginx answers 200 with a placeholder)."""
    deadline = time.monotonic() + timeout
    last = ""
    while time.monotonic() < deadline:
        try:
            response = stack.owner_session.get(f"{stack.url}{path}", timeout=30)
            if response.status_code == 200 and COLD_START_MARKER not in response.text:
                return response.json()
            last = f"{response.status_code}: {response.text[:300]}"
        except (requests.ConnectionError, ValueError) as e:
            last = repr(e)
        time.sleep(2)
    raise AssertionError(f"GET {path} never returned OpenChamber JSON; last: {last}{_logs(stack)}")


def test_owner_lands_in_app_without_login(stack: OpenhostStack) -> None:
    session = _get_json_when_ready(stack, "/auth/session")
    assert session.get("authenticated") is True, f"owner is not authenticated in OpenChamber: {session}"
    page = stack.owner_session.get(f"{stack.url}/", headers={"Accept": "text/html"}, timeout=30)
    assert page.status_code == 200 and COLD_START_MARKER not in page.text, (
        f"GET / did not serve the OpenChamber UI: {page.status_code}: {page.text[:300]}"
    )


def test_browser_owner_and_forged_anonymous_request(stack: OpenhostStack, page: Page) -> None:
    _get_json_when_ready(stack, "/auth/session")
    denied = requests.get(
        f"{stack.url}/api/fs/home", headers={"X-OpenHost-Is-Owner": "true"}, allow_redirects=False, timeout=15
    )
    # Newer routers hide private apps behind a 404 rather than redirecting to login.
    assert denied.status_code in (302, 303, 307, 401, 403, 404)
    stack.playwright_login(page)
    page.goto(stack.url, wait_until="domcontentloaded")
    page.locator("button:visible").first.wait_for(timeout=60000)
    assert page.url.startswith(stack.url + "/")
    assert page.evaluate("async () => (await (await fetch('/auth/session')).json()).authenticated")


def test_non_localhost_forwarded_host(stack: OpenhostStack) -> None:
    # The harness zone ends in .localhost, which upstream always allows. Boot the
    # same image with a production-shaped zone and send the headers nginx sees.
    def podman(*args: str) -> str:
        return subprocess.check_output(["podman", *args], text=True, timeout=60).strip()

    image = podman("inspect", "--format", "{{.Image}}", stack.container_name)
    container = podman(
        "run", "-d", "-p", "127.0.0.1::8080", "-e", "OPENHOST_APP_NAME=studio",
        "-e", "OPENHOST_ZONE_DOMAIN=demo.example.org", image,
    )
    try:
        url = f"http://{podman('port', container, '8080/tcp')}/auth/session"
        headers = {"X-OpenHost-Is-Owner": "true", "X-Forwarded-Host": "studio.demo.example.org"}
        deadline = time.monotonic() + 120
        while True:
            try:
                response = requests.get(url, headers=headers, timeout=10)
                if response.status_code == 200 and COLD_START_MARKER not in response.text:
                    assert response.json()["authenticated"] is True
                    break
                assert response.status_code != 403, response.text[:300]
            except requests.ConnectionError:
                pass
            assert time.monotonic() < deadline, "public host never became ready"
            time.sleep(1)
        headers["X-Forwarded-Host"] = "other.demo.example.org"
        assert requests.get(url, headers=headers, timeout=10).status_code == 403
    finally:
        podman("rm", "-fv", container)


def test_container_refuses_requests_without_owner_header(stack: OpenhostStack) -> None:
    _get_json_when_ready(stack, "/auth/session")
    # stack.app_url bypasses the router, so nothing stamps the owner header.
    anonymous = requests.get(f"{stack.app_url}/api/fs/home", timeout=30)
    assert anonymous.status_code == 403, (
        f"expected 403 without the owner header: {anonymous.status_code}: {anonymous.text[:300]}"
    )
    not_owner = requests.get(f"{stack.app_url}/api/fs/home", headers={"X-OpenHost-Is-Owner": "false"}, timeout=30)
    assert not_owner.status_code == 403, (
        f"expected 403 for a non-owner: {not_owner.status_code}: {not_owner.text[:300]}"
    )
    owner = requests.get(f"{stack.app_url}/api/fs/home", headers={"X-OpenHost-Is-Owner": "true"}, timeout=30)
    assert owner.status_code == 200, f"owner header should be let through: {owner.status_code}: {owner.text[:300]}"


def test_settings_are_stored_under_app_data(stack: OpenhostStack) -> None:
    _get_json_when_ready(stack, "/auth/session")
    theme = f"harness-theme-{int(time.time())}"
    response = stack.owner_session.put(f"{stack.url}/api/config/settings", json={"themeId": theme}, timeout=30)
    assert response.status_code == 200, f"saving settings failed: {response.status_code}: {response.text[:300]}"
    settings_file = stack.data_dir / "home" / ".config" / "openchamber" / "settings.json"
    # The file is owned by the container's app user, so read it inside podman's user namespace.
    result = subprocess.run(["podman", "unshare", "cat", str(settings_file)], capture_output=True, text=True)
    assert result.returncode == 0, f"{settings_file} not found under app data: {result.stderr}{_logs(stack)}"
    assert json.loads(result.stdout).get("themeId") == theme, (
        f"setting not persisted to {settings_file}: {result.stdout[:500]}"
    )
    # pasta can briefly retain the forwarded port after stop. Retry only that
    # bind failure, without stopping the container a second time.
    subprocess.run(["podman", "stop", stack.container_name], check=True, timeout=60)
    for attempt in range(4):
        start = subprocess.run(["podman", "start", stack.container_name], capture_output=True, text=True, timeout=60)
        if start.returncode == 0:
            break
        if attempt == 3 or "pasta failed" not in start.stderr or "Address already in use" not in start.stderr:
            raise AssertionError(f"podman start failed: {start.stderr}")
        time.sleep(1)
    assert _get_json_when_ready(stack, "/api/config/settings").get("themeId") == theme
    assert _get_json_when_ready(stack, "/auth/session").get("authenticated") is True


def test_private_relay_is_off(stack: OpenhostStack) -> None:
    status = _get_json_when_ready(stack, "/api/openchamber/relay/status")
    assert status.get("relayUrlLocked") is True and "openchamber.dev" not in str(status.get("relayUrl")), (
        f"relay endpoint is not pinned away from the hosted relay: {status}"
    )
    enable = stack.owner_session.post(f"{stack.url}/api/openchamber/relay/enable", json={}, timeout=30)
    assert enable.status_code == 403, f"turning on the relay was not refused: {enable.status_code}: {enable.text[:300]}"


def _connected_providers(providers: Any) -> list[str]:
    """Provider ids OpenCode has credentials for. OpenCode 2 lists only those, as {"data": [{"id": ...}]}."""
    if not isinstance(providers, dict):
        return []
    return [p.get("id") for p in providers.get("data", []) if isinstance(p, dict)]


def test_anthropic_key_from_secrets_reaches_agent(stack: OpenhostStack) -> None:
    deadline = time.monotonic() + 180
    providers: Any = None
    while time.monotonic() < deadline:
        providers = _get_json_when_ready(stack, "/api/provider")
        if "anthropic" in _connected_providers(providers):
            return
        time.sleep(3)
    raise AssertionError(f"anthropic not connected in OpenCode (providers={providers}){_logs(stack)}")
