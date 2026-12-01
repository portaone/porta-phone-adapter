"""Which SIP response code stands for which reason of refusing an outgoing call.

PortaSIP answers every refusal with 403 unless the account's Voice calls service policy
overrides the code per billing explanation (`sip.response_code_overrides`). The adapter
reads the policy of the account, turns its rules around to code -> cause and reports only
the codes that mean one cause. Both reads are cached; a failed read serves the last answer,
and fails the request when there is none, so Core never keeps "no mapping" by mistake.
"""

import asyncio
import json
import os
import sys
import types

import pytest

_app_path = os.path.join(os.path.dirname(__file__), "..", "app")
sys.path.insert(0, _app_path)

# PortaSwitchSettings is instantiated at import time and its URL/credential fields are
# mandatory; supply throwaway values before importing the adapter. main.py loads the
# configured adapter at import time too - the submodule, not the package, because another
# test module replaces the package with a stub that lacks the class.
os.environ.setdefault("BSS_ADAPTER_MODULE", "bss.adapters.portaswitch.adapter")
os.environ.setdefault("BSS_ADAPTER_CLASS", "PortaSwitchAdapter")
os.environ.setdefault("PORTASWITCH_ADMIN_API_URL", "https://pbx.example.com")
os.environ.setdefault("PORTASWITCH_ACCOUNT_API_URL", "https://pbx.example.com")
os.environ.setdefault("PORTASWITCH_ADMIN_API_LOGIN", "admin")
os.environ.setdefault("PORTASWITCH_ADMIN_API_TOKEN", "token")
os.environ.setdefault("PORTASWITCH_SIP_SERVER_HOST", "1.2.3.4")

from fastapi.security import HTTPAuthorizationCredentials
from fastapi.testclient import TestClient

import main
from app_config import AppConfig
from bss.adapters import BSSAdapter
from bss.adapters.portaswitch import adapter as adapter_module
from bss.adapters.portaswitch import config as config_module
from bss.adapters.portaswitch.config import PortaSwitchSettings
from bss.adapters.portaswitch.adapter import PortaSwitchAdapter
from bss.adapters.portaswitch.serializer import CALL_OUTCOME_CODES, CALL_REFUSAL_CAUSE_EXPLANATIONS, Serializer
from bss.types import Capabilities, CallRefusalCause, SessionInfo, UserCallRefusalCausesResponse, UserInfo
from report_error import WebTritErrorException

POLICY_TTL = config_module.DEFAULT_CALL_REFUSAL_POLICY_CACHE_TTL
CAUSES_TTL = config_module.DEFAULT_CALL_REFUSAL_CAUSES_CACHE_TTL
MAX_STALE = adapter_module.CALL_REFUSAL_CAUSES_MAX_STALE

ACCOUNT = 1001
OTHER_ACCOUNT = 1002
POLICY = 247


def rule(explanation, code):
    return json.dumps({"id": explanation, "sip_response_code": code})


def policy(*rules):
    return {
        "i_service_policy": POLICY,
        "i_service_type": 3,
        "attributes": [
            {"group_name": "sip", "name": "response_code_overrides", "i_sp_attribute": 153, "values": list(rules)}
        ],
    }


def features(i_service_policy):
    """The service features of an account, the way PortaSwitch reports a policy or the lack of one."""
    return [
        {"name": "call_recording", "effective_flag_value": "Y", "attributes": []},
        {
            "name": "voice_service_policy",
            "flag_value": "^",
            "effective_flag_value": "N" if i_service_policy is None else "Y",
            "attributes": [{"name": "id", "values": [None], "effective_values": [i_service_policy]}],
        },
    ]


DEFAULT_POLICY = policy(rule("cld_blocked", 499), rule("zero_balance", 402))


