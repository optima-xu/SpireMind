import json

import httpx
import pytest

from spiremind.config import ModelConfig
from spiremind.domain.decision import AgentContext, ProviderError
from spiremind.llm.calculator import CalculatorError, calculate, execute_calculator
from spiremind.llm.client import OpenAIProvider

CTX = AgentContext("x", "Choose JSON", "legal action A", 20, (), ())


@pytest.fixture
def settings(monkeypatch):
    monkeypatch.setenv("SPIREMIND_TEST_KEY", "private-test-secret")
    return ModelConfig(
        model="test-model",
        api_key_env="SPIREMIND_TEST_KEY",
        attempts=1,
        require_exact_model=True,
        calculator_mode="off",
    )


def response(choice, model="test-model"):
    return {
        "model": model,
        "choices": [{"message": {"content": json.dumps(choice)}, "finish_reason": "stop"}],
        "usage": {"prompt_tokens": 20, "completion_tokens": 5},
    }


async def test_generic_wire_contract(settings):
    def handler(req):
        body = json.loads(req.content)
        assert body["model"] == "test-model"
        assert body["max_tokens"] == 600
        assert "max_completion_tokens" not in body
        assert "enable_thinking" not in body
        assert "tools" not in body
        assert "private-test-secret" not in json.dumps(body)
        return httpx.Response(200, json=response({"action_id": "A", "confidence": 0.9, "reason": "ok"}))

    provider = OpenAIProvider(settings, httpx.AsyncClient(transport=httpx.MockTransport(handler)))
    assert (await provider.choose(CTX, {"A"})).choice.action_id == "A"
    assert provider.input_tokens == 20
    await provider.close()


def test_calculator_evaluates_arithmetic_and_rejects_code():
    assert calculate("48 - 11") == "37"
    assert calculate("max(0, 27 - (14 + 9))") == "4"
    assert calculate("(48 - 11) <= 0") == "false"
    assert calculate("1 / 4") == "0.25"
    for expression in ("__import__('os').getenv('SECRET')", "2 ** 1000000", "1 / 0", "[1][0]"):
        with pytest.raises(CalculatorError):
            calculate(expression)
    assert execute_calculator('{"expressions":["48-11","2 ** 4"]}') == [
        {"expression": "48-11", "result": "37"},
        {"expression": "2 ** 4", "error": "unsupported_expression"},
    ]
    assert execute_calculator('{"action_ids":["stale-action"]}') == [{"error": "invalid_arguments"}]


async def test_required_calculator_tool_round_trip(settings):
    required = settings.model_copy(update={"calculator_mode": "required"})
    requests = []

    def handler(req):
        body = json.loads(req.content)
        requests.append(body)
        if len(requests) == 1:
            assert body["tool_choice"] == "required"
            assert body["tools"][0]["function"]["name"] == "calculate"
            return httpx.Response(
                200,
                json={
                    "model": "test-model",
                    "choices": [
                        {
                            "message": {
                                "content": "",
                                "tool_calls": [
                                    {
                                        "id": "call_1",
                                        "type": "function",
                                        "function": {
                                            "name": "calculate",
                                            "arguments": '{"expressions":["48-11"]}',
                                        },
                                    }
                                ],
                            },
                            "finish_reason": "tool_calls",
                        }
                    ],
                    "usage": {"prompt_tokens": 20, "completion_tokens": 5},
                },
            )
        assert body["tool_choice"] == "auto"
        assert body["messages"][-1] == {
            "role": "tool",
            "tool_call_id": "call_1",
            "content": '[{"expression":"48-11","result":"37"}]',
        }
        answer = response({"action_id": "A", "confidence": 0.9, "reason": "37 HP remain"})
        answer["choices"][0]["message"]["content"] = (
            "The arithmetic is complete.\n```json\n" + answer["choices"][0]["message"]["content"] + "\n```"
        )
        return httpx.Response(200, json=answer)

    provider = OpenAIProvider(required, httpx.AsyncClient(transport=httpx.MockTransport(handler)))
    result = await provider.choose(CTX, {"A"})
    assert result.choice.action_id == "A"
    assert result.calculations == ({"expression": "48-11", "result": "37"},)
    assert (result.input_tokens, result.output_tokens) == (40, 10)
    assert provider.calls == 2
    assert provider.calculator_calls == 1
    await provider.close()


async def test_required_calculator_rejects_answer_without_successful_calculation(settings):
    required = settings.model_copy(update={"calculator_mode": "required"})
    provider = OpenAIProvider(
        required,
        httpx.AsyncClient(
            transport=httpx.MockTransport(
                lambda req: httpx.Response(
                    200, json=response({"action_id": "A", "confidence": 0.9, "reason": "48 - 11 is 0"})
                )
            )
        ),
    )
    with pytest.raises(ProviderError, match="invalid_model_response"):
        await provider.choose(CTX, {"A"})
    assert provider.invalid_responses == 1
    await provider.close()


