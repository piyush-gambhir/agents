import inspect
import sys
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, Mock, create_autospec

import pytest

from livekit import rtc
from livekit.agents.beta.workflows import TwilioConnectorWarmTransferTask, warm_transfer

pytestmark = [pytest.mark.unit, pytest.mark.no_concurrent]

CALLER_NUMBER = "+15555550101"
TWILIO_NUMBER = "+15555550102"
HUMAN_NUMBER = "+15555550103"
CALL_TOKEN = "opaque-call-token+with/encoding=="
CONNECT_URL = "wss://connector.example.test/stream?one=1&two=2"


class FakeTwilioRestException(Exception):
    def __init__(self, status: int, code: int) -> None:
        super().__init__("Twilio rejected the call")
        self.status = status
        self.code = code


def token_create(*, to: str, from_: str, twiml: str, call_token: str = "") -> None: ...


def legacy_create(*, to: str, from_: str, twiml: str) -> None: ...


class TokenCallList:
    create = staticmethod(token_create)


class LegacyCallList:
    create = staticmethod(legacy_create)


@pytest.fixture(autouse=True)
def mock_background_audio(monkeypatch: pytest.MonkeyPatch) -> None:
    # these tests exercise call origination only; no room or audio mixer is started
    monkeypatch.setattr(warm_transfer, "BackgroundAudioPlayer", Mock())


@pytest.fixture
def twilio_sdk(monkeypatch: pytest.MonkeyPatch) -> Any:
    """Install a stub `twilio` package and return the mocked REST client."""

    def install(call_list: type = TokenCallList) -> Mock:
        client = Mock()
        client.calls.create = create_autospec(
            call_list.create, return_value=SimpleNamespace(sid="CA_test_transfer")
        )
        rest = SimpleNamespace(Client=Mock(return_value=client))
        modules = {
            "twilio": SimpleNamespace(rest=rest),
            "twilio.rest": rest,
            "twilio.base.exceptions": SimpleNamespace(TwilioRestException=FakeTwilioRestException),
            "twilio.rest.api.v2010.account.call": SimpleNamespace(CallList=call_list),
        }
        for name, module in modules.items():
            monkeypatch.setitem(sys.modules, name, module)
        return client

    return install


@pytest.fixture
def connector(monkeypatch: pytest.MonkeyPatch) -> AsyncMock:
    connect = AsyncMock(return_value=SimpleNamespace(connect_url=CONNECT_URL))
    ctx = SimpleNamespace(
        api=SimpleNamespace(connector=SimpleNamespace(connect_twilio_call=connect))
    )
    monkeypatch.setattr(warm_transfer, "get_job_context", lambda: ctx)
    return connect


def build_task(**options: str) -> TwilioConnectorWarmTransferTask:
    return TwilioConnectorWarmTransferTask(
        HUMAN_NUMBER,
        twilio_from_number=TWILIO_NUMBER,
        twilio_account_sid="AC_test_account",
        twilio_auth_token="test_auth_token",
        **options,
    )


async def dial(task: TwilioConnectorWarmTransferTask, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(task, "_wait_for_human_agent", AsyncMock())
    await task._originate_human_agent(
        room_name="consult-room", identity="human", room=Mock(spec=rtc.Room)
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("options", "expected_from", "expect_token"),
    [
        (
            {"twilio_call_token": CALL_TOKEN, "original_caller_number": CALLER_NUMBER},
            CALLER_NUMBER,
            True,
        ),
        ({}, TWILIO_NUMBER, False),
        ({"original_caller_number": CALLER_NUMBER}, TWILIO_NUMBER, False),
    ],
    ids=["token-and-original", "no-token", "original-without-token"],
)
async def test_dial_uses_expected_caller_id(
    monkeypatch: pytest.MonkeyPatch,
    twilio_sdk: Any,
    connector: AsyncMock,
    options: dict[str, str],
    expected_from: str,
    expect_token: bool,
) -> None:
    client = twilio_sdk()

    await dial(build_task(**options), monkeypatch)

    connector.assert_awaited_once()
    client.calls.create.assert_called_once()
    kwargs = client.calls.create.call_args.kwargs
    assert kwargs["to"] == HUMAN_NUMBER
    assert kwargs["from_"] == expected_from
    assert ("call_token" in kwargs) is expect_token
    if expect_token:
        assert kwargs["call_token"] == CALL_TOKEN


@pytest.mark.asyncio
@pytest.mark.parametrize("code", [21210, 21212], ids=["unverified-from", "invalid-from"])
async def test_rejected_caller_id_retries_once_without_token(
    monkeypatch: pytest.MonkeyPatch, twilio_sdk: Any, connector: AsyncMock, code: int
) -> None:
    client = twilio_sdk()
    client.calls.create.side_effect = [
        FakeTwilioRestException(400, code),
        SimpleNamespace(sid="CA_retry"),
    ]

    await dial(
        build_task(twilio_call_token=CALL_TOKEN, original_caller_number=CALLER_NUMBER), monkeypatch
    )

    assert client.calls.create.call_count == 2
    first, second = (call.kwargs for call in client.calls.create.call_args_list)
    assert first["from_"] == CALLER_NUMBER
    assert first["call_token"] == CALL_TOKEN
    assert second["from_"] == TWILIO_NUMBER
    assert "call_token" not in second


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("status", "code"), [(400, 21211), (403, 21210), (500, 21210)], ids=["21211", "403", "500"]
)
async def test_other_twilio_errors_propagate_without_retry(
    monkeypatch: pytest.MonkeyPatch, twilio_sdk: Any, connector: AsyncMock, status: int, code: int
) -> None:
    client = twilio_sdk()
    client.calls.create.side_effect = FakeTwilioRestException(status, code)

    with pytest.raises(FakeTwilioRestException):
        await dial(
            build_task(twilio_call_token=CALL_TOKEN, original_caller_number=CALLER_NUMBER),
            monkeypatch,
        )

    client.calls.create.assert_called_once()


def test_call_token_requires_original_caller_number(twilio_sdk: Any) -> None:
    twilio_sdk()

    with pytest.raises(ValueError, match="original_caller_number"):
        build_task(twilio_call_token=CALL_TOKEN)


def test_call_token_requires_recent_twilio_sdk(twilio_sdk: Any) -> None:
    twilio_sdk(LegacyCallList)

    with pytest.raises(RuntimeError, match=r"twilio>=6\.55\.0"):
        build_task(twilio_call_token=CALL_TOKEN, original_caller_number=CALLER_NUMBER)

    # the token-free path stays usable on older SDKs
    build_task(original_caller_number=CALLER_NUMBER)


def test_installed_twilio_sdk_supports_call_token() -> None:
    pytest.importorskip("twilio")
    from twilio.rest.api.v2010.account.call import CallList

    assert "call_token" in inspect.signature(CallList.create).parameters