class FakeAdminAPI:
    def __init__(self, account_policies=None, policies=None):
        self.account_policies = {ACCOUNT: POLICY} if account_policies is None else account_policies
        self.policies = {POLICY: DEFAULT_POLICY} if policies is None else policies
        self.account_fail = None
        self.policy_fail = None
        self.account_reads = []
        self.policy_reads = []

    async def get_account_service_features(self, i_account):
        self.account_reads.append(i_account)
        if self.account_fail:
            raise self.account_fail
        return {
            "account_info": {
                "i_account": i_account,
                "service_features": features(self.account_policies.get(i_account)),
            }
        }

    async def get_service_policy_info(self, i_service_policy):
        self.policy_reads.append(i_service_policy)
        if self.policy_fail:
            raise self.policy_fail
        return {"service_policy_info": self.policies[i_service_policy]}


class FakeAccountAPI:
    """The account realm: the route must not need it - the session names the account."""

    def __init__(self):
        self.account_reads = []

    async def get_account_info(self, access_token):
        self.account_reads.append(access_token)
        raise RuntimeError("the account realm was asked")


def adapter(policy_ttl=POLICY_TTL, causes_ttl=CAUSES_TTL, **admin):
    subject = object.__new__(PortaSwitchAdapter)
    subject._init_call_refusal_causes_cache_state()
    subject._portaswitch_settings = types.SimpleNamespace(
        CALL_REFUSAL_POLICY_CACHE_TTL=policy_ttl, CALL_REFUSAL_CAUSES_CACHE_TTL=causes_ttl
    )
    subject._admin_api = FakeAdminAPI(**admin)
    subject._account_api = FakeAccountAPI()
    return subject


async def causes(subject, i_account=ACCOUNT, token=None):
    """The route's answer for the account, as Core receives it."""
    response = await subject.retrieve_call_refusal_causes(
        SessionInfo(user_id=str(i_account), access_token=token or str(i_account)), UserInfo(user_id=str(i_account))
    )
    return response.model_dump(mode="json")["items"]


def items_of(*rules):
    return [item.model_dump() for item in Serializer.get_call_refusal_causes(policy(*rules))]


@pytest.fixture
def clock(monkeypatch):
    now = [1000.0]
    monkeypatch.setattr(adapter_module.time, "monotonic", lambda: now[0])
    return now