async def test_completion_token_limit_uses_modern_openai_field(settings):
    modern = settings.model_copy(update={"max_completion_tokens": 8192})

    def handler(req):
        body = json.loads(req.content)
        assert body["max_completion_tokens"] == 8192
        assert "max_tokens" not in body
        return httpx.Response(200, json=response({"action_id": "A", "confidence": 0.9, "reason": "ok"}))

    provider = OpenAIProvider(modern, httpx.AsyncClient(transport=httpx.MockTransport(handler)))
    await provider.choose(CTX, {"A"})
    await provider.close()


async def test_provider_forwards_opt_in_thinking_and_records_reasoning(settings):
    thinking = settings.model_copy(
        update={"extra_body": {"enable_thinking": True}, "reasoning_effort": "low"}
    )

    def handler(req):
        body = json.loads(req.content)
        assert body["enable_thinking"] is True
        assert body["reasoning_effort"] == "low"
        data = response({"action_id": "A", "confidence": 0.9, "reason": "ok"})
        data["choices"][0]["message"]["reasoning_content"] = "private chain of thought"
        return httpx.Response(200, json=data)

    provider = OpenAIProvider(thinking, httpx.AsyncClient(transport=httpx.MockTransport(handler)))
    result = await provider.choose(CTX, {"A"})
    assert result.reasoning_present
    assert provider.reasoning_responses == 1
    await provider.close()


@pytest.mark.parametrize(
    "choice",
    [
        {"action_id": "INVENTED", "confidence": 0.9, "reason": "x"},
        {"action_id": "A", "confidence": 2, "reason": "x"},
        {"action_id": "A", "confidence": 0.9, "reason": "x", "params": {"target": "invented"}},
        {"action_id": "A", "confidence": float("nan"), "reason": "x"},
        {"action_id": "A", "confidence": "0.9", "reason": "x"},
        {
            "action_id": "A",
            "confidence": 0.9,
            "reason": "x",
            "strategy_update": {"route_preferences": ["x" * 121]},
        },
    ],
)
async def test_malformed_output_never_executes(settings, choice):
    provider = OpenAIProvider(
        settings,
        httpx.AsyncClient(
            transport=httpx.MockTransport(lambda req: httpx.Response(200, json=response(choice)))
        ),
    )
    with pytest.raises(ProviderError):
        await provider.choose(CTX, {"A"})
    await provider.close()


async def test_exact_model_required(settings):
    provider = OpenAIProvider(
        settings,
        httpx.AsyncClient(
            transport=httpx.MockTransport(
                lambda req: httpx.Response(
                    200, json=response({"action_id": "A", "confidence": 0.9, "reason": "ok"}, "other")
                )
            )
        ),
    )
    with pytest.raises(ProviderError, match="does not match"):
        await provider.choose(CTX, {"A"})
    await provider.close()


async def test_incomplete_response_is_counted_without_exposing_content(settings):
    data = response({"action_id": "A", "confidence": 0.9, "reason": "ok"})
    data["choices"][0]["finish_reason"] = "length"
    provider = OpenAIProvider(
        settings,
        httpx.AsyncClient(transport=httpx.MockTransport(lambda req: httpx.Response(200, json=data))),
    )
    with pytest.raises(ProviderError, match="incomplete_response"):
        await provider.choose(CTX, {"A"})
    assert provider.incomplete_responses == 1
    assert provider.invalid_responses == 0
    await provider.close()


async def test_error_body_is_redacted(settings):
    provider = OpenAIProvider(
        settings,
        httpx.AsyncClient(
            transport=httpx.MockTransport(lambda req: httpx.Response(401, text="private-test-secret"))
        ),
    )
    with pytest.raises(ProviderError) as error:
        await provider.choose(CTX, {"A"})
    assert "private-test-secret" not in str(error.value)
    await provider.close()


@pytest.mark.parametrize(
    "payload",
    [
        None,
        [],
        {},
        {"choices": []},
        {"choices": [None]},
        {"choices": [{"message": None}]},
        {"choices": [{"message": {"content": None}}]},
    ],
)
async def test_malformed_response_envelopes_use_provider_error(settings, payload):
    provider = OpenAIProvider(
        settings,
        httpx.AsyncClient(transport=httpx.MockTransport(lambda req: httpx.Response(200, json=payload))),
    )

    with pytest.raises(ProviderError, match="invalid_model_response"):
        await provider.choose(CTX, {"A"})

    assert provider.invalid_responses == 1
    await provider.close()


async def test_missing_usage_is_estimated_for_runtime_budget(settings):
    data = response({"action_id": "A", "confidence": 0.9, "reason": "ok"})
    data.pop("usage")
    provider = OpenAIProvider(
        settings,
        httpx.AsyncClient(transport=httpx.MockTransport(lambda req: httpx.Response(200, json=data))),
    )

    result = await provider.choose(CTX, {"A"})

    assert result.input_tokens >= CTX.estimated_tokens
    assert result.output_tokens == settings.max_tokens
    assert provider.input_tokens == result.input_tokens
    await provider.close()


