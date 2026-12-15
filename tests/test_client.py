"""Contract tests for the publishable NexusTrade JSON client."""

from __future__ import annotations

import contextlib
import datetime
import json
import os
import unittest
import urllib.error
import urllib.request
from collections.abc import Iterator
from io import BytesIO
from unittest import mock

import nexustrade as nt
from nexustrade import client as client_module
from nexustrade import congress as congress_module


@contextlib.contextmanager
def _without_utc_alias() -> Iterator[None]:
    """Make a 3.11+ interpreter behave like the 3.10 floor for `datetime.UTC`.

    `client` imports the same module object, so removing the attribute here
    removes it there too.
    """
    alias = getattr(datetime, "UTC", None)
    if alias is not None:
        delattr(datetime, "UTC")
    try:
        yield
    finally:
        if alias is not None:
            datetime.UTC = alias


class FakeTransport:
    def __init__(self, responses: list[dict]) -> None:
        self.responses = list(responses)
        self.calls: list[dict] = []

    def request(
        self,
        method: str,
        path: str,
        *,
        body=None,
        idempotency_key=None,
    ) -> dict:
        self.calls.append(
            {
                "method": method,
                "path": path,
                "body": body,
                "idempotency_key": idempotency_key,
            }
        )
        scripted = self.responses.pop(0)
        # A scripted exception simulates a transport-layer failure mid-poll.
        if isinstance(scripted, Exception):
            raise scripted
        return scripted


class UploadingTransport(FakeTransport):
    """FakeTransport that can also record presigned PUTs."""

    def __init__(self, responses: list[dict]) -> None:
        super().__init__(responses)
        self.uploads: list[dict] = []

    def put_bytes(self, url: str, data: bytes, *, content_type: str) -> None:
        self.uploads.append(
            {"url": url, "data": data, "content_type": content_type}
        )


class AlwaysRunningTransport:
    """Never terminal — for asserting the waiter's own give-up behavior."""

    def __init__(self) -> None:
        self.call_count = 0

    def request(self, method: str, path: str, **_: object) -> dict:
        self.call_count += 1
        return {"operation": {"id": "bt-1", "kind": "backtest", "status": "running"}}