class TestTurningThePolicyAround:
    def test_each_code_gets_the_cause_of_its_explanation(self):
        assert items_of(rule("cld_blocked", 499), rule("zero_balance", 402)) == [
            {"code": 402, "cause": "payment_required"},
            {"code": 499, "cause": "destination_not_covered"},
        ]

    def test_every_explanation_of_the_table_is_known(self):
        for cause, explanations in CALL_REFUSAL_CAUSE_EXPLANATIONS.items():
            for explanation in explanations:
                assert items_of(rule(explanation, 499)) == [{"code": 499, "cause": cause}]

    def test_explanations_of_one_cause_may_share_a_code(self):
        assert items_of(rule("zero_balance", 402), rule("credit_limit", 402), rule("funds_locked", 402)) == [
            {"code": 402, "cause": "payment_required"}
        ]

    def test_one_cause_may_have_several_codes(self):
        assert items_of(rule("zero_balance", 402), rule("insufficient_balance", 498)) == [
            {"code": 402, "cause": "payment_required"},
            {"code": 498, "cause": "payment_required"},
        ]

    @pytest.mark.parametrize("code", sorted(CALL_OUTCOME_CODES))
    def test_a_code_of_an_ordinary_call_outcome_is_never_reported(self, code):
        # A callee offline (480), busy (486) or not answering (408) ends the call with
        # the same code, and Core would name the billing reason for it.
        assert items_of(rule("zero_balance", code), rule("cld_blocked", 499)) == [
            {"code": 499, "cause": "destination_not_covered"}
        ]

    @pytest.mark.parametrize("explanation", ["cld_blocked", "zero_balance"])
    def test_the_code_of_every_other_refusal_is_never_reported(self, explanation):
        # 403 is what PortaSIP answers for every reason the policy does not override, so a
        # rule that names 403 for one reason does not make 403 mean that reason.
        assert items_of(rule(explanation, 403), rule("credit_limit", 402)) == [
            {"code": 402, "cause": "payment_required"}
        ]

    def test_an_explanation_without_a_cause_gives_nothing(self):
        assert items_of(rule("cld_barred", 603)) == []

    def test_a_code_of_two_causes_is_left_out(self):
        assert items_of(rule("cld_blocked", 499), rule("zero_balance", 499), rule("credit_limit", 402)) == [
            {"code": 402, "cause": "payment_required"}
        ]

    def test_a_code_shared_with_an_explanation_without_a_cause_is_left_out(self):
        assert items_of(rule("zero_balance", 402), rule("cld_barred", 402), rule("cld_blocked", 499)) == [
            {"code": 499, "cause": "destination_not_covered"}
        ]

    @pytest.mark.parametrize(
        "malformed",
        [
            "not json",
            "[402]",
            '"zero_balance"',
            json.dumps({"id": "zero_balance"}),
            json.dumps({"sip_response_code": 402}),
            json.dumps({"id": "zero_balance", "sip_response_code": "payment"}),
            json.dumps({"id": "zero_balance", "sip_response_code": None}),
            json.dumps({"id": "zero_balance", "sip_response_code": True}),
            json.dumps({"id": 7, "sip_response_code": 402}),
            None,
            402,
        ],
    )
    def test_a_rule_that_cannot_be_read_is_skipped(self, malformed):
        assert items_of(malformed, rule("cld_blocked", 499)) == [{"code": 499, "cause": "destination_not_covered"}]

    @pytest.mark.parametrize("code", [0, 200, 399, 700, -402])
    def test_a_code_that_is_not_a_sip_failure_is_skipped(self, code):
        assert items_of(rule("zero_balance", code), rule("cld_blocked", 499)) == [
            {"code": 499, "cause": "destination_not_covered"}
        ]

    @pytest.mark.parametrize("code", [400, 699])
    def test_the_edges_of_the_range_are_kept(self, code):
        assert items_of(rule("zero_balance", code)) == [{"code": code, "cause": "payment_required"}]

    def test_a_policy_that_overrides_nothing_gives_nothing(self):
        assert Serializer.get_call_refusal_causes({"i_service_policy": POLICY, "attributes": []}) == []
        assert Serializer.get_call_refusal_causes({"i_service_policy": POLICY}) == []
        assert items_of() == []

    def test_other_attributes_of_the_policy_are_not_read(self):
        info = policy(rule("cld_blocked", 499))
        info["attributes"].insert(0, {"group_name": "sip", "name": "other", "values": [rule("zero_balance", 402)]})
        info["attributes"].append(
            {"group_name": "other", "name": "response_code_overrides", "values": [rule("zero_balance", 402)]}
        )

        assert [item.model_dump() for item in Serializer.get_call_refusal_causes(info)] == [
            {"code": 499, "cause": "destination_not_covered"}
        ]


class TestThePolicyOfTheAccount:
    def test_the_policy_in_effect(self):
        assert Serializer.voice_service_policy_id({"service_features": features(POLICY)}) == POLICY

    def test_an_account_without_a_policy(self):
        assert Serializer.voice_service_policy_id({"service_features": features(None)}) is None

    def test_an_account_without_the_feature(self):
        assert Serializer.voice_service_policy_id({"service_features": []}) is None
        assert Serializer.voice_service_policy_id({}) is None


