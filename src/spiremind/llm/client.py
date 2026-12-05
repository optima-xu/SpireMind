"""OpenAI-compatible HTTP client with calculator tool loop and secret redaction."""

from __future__ import annotations

import asyncio
import json
import math
import random
import re
import time
from collections import deque
from collections.abc import Mapping
from email.utils import parsedate_to_datetime
from typing import Any

import httpx
from pydantic import ValidationError

from spiremind.config import DEFAULT_MAX_TOKENS, ModelConfig, read_api_key, safe_extra_body
from spiremind.domain.decision import (
    AgentContext,
    ModelChoice,
    ModelResponse,
    ProviderError,
    estimate_tokens,
)
from spiremind.llm.calculator import TOOL, execute_calculator

MAX_TOOL_CALLS_PER_ROUND = 8
MAX_REQUEST_RECORDS = 100
_RESERVED_FIELDS = {
    "model",
    "messages",
    "stream",
    "temperature",
    "reasoning_effort",
    "response_format",
    "tools",
    "tool_choice",
    "max_tokens",
    "max_completion_tokens",
}


class RejectedHTTP(ProviderError):
    def __init__(self, status_code):
        super().__init__(f"Provider HTTP {status_code}; check configuration")
        self.status_code = status_code


class IncompleteModelResponse(ValueError):
    pass


class RetryableHTTP(ValueError):
    def __init__(self, message, retry_after=None, status_code=None):
        super().__init__(message)
        self.retry_after = retry_after
        self.status_code = status_code


def retry_after_seconds(value):
    try:
        seconds = float(value)
        return max(0, seconds) if math.isfinite(seconds) else None
    except (ValueError, TypeError):
        try:
            return max(0, parsedate_to_datetime(value).timestamp() - time.time())
        except (ValueError, TypeError, OverflowError):
            return None


