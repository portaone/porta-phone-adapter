"""Which channel the OTP sign-in code goes by (WT-2443).

`PORTASWITCH_OTP_DELIVERY_CHANNELS` is an ordered list of `sms` and `email`. The code
goes by the first channel PortaBilling can reach the account on: a channel is skipped
only when `create_otp` refuses it for a missing recipient, which PortaBilling reports
with its own faults, and a refused try leaves no code behind. Any other error ends the
request as before. The default, `email`, keeps what every instance did until now.
"""

import os
import sys
import types

import pytest
from pydantic import ValidationError

_app_path = os.path.join(os.path.dirname(__file__), "..", "app")
sys.path.insert(0, _app_path)

# PortaSwitchSettings is instantiated at import time and its URL/credential fields are
# mandatory; supply throwaway values before importing the adapter.
os.environ.setdefault("PORTASWITCH_ADMIN_API_URL", "https://pbx.example.com")
os.environ.setdefault("PORTASWITCH_ACCOUNT_API_URL", "https://pbx.example.com")
os.environ.setdefault("PORTASWITCH_ADMIN_API_LOGIN", "admin")
os.environ.setdefault("PORTASWITCH_ADMIN_API_TOKEN", "token")
os.environ.setdefault("PORTASWITCH_SIP_SERVER_HOST", "1.2.3.4")

from bss.adapters.portaswitch.adapter import PortaSwitchAdapter
from bss.adapters.portaswitch.api.admin import AdminAPI
from bss.adapters.portaswitch.config import PortaSwitchSettings
from bss.models import DeliveryChannel
from bss.types import UserInfo
from report_error import WebTritErrorException

ACCOUNT_ID = "551152839636"
I_ACCOUNT = 102398
ENV_EMAIL = "pbx@example.com"
NO_PHONE = "Server.AccessControl.empty_rec_phone_num"
NO_EMAIL = "Server.AccessControl.empty_rec_and_bcc"

SMS = DeliveryChannel.sms
EMAIL = DeliveryChannel.email


def fault(code, status=500):
    return WebTritErrorException(
        status,
        error_message="fault",
        bss_response_trace={"status_code": status, "response_content": {"faultcode": code, "faultstring": "x"}},
    )


# --------------------------------------------------------------------------- #
# The setting
# --------------------------------------------------------------------------- #


class TestSetting:
    def test_default_is_email(self, monkeypatch):
        monkeypatch.delenv("PORTASWITCH_OTP_DELIVERY_CHANNELS", raising=False)

        assert PortaSwitchSettings().OTP_DELIVERY_CHANNELS == [EMAIL]

    @pytest.mark.parametrize(
        "value, expected",
        [
            ("sms;email", [SMS, EMAIL]),
            ("email;sms", [EMAIL, SMS]),
            ("sms", [SMS]),
            ("email", [EMAIL]),
            (" SMS ; Email ", [SMS, EMAIL]),
            ("sms;sms;email", [SMS, EMAIL]),
            ("sms;;email;", [SMS, EMAIL]),
            ('["sms", "email"]', [SMS, EMAIL]),
        ],
    )
    def test_env_value_is_read_in_order(self, monkeypatch, value, expected):
        monkeypatch.setenv("PORTASWITCH_OTP_DELIVERY_CHANNELS", value)

        assert PortaSwitchSettings().OTP_DELIVERY_CHANNELS == expected

    @pytest.mark.parametrize("value", ["", "   ", ";", "null"])
    def test_blank_value_is_the_default(self, monkeypatch, value):
        # The chart renders an unset value as "". pydantic-settings reads a JSON null as unset.
        monkeypatch.setenv("PORTASWITCH_OTP_DELIVERY_CHANNELS", value)

        assert PortaSwitchSettings().OTP_DELIVERY_CHANNELS == [EMAIL]

    @pytest.mark.parametrize("value", ["sms,email", "mail", "call", "other", "sms;whatsapp", '{"sms": 1}'])
    def test_unknown_value_fails_start_up(self, monkeypatch, value):
        monkeypatch.setenv("PORTASWITCH_OTP_DELIVERY_CHANNELS", value)

        with pytest.raises(ValidationError):
            PortaSwitchSettings()

    def test_list_value_is_accepted(self):
        assert PortaSwitchSettings(OTP_DELIVERY_CHANNELS=["sms", EMAIL]).OTP_DELIVERY_CHANNELS == [SMS, EMAIL]