class NexusTradeClientTests(unittest.TestCase):
    def test_anonymous_transport_lazily_bootstraps_and_reuses_workspace(self) -> None:
        workspace_response = mock.MagicMock()
        workspace_response.status = 200
        workspace_response.read.return_value = json.dumps(
            {
                "workspaceSession": "ws-guest",
                "user": {"id": "u-1", "accountKind": "Unregistered"},
                "capabilities": {},
                "expiresAt": "2026-10-08T00:00:00.000Z",
            }
        ).encode("utf-8")
        workspace_response.__enter__.return_value = workspace_response
        workspace_response.__exit__.return_value = False

        api_response = mock.MagicMock()
        api_response.status = 200
        api_response.read.return_value = json.dumps({"portfolios": []}).encode(
            "utf-8"
        )
        api_response.__enter__.return_value = api_response
        api_response.__exit__.return_value = False

        with mock.patch.object(
            client_module,
            "_urlopen",
            side_effect=[workspace_response, api_response, api_response],
        ) as urlopen:
            transport = client_module.HttpTransport(
                None,
                "https://gateway.example/api/v1",
            )
            transport.request("GET", "portfolios")
            transport.request("GET", "portfolios")

        self.assertEqual(urlopen.call_count, 3)
        bootstrap_request = urlopen.call_args_list[0].args[0]
        self.assertEqual(
            bootstrap_request.full_url,
            "https://gateway.example/api/workspace/session",
        )
        for call in urlopen.call_args_list[1:]:
            request = call.args[0]
            self.assertEqual(
                request.get_header("X-nexustrade-session"),
                "ws-guest",
            )
            self.assertIsNone(request.get_header("Authorization"))
        self.assertEqual(transport.export_workspace_session(), "ws-guest")

    def test_registered_auth_precedes_imported_workspace(self) -> None:
        response = mock.MagicMock()
        response.status = 200
        response.read.return_value = json.dumps({"portfolios": []}).encode("utf-8")
        response.__enter__.return_value = response
        response.__exit__.return_value = False

        with mock.patch.object(client_module, "_urlopen", return_value=response) as open_:
            transport = client_module.HttpTransport(
                "sk-temp",
                "https://gateway.example/api/v1",
                workspace_session="ws-ignored",
            )
            transport.request("GET", "portfolios")

        request = open_.call_args.args[0]
        self.assertEqual(request.get_header("Authorization"), "Bearer sk-temp")
        self.assertIsNone(request.get_header("X-nexustrade-session"))

    def test_expired_explicit_workspace_is_typed_and_never_replaced(self) -> None:
        error = urllib.error.HTTPError(
            "https://gateway.example/api/v1/nexustrade/portfolios",
            401,
            "Unauthorized",
            {},
            BytesIO(
                json.dumps(
                    {
                        "error": {
                            "code": "workspace_session_expired",
                            "message": "Anonymous workspace expired",
                        }
                    }
                ).encode("utf-8")
            ),
        )
        with mock.patch.object(
            client_module,
            "_urlopen",
            side_effect=error,
        ) as open_:
            transport = client_module.HttpTransport(
                None,
                "https://gateway.example/api/v1",
                workspace_session="ws-expired",
            )
            with self.assertRaises(
                client_module.NexusTradeWorkspaceSessionExpiredError
            ) as raised:
                transport.request("GET", "portfolios")

        self.assertEqual(raised.exception.code, "workspace_session_expired")
        self.assertEqual(open_.call_count, 1)

    def test_client_imports_and_exports_anonymous_workspace(self) -> None:
        transport = client_module.HttpTransport(
            None,
            "https://gateway.example/api/v1",
        )
        client = client_module.NexusTradeClient(transport=transport)

        client.import_workspace_session("ws-transfer")

        self.assertEqual(client.export_workspace_session(), "ws-transfer")

    def test_create_portfolio_uses_stable_json_contract(self) -> None:
        transport = FakeTransport(
            [{"portfolio": {"portfolioId": "p-1", "portfolioName": "Book"}}]
        )
        client = client_module.NexusTradeClient(transport=transport)

        result = client.create_portfolio(
            {"name": "Book", "strategies": [{"name": "s"}]},
            idempotency_key="book-v1",
        )

        self.assertEqual(result["portfolioId"], "p-1")
        self.assertEqual(
            transport.calls,
            [
                {
                    "method": "POST",
                    "path": "portfolios",
                    "body": {
                        "name": "Book",
                        "strategies": [{"name": "s"}],
                    },
                    "idempotency_key": "book-v1",
                }
            ],
        )

    def test_complete_authored_patch_uses_one_request(self) -> None:
        transport = FakeTransport([{"portfolio": {"id": "p-9", "name": "Combined"}}])
        client = client_module.NexusTradeClient(transport=transport)
        operations: list[client_module.PortfolioEditOperation] = [{"type": "updatePortfolio", "portfolio": {
            "name": "Combined", "strategies": [nt.strategy("Entry", nt.always(), nt.buy(nt.stock_asset("SPY"), 42, "dollars"))],
            "deployment": {"frequency": "Constant", "intervalSeconds": 60}, "dividendPolicy": "reinvest",
        }}]
        client.update_portfolio("p-9", operations, idempotency_key="combined-v1")
        self.assertEqual(len(transport.calls), 1)
        self.assertEqual(transport.calls[0]["body"], {"operations": operations})
        self.assertEqual(transport.calls[0]["idempotency_key"], "combined-v1")

    def test_typed_replace_strategy_keeps_its_waiting_limit_policy(self) -> None:
        transport = FakeTransport([{"portfolio": {"id": "p-9", "name": "AAPL Income"}}])
        client = client_module.NexusTradeClient(transport=transport)
        operations: list[client_module.PortfolioEditOperation] = [
            {
                "type": "replaceStrategy",
                "targetStrategyId": "s-1",
                "strategyObject": nt.strategy(
                    "Buy AAPL",
                    nt.always(),
                    nt.buy(nt.stock_asset("AAPL"), 25, "percent of portfolio"),
                    order_execution=nt.limit_order(
                        price=nt.unit_price_limit(150),
                        working_time=nt.good_for_day(),
                    ),
                ),
            }
        ]

        edited = client.update_portfolio("p-9", operations, idempotency_key="limit-v1")

        self.assertEqual(edited.id, "p-9")
        self.assertEqual(len(transport.calls), 1)
        self.assertEqual(transport.calls[0]["path"], "portfolios/p-9/operations")
        sent = transport.calls[0]["body"]["operations"]
        self.assertEqual(len(sent), 1)
        self.assertEqual(sent[0]["type"], "replaceStrategy")
        self.assertEqual(sent[0]["targetStrategyId"], "s-1")
        self.assertEqual(sent[0]["strategyObject"]["name"], "Buy AAPL")
        self.assertEqual(
            sent[0]["strategyObject"]["orderExecution"],
            {
                "type": "Limit",
                "price": {"type": "UnitPrice", "amount": 150},
                "workingTime": {"type": "Day"},
            },
        )

    def test_edit_fork_and_systematic_sweep_use_public_contracts(self) -> None:
        transport = FakeTransport(
            [
                {"portfolio": {"id": "p-1", "name": "Renamed"}},
                {"portfolio": {"id": "p-2", "name": "Forked"}},
                {
                    "operation": {
                        "id": "sweep-1",
                        "kind": "optimization",
                        "status": "running",
                    }
                },
                {
                    "operation": {
                        "id": "sweep-1",
                        "kind": "optimization",
                        "status": "completed",
                    }
                },
            ]
        )
        client = client_module.NexusTradeClient(transport=transport)

        edited = client.update_portfolio(
            "p-1",
            [{"type": "rename", "name": "Renamed"}],
            idempotency_key="edit-v1",
        )
        forked = client.fork_public_portfolio(
            "shared-1",
            idempotency_key="fork-v1",
            name="Forked",
        )
        sweep = client.create_systematic_sweep(
            {
                "tool": "optimize_portfolio",
                "portfolio": {"name": "Book", "strategies": [{}]},
                "args": {
                    "genes": [
                        {
                            "scope": "Action",
                            "field": "TakeProfitPct",
                            "values": [1, 2],
                        }
                    ]
                },
            },
            idempotency_key="sweep-v1",
        )
        completed = client.get_systematic_sweep("sweep-1")

        self.assertEqual(edited.id, "p-1")
        self.assertEqual(forked.id, "p-2")
        self.assertEqual(sweep["id"], "sweep-1")
        self.assertEqual(completed["status"], "completed")
        self.assertEqual(
            transport.calls,
            [
                {
                    "method": "POST",
                    "path": "portfolios/p-1/operations",
                    "body": {
                        "operations": [{"type": "rename", "name": "Renamed"}]
                    },
                    "idempotency_key": "edit-v1",
                },
                {
                    "method": "POST",
                    "path": "shared-portfolios/shared-1/fork",
                    "body": {
                        "target": "new",
                        "mode": "replace",
                        "name": "Forked",
                    },
                    "idempotency_key": "fork-v1",
                },
                {
                    "method": "POST",
                    "path": "sweeps",
                    "body": {
                        "portfolio": {"name": "Book", "strategies": [{}]},
                        "args": {
                            "genes": [
                                {
                                    "scope": "Action",
                                    "field": "TakeProfitPct",
                                    "values": [1, 2],
                                }
                            ]
                        },
                    },
                    "idempotency_key": "sweep-v1",
                },
                {
                    "method": "GET",
                    "path": "sweeps/sweep-1",
                    "body": None,
                    "idempotency_key": None,
                },
            ],
        )
    def test_backtest_batch_returns_operation_handles(self) -> None:
        transport = FakeTransport(
            [
                {
                    "operations": [
                        {
                            "id": "bt-1",
                            "kind": "backtest",
                            "status": "running",
                        }
                    ]
                }
            ]
        )
        client = client_module.NexusTradeClient(transport=transport)

        operations = client.create_backtests(
            [
                {
                    "portfolio": {"name": "Book"},
                    "startDate": "2024-01-01",
                    "endDate": "2024-12-31",
                }
            ],
            idempotency_key="bt-v1",
        )

        self.assertEqual(operations[0]["id"], "bt-1")
        self.assertEqual(transport.calls[0]["path"], "backtests/batch")

    def test_generated_backtest_handle_is_normalized_without_raw_wire_json(self) -> None:
        transport = FakeTransport(
            [
                {
                    "operations": [
                        {
                            "id": "bt-1",
                            "kind": "backtest",
                            "status": "running",
                        }
                    ]
                }
            ]
        )
        client = client_module.NexusTradeClient(transport=transport)

        operation = client.create_backtest(
            {
                "tool": "backtest_portfolio",
                "portfolio": {"name": "Book", "strategies": [{"name": "s"}]},
                "args": {
                    "start_date": "2024-01-01",
                    "end_date": "2024-12-31",
                    "baseline_symbol": "QQQ",
                    "initial_value": 25_000,
                },
            },
            idempotency_key="bt-generated-v1",
        )

        self.assertEqual(operation["id"], "bt-1")
        self.assertEqual(
            transport.calls[0]["body"],
            {
                "backtests": [
                    {
                        "portfolio": {
                            "name": "Book",
                            "strategies": [{"name": "s"}],
                        },
                        "startDate": "2024-01-01",
                        "endDate": "2024-12-31",
                        "baseline": "QQQ",
                        "initialValue": 25_000,
                    }
                ]
            },
        )

    def test_backtest_client_maps_baseline_asset(self) -> None:
        transport = FakeTransport(
            [
                {
                    "operations": [
                        {"id": "bt-2", "kind": "backtest", "status": "running"}
                    ]
                }
            ]
        )
        client = client_module.NexusTradeClient(transport=transport)

        client.create_backtest(
            nt.backtest(
                {"name": "Book", "strategies": [{"name": "s"}]},
                start_date="2024-01-01",
                end_date="2024-12-31",
                baseline_asset={
                    "type": "Cryptocurrency",
                    "symbol": "BTC-USD",
                    "name": "BTC-USD",
                },
            ),
            idempotency_key="bt-baseline-asset-v1",
        )

        self.assertEqual(
            transport.calls[0]["body"]["backtests"][0]["baselineAsset"],
            {"type": "Cryptocurrency", "symbol": "BTC-USD", "name": "BTC-USD"},
        )
        self.assertNotIn("baseline", transport.calls[0]["body"]["backtests"][0])

    def test_backtest_client_rejects_non_backtest_generated_handles(self) -> None:
        client = client_module.NexusTradeClient(
            transport=FakeTransport([]),
        )

        with self.assertRaisesRegex(ValueError, "backtest"):
            client.create_backtests(
                [
                    {
                        "tool": "optimize_portfolio",
                        "portfolio": {},
                        "args": {},
                    }
                ],
                idempotency_key="wrong-handle",
            )

    def test_job_builders_send_portfolio_and_args_without_internal_tool_name(self) -> None:
        transport = FakeTransport(
            [
                {
                    "operation": {
                        "id": "opt-1",
                        "kind": "optimization",
                        "status": "running",
                    }
                }
            ]
        )
        client = client_module.NexusTradeClient(transport=transport)

        operation = client.create_optimization(
            {
                "tool": "optimize_portfolio",
                "portfolio": {"name": "Book"},
                "args": {"start_date": "2022-01-01"},
            },
            idempotency_key="opt-v1",
        )

        self.assertEqual(operation["id"], "opt-1")
        self.assertEqual(
            transport.calls[0]["body"],
            {
                "portfolio": {"name": "Book"},
                "args": {"start_date": "2022-01-01"},
            },
        )

    def test_walk_forward_and_owner_scoped_reads_use_public_paths(self) -> None:
        transport = FakeTransport(
            [
                {
                    "operation": {
                        "id": "wf-1",
                        "kind": "walk_forward",
                        "status": "running",
                    }
                },
                {
                    "operation": {
                        "id": "wf-1",
                        "kind": "walk_forward",
                        "status": "completed",
                        "result": {"studyId": "wf-1", "status": "COMPLETE"},
                    }
                },
                {
                    "operation": {
                        "id": "bt-1",
                        "kind": "backtest",
                        "status": "running",
                    }
                },
            ]
        )
        client = client_module.NexusTradeClient(transport=transport)
        handle = {
            "tool": "run_walk_forward_study",
            "portfolio": {"name": "Book"},
            "args": {"global_start_date": "2022-01-01"},
        }

        created = client.create_walk_forward(
            handle,
            idempotency_key="wf-v1",
        )
        completed = client.get_walk_forward("wf-1")
        backtest = client.get_backtest("bt-1")

        self.assertEqual(created["id"], "wf-1")
        self.assertEqual(completed["status"], "completed")
        self.assertEqual(backtest["id"], "bt-1")
        self.assertEqual(
            [call["path"] for call in transport.calls],
            [
                "walk-forward-studies",
                "walk-forward-studies/wf-1",
                "backtests/bt-1",
            ],
        )

    def test_http_transport_sends_bearer_and_idempotency_headers(self) -> None:
        response = mock.MagicMock()
        response.status = 200
        response.read.return_value = json.dumps(
            {"portfolio": {"portfolioId": "p-1"}}
        ).encode("utf-8")
        response.__enter__.return_value = response
        response.__exit__.return_value = False

        with mock.patch.object(
            client_module,
            "_urlopen",
            return_value=response,
        ) as urlopen:
            transport = client_module.HttpTransport(
                "sk-temp",
                "https://gateway.example/api/v1",
            )
            result = transport.request(
                "POST",
                "portfolios",
                body={"name": "Book"},
                idempotency_key="book-v1",
            )

        self.assertEqual(result["portfolio"]["portfolioId"], "p-1")
        request = urlopen.call_args.args[0]
        self.assertEqual(
            request.full_url,
            "https://gateway.example/api/v1/nexustrade/portfolios",
        )
        self.assertEqual(request.get_header("Authorization"), "Bearer sk-temp")
        self.assertEqual(request.get_header("Idempotency-key"), "book-v1")
        self.assertNotIn("sk-temp", repr(transport))

    def test_public_rest_reads_sit_beside_the_versioned_path_without_a_workspace(
        self,
    ) -> None:
        response = mock.MagicMock()
        response.status = 200
        response.read.return_value = json.dumps({"data": {"trades": []}}).encode(
            "utf-8"
        )
        response.__enter__.return_value = response
        response.__exit__.return_value = False

        with mock.patch.object(
            client_module, "_urlopen", return_value=response
        ) as urlopen:
            page = nt.NexusTradeClient(
                transport=client_module.HttpTransport(
                    None, "https://gateway.example/api/v1"
                )
            ).list_congressional_trades(ticker="NVDA", limit=2)

        self.assertEqual(page["data"]["trades"], [])
        self.assertEqual(urlopen.call_count, 1)
        request = urlopen.call_args.args[0]
        self.assertEqual(
            request.full_url,
            "https://gateway.example/api/political-disclosures/trades?ticker=NVDA&limit=2",
        )
        self.assertIsNone(request.get_header("Authorization"))
        self.assertIsNone(request.get_header("X-nexustrade-session"))

    def test_public_rest_routes_get_the_api_key_and_surface_their_plain_message(
        self,
    ) -> None:
        error = urllib.error.HTTPError(
            "https://gateway.example",
            401,
            "Unauthorized",
            {},
            BytesIO(json.dumps({"message": "Not authenticated."}).encode("utf-8")),
        )
        with mock.patch.object(
            client_module, "_urlopen", side_effect=error
        ) as urlopen:
            with self.assertRaises(client_module.NexusTradeApiError) as raised:
                client_module.HttpTransport(
                    "sk-temp", "https://gateway.example/api/v1"
                ).get_public_api("political-disclosures/coverage")

        self.assertEqual(raised.exception.status, 401)
        self.assertEqual(raised.exception.code, "api_error")
        self.assertIn("Not authenticated.", str(raised.exception))
        self.assertEqual(
            urlopen.call_args.args[0].get_header("Authorization"), "Bearer sk-temp"
        )

    def test_congressional_reads_need_a_transport_with_public_rest_support(
        self,
    ) -> None:
        with self.assertRaises(client_module.NexusTradeApiError) as raised:
            nt.NexusTradeClient(
                transport=FakeTransport([])
            ).get_congressional_coverage()

        self.assertEqual(raised.exception.code, "unsupported_transport")

    def test_congressional_types_are_exported_and_declare_the_from_filter(
        self,
    ) -> None:
        for name in congress_module.__all__:
            self.assertIs(getattr(nt, name), getattr(congress_module, name), name)
            self.assertIn(name, nt.__all__)
        self.assertIn("from", nt.CongressionalAppliedFilters.__annotations__)
        self.assertIn(
            "initialValue", nt.CongressionalLeaderboardBasis.__annotations__
        )

    def test_http_transport_rejects_malformed_credentials_and_base_urls(self) -> None:
        for key in ("", "sk-token\nInjected: value", "sk token"):
            with self.subTest(key=repr(key)):
                with self.assertRaisesRegex(ValueError, "api_key"):
                    client_module.HttpTransport(
                        key,
                        "https://gateway.example/api/v1",
                    )
        for url in (
            "https://user:pass@gateway.example/api/v1",
            "https://gateway.example/api/v1?tenant=other",
            "https://gateway.example/api/v1#fragment",
        ):
            with self.subTest(url=url):
                with self.assertRaises(ValueError):
                    client_module.HttpTransport("sk-temp", url)

    def test_socket_failures_raise_stable_transport_error(self) -> None:
        with mock.patch.object(
            client_module,
            "_urlopen",
            side_effect=TimeoutError("timed out"),
        ):
            with self.assertRaises(client_module.NexusTradeApiError) as raised:
                client_module.HttpTransport(
                    "sk-temp",
                    "https://gateway.example/api/v1",
                ).request("GET", "backtests/bt-1")

        self.assertEqual(raised.exception.status, 0)
        self.assertEqual(raised.exception.code, "transport_error")

    def test_http_errors_raise_stable_api_error(self) -> None:
        body = BytesIO(
            json.dumps(
                {
                    "error": {
                        "code": "insufficient_scope",
                        "message": "write required",
                    }
                }
            ).encode("utf-8")
        )
        error = urllib.error.HTTPError(
            "https://gateway.example",
            403,
            "Forbidden",
            {},
            body,
        )
        with mock.patch.object(
            client_module,
            "_urlopen",
            side_effect=error,
        ):
            with self.assertRaises(client_module.NexusTradeApiError) as raised:
                client_module.HttpTransport(
                    "sk-temp",
                    "https://gateway.example/api/v1",
                ).request("GET", "backtests/bt-1")

        self.assertEqual(raised.exception.status, 403)
        self.assertEqual(raised.exception.code, "insufficient_scope")

    def test_environment_uses_anonymous_workspace_not_unrelated_openai_credentials(
        self,
    ) -> None:
        with mock.patch.dict(
            os.environ,
            {
                "OPENAI_API_KEY": "sk-unrelated",
                "OPENAI_BASE_URL": "https://api.openai.com/v1",
            },
            clear=True,
        ):
            client = client_module.NexusTradeClient.from_environment()

        self.assertIsNone(client.export_workspace_session())

    def test_http_transport_rejects_invalid_success_json(self) -> None:
        response = mock.MagicMock()
        response.status = 200
        response.read.return_value = b"not-json"
        response.__enter__.return_value = response
        response.__exit__.return_value = False

        with mock.patch.object(
            client_module,
            "_urlopen",
            return_value=response,
        ):
            with self.assertRaises(client_module.NexusTradeApiError) as raised:
                client_module.HttpTransport(
                    "sk-temp",
                    "https://gateway.example/api/v1",
                ).request("GET", "backtests/bt-1")

        self.assertEqual(raised.exception.code, "invalid_response")

    def test_http_transport_rejects_cross_origin_redirects(self) -> None:
        handler = client_module._SameOriginRedirectHandler()
        request = urllib.request.Request(
            "https://gateway.example/api/v1/nexustrade/portfolios",
            headers={"Authorization": "Bearer sk-temp"},
        )

        with self.assertRaises(client_module.NexusTradeApiError) as raised:
            handler.redirect_request(
                request,
                None,
                302,
                "Found",
                {},
                "https://attacker.example/collect",
            )

        self.assertEqual(raised.exception.code, "unsafe_redirect")

    def test_same_origin_redirect_on_a_mutation_is_refused(self) -> None:
        # urllib's default downgrades a redirected POST to a bodyless GET; the
        # TypeScript SDK's manual loop would re-POST and double-submit a paid
        # job. Both SDKs refuse, so the two cannot disagree.
        handler = client_module._SameOriginRedirectHandler()
        request = urllib.request.Request(
            "https://gateway.example/api/v1/nexustrade/backtests/batch",
            data=b"{}",
            headers={"Authorization": "Bearer sk-temp"},
            method="POST",
        )

        with self.assertRaises(client_module.NexusTradeApiError) as raised:
            handler.redirect_request(
                request,
                None,
                302,
                "Found",
                {},
                "https://gateway.example/api/v1/nexustrade/backtests/batch/",
            )

        self.assertEqual(raised.exception.code, "unsafe_redirect")
        self.assertIn("POST", raised.exception.message)

    def test_same_origin_redirect_on_a_read_is_followed(self) -> None:
        handler = client_module._SameOriginRedirectHandler()
        request = urllib.request.Request(
            "https://gateway.example/api/v1/nexustrade/backtests/bt-1",
            headers={"Authorization": "Bearer sk-temp"},
        )

        redirected = handler.redirect_request(
            request,
            None,
            302,
            "Found",
            {},
            "https://gateway.example/api/v1/nexustrade/backtests/bt-2",
        )

        self.assertIsNotNone(redirected)
        self.assertEqual(
            redirected.full_url,
            "https://gateway.example/api/v1/nexustrade/backtests/bt-2",
        )

    def test_redirect_budget_matches_the_typescript_sdk(self) -> None:
        self.assertEqual(client_module._MAX_REDIRECTS, 5)
        self.assertEqual(
            client_module._SameOriginRedirectHandler.max_redirections,
            client_module._MAX_REDIRECTS,
        )

    def test_wait_times_out_without_cancelling_the_job(self) -> None:
        # A timeout is a client-side give-up: the job keeps running, so the
        # message must not imply the work was cancelled or should be resubmitted.
        transport = AlwaysRunningTransport()
        client = client_module.NexusTradeClient(transport=transport)

        with self.assertRaises(client_module.NexusTradeApiError) as raised:
            client.wait_for_backtest(
                "bt-1",
                timeout_seconds=0.05,
                poll_interval_seconds=0,
            )

        self.assertEqual(raised.exception.code, "operation_timeout")
        self.assertIn("still running", raised.exception.message)
        self.assertGreater(transport.call_count, 0)

    def test_wait_can_return_a_failed_envelope_instead_of_raising(self) -> None:
        transport = FakeTransport(
            [{"operation": {"id": "bt-1", "status": "failed", "error": {"code": "x"}}}]
        )
        client = client_module.NexusTradeClient(transport=transport)

        operation = client.wait_for_backtest(
            "bt-1",
            poll_interval_seconds=0,
            raise_on_failure=False,
        )

        self.assertEqual(operation["status"], "failed")

    def test_wait_backs_off_and_respects_the_interval_ceiling(self) -> None:
        slept: list[float] = []
        responses = [{"operation": {"id": "bt-1", "status": "running"}} for _ in range(6)]
        responses.append({"operation": {"id": "bt-1", "status": "completed"}})
        transport = FakeTransport(responses)
        client = client_module.NexusTradeClient(transport=transport)

        with mock.patch.object(client_module.time, "sleep", slept.append):
            client.wait_for_backtest("bt-1", poll_interval_seconds=2)

        # 2 -> 3 -> 4.5 -> 6.75 -> 10.125 -> capped at 15.
        self.assertEqual(slept[:5], [2, 3, 4.5, 6.75, 10.125])
        self.assertTrue(all(delay <= 15 for delay in slept))

    def test_wait_does_not_swallow_transport_failures(self) -> None:
        # Reporting an outage as "still running" would hide it behind a timeout.
        transport = FakeTransport(
            [client_module.NexusTradeApiError(0, "transport_error", "dns") for _ in range(3)]
        )
        client = client_module.NexusTradeClient(transport=transport)

        with self.assertRaises(client_module.NexusTradeApiError) as raised:
            client.wait_for_backtest("bt-1", poll_interval_seconds=0)

        self.assertEqual(raised.exception.code, "transport_error")
        self.assertEqual(raised.exception.operation_id, "bt-1")

    def test_wait_recovers_a_transient_poll_without_resubmitting(self) -> None:
        transport = FakeTransport([
            client_module.NexusTradeApiError(0, "transport_error", "tls"),
            {"operation": {"id": "ns-1", "status": "completed"}},
        ])
        client = client_module.NexusTradeClient(transport=transport)
        with mock.patch.object(client_module.time, "sleep"):
            result = client.wait_for_nl_screen("ns-1", poll_interval_seconds=0)
        self.assertEqual(result["status"], "completed")
        self.assertEqual(len(transport.calls), 2)
        self.assertTrue(all(call["method"] == "GET" for call in transport.calls))
        self.assertEqual(transport.calls[0]["path"], transport.calls[1]["path"])

    def test_wait_does_not_retry_authentication_failure(self) -> None:
        transport = FakeTransport([client_module.NexusTradeApiError(401, "invalid_token", "expired")])
        client = client_module.NexusTradeClient(transport=transport)
        with self.assertRaises(client_module.NexusTradeApiError) as raised:
            client.wait_for_nl_screen("ns-1")
        self.assertEqual(raised.exception.code, "invalid_token")
        self.assertEqual(len(transport.calls), 1)

    def test_wait_rejects_a_nonpositive_timeout(self) -> None:
        client = client_module.NexusTradeClient(transport=FakeTransport([]))
        with self.assertRaises(ValueError):
            client.wait_for_backtest("bt-1", timeout_seconds=0)

    def test_http_transport_requires_https_except_on_loopback(self) -> None:
        with self.assertRaises(ValueError):
            client_module.HttpTransport(
                "sk-temp",
                "http://gateway.example/api/v1",
            )

        loopback = client_module.HttpTransport(
            "sk-temp",
            "http://127.0.0.1:3000/api/v1",
        )
        self.assertEqual(loopback.base_url, "http://127.0.0.1:3000/api/v1")

    def test_client_passes_request_timeout_to_http_transport(self) -> None:
        client = client_module.NexusTradeClient(
            api_key="sk-temp",
            base_url="https://api.example/v1",
            request_timeout_seconds=180,
        )
        self.assertEqual(client._transport.timeout_seconds, 180)

        default = client_module.NexusTradeClient(
            api_key="sk-temp",
            base_url="https://api.example/v1",
        )
        self.assertEqual(default._transport.timeout_seconds, 30.0)

        with mock.patch.dict(
            os.environ,
            {
                "NEXUSTRADE_API_KEY": "sk-env",
                "NEXUSTRADE_API_BASE_URL": "https://api.example/v1",
            },
        ):
            from_env = client_module.NexusTradeClient.from_environment(
                request_timeout_seconds=90
            )
        self.assertEqual(from_env._transport.timeout_seconds, 90)

        with self.assertRaises(ValueError):
            client_module.NexusTradeClient(
                api_key="sk-temp",
                base_url="https://api.example/v1",
                request_timeout_seconds=0,
            )
        with self.assertRaises(ValueError):
            client_module.NexusTradeClient(
                transport=FakeTransport([]),
                request_timeout_seconds=60,
            )


