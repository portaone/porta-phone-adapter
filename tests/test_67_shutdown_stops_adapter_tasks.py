"""The application stops the adapter's background tasks before it closes the HTTP clients
(WT-2117).

A contacts refresh left running was cut off mid-request when the shared clients were closed,
and opened a new client for the rest of its round, which nothing closed.
"""

import os
import sys

import pytest

_app_path = os.path.join(os.path.dirname(__file__), "..", "app")
sys.path.insert(0, _app_path)

# main.py loads the configured adapter at import time; PortaSwitch needs only these. The
# submodule, not the package: test_40 replaces the package with a stub that lacks the class.
os.environ.setdefault("BSS_ADAPTER_MODULE", "bss.adapters.portaswitch.adapter")
os.environ.setdefault("BSS_ADAPTER_CLASS", "PortaSwitchAdapter")
os.environ.setdefault("PORTASWITCH_ADMIN_API_URL", "https://pbx.example.com")
os.environ.setdefault("PORTASWITCH_ACCOUNT_API_URL", "https://pbx.example.com")
os.environ.setdefault("PORTASWITCH_ADMIN_API_LOGIN", "admin")
os.environ.setdefault("PORTASWITCH_ADMIN_API_TOKEN", "token")
os.environ.setdefault("PORTASWITCH_SIP_SERVER_HOST", "1.2.3.4")

import bss.async_http_api as async_http_api  # noqa: E402
import main  # noqa: E402


class _Adapter:
    def __init__(self, steps, fail=False):
        self.steps = steps
        self.fail = fail

    async def shutdown(self):
        self.steps.append("adapter stopped")
        if self.fail:
            raise RuntimeError("a task refused to stop")


@pytest.fixture
def steps(monkeypatch):
    done = []

    async def close_clients():
        done.append("clients closed")

    monkeypatch.setattr(async_http_api, "close_shared_async_clients", close_clients)
    return done


@pytest.mark.asyncio
async def test_the_adapter_is_stopped_before_the_clients_are_closed(monkeypatch, steps):
    monkeypatch.setattr(main, "bss", _Adapter(steps))

    await main._close_async_http_clients()

    assert steps == ["adapter stopped", "clients closed"]


@pytest.mark.asyncio
async def test_the_clients_are_closed_even_when_stopping_the_adapter_fails(monkeypatch, steps):
    monkeypatch.setattr(main, "bss", _Adapter(steps, fail=True))

    await main._close_async_http_clients()

    assert steps == ["adapter stopped", "clients closed"]