class OpenAIProvider:
    """SDK-independent Chat Completions transport with validated action-ID output."""

    def __init__(
        self,
        config: ModelConfig,
        client: httpx.AsyncClient | None = None,
        *,
        api_key_override: str | None = None,
    ):
        self.config = config
        self._key = read_api_key(config.api_key_env, api_key_override)
        self.client = client or httpx.AsyncClient(timeout=config.timeout_seconds)
        # Bounded diagnostics: one record per HTTP request, newest last.
        self.request_records: deque[dict[str, Any]] = deque(maxlen=MAX_REQUEST_RECORDS)
        self.calls = 0
        self.input_tokens = 0
        self.output_tokens = 0
        self.calculator_calls = 0
        self.last_model: str | None = None
        self.reasoning_responses = 0
        self.incomplete_responses = 0
        self.invalid_responses = 0
        self._usage_estimated = False
        self._metered_this_request = False

    def _body(self, messages: list[dict], first_round: bool) -> dict:
        body = {
            key: value
            for key, value in safe_extra_body(self.config.extra_body).items()
            if key not in _RESERVED_FIELDS
        }
        body.update(model=self.config.model, messages=messages, stream=False)
        if self.config.max_completion_tokens is not None:
            body["max_completion_tokens"] = self.config.max_completion_tokens
        elif self.config.max_tokens is not None:
            body["max_tokens"] = self.config.max_tokens
        if self.config.temperature is not None:
            body["temperature"] = self.config.temperature
        if self.config.reasoning_effort is not None:
            body["reasoning_effort"] = self.config.reasoning_effort
        if self.config.json_mode:
            body["response_format"] = {"type": "json_object"}
        if self.config.calculator_mode != "off":
            body["tools"] = [TOOL]
            body["tool_choice"] = (
                "required" if first_round and self.config.calculator_mode == "required" else "auto"
            )
        return body

    @staticmethod
    def _output_limit(body: dict) -> int:
        return body.get("max_completion_tokens", body.get("max_tokens", DEFAULT_MAX_TOKENS))

    async def _completion_unmetered(
        self, body: dict, estimated_tokens: int
    ) -> tuple[Mapping, Mapping, str, int, int, bool]:
        self.calls += 1
        response = await self.client.post(
            self.config.base_url.rstrip("/") + "/chat/completions",
            headers={"Authorization": f"Bearer {self._key}"} if self._key else {},
            json=body,
        )
        if response.status_code in {401, 403, 404}:
            raise RejectedHTTP(response.status_code)
        if not response.is_success:
            code = response.status_code
            if code in {408, 429, 500, 502, 503, 504}:
                raise RetryableHTTP(
                    f"http_{code}", retry_after_seconds(response.headers.get("Retry-After")), code
                )
            raise RejectedHTTP(code)
        data = response.json()
        if not isinstance(data, Mapping):
            raise ValueError("invalid_response_envelope")
        usage = data.get("usage")
        if not isinstance(usage, Mapping):
            usage = {}
        prompt_tokens = usage.get("prompt_tokens")
        completion_tokens = usage.get("completion_tokens")
        if not (type(prompt_tokens) is int and prompt_tokens >= 0):
            prompt_tokens = max(1, estimated_tokens)
            self._usage_estimated = True
        if not (type(completion_tokens) is int and completion_tokens >= 0):
            completion_tokens = self._output_limit(body)
            self._usage_estimated = True
        self.input_tokens += prompt_tokens
        self.output_tokens += completion_tokens
        self._metered_this_request = True
        choices = data.get("choices")
        if not isinstance(choices, list) or not choices:
            raise ValueError("invalid_choices")
        item = choices[0]
        if not isinstance(item, Mapping):
            raise ValueError("invalid_choice")
        message = item.get("message")
        if not isinstance(message, Mapping):
            raise ValueError("invalid_message")
        if message.get("tool_calls") is None and not isinstance(message.get("content"), str):
            raise ValueError("invalid_content")
        model = data.get("model", "")
        if not isinstance(model, str):
            raise ValueError("invalid_model")
        self.last_model = model
        if self.config.require_exact_model and model != self.config.model:
            raise ProviderError("Response model does not match requested exact model")
        reasoning = bool(message.get("reasoning_content") or message.get("reasoning"))
        self.reasoning_responses += int(reasoning)
        if item.get("finish_reason") not in {"stop", "tool_calls", None}:
            raise IncompleteModelResponse("incomplete_response")
        return item, message, model, prompt_tokens, completion_tokens, reasoning

    async def _completion(self, body, estimated_tokens):
        prompt_estimate = (max(estimated_tokens, estimate_tokens(body)) * 3 + 1) // 2 + 256
        output_limit = self._output_limit(body)
        before = self.input_tokens + self.output_tokens
        self._usage_estimated = self._metered_this_request = False
        started = time.perf_counter()
        status = "ok"
        http_status = None
        try:
            return await self._completion_unmetered(body, prompt_estimate)
        except BaseException as error:
            status = type(error).__name__
            http_status = getattr(error, "status_code", None)
            # Rejected authentication/configuration requests and 429 never
            # become fabricated billed usage. Ambiguous transport failures
            # still reserve a conservative estimate for the safety budget.
            rejected = isinstance(error, RejectedHTTP) or http_status == 429
            if not self._metered_this_request and not rejected:
                self.input_tokens += prompt_estimate
                self.output_tokens += output_limit
                self._usage_estimated = True
            raise
        finally:
            self.request_records.append(
                dict(
                    request=self.calls,
                    status=status,
                    tokens=self.input_tokens + self.output_tokens - before,
                    usage_estimated=self._usage_estimated,
                    http_status=http_status,
                    latency_ms=(time.perf_counter() - started) * 1000,
                )
            )

    @staticmethod
    def _tool_messages(message: Mapping) -> tuple[dict, list[dict], list[dict[str, str]]]:
        calls = message.get("tool_calls")
        if not isinstance(calls, list) or not 1 <= len(calls) <= MAX_TOOL_CALLS_PER_ROUND:
            raise ValueError("invalid_tool_calls")
        echoed = []
        results = []
        trace = []
        seen_ids = set()
        for call in calls:
            if not isinstance(call, Mapping) or call.get("type") != "function":
                raise ValueError("invalid_tool_call")
            call_id = call.get("id")
            function = call.get("function")
            if not isinstance(call_id, str) or not 1 <= len(call_id) <= 128 or call_id in seen_ids:
                raise ValueError("invalid_tool_call_id")
            seen_ids.add(call_id)
            if not isinstance(function, Mapping) or function.get("name") != "calculate":
                raise ValueError("unknown_tool")
            arguments = function.get("arguments")
            if not isinstance(arguments, str) or len(arguments) > 2048:
                raise ValueError("invalid_tool_arguments")
            computation = execute_calculator(arguments)
            echoed.append(
                {
                    "id": call_id,
                    "type": "function",
                    "function": {"name": "calculate", "arguments": arguments},
                }
            )
            results.append(
                {
                    "role": "tool",
                    "tool_call_id": call_id,
                    "content": json.dumps(computation, separators=(",", ":")),
                }
            )
            trace.extend(computation)
        assistant = {"role": "assistant", "content": message.get("content") or "", "tool_calls": echoed}
        return assistant, results, trace

    @staticmethod
    def _parse_choice(content: str) -> ModelChoice:
        # Some compatible endpoints ignore JSON mode on the turn after a tool
        # response and wrap the JSON in explanatory prose or a code fence.
        fenced = re.search(r"```(?:json)?\s*(.*?)\s*```", content, flags=re.DOTALL | re.IGNORECASE)
        candidate = fenced.group(1) if fenced else content.strip()
        try:
            return ModelChoice.model_validate_json(candidate)
        except ValidationError as original:
            if fenced:
                raise
            start = candidate.find("{")
            if start < 0:
                raise
            value, end = json.JSONDecoder().raw_decode(candidate[start:])
            if "{" in candidate[start + end :]:
                raise ValueError("multiple_json_objects") from original
            return ModelChoice.model_validate(value)

    async def choose(self, context: AgentContext, legal_ids: set[str]) -> ModelResponse:
        if not self.config.model:
            raise ProviderError("Configure a model ID before requesting decisions")
        error = "unknown"
        initial_input, initial_output = self.input_tokens, self.output_tokens
        reasoning_present = False
        messages = [{"role": "system", "content": context.system}, {"role": "user", "content": context.user}]
        calculations: list[dict[str, str]] = []
        repaired = False
        repair_pending = False
        tool_rounds = 0
        provider_error: ProviderError | None = None
        for attempt in range(self.config.attempts):
            delay = None
            if repair_pending:
                messages.append(
                    {
                        "role": "user",
                        "content": "Your last reply was not a valid decision. Reply with only the final JSON "
                        "object, choosing one legal action_id from: "
                        + json.dumps(sorted(legal_ids))
                        + ". Do not repeat completed arithmetic.",
                    }
                )
                repair_pending = False
            try:
                while True:
                    body = self._body(messages, tool_rounds == 0)
                    (
                        item,
                        message,
                        model,
                        prompt_tokens,
                        completion_tokens,
                        reasoning,
                    ) = await self._completion(body, context.estimated_tokens)
                    reasoning_present |= reasoning
                    if message.get("tool_calls") is not None:
                        if (
                            self.config.calculator_mode == "off"
                            or tool_rounds >= self.config.calculator_max_rounds
                        ):
                            raise ValueError("unexpected_or_excess_tool_calls")
                        assistant, tool_messages, trace = self._tool_messages(message)
                        messages.extend([assistant, *tool_messages])
                        calculations.extend(trace)
                        self.calculator_calls += len(tool_messages)
                        tool_rounds += 1
                        continue
                    if item.get("finish_reason") == "tool_calls":
                        raise ValueError("missing_tool_calls")
                    content = message.get("content")
                    if not isinstance(content, str) or not content.strip():
                        raise ValueError("invalid_content")
                    if self.config.calculator_mode == "required" and not any(
                        "result" in entry for entry in calculations
                    ):
                        raise ValueError("calculator_required")
                    choice = self._parse_choice(content)
                    if choice.action_id not in legal_ids:
                        raise ValueError("invalid_action_id")
                    return ModelResponse(
                        choice,
                        model,
                        self.input_tokens - initial_input,
                        self.output_tokens - initial_output,
                        reasoning_present,
                        tuple(calculations),
                    )
            except ProviderError as exc:
                provider_error = exc
                break
            except httpx.TransportError:
                error = "transport_error"  # Never log headers, raw responses, credentials, or exception text.
            except RetryableHTTP as failure:
                error = str(failure)
                delay = failure.retry_after
            except IncompleteModelResponse:
                self.incomplete_responses += 1
                error = "incomplete_response"
            except (ValueError, ValidationError, KeyError, IndexError, TypeError, json.JSONDecodeError):
                self.invalid_responses += 1
                error = "invalid_model_response"
                if repaired:
                    break
                repaired = repair_pending = True
            if attempt + 1 < self.config.attempts:
                await asyncio.sleep(
                    delay if delay is not None else min(2**attempt, 4) + random.uniform(0, 0.25)
                )
        if provider_error is None:
            provider_error = ProviderError(f"Provider exhausted {self.config.attempts} attempts: {error}")
        provider_error.input_tokens = self.input_tokens - initial_input
        provider_error.output_tokens = self.output_tokens - initial_output
        raise provider_error

    async def close(self):
        await self.client.aclose()