class HyperliquidTests(unittest.TestCase):
    def test_ranking_filters_and_replay_separation(self) -> None:
        transport = FakeTransport([{"wallets": []}])
        client = client_module.NexusTradeClient(transport=transport)
        client.research_hyperliquid(
            dataset="research", coin="BTC", through=86399999999, days=90,
            ranking="activeDays", min_fills=250, min_active_days=18,
            offset=50, manifest_sha256="b" * 64,
        )
        self.assertEqual(transport.calls[0]["body"], {
            "dataset": "research", "coin": "BTC", "through": 86399999999,
            "days": 90, "ranking": "activeDays", "minFills": 250,
            "minActiveDays": 18, "offset": 50, "manifestSha256": "b" * 64,
        })
        with self.assertRaises(ValueError):
            client.research_hyperliquid(dataset="tracked", coin="BTC", min_fills=1)
        with self.assertRaises(ValueError):
            client.research_hyperliquid(
                dataset="research", coin="BTC", through=86399999999,
                wallet="0x" + "a" * 40, view="fills", ranking="volume",
            )
        self.assertEqual(len(transport.calls), 1)

    def test_pinned_ranking_page(self) -> None:
        transport = FakeTransport([{"wallets": []}])
        client = client_module.NexusTradeClient(transport=transport)
        client.research_hyperliquid(
            dataset="research", coin="BTC", through=86399999, view="wallets",
            manifest_sha256="b" * 64, offset=50,
        )
        self.assertEqual(transport.calls[0]["body"], {
            "dataset": "research", "coin": "BTC", "through": 86399999,
            "view": "wallets", "manifestSha256": "b" * 64, "offset": 50,
        })

    def test_archive_budget_respects_explicit_timeouts(self) -> None:
        for explicit, expected in ((None, 100.0), (30.0, 30.0), (7.0, 7.0)):
            client = client_module.NexusTradeClient(
                api_key="nt-test", base_url="http://localhost", request_timeout_seconds=explicit,
            )
            with mock.patch.object(client_module, "_urlopen", side_effect=RuntimeError("stop")) as send:
                with self.assertRaises(RuntimeError):
                    client.research_hyperliquid(dataset="research", coin="BTC", through=86399999)
                self.assertEqual(send.call_args.kwargs["timeout"], expected)
                with self.assertRaises(RuntimeError):
                    client.research_hyperliquid(dataset="tracked", coin="BTC")
                self.assertEqual(send.call_args.kwargs["timeout"], explicit or 30.0)

    def test_separate_clocks_and_idempotent_signal(self) -> None:
        indicator = {"customIndicatorId": "ci-1"}
        transport = FakeTransport([{"wallets": []}, {"fills": []}, {"indicator": indicator}])
        client = client_module.NexusTradeClient(transport=transport)
        wallet = "0x" + "a" * 40
        client.research_hyperliquid(dataset="tracked", coin="BTC", as_of=1000)
        client.research_hyperliquid(
            dataset="research", coin="BTC", through=86399999, view="fills",
            wallet=wallet, manifest_sha256="b" * 64, offset=0,
        )
        result = client.create_hyperliquid_indicator(
            name="Flow", coin="BTC", wallets=[wallet], metric="netFlow",
            window_minutes=10, idempotency_key="flow-1",
        )
        tracked, archive, create = transport.calls
        self.assertEqual(tracked["body"], {"dataset": "tracked", "coin": "BTC", "asOf": 1000})
        self.assertEqual(archive["path"], "hyperliquid/research")
        self.assertEqual(archive["body"]["manifestSha256"], "b" * 64)
        self.assertEqual(archive["body"]["offset"], 0)
        self.assertNotIn("asOf", archive["body"])
        self.assertEqual(create["path"], "custom-indicators/hyperliquid")
        self.assertEqual(create["idempotency_key"], "flow-1")
        self.assertEqual(create["body"]["windowMinutes"], 10)
        self.assertEqual(result, indicator)


