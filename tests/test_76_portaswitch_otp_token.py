"""OTP ids that carry the pending sign-in themselves (OtpStorageInToken).

Any adapter instance sharing OTP_SECRET must resolve an id another one issued,
and nothing without that secret may read or forge one.
"""

import os
import sys
import time
from unittest import mock

_app_path = os.path.join(os.path.dirname(__file__), "..", "app")
sys.path.insert(0, _app_path)

os.environ.setdefault("PORTASWITCH_ADMIN_API_URL", "https://pbx.example.com")
os.environ.setdefault("PORTASWITCH_ACCOUNT_API_URL", "https://pbx.example.com")
os.environ.setdefault("PORTASWITCH_ADMIN_API_LOGIN", "admin")
os.environ.setdefault("PORTASWITCH_ADMIN_API_TOKEN", "token")
os.environ.setdefault("PORTASWITCH_SIP_SERVER_HOST", "1.2.3.4")

from bss.adapters.portaswitch.otp_storage import (
    NO_OTP,
    OtpStorageInMemory,
    OtpStorageInToken,
    configure_otp_storage,
)
from bss.adapters.portaswitch.config import OTPSettings

SECRET = "k" * 64
BSS_TOKEN = "admin-session-token-" + "x" * 300


class Settings:
    STORAGE_TTL_MINUTES = 30

    def __init__(self, SECRET=None):
        self.SECRET = SECRET


class TestOtpStorageInToken:
    def test_another_instance_resolves_the_id(self):
        otp_id = OtpStorageInToken(SECRET).issue(102398, "555002", BSS_TOKEN)

        assert OtpStorageInToken(SECRET).retrieve(otp_id) == (102398, "555002", BSS_TOKEN)

    def test_no_admin_session(self):
        otp_id = OtpStorageInToken(SECRET).issue(7, "a@example.com")

        assert OtpStorageInToken(SECRET).retrieve(otp_id) == (7, "a@example.com", None)

    def test_the_id_does_not_show_the_record(self):
        otp_id = OtpStorageInToken(SECRET).issue(102398, "555002", BSS_TOKEN)

        assert "555002" not in otp_id and "admin-session" not in otp_id

    def test_another_secret_cannot_read_it(self):
        otp_id = OtpStorageInToken(SECRET).issue(102398, "555002", BSS_TOKEN)

        assert OtpStorageInToken("other" * 13).retrieve(otp_id) == NO_OTP

    def test_a_changed_id_is_refused(self):
        otp_id = OtpStorageInToken(SECRET).issue(102398, "555002", BSS_TOKEN)
        position = len(otp_id) // 2
        forged = otp_id[:position] + ("A" if otp_id[position] != "A" else "B") + otp_id[position + 1 :]

        assert OtpStorageInToken(SECRET).retrieve(forged) == NO_OTP

    def test_garbage_and_old_ids_are_refused(self):
        storage = OtpStorageInToken(SECRET)

        for otp_id in ("", "otp-1", "a" * 64, "Ж", "gAAAAA" + "=" * 10):
            assert storage.retrieve(otp_id) == NO_OTP

    def test_expires_after_the_ttl(self):
        storage = OtpStorageInToken(SECRET, ttl_minutes=30)
        otp_id = storage.issue(102398, "555002")
        now = time.time()

        with mock.patch("time.time", return_value=now + 29 * 60):
            assert storage.retrieve(otp_id)[0] == 102398
        with mock.patch("time.time", return_value=now + 31 * 60):
            assert storage.retrieve(otp_id) == NO_OTP

    def test_delete_keeps_nothing_to_delete(self):
        storage = OtpStorageInToken(SECRET)
        otp_id = storage.issue(102398, "555002")

        storage.delete(otp_id)

        assert storage.retrieve(otp_id)[0] == 102398


class TestConfigureOtpStorage:
    def test_otp_secret_gives_token_ids(self):
        assert isinstance(configure_otp_storage(Settings(SECRET=SECRET)), OtpStorageInToken)

    def test_without_it_memory(self):
        assert isinstance(configure_otp_storage(Settings()), OtpStorageInMemory)
        assert isinstance(configure_otp_storage(Settings(SECRET="")), OtpStorageInMemory)

    def test_read_from_otp_secret_env(self, monkeypatch):
        monkeypatch.setenv("OTP_SECRET", SECRET)
        assert OTPSettings().SECRET == SECRET
