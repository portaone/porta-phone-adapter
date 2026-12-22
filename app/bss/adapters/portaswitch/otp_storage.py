import base64
import hashlib
import json
import logging
from abc import ABC, abstractmethod
from typing import Any, Optional, Tuple

from cryptography.fernet import Fernet, InvalidToken

from bss.dbs import TiedKeyValue
from .utils import generate_otp_id

#: What retrieve returns for an OTP id it cannot resolve.
NO_OTP: Tuple[None, None, None] = (None, None, None)


class OtpStorage(ABC):
    """Keeps what an OTP sign-in needs between otp-create and otp-verify.

    issue returns the OTP id the adapter hands to Core; retrieve gets
    (i_account, user_id, bss_token) back for it, or NO_OTP.
    """

    @abstractmethod
    def issue(self, i_account: Any, user_id: str, bss_token: Optional[str] = None) -> str:
        pass

    @abstractmethod
    def retrieve(self, otp_id: str) -> Tuple[Any, Optional[str], Optional[str]]:
        pass

    @abstractmethod
    def delete(self, otp_id: str) -> None:
        pass


class OtpStorageInMemory(OtpStorage):
    """Fallback without OTP_SECRET: pending OTPs live in this process's memory, so only
    the adapter instance that sent a code can verify it. Fine for a single instance;
    with several, set OTP_SECRET (OtpStorageInToken)."""

    def __init__(self):
        self._db = TiedKeyValue()
        logging.warning(
            "OTP storage: in-process memory, as OTP_SECRET is not set "
            "(OTP sign-in breaks with more than one adapter instance)"
        )

    def issue(self, i_account: Any, user_id: str, bss_token: Optional[str] = None) -> str:
        otp_id = generate_otp_id()
        self._db[otp_id] = (i_account, user_id, bss_token)
        return otp_id

    def retrieve(self, otp_id: str) -> Tuple[Any, Optional[str], Optional[str]]:
        return self._db.get(otp_id, NO_OTP)

    def delete(self, otp_id: str) -> None:
        self._db.pop(otp_id, None)


class OtpStorageInToken(OtpStorage):
    """Keeps nothing: the OTP id itself carries the record, encrypted and signed.

    The id is a Fernet token (AES-CBC + HMAC-SHA256) under a key derived from
    OTP_SECRET, so every adapter instance sharing that secret can read it and
    nobody without it can read or forge one. Fernet stamps the creation time, which
    gives the TTL. Core keeps the id on its side and never shows it to the app.

    Changing OTP_SECRET voids the OTPs not verified yet; the user asks for a
    new code. An id cannot be revoked, so delete does nothing: whether a code was
    already used is checked by PortaBilling, and Core refuses a used OTP itself.
    """

    #: Ties the derived key to this use, should the secret be reused elsewhere.
    KEY_CONTEXT = "adapter-otp-id:"

    def __init__(self, secret: str, ttl_minutes: int = 30):
        key = hashlib.sha256((self.KEY_CONTEXT + secret).encode("utf-8")).digest()
        self._fernet = Fernet(base64.urlsafe_b64encode(key))
        self._ttl_seconds = ttl_minutes * 60
        logging.info(f"OTP storage: none, the OTP id carries the record (valid for {ttl_minutes} min)")

    def issue(self, i_account: Any, user_id: str, bss_token: Optional[str] = None) -> str:
        record = json.dumps({"a": i_account, "u": user_id, "t": bss_token}, separators=(",", ":"))
        return self._fernet.encrypt(record.encode("utf-8")).decode("ascii")

    def retrieve(self, otp_id: str) -> Tuple[Any, Optional[str], Optional[str]]:
        try:
            record = json.loads(self._fernet.decrypt(otp_id.encode("ascii"), ttl=self._ttl_seconds))
            return record["a"], record["u"], record["t"]
        except (InvalidToken, UnicodeError, ValueError, TypeError, KeyError):
            # Expired, made under another OTP_SECRET, or not an id of ours.
            return NO_OTP

    def delete(self, otp_id: str) -> None:
        pass


def configure_otp_storage(settings) -> OtpStorage:
    if settings.SECRET:
        return OtpStorageInToken(settings.SECRET, ttl_minutes=settings.STORAGE_TTL_MINUTES)
    return OtpStorageInMemory()