class CustomIndicatorTests(unittest.TestCase):
    @staticmethod
    def _big_points(count: int) -> list[dict]:
        return [
            {"timestamp": f"2024-04-{(index % 28) + 1:02d}", "value": index,
             "ticker": f"TCK{index:05d}"}
            for index in range(count)
        ]

    def test_a_large_batch_uploads_instead_of_inlining(self) -> None:
        points = self._big_points(20_000)
        transport = UploadingTransport(
            [
                {"indicator": {"customIndicatorId": "ci-1", "pointCount": 0}},
                {
                    "ticket": {
                        "jobId": "job-1",
                        "uploadUrl": "https://storage.example/put",
                        "headers": {"Content-Type": "application/x-ndjson"},
                    }
                },
                {"operation": {"id": "job-1", "status": "queued"}},
                {
                    "operation": {
                        "id": "job-1",
                        "status": "completed",
                        "result": {"acceptedRows": len(points)},
                    }
                },
                {
                    "indicator": {
                        "customIndicatorId": "ci-1",
                        "pointCount": len(points),
                    }
                },
            ]
        )
        client = client_module.NexusTradeClient(transport=transport)

        result = client.create_custom_indicator(
            {"name": "Big", "scope": "asset", "points": points},
            idempotency_key="big-v1",
        )

        # The create request carries no points; they went to storage directly.
        self.assertNotIn("points", transport.calls[0]["body"])
        self.assertEqual(
            [call["path"] for call in transport.calls],
            [
                "custom-indicators",
                "custom-indicators/ci-1/uploads",
                "custom-indicators/ci-1/uploads/job-1/complete",
                "custom-indicators/ci-1/uploads/job-1",
                "custom-indicators/ci-1",
            ],
        )
        ticket_body = transport.calls[1]["body"]
        self.assertEqual(ticket_body["format"], "jsonl")
        self.assertEqual(ticket_body["sizeBytes"], len(transport.uploads[0]["data"]))
        # The server namespaces claims by operation, so reusing the key is
        # safe and cannot overrun its length limit.
        self.assertEqual(transport.calls[1]["idempotency_key"], "big-v1")
        self.assertEqual(transport.uploads[0]["url"], "https://storage.example/put")
        self.assertEqual(
            transport.uploads[0]["content_type"],
            "application/x-ndjson",
        )
        self.assertEqual(
            transport.uploads[0]["data"].count(b"\n"),
            len(points),
        )
        self.assertEqual(result["pointCount"], len(points))
        self.assertEqual(result["upload"]["result"]["acceptedRows"], len(points))

    def test_a_retry_resumes_polling_instead_of_resending_the_batch(self) -> None:
        """An upload interrupted after its PUT must be resumable.

        The replayed ticket carries no uploadUrl because the bytes already
        landed; re-sending them (or failing outright) would strand a caller
        whose only fault was a poll timeout.
        """
        points = self._big_points(20_000)
        transport = UploadingTransport(
            [
                {"indicator": {"customIndicatorId": "ci-1", "pointCount": 0}},
                # Replayed ticket: job known, nothing left to upload.
                {"ticket": {"jobId": "job-1", "status": "validating"}},
                {
                    "operation": {
                        "id": "job-1",
                        "status": "completed",
                        "result": {"acceptedRows": len(points)},
                    }
                },
                {
                    "indicator": {
                        "customIndicatorId": "ci-1",
                        "pointCount": len(points),
                    }
                },
            ]
        )
        client = client_module.NexusTradeClient(transport=transport)

        result = client.create_custom_indicator(
            {"name": "Big", "scope": "asset", "points": points},
            idempotency_key="big-v1",
        )

        self.assertEqual(transport.uploads, [])
        self.assertEqual(
            [call["path"] for call in transport.calls],
            [
                "custom-indicators",
                "custom-indicators/ci-1/uploads",
                # No /complete — the first attempt already started validation.
                "custom-indicators/ci-1/uploads/job-1",
                "custom-indicators/ci-1",
            ],
        )
        self.assertEqual(result["pointCount"], len(points))

    def test_a_failed_upload_raises_rather_than_reporting_success(self) -> None:
        transport = UploadingTransport(
            [
                {"indicator": {"customIndicatorId": "ci-1"}},
                {
                    "ticket": {
                        "jobId": "job-1",
                        "uploadUrl": "https://storage.example/put",
                        "headers": {"Content-Type": "application/x-ndjson"},
                    }
                },
                {"operation": {"id": "job-1", "status": "queued"}},
                {
                    "operation": {
                        "id": "job-1",
                        "status": "failed",
                        "error": {
                            "code": "custom_indicator_upload_failed",
                            "message": "row 4: Invalid datetime",
                        },
                    }
                },
            ]
        )
        client = client_module.NexusTradeClient(transport=transport)

        with self.assertRaises(client_module.NexusTradeApiError) as raised:
            client.create_custom_indicator(
                {"name": "Big", "scope": "asset", "points": self._big_points(20_000)},
                idempotency_key="big-v1",
            )
        self.assertEqual(raised.exception.code, "custom_indicator_upload_failed")

    def test_a_large_batch_needs_an_upload_capable_transport(self) -> None:
        transport = FakeTransport([{"indicator": {"customIndicatorId": "ci-1"}}])
        client = client_module.NexusTradeClient(transport=transport)

        with self.assertRaises(client_module.NexusTradeApiError) as raised:
            client.create_custom_indicator(
                {"name": "Big", "points": self._big_points(20_000)},
                idempotency_key="big-v1",
            )
        self.assertEqual(raised.exception.code, "unsupported_transport")

    def test_datetime_points_are_serialized_as_iso_strings(self) -> None:
        transport = FakeTransport([{"indicator": {"customIndicatorId": "ci-1"}}])
        client = client_module.NexusTradeClient(transport=transport)

        client.create_custom_indicator(
            {
                "name": "Dated",
                "points": [{"timestamp": datetime.date(2024, 4, 1), "value": 3}],
            },
            idempotency_key="dated-v1",
        )
        self.assertEqual(
            transport.calls[0]["body"]["points"],
            [{"timestamp": "2024-04-01", "value": 3}],
        )

    def test_observation_point_kind_materializes_same_day_availability(self) -> None:
        transport = FakeTransport([{"indicator": {"customIndicatorId": "ci-1"}}])
        client = client_module.NexusTradeClient(transport=transport)

        client.create_custom_indicator(
            {
                "name": "Observed",
                "point_kind": "observation",
                "points": [
                    {
                        "timestamp": "2024-04-05",
                        "availableAt": "2024-04-05",
                        "value": 3,
                    }
                ],
            },
            idempotency_key="observed-v1",
        )

        self.assertEqual(transport.calls[0]["body"]["pointKind"], "observation")
        self.assertEqual(
            transport.calls[0]["body"]["points"][0],
            {
                "timestamp": "2024-04-05",
                "availableAt": "2024-04-05T00:00:00.000Z",
                "value": 3,
            },
        )

    def test_large_observation_upload_uses_the_same_availability_contract(self) -> None:
        points = [
            {
                "timestamp": f"2024-04-{(index % 28) + 1:02d}",
                "availableAt": f"2024-04-{(index % 28) + 1:02d}",
                "value": index,
                "ticker": f"TCK{index:05d}",
            }
            for index in range(20_000)
        ]
        transport = UploadingTransport(
            [
                {"indicator": {"customIndicatorId": "ci-1", "pointCount": 0}},
                {
                    "ticket": {
                        "jobId": "job-1",
                        "uploadUrl": "https://storage.example/put",
                        "headers": {"Content-Type": "application/x-ndjson"},
                    }
                },
                {"operation": {"id": "job-1", "status": "queued"}},
                {
                    "operation": {
                        "id": "job-1",
                        "status": "completed",
                        "result": {"acceptedRows": len(points)},
                    }
                },
                {"indicator": {"customIndicatorId": "ci-1", "pointCount": len(points)}},
            ]
        )
        client = client_module.NexusTradeClient(transport=transport)

        client.create_custom_indicator(
            {
                "name": "Observed big",
                "scope": "asset",
                "point_kind": "observation",
                "points": points,
            },
            idempotency_key="observed-big-v1",
        )

        first_row = json.loads(transport.uploads[0]["data"].splitlines()[0])
        self.assertEqual(first_row["availableAt"], "2024-04-01T00:00:00.000Z")
        self.assertEqual(transport.calls[0]["body"]["pointKind"], "observation")

    def test_period_aggregate_derives_availability_from_full_utc_timestamp(self) -> None:
        transport = FakeTransport([{"indicator": {"customIndicatorId": "ci-1"}}])
        client = client_module.NexusTradeClient(transport=transport)

        client.create_custom_indicator(
            {
                "name": "Daily close",
                "point_kind": "period_aggregate",
                "aggregate_period": "1d",
                "points": [
                    {"timestamp": "2024-04-05T00:00:00Z", "value": 3}
                ],
            },
            idempotency_key="daily-close-v1",
        )

        self.assertEqual(
            transport.calls[0]["body"]["points"][0]["availableAt"],
            "2024-04-06T00:00:00.000Z",
        )

    def test_list_passes_the_archive_filter(self) -> None:
        transport = FakeTransport([{"indicators": [{"customIndicatorId": "ci-1"}]}])
        client = client_module.NexusTradeClient(transport=transport)

        indicators = client.list_custom_indicators(include_archived=True)

        self.assertEqual(
            transport.calls[0]["path"],
            "custom-indicators?includeArchived=true",
        )
        self.assertEqual(indicators, [{"customIndicatorId": "ci-1"}])

    def test_replace_archive_restore_use_public_lifecycle(self) -> None:
        transport = FakeTransport(
            [
                {"indicator": {"customIndicatorId": "ci-1", "dataVersion": 2}},
                {"archive": {"customIndicatorId": "ci-1", "forksPaused": 0}},
                {"indicator": {"customIndicatorId": "ci-1", "status": "active"}},
            ]
        )
        client = client_module.NexusTradeClient(transport=transport)

        client.replace_custom_indicator_points(
            "ci-1",
            [{"timestamp": "2024-04-01", "value": 3}],
            idempotency_key="replace-v2",
            allow_shrink=True,
        )
        client.archive_custom_indicator("ci-1", confirm=True)
        client.restore_custom_indicator("ci-1")

        self.assertEqual(
            transport.calls,
            [
                {
                    "method": "PUT",
                    "path": "custom-indicators/ci-1/points",
                    "body": {
                        "points": [{"timestamp": "2024-04-01", "value": 3}],
                        "allowShrink": True,
                    },
                    "idempotency_key": "replace-v2",
                },
                {
                    "method": "DELETE",
                    "path": "custom-indicators/ci-1",
                    "body": {"confirm": True},
                    "idempotency_key": None,
                },
                {
                    "method": "POST",
                    "path": "custom-indicators/ci-1/restore",
                    "body": {},
                    "idempotency_key": None,
                },
            ],
        )

    def test_put_bytes_refuses_a_plaintext_upload_url(self) -> None:
        transport = client_module.HttpTransport("sk-temp", "https://api.example/v1")
        with self.assertRaises(client_module.NexusTradeApiError) as raised:
            transport.put_bytes("http://storage.example/put", b"x", content_type="text/csv")
        self.assertEqual(raised.exception.code, "unsafe_upload_url")

    def test_put_bytes_sends_no_credential(self) -> None:
        transport = client_module.HttpTransport("sk-secret", "https://api.example/v1")
        captured: list[urllib.request.Request] = []

        def fake_urlopen(request, timeout=None):  # noqa: ANN001 - test double
            captured.append(request)
            response = mock.MagicMock()
            response.status = 204
            response.__enter__.return_value = response
            response.__exit__.return_value = False
            return response

        with mock.patch.object(urllib.request, "urlopen", fake_urlopen):
            transport.put_bytes(
                "https://storage.example/put",
                b"rows",
                content_type="application/x-ndjson",
            )

        self.assertEqual(captured[0].get_method(), "PUT")
        self.assertIsNone(captured[0].get_header("Authorization"))
        self.assertEqual(captured[0].data, b"rows")