class TestTheAnswer:
    @pytest.mark.asyncio
    async def test_the_codes_of_the_accounts_policy(self):
        subject = adapter()

        assert await causes(subject) == [
            {"code": 402, "cause": "payment_required"},
            {"code": 499, "cause": "destination_not_covered"},
        ]
        assert subject._admin_api.account_reads == [ACCOUNT]
        assert subject._admin_api.policy_reads == [POLICY]

    @pytest.mark.asyncio
    async def test_an_account_without_a_policy_has_no_items(self):
        subject = adapter(account_policies={})

        assert await causes(subject) == []
        assert subject._admin_api.policy_reads == []

    @pytest.mark.asyncio
    async def test_a_policy_without_overrides_has_no_items(self):
        subject = adapter(policies={POLICY: {"i_service_policy": POLICY, "attributes": []}})

        assert await causes(subject) == []


class TestCache:
    @pytest.mark.asyncio
    async def test_the_second_request_reads_nothing(self, clock):
        subject = adapter()

        first = await causes(subject)
        clock[0] += CAUSES_TTL - 1
        assert await causes(subject) == first

        assert subject._admin_api.account_reads == [ACCOUNT]
        assert subject._admin_api.policy_reads == [POLICY]

    @pytest.mark.asyncio
    async def test_an_account_without_a_policy_is_remembered_too(self):
        subject = adapter(account_policies={})

        await causes(subject)
        await causes(subject)

        assert subject._admin_api.account_reads == [ACCOUNT]

    @pytest.mark.asyncio
    async def test_one_policy_read_serves_every_account_it_is_assigned_to(self):
        subject = adapter(account_policies={ACCOUNT: POLICY, OTHER_ACCOUNT: POLICY})

        assert await causes(subject, ACCOUNT) == await causes(subject, OTHER_ACCOUNT)

        assert subject._admin_api.account_reads == [ACCOUNT, OTHER_ACCOUNT]
        assert subject._admin_api.policy_reads == [POLICY]

    @pytest.mark.asyncio
    async def test_both_are_read_again_once_they_expire(self, clock):
        subject = adapter()
        await causes(subject)

        clock[0] += max(POLICY_TTL, CAUSES_TTL) + 1
        subject._admin_api.policies = {POLICY: policy(rule("zero_balance", 498))}

        assert await causes(subject) == [{"code": 498, "cause": "payment_required"}]
        assert subject._admin_api.account_reads == [ACCOUNT, ACCOUNT]
        assert subject._admin_api.policy_reads == [POLICY, POLICY]

    @pytest.mark.asyncio
    async def test_the_caches_are_bounded(self, monkeypatch):
        monkeypatch.setattr(adapter_module, "CALL_REFUSAL_CAUSES_CACHE_MAX", 2)
        subject = adapter(
            account_policies={1: 11, 2: 12, 3: 13},
            policies={11: DEFAULT_POLICY, 12: DEFAULT_POLICY, 13: DEFAULT_POLICY},
        )

        for i_account in (1, 2, 3):
            await causes(subject, i_account)

        assert list(subject._call_refusal_policy_cache) == [2, 3]
        assert list(subject._call_refusal_causes_cache) == [12, 13]


