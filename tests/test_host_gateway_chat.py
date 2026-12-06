from __future__ import annotations

import json
import os
import tempfile
import unittest
import urllib.error
from io import BytesIO
from unittest.mock import patch

from nexustrade import host


class _Response:
    def __init__(self, payload: dict[str, object]) -> None:
        self.payload = payload

    def __enter__(self) -> "_Response":
        return self

    def __exit__(self, *_: object) -> None:
        return None

    def read(self) -> bytes:
        return json.dumps(self.payload).encode("utf-8")


class _StreamResponse:
    def __init__(self, lines: list[bytes]) -> None:
        self.lines = iter(lines)

    def __enter__(self) -> "_StreamResponse":
        return self

    def __exit__(self, *_: object) -> None:
        return None

    def readline(self) -> bytes:
        return next(self.lines, b"")


def _http_error(status: int) -> urllib.error.HTTPError:
    return urllib.error.HTTPError(
        "https://gateway.example/chat/completions",
        status,
        "gateway error",
        {},
        BytesIO(f"error code: {status}".encode("utf-8")),
    )


class GatewayChatRetryTest(unittest.TestCase):
    def test_streaming_json_ignores_keepalives_and_collects_terminal_usage(self) -> None:
        captured_body: dict[str, object] = {}

        def fake_urlopen(request: object, **__: object) -> _StreamResponse:
            nonlocal captured_body
            data = getattr(request, "data", None)
            self.assertIsInstance(data, bytes)
            captured_body = json.loads(data.decode("utf-8"))
            return _StreamResponse(
                [
                    b": connected\n",
                    b"\n",
                    b'data: {"id":"r1","model":"test","choices":[{"index":0,"delta":{"content":"{\\\"ok\\\":"}}]}\n',
                    b"\n",
                    b": keep-alive\n",
                    b"\n",
                    b'data: {"model":"test","choices":[{"index":0,"delta":{"content":"true}"},"finish_reason":"stop"}]}\n',
                    b"\n",
                    b'data: {"model":"test","choices":[],"usage":{"prompt_tokens":4,"completion_tokens":2,"total_tokens":6}}\n',
                    b"\n",
                    b"data: [DONE]\n",
                    b"\n",
                ]
            )

        with (
            patch.dict(
                host.os.environ,
                {
                    "OPENAI_BASE_URL": "https://gateway.example",
                    "OPENAI_API_KEY": "test-key",
                },
            ),
            patch.object(host.urllib.request, "urlopen", fake_urlopen),
        ):
            result = host.gateway_chat_json(
                "extract the corpus",
                json_schema={"type": "object"},
                stream=True,
            )

        self.assertEqual(result, {"ok": True})
        self.assertIs(captured_body["stream"], True)
        self.assertEqual(captured_body["stream_options"], {"include_usage": True})

    def test_streaming_response_without_done_fails_closed(self) -> None:
        def fake_urlopen(*_: object, **__: object) -> _StreamResponse:
            return _StreamResponse(
                [
                    b'data: {"choices":[{"index":0,"delta":{"content":"partial"}}]}\n',
                    b"\n",
                ]
            )

        with (
            patch.dict(
                host.os.environ,
                {
                    "OPENAI_BASE_URL": "https://gateway.example",
                    "OPENAI_API_KEY": "test-key",
                },
            ),
            patch.object(host.urllib.request, "urlopen", fake_urlopen),
            self.assertRaisesRegex(host.GatewayChatTransportError, "terminal"),
        ):
            host.gateway_chat(prompt="extract this corpus", stream=True)

    def test_streaming_error_frame_preserves_the_gateway_failure(self) -> None:
        def fake_urlopen(*_: object, **__: object) -> _StreamResponse:
            return _StreamResponse(
                [
                    b": connected\n",
                    b"\n",
                    b'data: {"error":{"message":"schema rejected","type":"gateway_error"}}\n',
                    b"\n",
                ]
            )

        with (
            patch.dict(
                host.os.environ,
                {
                    "OPENAI_BASE_URL": "https://gateway.example",
                    "OPENAI_API_KEY": "test-key",
                },
            ),
            patch.object(host.urllib.request, "urlopen", fake_urlopen),
            self.assertRaisesRegex(host.GatewayChatRequestError, "schema rejected"),
        ):
            host.gateway_chat(prompt="extract this corpus", stream=True)

    def test_streaming_transport_defaults_to_one_paid_attempt(self) -> None:
        attempts = 0

        def fake_urlopen(*_: object, **__: object) -> _StreamResponse:
            nonlocal attempts
            attempts += 1

            class _TimeoutStream(_StreamResponse):
                def readline(self) -> bytes:
                    raise TimeoutError("idle stream")

            return _TimeoutStream([])

        with (
            patch.dict(
                host.os.environ,
                {
                    "OPENAI_BASE_URL": "https://gateway.example",
                    "OPENAI_API_KEY": "test-key",
                },
            ),
            patch.object(host.urllib.request, "urlopen", fake_urlopen),
            self.assertRaises(host.GatewayChatTransportError),
        ):
            host.gateway_chat(prompt="extract this corpus", stream=True)

        self.assertEqual(attempts, 1)

    def test_touches_runner_activity_file_without_growing_it(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            activity_path = os.path.join(directory, "host-activity")
            with patch.dict(
                host.os.environ,
                {"NEXUSTRADE_HOST_ACTIVITY_FILE": activity_path},
            ):
                host._touch_host_activity()
                first_mtime = os.stat(activity_path).st_mtime_ns
                host._touch_host_activity()

            self.assertEqual(os.path.getsize(activity_path), 0)
            self.assertGreaterEqual(os.stat(activity_path).st_mtime_ns, first_mtime)

    def test_accepts_positional_prompt_text(self) -> None:
        captured_body: dict[str, object] = {}

        def fake_urlopen(request: object, **__: object) -> _Response:
            nonlocal captured_body
            data = getattr(request, "data", None)
            self.assertIsInstance(data, bytes)
            captured_body = json.loads(data.decode("utf-8"))
            return _Response(
                {
                    "choices": [{"message": {"content": '{"ok":true}'}}],
                    "model": "test",
                }
            )

        with (
            patch.dict(
                host.os.environ,
                {
                    "OPENAI_BASE_URL": "https://gateway.example",
                    "OPENAI_API_KEY": "test-key",
                },
            ),
            patch.object(host.urllib.request, "urlopen", fake_urlopen),
        ):
            result = host.gateway_chat_json(
                "adjudicate this transaction",
                system="Use source evidence only.",
                json_schema={"type": "object"},
            )

        self.assertEqual(result, {"ok": True})
        self.assertEqual(
            captured_body["messages"],
            [
                {"role": "system", "content": "Use source evidence only."},
                {"role": "user", "content": "adjudicate this transaction"},
            ],
        )

    def test_accepts_positional_mapping_as_json_prompt(self) -> None:
        captured_body: dict[str, object] = {}

        def fake_urlopen(request: object, **__: object) -> _Response:
            nonlocal captured_body
            data = getattr(request, "data", None)
            self.assertIsInstance(data, bytes)
            captured_body = json.loads(data.decode("utf-8"))
            return _Response(
                {
                    "choices": [{"message": {"content": '{"ok":true}'}}],
                    "model": "test",
                }
            )

        payload = {"task": "adjudicate", "records": [{"input_index": 0}]}
        with (
            patch.dict(
                host.os.environ,
                {
                    "OPENAI_BASE_URL": "https://gateway.example",
                    "OPENAI_API_KEY": "test-key",
                },
            ),
            patch.object(host.urllib.request, "urlopen", fake_urlopen),
        ):
            result = host.gateway_chat_json(payload, system="Use source evidence only.")

        self.assertEqual(result, {"ok": True})
        self.assertEqual(
            captured_body["messages"],
            [
                {"role": "system", "content": "Use source evidence only."},
                {
                    "role": "user",
                    "content": '{"task":"adjudicate","records":[{"input_index":0}]}',
                },
            ],
        )

    def test_rejects_positional_and_keyword_prompt_together(self) -> None:
        with self.assertRaisesRegex(ValueError, "not both"):
            host.gateway_chat("one", prompt="two")

    def test_retries_cloudflare_524_then_succeeds(self) -> None:
        calls = 0

        def fake_urlopen(*_: object, **__: object) -> _Response:
            nonlocal calls
            calls += 1
            if calls < 3:
                raise _http_error(524)
            return _Response(
                {"choices": [{"message": {"content": "ok"}}], "model": "test"}
            )

        with (
            patch.dict(
                host.os.environ,
                {
                    "OPENAI_BASE_URL": "https://gateway.example",
                    "OPENAI_API_KEY": "test-key",
                },
            ),
            patch.object(host.urllib.request, "urlopen", fake_urlopen),
            patch.object(host.time, "sleep") as sleep,
            patch.object(host.random, "uniform", return_value=0.5),
            patch.object(host, "_touch_host_activity") as touch_activity,
        ):
            result = host.gateway_chat(prompt="extract this document")

        self.assertEqual(result["model"], "test")
        self.assertEqual(calls, 3)
        self.assertEqual(sleep.call_count, 2)
        self.assertEqual(touch_activity.call_count, 6)

    def test_reports_524_as_transport_after_bounded_retries(self) -> None:
        calls = 0

        def fake_urlopen(*_: object, **__: object) -> _Response:
            nonlocal calls
            calls += 1
            raise _http_error(524)

        with (
            patch.dict(
                host.os.environ,
                {
                    "OPENAI_BASE_URL": "https://gateway.example",
                    "OPENAI_API_KEY": "test-key",
                },
            ),
            patch.object(host.urllib.request, "urlopen", fake_urlopen),
            patch.object(host.time, "sleep") as sleep,
            patch.object(host.random, "uniform", return_value=0.5),
            self.assertRaisesRegex(host.GatewayChatTransportError, "HTTP 524"),
        ):
            host.gateway_chat(prompt="extract this document")

        self.assertEqual(calls, host._GATEWAY_CHAT_MAX_ATTEMPTS)
        self.assertEqual(
            sleep.call_count,
            host._GATEWAY_CHAT_MAX_ATTEMPTS - 1,
        )

    def test_caller_can_own_transport_recovery_without_nested_retries(self) -> None:
        calls = 0

        def fake_urlopen(*_: object, **__: object) -> _Response:
            nonlocal calls
            calls += 1
            raise _http_error(524)

        with (
            patch.dict(
                host.os.environ,
                {
                    "OPENAI_BASE_URL": "https://gateway.example",
                    "OPENAI_API_KEY": "test-key",
                },
            ),
            patch.object(host.urllib.request, "urlopen", fake_urlopen),
            patch.object(host.time, "sleep") as sleep,
            self.assertRaisesRegex(host.GatewayChatTransportError, "HTTP 524"),
        ):
            host.gateway_chat(
                prompt="extract this corpus",
                max_transport_attempts=1,
            )

        self.assertEqual(calls, 1)
        sleep.assert_not_called()

    def test_forwards_caller_idempotency_key(self) -> None:
        captured: object | None = None

        def fake_urlopen(request: object, **__: object) -> _Response:
            nonlocal captured
            captured = request
            return _Response(
                {"choices": [{"message": {"content": "ok"}}], "model": "test"}
            )

        with (
            patch.dict(
                host.os.environ,
                {
                    "OPENAI_BASE_URL": "https://gateway.example",
                    "OPENAI_API_KEY": "test-key",
                },
            ),
            patch.object(host.urllib.request, "urlopen", fake_urlopen),
        ):
            host.gateway_chat(
                prompt="extract this corpus",
                idempotency_key="exact-request-key",
            )

        self.assertIsNotNone(captured)
        self.assertEqual(
            getattr(captured, "get_header")("Idempotency-key"),
            "exact-request-key",
        )

    def test_does_not_retry_permanent_403(self) -> None:
        calls = 0

        def fake_urlopen(*_: object, **__: object) -> _Response:
            nonlocal calls
            calls += 1
            raise _http_error(403)

        with (
            patch.dict(
                host.os.environ,
                {
                    "OPENAI_BASE_URL": "https://gateway.example",
                    "OPENAI_API_KEY": "test-key",
                },
            ),
            patch.object(host.urllib.request, "urlopen", fake_urlopen),
            self.assertRaisesRegex(host.GatewayChatRequestError, "HTTP 403"),
        ):
            host.gateway_chat(prompt="invalid request")

        self.assertEqual(calls, 1)

    def test_retries_429_as_transient_and_raises_transport_error_when_exhausted(self) -> None:
        calls = 0

        def fake_urlopen(*_: object, **__: object) -> _Response:
            nonlocal calls
            calls += 1
            if calls < 2:
                raise _http_error(429)
            return _Response(
                {"choices": [{"message": {"content": "ok"}}], "model": "test"}
            )

        with (
            patch.dict(
                host.os.environ,
                {
                    "OPENAI_BASE_URL": "https://gateway.example",
                    "OPENAI_API_KEY": "test-key",
                },
            ),
            patch.object(host.urllib.request, "urlopen", fake_urlopen),
            patch.object(host.time, "sleep") as sleep,
            patch.object(host.random, "uniform", return_value=0.1),
        ):
            result = host.gateway_chat(prompt="rate limited test")

        self.assertEqual(result["model"], "test")
        self.assertEqual(calls, 2)
        self.assertEqual(sleep.call_count, 1)

    def test_streaming_bounds_oversized_single_line_without_newline(self) -> None:
        observed_sizes: list[int] = []

        class _BoundedLineResponse:
            def __init__(self, payload: bytes) -> None:
                self._buf = BytesIO(payload)

            def __enter__(self) -> "_BoundedLineResponse":
                return self

            def __exit__(self, *_: object) -> None:
                return None

            def readline(self, size: int = -1) -> bytes:
                observed_sizes.append(size)
                return self._buf.readline(size)

        def fake_urlopen(*_: object, **__: object) -> _BoundedLineResponse:
            return _BoundedLineResponse(b"data: " + (b"x" * 1024))

        with (
            patch.dict(
                host.os.environ,
                {
                    "OPENAI_BASE_URL": "https://gateway.example",
                    "OPENAI_API_KEY": "test-key",
                },
            ),
            patch.object(host, "_MAX_GATEWAY_RESPONSE_BYTES", 64),
            patch.object(host.urllib.request, "urlopen", fake_urlopen),
            self.assertRaisesRegex(host._GatewayResponseTooLargeError, "64-byte limit"),
        ):
            host.gateway_chat(prompt="bounded stream test", stream=True)

        self.assertEqual(observed_sizes, [65])


if __name__ == "__main__":
    unittest.main()