class MinimumPythonCompatTests(unittest.TestCase):
    """`requires-python` is >=3.10, but developers here run 3.13.

    `datetime.UTC` is a 3.11 alias, so three availability helpers raised
    AttributeError on every 3.10 install while passing locally and shipping to
    PyPI under a 3.10 classifier. CI caught it only as a runtime error deep in
    an unrelated test.

    Deleting the alias reproduces a 3.10 interpreter on any newer one, so this
    fails on the machine that introduces the regression rather than in CI.
    """

    def test_date_only_availability_works_without_the_3_11_utc_alias(self) -> None:
        with _without_utc_alias():
            transport = FakeTransport([{"indicator": {"customIndicatorId": "ci"}}])
            client = client_module.NexusTradeClient(transport=transport)
            client.create_custom_indicator(
                {
                    "name": "Observed",
                    "point_kind": "observation",
                    "points": [
                        {
                            "timestamp": "2024-04-05",
                            "availableAt": "2024-04-05",
                            "value": 3,
                        }
                    ],
                },
                idempotency_key="compat-v1",
            )

        self.assertEqual(transport.calls[0]["body"]["pointKind"], "observation")

    def test_full_timestamp_availability_works_without_the_3_11_utc_alias(
        self,
    ) -> None:
        # Distinct from the date-only case: only a tz-aware ISO timestamp
        # reaches the `astimezone` branch, so the date-only test alone passes
        # even with the alias restored.
        with _without_utc_alias():
            transport = FakeTransport([{"indicator": {"customIndicatorId": "ci"}}])
            client = client_module.NexusTradeClient(transport=transport)
            client.create_custom_indicator(
                {
                    "name": "Daily close",
                    "point_kind": "period_aggregate",
                    "aggregate_period": "1d",
                    "points": [{"timestamp": "2024-04-05T00:00:00Z", "value": 3}],
                },
                idempotency_key="compat-v2",
            )

        self.assertEqual(
            transport.calls[0]["body"]["points"][0]["availableAt"],
            "2024-04-06T00:00:00.000Z",
        )