class TestCacheSwitchedOff:
    @pytest.mark.asyncio
    async def test_with_both_at_zero_every_request_reads_the_switch(self):
        subject = adapter(policy_ttl=0, causes_ttl=0)

        await causes(subject)
        subject._admin_api.policies = {POLICY: policy(rule("zero_balance", 498))}

        assert await causes(subject) == [{"code": 498, "cause": "payment_required"}]
        assert subject._admin_api.account_reads == [ACCOUNT, ACCOUNT]
        assert subject._admin_api.policy_reads == [POLICY, POLICY]

    @pytest.mark.asyncio
    async def test_a_policy_assigned_right_before_the_call_is_seen_at_once(self):
        subject = adapter(policy_ttl=0, causes_ttl=0, account_policies={})
        assert await causes(subject) == []

        subject._admin_api.account_policies = {ACCOUNT: POLICY}

        assert await causes(subject) == [
            {"code": 402, "cause": "payment_required"},
            {"code": 499, "cause": "destination_not_covered"},
        ]

    @pytest.mark.asyncio
    async def test_each_is_switched_off_on_its_own(self):
        subject = adapter(policy_ttl=0)

        await causes(subject)
        await causes(subject)

        assert subject._admin_api.account_reads == [ACCOUNT, ACCOUNT]
        assert subject._admin_api.policy_reads == [POLICY]

    @pytest.mark.asyncio
    async def test_a_failed_read_still_serves_the_last_answer(self):
        subject = adapter(policy_ttl=0, causes_ttl=0)
        known = await causes(subject)

        subject._admin_api.account_fail = RuntimeError("switch down")
        subject._admin_api.policy_fail = RuntimeError("switch down")

        assert await causes(subject) == known

    @pytest.mark.asyncio
    async def test_a_failed_read_with_nothing_known_still_fails_the_request(self):
        subject = adapter(policy_ttl=0, causes_ttl=0)
        subject._admin_api.policy_fail = RuntimeError("switch down")

        with pytest.raises(WebTritErrorException):
            await causes(subject)


TTL_SETTINGS = ("CALL_REFUSAL_POLICY_CACHE_TTL", "CALL_REFUSAL_CAUSES_CACHE_TTL")


class TestSettings:
    @pytest.mark.parametrize("name", TTL_SETTINGS)
    def test_five_minutes_when_the_deployment_says_nothing(self, monkeypatch, name):
        monkeypatch.delenv(f"PORTASWITCH_{name}", raising=False)

        assert getattr(PortaSwitchSettings(), name) == 300

    @pytest.mark.parametrize("name", TTL_SETTINGS)
    @pytest.mark.parametrize("value, expected", [("5", 5), ("0", 0), (" 45 ", 45)])
    def test_the_value_of_the_deployment_is_read(self, monkeypatch, name, value, expected):
        monkeypatch.setenv(f"PORTASWITCH_{name}", value)

        assert getattr(PortaSwitchSettings(), name) == expected

    def test_each_has_its_own_variable(self, monkeypatch):
        monkeypatch.setenv("PORTASWITCH_CALL_REFUSAL_POLICY_CACHE_TTL", "1")
        monkeypatch.setenv("PORTASWITCH_CALL_REFUSAL_CAUSES_CACHE_TTL", "2")

        settings = PortaSwitchSettings()

        assert settings.CALL_REFUSAL_POLICY_CACHE_TTL == 1
        assert settings.CALL_REFUSAL_CAUSES_CACHE_TTL == 2

    @pytest.mark.parametrize("name", TTL_SETTINGS)
    @pytest.mark.parametrize("value", ["", "   "])
    def test_a_blank_value_means_the_default(self, monkeypatch, name, value):
        monkeypatch.setenv(f"PORTASWITCH_{name}", value)

        assert getattr(PortaSwitchSettings(), name) == 300

    @pytest.mark.parametrize("name", TTL_SETTINGS)
    @pytest.mark.parametrize("value", ["soon", "-1", "1.5"])
    def test_an_invalid_value_fails_start_up(self, monkeypatch, name, value):
        monkeypatch.setenv(f"PORTASWITCH_{name}", value)

        with pytest.raises(ValueError):
            PortaSwitchSettings()