# --------------------------------------------------------------------------- #
# generate_otp
# --------------------------------------------------------------------------- #


class FakeAdminAPI:
    """The admin realm; `refusals` maps a channel to the fault create_otp raises for it."""

    def __init__(self, refusals=None, success=1):
        self.calls = []
        self.created = []
        self._refusals = refusals or {}
        self._success = success

    async def get_account_info(self, **params):
        self.calls.append("get_account_info")
        return {"account_info": {"i_account": I_ACCOUNT, "id": ACCOUNT_ID}}

    async def create_otp(self, i_account, delivery_channel):
        self.calls.append("create_otp")
        self.created.append((i_account, delivery_channel))
        if delivery_channel in self._refusals:
            raise self._refusals[delivery_channel]
        return {"success": self._success}

    def current_access_token(self):
        return None

    async def get_env_info(self):
        self.calls.append("get_env_info")
        return {"email": ENV_EMAIL}


class FakeOTPStorage:
    def __init__(self):
        self.stored = []

    def issue(self, i_account, user_id, bss_token=None):
        otp_id = f"otp-{len(self.stored)}"
        self.stored.append((otp_id, i_account, user_id))
        return otp_id


def adapter(channels, refusals=None, success=1):
    subject = object.__new__(PortaSwitchAdapter)
    subject._admin_api = FakeAdminAPI(refusals, success)
    subject._otp_storage = FakeOTPStorage()
    subject._init_env_email_cache_state()
    subject._portaswitch_settings = types.SimpleNamespace(
        ALLOWED_ADDONS=[], ADMIN_API_TOKEN="token", OTP_DELIVERY_CHANNELS=list(channels)
    )
    return subject


async def request_otp(subject):
    return await subject.generate_otp(UserInfo(user_id=ACCOUNT_ID))