async def test_invalid_reply_is_repaired_once_keeping_tool_results(monkeypatch):
    monkeypatch.setenv("ROBUSTNESS_TEST_KEY", "test-key")
    provider_settings = ModelConfig(
        model="test", api_key_env="ROBUSTNESS_TEST_KEY", attempts=2, max_tokens=128
    )

    async def no_sleep(_):
        pass

    monkeypatch.setattr("spiremind.llm.client.asyncio.sleep", no_sleep)
    calls = []

    def wire_answer(choice):
        return {
            "model": "test",
            "choices": [{"message": {"content": json.dumps(choice)}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 20, "completion_tokens": 5},
        }

    def handler(request):
        body = json.loads(request.content)
        calls.append(body)
        if len(calls) == 1:
            data = wire_answer({})
            data["choices"][0] = {
                "finish_reason": "tool_calls",
                "message": {
                    "tool_calls": [
                        {
                            "id": "calc",
                            "type": "function",
                            "function": {"name": "calculate", "arguments": '{"expressions":["5+3"]}'},
                        }
                    ]
                },
            }
            return httpx.Response(200, json=data)
        if len(calls) == 2:  # invalid action id after the tool round
            return httpx.Response(
                200, json=wire_answer({"action_id": "NOPE", "reason": "x", "confidence": 0.9})
            )
        assert body["messages"][-1]["role"] == "user"
        assert '"A"' in body["messages"][-1]["content"]
        assert sum(m["role"] == "tool" for m in body["messages"]) == 1
        return httpx.Response(200, json=wire_answer({"action_id": "A", "reason": "ok", "confidence": 0.9}))

    provider = OpenAIProvider(provider_settings, httpx.AsyncClient(transport=httpx.MockTransport(handler)))
    result = await provider.choose(CTX, {"A"})
    assert result.choice.action_id == "A"
    assert provider.calculator_calls == provider.invalid_responses == 1
    assert provider.calls == 3
    await provider.close()


@pytest.mark.parametrize("attempts", [1, 2])
async def test_calculator_round_limit_follows_config(monkeypatch, attempts):
    monkeypatch.setenv("ROBUSTNESS_TEST_KEY", "test-key")
    limited = ModelConfig(
        model="test",
        api_key_env="ROBUSTNESS_TEST_KEY",
        attempts=attempts,
        max_tokens=128,
        calculator_max_rounds=1,
    )

    async def no_sleep(_):
        pass

    monkeypatch.setattr("spiremind.llm.client.asyncio.sleep", no_sleep)
    tool_call = {
        "model": "test",
        "choices": [
            {
                "finish_reason": "tool_calls",
                "message": {
                    "tool_calls": [
                        {
                            "id": "calc",
                            "type": "function",
                            "function": {"name": "calculate", "arguments": '{"expressions":["1+1"]}'},
                        }
                    ]
                },
            }
        ],
        "usage": {"prompt_tokens": 20, "completion_tokens": 5},
    }
    requests = []

    def handler(request):
        requests.append(request)
        return httpx.Response(200, json=tool_call)

    provider = OpenAIProvider(limited, httpx.AsyncClient(transport=httpx.MockTransport(handler)))
    with pytest.raises(ProviderError, match="invalid_model_response") as error:
        await provider.choose(CTX, {"A"})
    assert len(requests) == attempts + 1
    assert provider.calculator_calls == 1
    assert (error.value.input_tokens, error.value.output_tokens) == (20 * len(requests), 5 * len(requests))
    await provider.close()


async def test_keyless_endpoint_and_unset_output_cap_keep_the_wire_contract(monkeypatch, settings):
    monkeypatch.setattr("spiremind.llm.client.read_api_key", lambda *_: "")
    data = response({"action_id": "A", "confidence": 0.9, "reason": "ok"})
    data.pop("usage")
    settings = settings.model_copy(
        update={
            "max_tokens": None,
            "extra_body": {"tools": [], "stream": True, "messages": [], "api_key": "x"},
        }
    )

    def handler(request):
        wire = json.loads(request.content)
        assert "authorization" not in request.headers
        assert wire["messages"] and wire["stream"] is False
        assert "api_key" not in wire and "tools" not in wire and "max_tokens" not in wire
        return httpx.Response(200, json=data)

    provider = OpenAIProvider(settings, httpx.AsyncClient(transport=httpx.MockTransport(handler)))
    result = await provider.choose(CTX, {"A"})
    assert result.choice.action_id == "A"
    assert result.output_tokens > 0
    await provider.close()


@pytest.mark.parametrize("status", [403, 429])
async def test_http_rejection_is_not_recorded_as_fabricated_billed_tokens(monkeypatch, status):
    monkeypatch.setenv("ROBUSTNESS_TEST_KEY", "test-key")
    settings = ModelConfig(model="test", api_key_env="ROBUSTNESS_TEST_KEY", attempts=1, max_tokens=128)
    provider = OpenAIProvider(
        settings,
        httpx.AsyncClient(
            transport=httpx.MockTransport(lambda req: httpx.Response(status, text="private body"))
        ),
    )
    with pytest.raises(ProviderError):
        await provider.choose(AgentContext("x", "Choose", "A", 20, (), ()), {"A"})
    assert provider.input_tokens == provider.output_tokens == 0
    assert provider.request_records[0]["http_status"] == status
    await provider.close()