class TestFailedRead:
    @pytest.mark.asyncio
    async def test_a_failed_policy_read_serves_the_last_answer_for_an_hour(self, clock):
        subject = adapter()
        known = await causes(subject)

        clock[0] += MAX_STALE - 1
        subject._admin_api.policy_fail = RuntimeError("switch down")

        assert await causes(subject) == known
        assert subject._admin_api.policy_reads == [POLICY, POLICY]

    @pytest.mark.asyncio
    async def test_an_answer_older_than_that_is_not_served(self, clock):
        subject = adapter()
        await causes(subject)

        clock[0] += MAX_STALE + 1
        subject._admin_api.account_fail = RuntimeError("switch down")
        subject._admin_api.policy_fail = RuntimeError("switch down")

        with pytest.raises(WebTritErrorException) as error:
            await causes(subject)

        assert error.value.code == "external_api_issue"

    @pytest.mark.asyncio
    async def test_a_failed_account_read_serves_the_last_answer_for_an_hour(self, clock):
        subject = adapter()
        known = await causes(subject)

        clock[0] += MAX_STALE - 1
        subject._admin_api.account_fail = RuntimeError("switch down")
        subject._admin_api.policy_fail = RuntimeError("switch down")

        assert await causes(subject) == known

    @pytest.mark.asyncio
    async def test_a_failed_account_read_with_nothing_known_fails_the_request(self):
        subject = adapter()
        subject._admin_api.account_fail = RuntimeError("switch down")

        with pytest.raises(WebTritErrorException) as error:
            await causes(subject)

        assert error.value.status_code == 500
        assert error.value.code == "external_api_issue"
        assert subject._admin_api.policy_reads == []

    @pytest.mark.asyncio
    async def test_a_failed_policy_read_with_nothing_known_fails_the_request(self):
        subject = adapter()
        subject._admin_api.policy_fail = RuntimeError("switch down")

        with pytest.raises(WebTritErrorException) as error:
            await causes(subject)

        assert error.value.status_code == 500

    @pytest.mark.asyncio
    async def test_a_switch_that_does_not_answer_fails_the_request_in_time(self, monkeypatch):
        monkeypatch.setattr(adapter_module, "CALL_REFUSAL_CAUSES_READ_TIMEOUT", 0.05)
        subject = adapter()

        async def hang(i_service_policy):
            await asyncio.sleep(10)

        subject._admin_api.get_service_policy_info = hang

        with pytest.raises(WebTritErrorException):
            await causes(subject)

    @pytest.mark.asyncio
    async def test_it_is_not_tried_again_for_a_while(self, clock):
        subject = adapter()
        subject._admin_api.policy_fail = RuntimeError("switch down")

        with pytest.raises(WebTritErrorException):
            await causes(subject)
        clock[0] += adapter_module.CALL_REFUSAL_CAUSES_RETRY_AFTER - 1
        # Still failing rather than empty: nothing is known, and the switch is not asked.
        with pytest.raises(WebTritErrorException):
            await causes(subject)
        assert subject._admin_api.policy_reads == [POLICY]

        clock[0] += 2
        subject._admin_api.policy_fail = None
        assert await causes(subject) == [
            {"code": 402, "cause": "payment_required"},
            {"code": 499, "cause": "destination_not_covered"},
        ]
        assert subject._admin_api.policy_reads == [POLICY, POLICY]

    @pytest.mark.asyncio
    async def test_the_last_answer_is_served_without_asking_during_that_time(self, clock):
        subject = adapter()
        known = await causes(subject)

        clock[0] += CAUSES_TTL + 1
        subject._admin_api.policy_fail = RuntimeError("switch down")
        await causes(subject)
        clock[0] += adapter_module.CALL_REFUSAL_CAUSES_RETRY_AFTER - 1

        assert await causes(subject) == known
        assert subject._admin_api.policy_reads == [POLICY, POLICY]


def capabilities_of(**config):
    """Capabilities the real PortaSwitch adapter reports under this config."""
    subject = object.__new__(PortaSwitchAdapter)
    subject.config = AppConfig({"Capabilities": config})
    return set(subject.calculate_capabilities())