class HttpTransportUploadTests(unittest.TestCase):
    def test_put_bytes_retries_transient_connection_reset(self) -> None:
        transport = client_module.HttpTransport("sk-temp", "https://api.example/v1")
        attempts = {"count": 0}

        def fake_urlopen(request, timeout=None):  # noqa: ANN001 - test double
            attempts["count"] += 1
            if attempts["count"] == 1:
                raise ConnectionResetError("[Errno 104] Connection reset by peer")
            response = mock.MagicMock()
            response.status = 204
            response.__enter__.return_value = response
            response.__exit__.return_value = False
            return response

        with mock.patch.object(urllib.request, "urlopen", fake_urlopen):
            with mock.patch.object(client_module.time, "sleep"):
                transport.put_bytes(
                    "https://storage.example/put",
                    b"rows",
                    content_type="application/x-ndjson",
                )

        self.assertEqual(attempts["count"], 2)

    def test_put_bytes_does_not_retry_permanent_403(self) -> None:
        transport = client_module.HttpTransport("sk-temp", "https://api.example/v1")
        attempts = {"count": 0}

        def fake_urlopen(request, timeout=None):  # noqa: ANN001 - test double
            attempts["count"] += 1
            raise urllib.error.HTTPError(
                "https://storage.example/put",
                403,
                "Forbidden",
                {},
                None,
            )

        with mock.patch.object(urllib.request, "urlopen", fake_urlopen):
            with mock.patch.object(client_module.time, "sleep"):
                with self.assertRaises(client_module.NexusTradeApiError) as raised:
                    transport.put_bytes(
                        "https://storage.example/put",
                        b"rows",
                        content_type="application/x-ndjson",
                    )

        self.assertEqual(attempts["count"], 1)
        self.assertEqual(raised.exception.code, "upload_failed")
        self.assertEqual(raised.exception.status, 403)

    def test_put_bytes_refuses_redirects_via_no_redirect_handler(self) -> None:
        handler = client_module._NoRedirectHandler()
        request = urllib.request.Request(
            "https://storage.example/put",
            data=b"rows",
            method="PUT",
        )
        with self.assertRaises(client_module.NexusTradeApiError) as raised:
            handler.redirect_request(
                request,
                None,
                302,
                "Found",
                {"Location": "https://other.example/put"},
                "https://other.example/put",
            )
        self.assertEqual(raised.exception.code, "unsafe_redirect")
        self.assertEqual(raised.exception.status, 302)