async def probe_llm(config: ModelConfig, api_key_override: str | None = None) -> dict[str, Any]:
    """Verify LLM API connectivity, auth, and model responsiveness with minimal token usage."""
    started = time.perf_counter()
    limit_field = "max_tokens" if config.max_completion_tokens is None else "max_completion_tokens"
    updates = {"attempts": 1, "calculator_mode": "off", limit_field: 128}
    provider = OpenAIProvider(
        config.model_copy(update=updates),
        api_key_override=api_key_override,
    )
    try:
        ctx = AgentContext(
            id="doctor-probe",
            system='Reply strictly with JSON: {"action_id":"OK","confidence":1.0,"reason":"pong"}',
            user="Health check.",
            estimated_tokens=30,
            packages=(),
            dropped_layers=(),
        )
        res = await provider.choose(ctx, {"OK"})
        return {
            "ok": True,
            "configured_model": config.model,
            "response_model": res.model or provider.last_model or config.model,
            "base_url": config.base_url,
            "latency_ms": int((time.perf_counter() - started) * 1000),
            "input_tokens": res.input_tokens,
            "output_tokens": res.output_tokens,
            "error": None,
        }
    except Exception as exc:
        return {
            "ok": False,
            "configured_model": config.model,
            "base_url": config.base_url,
            "latency_ms": int((time.perf_counter() - started) * 1000),
            "error": str(exc),
        }
    finally:
        await provider.close()