class TestCapability:
    def test_the_wire_value(self):
        assert Capabilities.call_refusal_causes.value == "callRefusalCauses"

    def test_portaswitch_codes_for_it(self):
        assert Capabilities.call_refusal_causes in PortaSwitchAdapter.CAPABILITIES

    def test_on_when_the_deployment_says_nothing(self):
        assert Capabilities.call_refusal_causes in capabilities_of()

    def test_the_switch_turns_it_off(self):
        assert Capabilities.call_refusal_causes not in capabilities_of(CALL_REFUSAL_CAUSES="0")

    def test_the_option_name_matches_the_env_var(self):
        # AppConfig derives the env var by upper-casing and "_"-joining the path, so the
        # key below is literally what CAPABILITIES_CALL_REFUSAL_CAUSES sets.
        option = BSSAdapter.CONFIG_CAPABILITIES_OPTIONS["CALL_REFUSAL_CAUSES"]

        assert option["option"] == Capabilities.call_refusal_causes
        assert option["default"] is True


class _StubAdapter:
    async def validate_session(self, access_token):
        return SessionInfo(user_id="1", access_token=access_token)

    async def retrieve_call_refusal_causes(self, session, user):
        return UserCallRefusalCausesResponse(items=[CallRefusalCause(code=402, cause="payment_required")])

    def default_id_if_none(self, tenant_id):
        return tenant_id

    def name(self):
        return "stub"

    def version(self):
        return "1"


async def _route(monkeypatch, capabilities):
    monkeypatch.setattr(main, "bss", _StubAdapter())
    monkeypatch.setattr(main, "bss_capabilities", capabilities)
    return await main.get_user_call_refusal_causes(
        auth_data=HTTPAuthorizationCredentials(scheme="Bearer", credentials="token"),
        x_webtrit_tenant_id=None,
    )


class TestRoute:
    def test_it_is_served_next_to_the_other_user_routes(self):
        routes = {route.path: route.methods for route in main.router.routes}

        assert routes["/user/call-refusal-causes"] == {"GET"}

    def test_over_http_it_answers_the_contract(self, monkeypatch):
        monkeypatch.setattr(main, "bss", _StubAdapter())
        monkeypatch.setattr(main, "bss_capabilities", [Capabilities.call_refusal_causes])

        # Not entered as a context manager, so the start-up and shutdown hooks of the
        # application do not run.
        response = TestClient(main.app).get(
            "/api/v1/user/call-refusal-causes", headers={"Authorization": "Bearer token"}
        )

        assert response.status_code == 200
        assert response.json() == {"items": [{"code": 402, "cause": "payment_required"}]}

    def test_over_http_without_the_capability_it_answers_501(self, monkeypatch):
        monkeypatch.setattr(main, "bss", _StubAdapter())
        monkeypatch.setattr(main, "bss_capabilities", [Capabilities.passwordSignin])

        response = TestClient(main.app).get(
            "/api/v1/user/call-refusal-causes", headers={"Authorization": "Bearer token"}
        )

        assert response.status_code == 501

    @pytest.mark.asyncio
    async def test_the_answer_of_the_adapter_is_the_body(self, monkeypatch):
        response = await _route(monkeypatch, [Capabilities.call_refusal_causes])

        assert response.model_dump(mode="json") == {"items": [{"code": 402, "cause": "payment_required"}]}

    @pytest.mark.asyncio
    async def test_without_the_capability_it_is_not_implemented(self, monkeypatch):
        with pytest.raises(WebTritErrorException) as error:
            await _route(monkeypatch, [Capabilities.passwordSignin])

        assert error.value.status_code == 501


class TestTheAccount:
    @pytest.mark.asyncio
    async def test_it_is_the_one_the_session_was_confirmed_for_with_no_read(self):
        subject = adapter()

        await causes(subject)

        assert subject._account_api.account_reads == []
        assert subject._admin_api.account_reads == [ACCOUNT]

    @pytest.mark.asyncio
    async def test_the_claim_of_the_token_is_not_read(self):
        # validate_session confirms the account with PortaBilling (WT-2427); the token's
        # own i_account is unsigned and may name another account.
        subject = adapter()

        await causes(subject, token=str(OTHER_ACCOUNT))

        assert subject._admin_api.account_reads == [ACCOUNT]