class TestGenerateOtp:
    @pytest.mark.asyncio
    async def test_email_alone_is_what_it_always_was(self):
        subject = adapter([EMAIL])

        response = await request_otp(subject)

        assert subject._admin_api.created == [(I_ACCOUNT, EMAIL)]
        assert response.delivery_channel == EMAIL
        assert response.delivery_from == ENV_EMAIL
        assert len(subject._otp_storage.stored) == 1

    @pytest.mark.asyncio
    async def test_sms_alone_sends_an_sms_with_no_sender_address(self):
        subject = adapter([SMS])

        response = await request_otp(subject)

        assert subject._admin_api.created == [(I_ACCOUNT, SMS)]
        assert response.delivery_channel == SMS
        assert response.delivery_from is None
        # No email can be used, so its sender is not read either.
        assert "get_env_info" not in subject._admin_api.calls

    @pytest.mark.asyncio
    async def test_first_channel_wins_when_the_account_has_its_recipient(self):
        subject = adapter([SMS, EMAIL])

        response = await request_otp(subject)

        assert subject._admin_api.created == [(I_ACCOUNT, SMS)]
        assert response.delivery_channel == SMS
        assert response.delivery_from is None

    @pytest.mark.asyncio
    async def test_account_without_a_phone_gets_the_email(self):
        subject = adapter([SMS, EMAIL], refusals={SMS: fault(NO_PHONE)})

        response = await request_otp(subject)

        assert subject._admin_api.created == [(I_ACCOUNT, SMS), (I_ACCOUNT, EMAIL)]
        assert response.delivery_channel == EMAIL
        assert response.delivery_from == ENV_EMAIL
        assert len(subject._otp_storage.stored) == 1

    @pytest.mark.asyncio
    async def test_account_without_an_email_gets_the_sms(self):
        subject = adapter([EMAIL, SMS], refusals={EMAIL: fault(NO_EMAIL)})

        response = await request_otp(subject)

        assert subject._admin_api.created == [(I_ACCOUNT, EMAIL), (I_ACCOUNT, SMS)]
        assert response.delivery_channel == SMS
        assert response.delivery_from is None

    @pytest.mark.asyncio
    async def test_sender_address_is_read_before_any_code_is_sent(self):
        # A failed or slow read after a code went out would make the client retry and
        # the user get a second code (WT-1663).
        subject = adapter([SMS, EMAIL], refusals={SMS: fault(NO_PHONE)})

        await request_otp(subject)

        calls = subject._admin_api.calls
        assert calls.index("get_env_info") < calls.index("create_otp")

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "channels, refusals",
        [
            ([SMS, EMAIL], {SMS: fault(NO_PHONE), EMAIL: fault(NO_EMAIL)}),
            ([SMS], {SMS: fault(NO_PHONE)}),
            ([EMAIL], {EMAIL: fault(NO_EMAIL)}),
        ],
    )
    async def test_no_reachable_channel_is_delivery_channel_unspecified(self, channels, refusals):
        subject = adapter(channels, refusals=refusals)

        with pytest.raises(WebTritErrorException) as error:
            await request_otp(subject)

        assert error.value.status_code == 422
        assert error.value.code == "delivery_channel_unspecified"
        assert [channel for _, channel in subject._admin_api.created] == channels
        assert subject._otp_storage.stored == []

    @pytest.mark.asyncio
    async def test_another_fault_is_not_retried_on_the_next_channel(self):
        refused = fault("Server.AccessControl.some_other_fault")
        subject = adapter([SMS, EMAIL], refusals={SMS: refused})

        with pytest.raises(WebTritErrorException) as error:
            await request_otp(subject)

        assert error.value is refused
        assert subject._admin_api.created == [(I_ACCOUNT, SMS)]
        assert subject._otp_storage.stored == []

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "error",
        [
            WebTritErrorException(500, "AccessControl/create_otp timed out"),
            TimeoutError("read timeout"),
        ],
    )
    async def test_an_error_without_a_fault_is_not_retried_on_the_next_channel(self, error):
        # No answer from the switch says nothing about the recipient: the code may have gone out.
        subject = adapter([SMS, EMAIL], refusals={SMS: error})

        with pytest.raises(type(error)) as raised:
            await request_otp(subject)

        assert raised.value is error
        assert subject._admin_api.created == [(I_ACCOUNT, SMS)]
        assert subject._otp_storage.stored == []

    @pytest.mark.asyncio
    async def test_the_last_channel_failing_otherwise_reports_its_own_error(self):
        refused = fault("Server.AccessControl.some_other_fault")
        subject = adapter([SMS, EMAIL], refusals={SMS: fault(NO_PHONE), EMAIL: refused})

        with pytest.raises(WebTritErrorException) as error:
            await request_otp(subject)

        assert error.value is refused
        assert subject._admin_api.created == [(I_ACCOUNT, SMS), (I_ACCOUNT, EMAIL)]
        assert subject._otp_storage.stored == []

    @pytest.mark.asyncio
    async def test_unsuccessful_answer_is_not_retried_on_the_next_channel(self):
        subject = adapter([SMS, EMAIL], success=0)

        with pytest.raises(WebTritErrorException):
            await request_otp(subject)

        assert subject._admin_api.created == [(I_ACCOUNT, SMS)]
        assert subject._otp_storage.stored == []


# --------------------------------------------------------------------------- #
# AdminAPI.create_otp
# --------------------------------------------------------------------------- #


@pytest.mark.asyncio
@pytest.mark.parametrize("channel, notification_type", [(EMAIL, "mail"), (SMS, "sms")])
async def test_create_otp_names_the_channel_as_portabilling_does(channel, notification_type):
    sent = []

    async def send_request(**request):
        sent.append(request)
        return {"success": 1}

    api = object.__new__(AdminAPI)
    api._send_request = send_request

    await api.create_otp(I_ACCOUNT, channel)

    assert sent[0]["params"] == {
        "send_to": "account",
        "id": I_ACCOUNT,
        "notification_type": notification_type,
        "operation": "General",
    }