class Wave2PythonClientHardeningTests(unittest.TestCase):
    def test_create_backtest_rejects_preview_only_force_new_run_and_unknown_args(self) -> None:
        import nexustrade as nt

        transport = FakeTransport([])
        client = client_module.NexusTradeClient(transport=transport)
        book = nt.portfolio("Book", [nt.strategy("S", nt.always(), nt.buy(nt.stock_asset("SPY"), 100))])

        for bad in (
            nt.backtest(book, start_date="2024-01-01", end_date="2024-12-31", preview_only=True),
            nt.backtest(book, start_date="2024-01-01", end_date="2024-12-31", force_new_run=True),
            {
                "tool": "backtest_portfolio",
                "portfolio": book,
                "args": {
                    "start_date": "2024-01-01",
                    "end_date": "2024-12-31",
                    "future_unknown_opt": True,
                },
            },
            {
                "portfolioId": "p-1",
                "startDate": "2024-01-01",
                "endDate": "2024-12-31",
                "previewOnly": True,
            },
        ):
            with self.assertRaises(client_module.UnsupportedBacktestOptionError) as raised:
                client.create_backtest(bad, idempotency_key="bt-bad")
            self.assertIsInstance(raised.exception, ValueError)
        self.assertEqual(transport.calls, [])

    def test_wait_for_operation_preserves_workspace_session_expired_subclass(self) -> None:
        def fetch(_: str) -> dict[str, object]:
            raise client_module.NexusTradeWorkspaceSessionExpiredError(
                401,
                "session expired",
            )

        with self.assertRaises(client_module.NexusTradeWorkspaceSessionExpiredError) as raised:
            client_module.wait_for_operation(
                fetch,
                "op-expired",
                timeout_seconds=1,
                poll_interval_seconds=0,
            )
        self.assertEqual(raised.exception.operation_id, "op-expired")
        self.assertEqual(raised.exception.code, "workspace_session_expired")

    def test_rejects_dot_traversal_segments_and_invalid_timeouts(self) -> None:
        transport = client_module.HttpTransport("sk-test", "https://api.example/api/v1")
        for bad_segment in ("", ".", ".."):
            with self.assertRaises(ValueError):
                client_module._encode_path_segment(bad_segment)
        for bad_path in (
            "portfolios/../secret",
            "portfolios/%2e/admin",
            "portfolios/%2e%2e/admin",
            "portfolios/%2E%2E/admin",
            "portfolios/.%2e/admin",
            "portfolios/%2e./admin",
        ):
            with self.subTest(bad_path=bad_path):
                with self.assertRaises(ValueError):
                    transport.request("GET", bad_path)
        for bad_public_path in (
            "political-disclosures/./trades",
            "political-disclosures/%2E%2E/secret",
            "political-disclosures/%2e%2e/secret",
        ):
            with self.subTest(bad_public_path=bad_public_path):
                with self.assertRaises(ValueError):
                    transport.get_public_api(bad_public_path)

        # Legitimate opaque IDs (including double-encoded literal "%2e%2e" -> "%252e%252e"
        # and dotted IDs like "p.123") are allowed.
        captured_urls: list[str] = []

        def fake_send(req: urllib.request.Request) -> dict[str, object]:
            captured_urls.append(req.full_url)
            return {"ok": True}

        with mock.patch.object(transport, "_send", side_effect=fake_send):
            transport.request(
                "GET",
                f"portfolios/{client_module._encode_path_segment('%2e%2e')}",
            )
            transport.request(
                "GET",
                f"portfolios/{client_module._encode_path_segment('p.123')}",
            )
        self.assertEqual(
            captured_urls,
            [
                "https://api.example/api/v1/nexustrade/portfolios/%252e%252e",
                "https://api.example/api/v1/nexustrade/portfolios/p.123",
            ],
        )

        for bad_timeout in (True, False, float("nan"), float("inf"), float("-inf"), 0, -1):
            with self.subTest(bad_timeout=bad_timeout):
                with self.assertRaises(ValueError):
                    client_module.HttpTransport(
                        "sk-test",
                        "https://api.example/api/v1",
                        timeout_seconds=bad_timeout,  # type: ignore[arg-type]
                    )

        fake = FakeTransport(
            [
                {"brokerage": {"connected": False, "connectUrl": "https://nexustrade.io/connect"}}
                for _ in range(4)
            ]
        )
        client = client_module.NexusTradeClient(transport=fake)
        for bad_timeout in (True, float("nan"), float("inf"), 0):
            with self.assertRaises(ValueError):
                client.connect_brokerage(
                    "alpaca",
                    wait=True,
                    timeout_seconds=bad_timeout,  # type: ignore[arg-type]
                )

    def test_large_append_and_replace_materialize_period_aggregate_availability_without_dead_ticket_fields(
        self,
    ) -> None:
        quarter_points = [
            {
                "timestamp": "2024-04-01T00:00:00Z",
                "value": index,
                "ticker": f"TCK{index:05d}",
            }
            for index in range(20_000)
        ]
        append_transport = UploadingTransport(
            [
                {
                    "ticket": {
                        "jobId": "job-a",
                        "uploadUrl": "https://storage.example/a",
                        "headers": {"Content-Type": "application/x-ndjson"},
                    }
                },
                {"operation": {"id": "job-a", "status": "queued"}},
                {"operation": {"id": "job-a", "status": "completed"}},
                {"indicator": {"customIndicatorId": "ci-1", "pointCount": len(quarter_points)}},
            ]
        )
        client_module.NexusTradeClient(transport=append_transport).append_custom_indicator_points(
            "ci-1",
            quarter_points,
            idempotency_key="append-pk",
            point_kind="period_aggregate",
            aggregate_period="1q",
        )
        first_append_row = json.loads(append_transport.uploads[0]["data"].splitlines()[0])
        self.assertEqual(first_append_row["availableAt"], "2024-07-01T00:00:00.000Z")
        self.assertNotIn("pointKind", append_transport.calls[0]["body"])
        self.assertNotIn("aggregatePeriod", append_transport.calls[0]["body"])

        daily_points = [
            {
                "timestamp": f"2024-04-{(index % 28) + 1:02d}T00:00:00Z",
                "value": index,
                "ticker": f"TCK{index:05d}",
            }
            for index in range(20_000)
        ]
        replace_transport = UploadingTransport(
            [
                {
                    "ticket": {
                        "jobId": "job-r",
                        "uploadUrl": "https://storage.example/r",
                        "headers": {"Content-Type": "application/x-ndjson"},
                    }
                },
                {"operation": {"id": "job-r", "status": "queued"}},
                {"operation": {"id": "job-r", "status": "completed"}},
                {"indicator": {"customIndicatorId": "ci-1", "pointCount": len(daily_points)}},
            ]
        )
        client_module.NexusTradeClient(transport=replace_transport).replace_custom_indicator_points(
            "ci-1",
            daily_points,
            idempotency_key="replace-pk",
            allow_shrink=True,
            point_kind="period_aggregate",
            aggregate_period="1d",
        )
        first_replace_row = json.loads(replace_transport.uploads[0]["data"].splitlines()[0])
        self.assertEqual(first_replace_row["availableAt"], "2024-04-02T00:00:00.000Z")
        self.assertNotIn("pointKind", replace_transport.calls[0]["body"])
        self.assertNotIn("aggregatePeriod", replace_transport.calls[0]["body"])
        self.assertEqual(replace_transport.calls[0]["body"]["mode"], "replace")


if __name__ == "__main__":
    unittest.main()
