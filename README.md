<div align="center">

<img src="https://nexustrade.io/logo192.jpeg" alt="NexusTrade" width="88" height="88">

# NexusTrade Python SDK

**Author trading strategies in typed Python. Backtest them on the engine that runs them live.**

[![PyPI](https://img.shields.io/pypi/v/nexustrade.svg)](https://pypi.org/project/nexustrade/)
[![Python](https://img.shields.io/pypi/pyversions/nexustrade.svg)](https://pypi.org/project/nexustrade/)
[![License](https://img.shields.io/badge/license-MIT-blue.svg)](LICENSE)
[![Types](https://img.shields.io/badge/types-py.typed-informational.svg)](https://peps.python.org/pep-0561/)

[Quickstart](#quickstart) · [Authoring](#authoring-strategies) · [Polling](#jobs-run-on-the-engine--you-poll) · [Agents](#agent-runs) · [Screener](#natural-language-screener) · [Auth](#authentication) · [Errors](#errors)

</div>

---

```bash
pip install nexustrade
```

The base install is **stdlib-only** — no third-party dependencies, importable anywhere.

```bash
pip install 'nexustrade[stats]'   # spec curves, Newey-West, bootstrap
pip install 'nexustrade[documents]' # PDF inspection, OCR, structured extraction
pip install 'nexustrade[compute]' # exact union used by NexusTrade compute
```

Compute helpers such as `nexustrade.host`, `nexustrade.scanned_table`,
`nexustrade.signal`, and `nexustrade.report` ship in this package. Host-backed
operations require the short-lived environment supplied by a NexusTrade compute
run.

Use `nt.prepare_web_pages(pages, max_chars_per_document=1_000_000)` for
deterministic HTML inspection without a model call. `pages` maps source IDs to
HTML strings/bytes, `{"html": ..., "url": ...}` objects, or successful
`host.fetch` result rows. Each result has `document` and `error`; successful
documents contain complete `visible_text` plus separate title, description and
publication hints. The helper removes hidden content and page chrome and decodes
HTML entities using the same parser as `extract_web_pages` and host evidence
verification. Select contiguous report quotes from `document["visible_text"]`;
do not concatenate metadata or separate passages. Over-budget text returns an
explicit error, so a partial source is never presented as complete.

For source tables, `nt.read_source_tables(original_html, source_id=...)` preserves
cells, spans, equal adjacent values and inline fact attributes. Inspect its grid;
`nt.select_source_table_cell(document, table=..., row=..., column=...,
row_headers=[{row, column, text}], column_headers=[{row, column, text}],
role=..., rationale=..., fact_attributes=...)` asserts the exact source context.
It raises on a failed selector rather than silently omitting a historical period.
It does not choose accounting roles or establish absence. Prefer structured SEC
role candidates/resolved facts when available; preserve selected records intact.

Both web helpers also accept successful fetch receipts typed `text/markdown`,
including rendered fallback responses. These preserve the returned Markdown
verbatim in `visible_text` and retain `content_type`; publisher metadata remains
unset. Rendered text is evidence from that fetch response, not original HTML.

`extract_web_pages` supplies the complete prepared visible body, including notes
outside `main`/`article`, within explicit character limits (default 200,000 per
document and request). It never splices a page's beginning and end. Oversized
sources return an error before a model call: inspect the retained source with
`prepare_web_pages`, then explicitly raise affordable limits or select exact
contiguous passages for narrower extraction. Successful results include
host-owned `coverage` alongside `document`/`error`. This describes supplied text,
not proof that the model correctly extracted every fact. Scripts, hidden text and
page chrome are excluded by the visible-text projection; original fetched bytes
remain the authority for inspecting those elements. A size error or a partial
passage cannot support a claim that a disclosure is absent from the whole source.

For document-derived computation, keep extraction and interpretation separate.
`extract_rows`/`extract_pdfs` preserve source observations. A corpus can recover
document-level facts and logical rows in one schema-bound pass:

```python
extracted = nt.extract_pdfs(
    documents,  # PDF bytes or successful host.fetch result objects
    document_schema={"report_date": "string", "filing_type": "string"},
    rows_schema={"asset": "string", "transaction_date": "string"},
    instructions="Return the rows requested by the task, preserving repeated rows.",
)

for source_id, result in extracted.items():
    document = result["document"]  # includes source_id
    rows = result["rows"]          # each includes source_id + _source_row_index
```

The helper sends the supplied PDF corpus in one schema-bound request by default
when it fits the gateway's combined file-input limit. It partitions only at that real
byte boundary. By default, a transport or structured-output failure remains one
failed logical request; it is not retried as smaller paid model requests. Set
`min_rows_per_document=1` only when the selected source class guarantees every
document contains at least one logical row; this constrains the same request and
prevents a schema-valid empty shell. Omit it when a valid document may be empty.
In a full JSON Schema row object, explicitly declared `required` fields retain
their non-null types; undeclared fields are made nullable for strict output. Use
that standard schema mechanism only for source-guaranteed row anchors.
Set `rows_retries` explicitly only to retry the same peer corpus. Set
`documents_per_request` only to intentionally partition a corpus; use `1` for
the compatibility one-document OCR path. Use
`inspect_document` only when a concrete ambiguity actually needs visual review.
For complete-corpus work, treat search results as leads rather than an inventory.
Use the publisher's listing/API/index boundary; when its metadata does not prove
document membership, extract the minimal identity fields with `document_schema`
and exclude mismatches before projecting rows.
`derive_rows` then adds a schema-bound `derived` object while retaining every
raw record unchanged:

```python
projected = nt.derive_rows(
    source_rows,
    instruction={
        "request": user_request,
        "decision": "Derive the requested component predicates from the complete record.",
    },
    derived_schema={
        "type": "object",
        "properties": {
            "eligible": {"type": "boolean"},
            "resolution_status": {"type": "string"},
            "evidence": {"type": "array", "items": {"type": "string"}},
        },
    },
    evidence_requirements={"eligible": "always"},
)
```

`evidence_requirements` is optional. Its values are `always`, `truthy`,
`falsey`, or `nonempty`. When a condition applies, the model must cite a scalar
value through an RFC 6901 JSON Pointer relative to the same raw row. The SDK
resolves the pointer and attaches the immutable value under `evidence_refs`;
free-form model quotations are not the evidence boundary.
Malformed multi-row responses are split into smaller batches. When splitting
reaches its configured depth, that terminal batch receives up to two
schema-repair attempts by default via `max_validation_retries`. Repair feedback
includes bounded valid scalar paths from the same row, never another row or a
hidden answer. Gateway transport retries remain a separate policy.

For acceptance-critical semantic filters, code computes the requested Boolean
predicate from independent derived fields and may then audit only the proposed
inclusions. Preserve each raw record and its candidate predicates; the audit can
block direct contradictions or explicit exclusions but cannot invent a stricter
proof burden from missing corroboration:

```python
audited = nt.audit_inclusions(
    proposed,
    instruction="The user's exact inclusion and exclusion contract.",
)
```

A blocked audit result always includes a host-validated record-local evidence
reference. Its `value` is copied by the SDK from the proposed row, not authored
by the model. The exact result shape is one `{raw, derived}` pair per input;
`derived` contains the model-reported `required_predicate_contradicted` and
`explicit_exclusion_present` components, `reason`, and `evidence_refs`. The SDK
mechanically adds `inclusion_supported` as the negation of those two blockers.

When a material task-local decision already has a positive condition, proposed
outcome, reason, and same-record evidence pointers, independently verify that
the proposal agrees with the complete record before trusting it:

```python
verification = nt.verify_semantic_citations(
    evidence_id="semantic-batch-1",
    request=user_request,
    assertions=[
        {
            "assertionId": "source-row-1",
            "completeRecordEvidence": source_row,
            "criteria": [
                {
                    "criterionId": "requested-state",
                    "positiveCondition": "The requested state is present.",
                    "proposedOutcome": "true",
                    "proposedReason": "The complete record supports it.",
                    "citedPaths": ["/status"],
                }
            ],
        }
    ],
)
```

The host resolves each RFC 6901 pointer, exposes all scalar evidence from that
same record to the native-Luna verifier, and rejects changed IDs, lost
decisions, or cross-record citations. Verdicts are `supported`,
`contradicted`, or `insufficient`; the verifier never rewrites the proposal.

The model can only return task-specific derived fields keyed to a host-owned
input index; it cannot rewrite or drop the raw record.

## Quickstart

```python
from nexustrade import NexusTradeClient, always, backtest, buy, portfolio, stock_asset, strategy

client = NexusTradeClient()

book = portfolio("Example", [
    strategy("Buy SPY", always(), buy(stock_asset("SPY"), 100)),
])

operation = client.create_backtest(
    backtest(book, start_date="2024-01-01", end_date="2024-12-31"),
    idempotency_key="example-v1",
)
result = client.wait_for_backtest(operation["id"])
print(result["result"])
```

Backtest operations may include `warnings: list[str]` immediately after
submission and again in the terminal `result`. Treat them as material caveats;
they do not change a successful operation into a failure.

### Benchmark

A terminal `result` also carries the benchmark the run was compared against:
`result["baselineSymbol"]` and `result["baselineStatistics"]`, the buy-and-hold
benchmark's statistics over the same window (for example
`baselineStatistics["percentChange"]`). Choose the benchmark with
`backtest(..., baseline_asset={"type": "Stock", "symbol": "QQQ"})`, or
`{"type": "Cryptocurrency", "symbol": "BTC-USD"}`. `baseline_symbol` is the
older Stock-only shorthand; pass one or the other, never both. When both are
omitted, the single traded stock or option underlying is the benchmark,
otherwise SPY.

Changed in 5.2.0: an omitted baseline used to be SPY for every API backtest.
It is now inferred exactly as the MCP `backtest_portfolio` tool infers it, and
an explicit baseline symbol is uppercased. Earlier results were not rerun. A
new run of the same book can therefore report a different benchmark, so pass
the baseline explicitly where an earlier comparison must hold.
A cached single-name spec that omitted the baseline therefore runs once more
after upgrading, because its benchmark is now part of the run's identity. The
portfolio handle accepts the same typed benchmark: `Portfolio.backtest(..., baseline_asset=...)`.

### Equity curve and fills

The terminal `result["statistics"]` carries the aggregates (`percentChange`,
`sharpeRatio`, `sortinoRatio`, `maxDrawdown`, `winRate`, `profitFactor`,
`closedTradeCount`, `totalFees`). The curve and the individual fills are
separate reads:

```python
curve, page = [], 1
while page is not None:
    batch = client.get_backtest_history(backtest_id, page=page, page_size=5000)
    curve += batch["points"]          # time, value, cash, positionValue, comparisonValue, reservedCollateral
    page = batch["nextPage"]

fills = client.list_backtest_events(
    backtest_id, event_types=["Order"], order_statuses=["Filled"], page_size=50,
)
for row in fills["events"]:
    print(row["timestamp"], row["event"])
```

Per-tick history is retained for 30 days. Events exist only for a run
submitted with `backtest(..., generate_events=True)` (5x research tokens) and
are retained for 3 days; otherwise `list_backtest_events` raises
`events_unavailable`. Both raise `backtest_not_ready` while the run is in
flight.

### Collateral at risk

A terminal operation's `result["statistics"]` answers how much capital the run
had on the line, not only what it returned. Two keys carry it, typed as
`BacktestCollateralStatistics`:

| Key                         | Meaning                                                     |
| --------------------------- | ----------------------------------------------------------- |
| `peakReservedCollateral`    | Largest collateral locked at any tick, in account currency  |
| `medianReservedCollateral`  | Median across the ticks that held at least one position     |

Both are optional and may be `None`, and that absence is a real answer: a
backtest run before the engine reported collateral has no value, which is not
the same as a book that locked nothing. Display "not recorded" rather than `$0`
— a zero here reads as "this strategy risks nothing", the opposite of what an
unpopulated field means. Do not substitute the portfolio's value either: a book
risking a few thousand dollars would be reported as risking all of it.

Never reconstruct either number from `cash - buyingPower`. Buying power is
clamped at both ends and carries an open credit-spread premium term, so the
inversion breaks precisely on the heavily collateralised books this measures.

## Authoring strategies

Every builder is generated from the same indicator specification the NexusTrade
engine runs, so a book is **valid by construction** rather than by convention.
Indicators compose with ordinary Python operators.

```python
import nexustrade as nt

book = nt.portfolio("Momentum", [
    nt.strategy(
        "Rotate into strength",
        nt.always(),
        nt.dynamic_rebalance(
            universe_config=nt.universe("SP500"),
            pipeline=[
                nt.filter(nt.Price(nt.CANDIDATE) > nt.SMA(nt.CANDIDATE, 200)),
                nt.select_top(nt.RSI(nt.CANDIDATE, 14), 10),
            ],
            weight_indicator=nt.RSI(nt.CANDIDATE, 14),
            limit=10,
            deployment_percent=nt.Value(80),
        ),
    ),
], initial_value=100_000)
```

Congressional-disclosure signals are native indicators too. House and Senate
are combined unless you explicitly choose a chamber; amount metrics default to
the disclosed lower bound and confirmed option disclosures are excluded by
default:

```python
pelosi_purchases = nt.PoliticalTrades(
    nt.CANDIDATE,
    "Nancy Pelosi",
    "BuyAmount",
    90,
    "LowerBound",
    "Equity",
)
```

Use `""` as the filer to include all members. `BuyCount` counts canonical
purchase events, while `BuyAmount` measures disclosed magnitude. Select
`"Option"` only when you want option-disclosure activity associated with the
underlying ticker.

Order execution belongs to the strategy. Omit it for the backward-compatible
Market default, use a fixed unit price for Buy/Sell, or set an option strategy's
maximum net debit / minimum net credit:

```python
nt.strategy(
    "Buy SPY at my price",
    nt.always(),
    nt.buy(nt.stock_asset("SPY"), 10),
    order_execution=nt.limit_order(
        price=nt.unit_price_limit(500),
        working_time=nt.good_for_day(),
    ),
)

nt.strategy(
    "Sell the spread for $1.50 or better",
    nt.always(),
    option_action,
    order_execution=nt.limit_order(
        price=nt.minimum_net_credit(1.5),
        working_time=nt.good_for_minutes(30),
    ),
)
```

An option net limit can also follow a position the strategy holds. Pass an
indicator instead of a number and the engine evaluates it when the strategy
fires. If it has no positive value at that moment, no order is placed:

```python
nt.strategy(
    "Sell the credit spread for the debit fill plus $0.50",
    when_debit_spread_held,
    credit_spread_action,
    order_execution=nt.limit_order(
        price=nt.minimum_net_credit(
            nt.Plus(nt.OptionSpreadEntryPrice("SPX", "call", "long", "vertical"), nt.Value(0.5))
        ),
        working_time=nt.good_for_day(),
    ),
)
```

`current_limit()` creates a quote-relative Limit for dynamic rebalance
strategies. It keeps the no-worse-than-current-quote protection, but it is not a
resting price target. Live option strategies must choose an explicit Limit
policy.

### Option selection and execution limits

`strategy(..., pending_order_policy="CancelConflictingBuys")` enables backtest-only
exit priority over conflicting pending buys. Omission preserves waiting. Paper
and live deployment reject this opt-in because broker cancellation acknowledgements
are not implemented. The setting also accepts explicit `"Wait"`.

Builders describe drafts. Generation does not prove that the engine can execute
every requested rule; the API validates complete portfolios and their conditions.

- Expiration selectors support a DTE window and `nearest`, `middle`, or
  `furthest`. `middle` selects the middle eligible expiration by index, not the
  expiration nearest a target such as 180 days. There is no monthly-only or
  quarterly-only expiration filter.
- `rebalance_option` accepts `renew_before_days` (integer 1–90) and
  `revisit_disclosed_targets`. These maintain modeled political-disclosure
  option targets. The strategy must contain a `NewPoliticalDisclosure` condition
  for instrument `Option` with exactly one member ID. These fields do not
  implement a general close-and-replace roll for a trend strategy.
- For backtests, the job's `fee_config["OptionSlippageFraction"]` sets quote-side
  fills: `0` uses the midpoint, `1` uses ask for buys and bid for sells, and the
  default is `0.5`. This job setting does not add a last-trade fallback or define
  live order execution.
- Evaluation timing and order execution are separate. `OpenClose` schedules
  evaluations at session open and close; it does not itself carry a signal
  observed at close into an order at the next open. Explicit zero timing offsets
  and a `gt(MinutesAfterOpen(), Value(0))` condition can restrict evaluations
  to the calendar session close. `MinutesUntilClose` counts down to 16:00 Eastern,
  so it cannot identify an early session close.

When authoring an approximation, describe the actual expiration policy, signal
timing, fills, and replacement behavior. Backtest results describe that
implementation, not the exact method it approximates.

<details>
<summary><b>What you can build</b> — 170+ generated builders</summary>

| Group               | Examples                                                                                       |
| ------------------- | ---------------------------------------------------------------------------------------------- |
| **Price & volume**  | `Price` `OpeningPrice` `HighOfDay` `MinuteBarHigh` `MinuteBarLow` `HeikinAshi` `VWAP` `Volume` `GapPercentage` |
| **Technicals**      | `SMA` `EMA` `RSI` `BollingerBand` `AverageTrueRange` `CrossAbove`                              |
| **Position state**  | `PositionValue` `PositionPercentChange` `PositionMaxDrawdown`                                  |
| **Portfolio state** | `PortfolioValue` `BuyingPower` `MaxDrawdown` `InitialValue`                                    |
| **Fundamentals**    | `Fundamental` `Economic` `DaysUntilEarnings` `IsIndexMember` `IsIndustry`                      |
| **Options**         | `OptionDaysToExpiration` `OptionCollateral` `OptionSpreadEntryPrice` `OptionUnrealizedPnL` `open_option` `close_option` |
| **Actions**         | `buy` `sell` `alert` `dynamic_rebalance` `rebalance_option`                                    |
| **Selection**       | `filter` `select_top` `select_percentile` `universe`                                           |
| **Logic**           | `always` `at_least` `at_most` `exactly` `fewer_than` `multi` `sequence`                        |
| **Anchored levels** | `IndicatorAtEntry` `LastOrderPrice` `IndicatorAtMinutesAfterOpen` `IndicatorWindowAgo`         |

Full list: `python -c "import nexustrade; print(nexustrade.__all__)"`

</details>

## Jobs run on the engine — you poll

`create_*` enqueues work and returns immediately. It does **not** block until
results exist. There are no webhooks today.

```mermaid
sequenceDiagram
    participant You
    participant SDK
    participant Engine

    You->>SDK: create_backtest(book)
    SDK->>Engine: POST (enqueue)
    Engine-->>SDK: id, status=queued
    SDK-->>You: operation (returns immediately)

    loop wait_for_backtest — backoff 2s→15s
        SDK->>Engine: GET /operations/{id}
        Engine-->>SDK: status update
    end

    SDK-->>You: result (when completed)

    Note over You,Engine: Poll timeout raises operation_timeout.<br/>The job keeps running — call wait again with the same id.
```

Every job kind reports the same envelope, so one poller serves all of them:

```python
{
  "id": "op_...",
  "kind": "backtest",          # backtest | optimization | walk_forward
  "status": "queued",          # queued | running | completed | failed | cancelled
  "result": {...},             # present only once terminal
  "error": {"code": ..., "message": ..., "retryable": ...},
}
```

```python
finished = client.wait_for_backtest(operation["id"])   # blocks on deterministic backoff
```

| Option                      | Default | Meaning                                            |
| --------------------------- | ------- | -------------------------------------------------- |
| `timeout_seconds`           | `900`   | Give up waiting (the job keeps running)            |
| `poll_interval_seconds`     | `2`     | First interval; backs off 1.5×                     |
| `max_poll_interval_seconds` | `15`    | Interval ceiling                                   |
| `raise_on_failure`          | `True`  | Raise on `failed`/`cancelled` instead of returning |

A timeout raises `operation_timeout` and does **not** cancel the job — call the
waiter again with the same id rather than resubmitting.

Transient network and HTTP 408/429/5xx polling failures retry the same operation
at most twice consecutively, within the wait deadline. Persistent failures keep
their original error code and operation ID; no new job is submitted.

**Batches.** `create_backtests` submits many in one request and returns one
operation each; `wait_for_backtests(operations)` waits on all of them. Prefer it
over a loop: one request, one idempotency key, one rate-limit slot.

**Optimization and walk-forward** follow the identical shape:

```python
study = client.create_walk_forward(
    nt.walk_forward(book, global_start_date="2022-01-01",
                    global_end_date="2024-12-31", fold_count=4),
    idempotency_key="wf-v1",
)
client.wait_for_walk_forward(study["id"])
```

## Deploying a portfolio

Authoring and backtesting a book does not persist it. `save` writes it to your
account; `deploy` starts running it.

```python
book = portfolio("Momentum", [...])

book.save(idempotency_key="momentum-v1", client=client)   # persists; sets book.id
deployment = book.deploy(client=client)                   # starts paper trading
book.undeploy(client=client)                              # stops it
```

**`save` and `deploy` produce different ids, and the distinction matters.**
`save` persists a _draft_ and sets `book.id` to it. `deploy` mints the real
paper portfolio and returns its own `portfolioId` — deploying creates a
portfolio rather than converting the draft into one, so the two ids coexist.
Hold on to `deployment["portfolioId"]` for anything that reads live state;
`book.id` addresses the draft.

```python
deployment["portfolioId"]      # the running portfolio
deployment["deploymentType"]   # paper, unless you deployed an existing live one
deployment["outcome"]          # created | reactivated
```

Every handle method takes `client=` as a keyword argument and falls back to
`NexusTradeClient.from_environment()` when omitted. The same operations exist on
the client itself — `client.deploy(portfolio_id)`, `client.undeploy(...)` — when
you have an id rather than a handle.

```python
client.list_portfolios(include_paper=True, include_positions=True)
client.get_portfolio(portfolio_id)
```

### Editing a saved portfolio

`update_portfolio` applies deterministic edits with no LLM in the path. The
`operations` sequence is a typed union of `TypedDict`s, so a type checker knows
which keys each edit needs.

```python
from nexustrade import PortfolioEditOperation

operations: list[PortfolioEditOperation] = [
    {"type": "rename", "name": "AAPL Income"},
    {
        "type": "replaceStrategy",
        "targetStrategyId": strategy_id,  # or targetStrategyName
        "strategyObject": nt.strategy(
            "Buy AAPL",
            nt.always(),
            nt.buy(nt.stock_asset("AAPL"), 25, "percent of portfolio"),
            order_execution=nt.limit_order(
                price=nt.unit_price_limit(150),
                working_time=nt.good_for_day(),
            ),
        ),
    },
]

client.update_portfolio(portfolio_id, operations, idempotency_key="aapl-limit-v1")
```

Prefer one `updatePortfolio` operation with a finished `portfolio` patch.
It can combine `strategies`, `deployment` (frequency and timing), `name`,
`policy.stockEligibility`, `dividendPolicy`, and alerts. Omitted fields retain
their saved values. Draft starting capital and capabilities can change only
before deployment. The existing strategy and rename operations remain supported.
Every authored operation for the target in one call commits together; validation
failure saves none of them. Reusing the same idempotency key replays the saved
result. Deploy, undeploy, delete and automated approval remain separate account
operations.

**`replaceStrategies` replaces the whole set**, so a strategy left out of the
list is deleted. Carry unchanged strategies through verbatim, including the
`orderExecution` each already has, or a working Limit silently reverts to
Market. `removeStrategies` takes strategy ids from a fetched portfolio; removal
by name is rejected.

Stock eligibility is part of what you author. Pass
`policy={"stockEligibility": {...}}` to `portfolio(...)`, or call
`set_stock_eligibility(...)` on a portfolio, to set market-cap bounds, an
industry filter, `missingMarketCapBehavior`, `shareClassBehavior`, or
`excludedTickers`, the tickers the portfolio never picks. Omitted fields take the
defaults. A GOOG/GOOGL pairs book needs `ALL_CLASSES`, because
the default keeps one share class per company:

```python
pair = portfolio(
    "GOOG/GOOGL pair",
    strategies,
    policy={"stockEligibility": {"shareClassBehavior": "ALL_CLASSES"}},
)
```

Automated trading is never authored. Only the owner enables it, in Portfolio
Settings, and a policy that names `automatedApproval` raises before anything is
sent. Fetched portfolios include a read-only `policy` snapshot; saving or
backtesting a copy of one sends its stock eligibility and nothing else.

`list_portfolios` filters with `include_paper`, `include_live`,
`include_inactive`, `include_chat_portfolios`, `search`, `limit`, and `page`.
`include_positions` defaults off when `search` is set.

**A portfolio you create here is always paper**, and minting a _live_ one still
happens in the web app. Orders and brokerage status are reachable from here;
see [Live trading](#live-trading).

**But `deploy` can start live trading.** Given the id of a portfolio that is
already deployed, it reactivates that portfolio as whatever it already is — so
`client.deploy(id)` on a paused live portfolio resumes live trading against the connected
brokerage, and `include_live=True` above will hand you such an id. Check `deployment["deploymentType"]` before
treating a deploy as simulated.

## Live trading

Live trading needs a brokerage linked to your account. Linking is an OAuth
redirect, so an API key cannot complete it — a human opens the URL.

```python
client.list_brokerages()
# [{"brokerage": "Alpaca", "connected": False,
#   "connectUrl": "https://nexustrade.io/live-trading"}, ...]

client.connect_brokerage("Alpaca")   # prints the URL, waits until connected
```

`connect_brokerage` waits by default **only when stdout is a terminal**. In CI or
cron it raises `brokerage_not_connected` immediately with the
URL in the message, rather than stalling for five minutes in front of nobody.
Pass `wait=True` or `wait=False` to force either.

A live-only listing that comes back empty raises the same error rather than an
empty list, since an empty array says nothing about why:

```python
client.list_portfolios(include_live=True, include_paper=False)
# NexusTradeApiError: brokerage_not_connected: No live portfolios, and no
# brokerage is connected. Connect one at https://nexustrade.io/live-trading
```

### Orders

```python
result = client.create_orders(
    portfolio_id,
    [{"asset": {"name": "SPY", "type": "STOCK", "symbol": "SPY"},
      "side": "BUY", "quantity": 10, "orderType": "MARKET"}],
    idempotency_key="rebalance-2024-04-01",
)

# Dollar notional (stock/crypto only — options require contract quantity):
client.create_orders(
    portfolio_id,
    [{"asset": {"name": "AAPL", "type": "STOCK", "symbol": "AAPL"},
      "side": "BUY", "amount": 500, "orderType": "MARKET"}],
    idempotency_key="buy-aapl-500",
)
```

**Paper orders are accepted immediately. Live orders are staged for approval
and are never sent to a broker by this call.**

```python
if result["requiresApproval"]:
    print("nothing has traded yet — approve at", result["approvalUrl"])
```

There is no argument, scope, or flag that submits a live order without
approval. The brokerage boundary refuses an unapproved live order regardless of
what any caller asks for, so this is a property of the system rather than a
promise made by this method. At most 50 orders per request.

Listing requires a `read` key; cancellation requires a `trade` key. Both
require a registered account.

```python
page = client.list_orders(
    portfolio_id=portfolio_id,
    statuses=["Accepted", "Pending User Approval"],
    page=1,
    limit=50,
)
print(page["orders"], page["totalPages"])

# Cancel only explicit IDs you selected from the listing.
cancellation = client.cancel_orders(
    ["ORDER_ID"],
    portfolio_id=portfolio_id,
    idempotency_key="cancel-order-v1",
)
print(cancellation["canceled"], cancellation["rejected"])
```

Listing defaults to `Accepted` and `Pending User Approval`. Request `Pending`,
`Partially Filled`, `Filled`, or `Canceled` explicitly to inspect other states.
Pages are 1-based, with a default limit of 50 and a maximum of 100. The response
includes `orders`, `total`, `returned`, `page`, `limit`, `totalPages`, `truncated`,
and `ignoredStatuses`; unknown statuses are reported there when valid statuses
remain, and a wholly invalid filter raises an error. Set
`include_rebalance_orders=True`
for an additional page of pending rebalance actions. Their IDs are separate from
order IDs and cannot be passed to cancellation.

Cancellation accepts at most 50 IDs and returns `canceled` and `rejected` arrays.
Each success includes `orderId`, `mode` (`db`, `broker`, or `already_canceled`),
and `canceledOrderIds`, including sibling legs canceled together. Each rejection
includes `orderId` and `reason`. Inspect both arrays: HTTP success does not mean
every order was canceled. The optional portfolio ID guards against canceling an
order from another portfolio. Reuse the same idempotency key and identical
payload when retrying; an already canceled order returns `already_canceled`.

The same cancellation rules as MCP/REST apply: `Accepted` and
`Pending User Approval` orders can be canceled; `Pending`, `Partially Filled`,
and `Filled` orders are rejected. Rebalance children must be managed through
their parent action. Live orders with a broker ID invoke broker cancellation.
Creation still stages live orders for human approval.

## Your own data

A custom data source is a time series you own — sentiment counts, a proprietary
factor, anything the platform does not already carry. Create one, then reference
it from a strategy with `CustomIndicator`.

```python
series = client.create_custom_indicator(
    {
        "name": "WSB NVDA Mentions",
        "scope": "asset",
        "description": "Daily r/wallstreetbets mentions",
        "point_kind": "observation",
        "points": [
            {"timestamp": "2024-04-01", "value": 152, "ticker": "NVDA"},
            {"timestamp": "2024-04-02", "value": 90, "ticker": "NVDA"},
        ],
    },
    idempotency_key="wsb-mentions-v1",
)

busy = CustomIndicator(stock_asset("NVDA"), series["customIndicatorId"]) > 100
book = portfolio("Attention", [
    strategy("Buy the buzz", busy, buy(stock_asset("NVDA"), 25)),
])
```

`scope` is `"global"` (one series) or `"asset"` (one series per ticker, so every
point needs a `ticker`). It cannot be changed after creation.

Declare `point_kind` whenever the time semantics are known: `observation` for
point-in-time samples, `period_aggregate` plus `aggregate_period` (`1d`, `1w`,
`1mo`, or `1q`) for closed-period values, and `disclosed` for values with an
explicit publication time on every row. The SDK applies this contract before
both inline and large-upload writes. In particular, a same-day date-only
observation becomes an explicit same-day UTC instant instead of being shifted
to the next calendar day by the conservative date-only ingestion fallback.

**Size is not a constraint.** `points` is unlimited. A batch that fits the
request goes with it; a larger one is uploaded to storage and validated before
the call returns. Either way the returned indicator reflects what actually
landed, and an upload that fails validation raises rather than reporting
success.

**Growing a series.** Append to the same id every run:

```python
client.append_custom_indicator_points(
    series["customIndicatorId"],
    [{"timestamp": "2024-04-03", "value": 118, "ticker": "NVDA"}],
    idempotency_key="wsb-mentions-2024-04-03",
)
```

Creating a fresh series per run splits the history into fragments no strategy
can read. Re-sending an identical batch is safe — the duplicate is not written
twice.

| Call                                                              | Purpose                   |
| ----------------------------------------------------------------- | ------------------------- |
| `create_custom_indicator(spec, idempotency_key=...)`              | Create, optionally seeded |
| `append_custom_indicator_points(id, points, idempotency_key=...)` | Add points                |
| `replace_custom_indicator_points(id, points, idempotency_key=...)` | Replace points, retain id |
| `archive_custom_indicator(id)` / `restore_custom_indicator(id)`  | Reversible lifecycle      |
| `list_custom_indicators()` / `get_custom_indicator(id)`           | Discover ids and coverage |

Points accept `timestamp`, `value`, `ticker`, `asset_type`, and `available_at`
— snake_case or camelCase, with `date`/`datetime` objects allowed. Set
`available_at` when a value became knowable later than it is dated: an earnings
figure stamped to quarter-end but published weeks after. An unrecognized field
raises rather than being silently dropped.

To hand over a file you already have on disk,
`create_custom_indicator_upload` / `complete_custom_indicator_upload` /
`wait_for_custom_indicator_upload` expose the three steps directly. CSV, JSON,
and JSONL up to 100 MB.

## Agent runs

Every other job is fire-and-poll. **Agents are not** — three states
(`pending_plan_approval`, `pending_action_approval`, `awaiting_user_input`)
cannot advance without you. Iterate the run and answer when it blocks:

```mermaid
sequenceDiagram
    participant You
    participant Run as AgentRun
    participant Engine

    You->>Run: create_agent(prompt)
    Run->>Engine: POST /agents
    Engine-->>Run: run id

    loop for event in run
        Run->>Engine: GET events (cursor)
        Engine-->>Run: new events

        alt event.needs_approval
            Run-->>You: plan or action awaiting approval
            You->>Run: approve() or reject()
            Run->>Engine: POST approval
        else event.needs_input
            Run-->>You: awaiting user input
            You->>Run: say("...")
            Run->>Engine: POST message
        else
            Run-->>You: event.text
        end
    end

    Run-->>You: terminal

    Note over You,Engine: Without approve/say, the run stalls and bills.<br/>Reattach later with attach_agent(run.id).
```

```python
run = client.create_agent("Find momentum names in the S&P 500",
                          idempotency_key="momentum-scan-v1")
for event in run:
    print(event.text)
    if event.needs_approval:
        run.approve()
    if event.needs_input:
        run.say("Focus on tech")
```

## Natural-language screener

Market data is available through the natural-language screener: describe the
screen and NexusTrade returns the matching rows.

```python
import nexustrade as nt

screen = nt.nl.screen_stocks(
    "technology stocks with a market cap over 100 billion and a PE under 30"
)
print(screen.outcome, screen.row_count)
print(screen.rows)
```

The low-level client methods are there when you want to poll yourself:

```python
started = client.create_nl_screen("large cap biotech with positive free cash flow")
done = client.wait_for_nl_screen(started["id"])
```

Branch on `outcome`, not on status alone:

| `outcome`           | Meaning                                                   |
| ------------------- | --------------------------------------------------------- |
| `ROWS`              | Matches found                                              |
| `EMPTY`             | Every filter ran and nothing cleared them all — an answer  |
| `CLARIFICATION`     | The question was ambiguous; `clarification` asks           |
| `GENERATION_FAILED` | The retry budget was spent — the only case worth retrying  |

`screen.tables` names the datasets the answer drew on, and
`screen.used_fallback_tables` is `True` when the screener could not narrow its
sources first, which makes a wrong-table answer more likely. Screening spends
LLM credits.

## Hyperliquid wallet research

Rank wallets by gross closed P&L for a completed UTC week on one perpetual market.
Use a registered account with read scope. The built-in client allows 100 seconds for retrospective queries by default. An explicit request timeout overrides this.

```python
import datetime as dt

client = NexusTradeClient.from_environment()
end = dt.datetime(2026, 12, 14, tzinfo=dt.timezone.utc)
results = client.research_hyperliquid(
    dataset="research", coin="xyz:NVDA", days=7,
    through=int(end.timestamp() * 1000) - 1, limit=5,
)
```

For historical wallet rankings, select `ranking` from `grossClosedPnl` (default),
`netClosedPnl`, `fills`, `activeDays` or `volume`. Set `min_fills` and
`min_active_days` to require minimum activity before sorting.

`netClosedPnl` subtracts USDC trading fees on every fill in the window, including
opening trades, from gross closed P&L. It excludes funding and unrealized P&L.
Net rankings omit wallets with missing fees or nonzero fees outside USDC.
Other rankings retain those wallets and omit their `netClosedPnl` field.

Use a window within one verified archive. Retain these filters when paging
through rankings and omit them for individual wallet fills.

Use `view="fills"` with a wallet from the result and set `manifest_sha256` to
`provenance.manifestSha256` from the ranking. Keep the same dates and pin
when paginating either wallet rankings or fills. Set `offset` to the number
of rows already read. Historical results cannot establish leverage,
net returns, or when a strategy could have known about a trade.

For monitored wallets, use `dataset="tracked"` with an optional `as_of`
in epoch milliseconds. Check `truncated` before interpreting a ranking.
Creating a managed indicator requires write scope, a stable idempotency key
and continuous live coverage for every selected wallet. Missing coverage
returns a conflict. Creating an indicator never places orders.

## Congressional trades

House and Senate stock disclosures (STOCK Act periodic transaction reports) are
readable as data, separately from the `PoliticalTrades` strategy indicators.
The client calls NexusTrade's REST API at `/api/political-disclosures`, on the
same host as the SDK routes.

Seven reads work with no API key and no workspace, so a bare client is enough:

```python
from nexustrade import NexusTradeClient

client = NexusTradeClient()  # no API key needed for these reads

page = client.list_congressional_trades(
    ticker="NVDA", from_date="2026-01-01", limit=5
)
for trade in page["data"]["trades"]:
    print(
        trade["availableAt"],  # public from here: the date to trade from
        trade["filerName"],
        trade["action"],
        trade["ticker"],
        trade["amountBracket"],
    )

# Next page: the same filters plus the cursor.
if page["data"]["nextCursor"]:
    client.list_congressional_trades(
        ticker="NVDA",
        from_date="2026-01-01",
        limit=5,
        cursor=page["data"]["nextCursor"],
    )

pelosi = client.get_politician("nancy-pelosi")
print(pelosi["data"]["politician"]["displayName"], pelosi["data"]["profile"]["summary"])

board = client.get_congressional_leaderboard(limit=5)
print([(row["displayName"], row["excessReturn"]) for row in board["best"]])

slowest = client.list_congressional_filing_latency(limit=5)
print([(row["displayName"], row["medianDaysToPublic"]) for row in slowest["data"]])
```

**Trade from `availableAt`.** Each trade carries `transactionDate` (when the
member traded) and `availableAt` (when the disclosure became public). The gap is
usually weeks. A backtest or signal that acts on `transactionDate` uses
information nobody outside Congress had, so every date filter here
(`from_date`, `to_date`, `as_of`) is compared against a public date, never the trade
date. `from_date`, `to_date` and `sort` use `firstAvailableAt`, the day the first
version of a disclosure became public. It equals `availableAt` unless the
disclosure was later amended.

Filters, all optional: `q` (free text; a phrase naming exactly one member
resolves to that member), `filer_key` (Bioguide ID such as `P000197`), `ticker`,
`chamber` (`house`, `senate`, `all`), `action` (`purchase`, `sale`, `exchange`,
`unmarked`, `all`), `instrument` (`equity`, `option`, `fund`, `bond`, `other`,
`all`), `sort` (`newest`, `oldest`), `from_date` / `to_date` (`YYYY-MM-DD`), `as_of` (ISO
timestamp; reads the record as it was publicly known then), `cursor` and
`limit` (1 to 100, default 25). `to_date` defaults to the day of `as_of`, which
defaults to the dataset's last update (`dataUpdatedAt`), and `from_date` defaults
to 29 days before `to_date`, so with no dates the feed covers the 30 days ending
on the last update day. `instrument` defaults to `equity`. Amounts are the disclosed brackets (`amountLow`,
`amountHigh`), never exact figures.

Each method takes the filters its route reads. The summary takes no `sort`,
`cursor` or `limit`. The filer, filing latency and volume lists take `limit`
but no `sort` or `cursor`. The member records (`get_politician`,
`get_congressional_filer`) take `ticker`, `action`, `instrument`, `sort`, the
dates, `cursor` and `limit`; with neither date they cover the whole record,
2012-01-01 to today, and `instrument` defaults to `all`.

Every read except the leaderboard and the copy bot returns an envelope:
`data`, plus `snapshotId`, `asOf`, `dataUpdatedAt`, `stale`, `cache`,
`coverage` and the applied `filters`.

The detail and coverage reads need an API key with the `read` scope. Without
one they raise `NexusTradeApiError` with status 401. The client sends its key
on every read when it holds one, so a key that is supplied must be valid and
have the `read` scope even on the calls that need no key.

```python
import os

authed = NexusTradeClient(api_key=os.environ["NEXUSTRADE_API_KEY"])

detail = authed.get_congressional_trade("house:20035831:0")
print(detail["data"]["current"], len(detail["data"]["history"]))

coverage = authed.get_congressional_coverage()
print(coverage["data"]["events"], coverage["data"]["latestAvailableAt"])
```

| Method | Endpoint | API key |
| --- | --- | --- |
| `list_congressional_trades` | `GET /trades` | No |
| `get_congressional_trade_summary` | `GET /summary` | No |
| `get_congressional_leaderboard` | `GET /leaderboard` | No |
| `list_congressional_filing_latency` | `GET /filer-latency` | No |
| `list_congressional_trade_volume` | `GET /filer-volume` | No |
| `get_politician` | `GET /politicians/:id` | No |
| `get_politician_bot` | `GET /politicians/:id/bot` | No |
| `list_congressional_filers` | `GET /filers` | Yes |
| `get_congressional_filer` | `GET /filers/:filerKey` | Yes |
| `get_congressional_trade` | `GET /trades/:eventId` | Yes |
| `get_congressional_filing` | `GET /filings/:chamber/:docId` | Yes |
| `get_congressional_coverage` | `GET /coverage` | Yes |

`get_politician_bot` returns a `sharedPortfolioId` you can pass to
`fork_public_portfolio` to copy that member's bot into your workspace.

## SEC statements and filing facts

Run Compute can read point-in-time SEC fundamentals without reconstructing
filing selection yourself:

```python
import nexustrade as nt

# Batch the documented supported roles once for each ticker/cadence/as-of
# combination. Do not probe roles one at a time or guess role names; inspect
# the returned reconciliation entries to decide which facts are usable.

statement = nt.sec.statement(
    ticker="GOOGL",
    periods=10,
    cadence="annual",
    as_of="2026-08-28",
)

# Inspect exact required period/field inputs without filling missing values.
coverage = nt.sec.statement_availability(statement, {
    "latest_cash": {"period_end": "2025-12-31", "field": "cash",
                    "cadence": "annual"},
})
# selected includes the original row/value. null_in_response, field_not_in_response,
# period_not_in_response and ambiguous require targeted source review; none proves
# that an issuer omitted a disclosure. Zero is a usable value, not missing data.

# Locate a document using the exact accession/form returned by SEC data.
# Older primary filenames are irregular; source_filing_url can be a directory.
row = statement["rows"][0]
locator = nt.sec.filing(ticker="GOOGL", accession=row["accession"],
                       form=row["form"], as_of="2026-08-28")
# Fetch locator['filing']['primary_document_url'] when status == 'located'.
# Never append a ticker/year filename to a directory URL.

candidates = nt.sec.fact_candidates(
    ticker="GOOGL",
    roles=[
        "pretax_income",
        "income_tax_expense",
        "interest_expense",
        "cash_taxes_paid",
        "cash_interest_paid",
        "research_and_development",
        "stock_based_compensation",
        "diluted_shares",
        "depreciation_and_amortization",
        "capital_expenditures",
        "operating_cash_flow",
        "current_operating_assets",
        "current_operating_liabilities",
    ],
    periods=10,
    cadence="annual",
    as_of="2026-08-28",
)
```

`statement["rows"]` is ordered newest first and keeps accession, form, filing
URL, availability time, and archive provenance. `fact_candidates` returns the
underlying concepts plus a reconciliation result for each role and period.
Working-capital components are deliberately not presented as a reported total;
the result says when a component set is incomplete or requires review. SEC
CompanyFacts does not expose inline-XBRL dimensional contexts, so candidates
also say that their consolidated-versus-dimensional scope is not proven.

The audited SEC Financial Statement and Notes dataset exposes exact filing facts
without downloading or parsing filing HTML during a compute run. Start with
discovery, then query only exact returned concepts:

```python
concepts = nt.sec.dimensioned_concepts(
    ticker="GOOGL",
    as_of="2026-08-28",
    period_end_from="2022-01-01",
    forms=["10-K"],
    max_filings=4,
    limit=100,
)

facts = nt.sec.fact_instances(
    ticker="GOOGL",
    as_of="2026-08-28",
    concepts=["RevenueFromContractWithCustomerExcludingAssessedTax"],
    period_end_from="2022-01-01",
    forms=["10-K"],
    dimensional="all",
    max_filings=4,
    limit=500,
)

breakdown_candidates = nt.sec.business_breakdowns(
    ticker="GOOGL",
    as_of="2026-08-28",
    concepts=["RevenueFromContractWithCustomerExcludingAssessedTax"],
    period_end_from="2022-01-01",
    forms=["10-K"],
    max_filings=4,
)
```

Each result carries the immutable dataset snapshot, exact accession and filing
URL, point-in-time availability, raw dimension strings, and an explicit status.
Each Notes call opens at most four filing generations so it remains inside the
host deadline. Use explicit non-overlapping period windows for a longer history;
query a current 10-Q separately when the annual filing window is insufficient.
`business_breakdowns` is a bounded dimensional-fact query; a successful row set
is deliberately labeled `unreconciled`. Treat it as a complete business split
only after executable analysis selects a non-overlapping disclosure set and
reconciles it to the matching consolidated fact. Truncation, incomplete source
metadata, no matching facts, and uncovered dates remain distinct outcomes.

## Financial-model arithmetic

The base install includes dependency-free accounting and valuation helpers.
They compute disclosed assumptions; they do not choose forecasts, tax rates,
capital structures, or missing inputs.

```python
operating_profit_after_tax = nt.finance.nopat(operating_income, tax_rate)
working_capital_change = nt.finance.change_in_operating_nwc(
    nt.finance.operating_nwc(current_operating_assets, current_operating_liabilities),
    nt.finance.operating_nwc(prior_operating_assets, prior_operating_liabilities),
)
historical_fcff = nt.finance.fcff(
    operating_profit_after_tax,
    depreciation_and_amortization,
    capital_expenditures,
    working_capital_change,
)

terminal_value = nt.finance.gordon_growth_terminal_value(
    forecast_fcff[-1], discount_rate, perpetual_growth_rate
)
enterprise_value = nt.finance.enterprise_value_from_fcff(
    forecast_fcff, discount_rate, terminal_value
)
equity_value = nt.finance.enterprise_to_equity_value(
    enterprise_value,
    cash_and_non_operating_assets,
    debt_and_debt_like_liabilities,
)
per_share = nt.finance.per_share_value(equity_value, diluted_shares)
```

Other helpers cover CAPM cost of equity, WACC, probability-weighted values,
margin of safety, invested capital, net investment, ROIC, incremental ROIC,
reinvestment rate, EVA, and conventional IRR. Build one model object from these
results. For a compute report, pass that object with research findings, exact
source identities, method requirements, and assumptions to
`nexustrade.report.write(inputs=analysis_outputs, model=model, images=chart_files)`.

The full current model is exported as `calculationModel`; selected `report.ref`
fields organize the handoff without hiding other computed sections. Keep this
object focused on calculation data, assumptions and provenance; retain raw
source documents separately.
The host Report Generator authors the report, and the same generated document
is graded and delivered. Optional local Markdown exports are not report inputs.

## Managed watchlist universes

`nt.update_watchlist(watchlist_key=..., member_id=..., instrument=..., amount_basis=..., chamber=..., output=...)`
maintains a visible managed list from `PoliticalRemainingPurchases`. Its strategy
has no condition and places no orders. `nt.watchlist_universe(watchlist_key)` selects
that producer's committed membership for a separate `DynamicRebalance` in the same
portfolio. Each key has one producer and may have several consumers. Other action
types cannot consume this universe.

```python
producer = nt.update_watchlist(
    watchlist_key="pelosi-holdings", member_id="P000197", instrument="Equity",
    amount_basis="Midpoint", chamber="All",
    output={"name": "Pelosi disclosed holdings", "purpose": "Follow public holdings",
            "alertSettings": {"onChange": True, "inApp": True, "email": True,
                              "briefCadence": "weekly"}},
)
consumer_universe = nt.watchlist_universe("pelosi-holdings")
```

`output` supplies initial name, purpose and alerts. Subsequent user renames and
settings remain authoritative. Live and paper consumers wait for durable list
publication; backtests keep membership local to the run and never edit the user's
visible list. Discovery and data loads remain full, so this does not establish a
performance saving. Omitted amount basis uses `LowerBound`.

`update_institutional_watchlist` follows an exact manager's latest publicly
available complete equity book. `update_insider_watchlist` selects qualifying
positive purchases by first public availability, with optional owner, issuer,
and role scope. `role="Ceo"` keeps an owner only when the officer title on that
same filing names the company's chief executive; a later title never
reclassifies an earlier purchase. Both use the same publication and consumer
contract:

```python
manager = nt.update_institutional_watchlist(
    watchlist_key="berkshire-equities", manager_cik="1067983",
)
insider = nt.update_insider_watchlist(
    watchlist_key="insider-purchases", window_days=90, role="OfficerOrDirector",
)
screen = nt.update_screener_watchlist(
    watchlist_key="berkshire-top-20", refresh_minutes=1440,
    columns=[nt.screen_column("price", nt.screen_price()),
             nt.screen_column("holding", nt.screen_disclosure(manager["source"]))],
    filter=nt.screen_all(nt.screen_compare("price", "Gte", 5),
                         nt.screen_compare("holding", "Gt", 0)),
    selection=nt.screen_top("holding", 20),
)
screen_universe = nt.watchlist_universe("berkshire-top-20")
```

The screen evaluates on its scheduled cadence and reuses accepted membership
between refreshes. Missing facts remain unknown. `screen_any` composes OR rules;
`screen_percentile` ranks the filtered candidates with known rank values.
`screen_bar_volume` and `screen_bar_dollar_volume` require a completed historical
bar; live quotes do not supply those metrics in this release. Price and disclosure
metrics support live screens. Failed coverage or publication blocks new allocation
while consumers retain their exit behavior. Refreshes require no LLM call.

## Complete method reference

Every public method on `NexusTradeClient`. A test in this package fails if one
is missing here, so this list cannot drift from the code.

**Live trading and orders**

| Method                                                   | Purpose                                              |
| -------------------------------------------------------- | ---------------------------------------------------- |
| `list_brokerages()`                                      | Every connectable brokerage and whether it is linked |
| `get_brokerage(brokerage)`                               | Whether one brokerage is linked                      |
| `connect_brokerage(brokerage, wait=…)`                   | Print the connect URL and wait for the link          |
| `create_orders(portfolio_id, orders, idempotency_key=…)` | Stage orders; live ones need approval                |
| `list_orders(portfolio_id=…, statuses=…, page=…, limit=…)` | List owned orders by portfolio/status, with pagination |
| `cancel_orders(order_ids, idempotency_key=…, portfolio_id=…)` | Cancel explicit IDs with a result for each |

**Portfolios**

| Method                                      | Purpose                                      |
| ------------------------------------------- | -------------------------------------------- |
| `create_portfolio(book, idempotency_key=…)` | Persist a portfolio definition               |
| `list_portfolios(…)`                        | List portfolios, with filters and pagination |
| `get_portfolio(portfolio_id)`               | Read one portfolio                           |
| `update_portfolio(id, operations, idempotency_key=…)` | Rename or edit strategies deterministically |
| `fork_public_portfolio(shared_id, idempotency_key=…)` | Fork a public portfolio into the workspace |
| `deploy(portfolio_id, frequency=…)`         | Start paper trading it                       |
| `undeploy(portfolio_id)`                    | Stop it                                      |

**Backtests**

| Method                                         | Purpose                    |
| ---------------------------------------------- | -------------------------- |
| `create_backtest(handle, idempotency_key=…)`   | Submit one backtest        |
| `create_backtests(handles, idempotency_key=…)` | Submit many in one request |
| `get_backtest(backtest_id)`                    | Read the operation         |
| `wait_for_backtest(backtest_id, …)`            | Block until terminal       |
| `wait_for_backtests(operations, …)`            | Block on a whole batch     |
| `get_backtest_history(backtest_id, …)`         | Equity curve, one page     |
| `list_backtest_events(backtest_id, …)`         | Orders, fills and signals  |

**Optimization and walk-forward**

| Method                                           | Purpose                     |
| ------------------------------------------------ | --------------------------- |
| `create_optimization(handle, idempotency_key=…)` | Submit an optimization      |
| `get_optimization(optimization_id)`              | Read the operation          |
| `wait_for_optimization(optimization_id, …)`      | Block until terminal        |
| `create_systematic_sweep(handle, idempotency_key=…)` | Submit an explicit-gene sweep |
| `get_systematic_sweep(optimization_id)`          | Read the sweep operation      |
| `wait_for_systematic_sweep(optimization_id, …)`  | Block until terminal          |
| `create_walk_forward(handle, idempotency_key=…)` | Submit a walk-forward study |
| `get_walk_forward(study_id)`                     | Read the operation          |
| `wait_for_walk_forward(study_id, …)`             | Block until terminal        |

**Custom data sources**

| Method                                                                           | Purpose                                            |
| -------------------------------------------------------------------------------- | -------------------------------------------------- |
| `create_custom_indicator(spec, idempotency_key=…)`                               | Create a series, optionally seeded                 |
| `research_hyperliquid(dataset=…, coin=…, …)` | Read tracked wallets or a retrospective snapshot |
| `create_hyperliquid_indicator(name=…, coin=…, wallets=…, metric=…, window_minutes=…, idempotency_key=…)` | Create a managed wallet signal |
| `list_custom_indicators(include_archived=…)`                                     | List owned series                                  |
| `get_custom_indicator(id)`                                                       | Read one, with its point count and range           |
| `append_custom_indicator_points(id, points, idempotency_key=…)`                  | Add points                                         |
| `replace_custom_indicator_points(id, points, idempotency_key=…, allow_shrink=…)` | Replace the complete series while retaining its id |
| `archive_custom_indicator(id, confirm=…)`                                        | Soft-archive a series                              |
| `restore_custom_indicator(id)`                                                   | Restore an archived series                         |
| `create_custom_indicator_upload(id, …)`                                          | Open an upload slot (CSV/JSON/JSONL)               |
| `complete_custom_indicator_upload(id, job_id)`                                   | Start validating uploaded bytes                    |
| `get_custom_indicator_upload(id, job_id)`                                        | Read the upload operation                          |
| `wait_for_custom_indicator_upload(id, job_id, …)`                                | Block until validated                              |

**Agent runs**

| Method                                    | Purpose                             |
| ----------------------------------------- | ----------------------------------- |
| `create_agent(prompt, idempotency_key=…)` | Start a run                         |
| `get_agent(agent_id)`                     | Read its status                     |
| `attach_agent(agent_id, cursor=…)`        | Reattach to a run already in flight |

**Natural language**

| Method                                        | Purpose                                      |
| --------------------------------------------- | -------------------------------------------- |
| `create_nl_screen(question)`                  | Screen stocks from a plain-language question |
| `get_nl_screen(screen_id)`                    | Read the operation                           |
| `wait_for_nl_screen(screen_id, **options)`    | Block until terminal                         |
| `cancel_nl_screen(screen_id)`                 | Cancel an owned screen                       |

**Client construction**

| Method                                    | Purpose                                  |
| ----------------------------------------- | ---------------------------------------- |
| `NexusTradeClient(api_key=…, base_url=…)` | Explicit credentials                     |
| `NexusTradeClient()`                      | Lazy anonymous workspace with strict limits |
| `NexusTradeClient.from_environment()`     | Read them from the environment or `.env` |
| `NexusTradeClient(request_timeout_seconds=…)` | Per-request HTTP timeout (default 30); also accepted by `from_environment` |
| `export_workspace_session()`              | Export an anonymous workspace for later use |
| `import_workspace_session(token)`         | Resume an existing anonymous workspace      |

**Congressional trades**

| Method | Purpose |
| --- | --- |
| `list_congressional_trades(ticker=…, from_date=…, cursor=…, …)` | Disclosed trades, newest first (no API key) |
| `get_congressional_trade_summary(…)` | Purchase and sale totals over the same filters (no API key) |
| `get_congressional_leaderboard(limit=…)` | Members ranked by their copy bot against SPY (no API key) |
| `list_congressional_filing_latency(…)` | Days from trade to public disclosure per member (no API key) |
| `list_congressional_trade_volume(…)` | Disclosed dollar volume per member (no API key) |
| `get_politician(politician_id, …)` | One member's profile and trading record (no API key) |
| `get_politician_bot(politician_id)` | A member's copy bot and cached backtest (no API key) |
| `list_congressional_filers(…)` | Members with matching disclosures (API key) |
| `get_congressional_filer(filer_key, …)` | One member's record by Bioguide ID (API key) |
| `get_congressional_trade(event_id, as_of=…)` | One disclosure with its amendment history (API key) |
| `get_congressional_filing(chamber, doc_id)` | One source filing and its trades (API key) |
| `get_congressional_coverage()` | How much of the public record the dataset holds (API key) |

**Portfolio handle** — returned by the `portfolio(...)` builder and by
`get_portfolio` / `list_portfolios`.

| Method                                                     | Purpose                                |
| ---------------------------------------------------------- | -------------------------------------- |
| `save(idempotency_key=…, client=…)`                        | Persist it as a draft, setting `.id`   |
| `backtest(start_date=…, end_date=…, idempotency_key=…, …)` | Backtest it, preferring the saved id   |
| `deploy(frequency=…, client=…)`                            | Mint the real paper portfolio (new id) |
| `undeploy(client=…)`                                       | Deactivate its deployment              |
| `set_stock_eligibility(eligibility)`                       | Set the stock eligibility it will send |

## Authentication

An API key is optional. With no key, the first API operation lazily creates a
real unregistered NexusTrade workspace and applies stricter request, backtest,
and AI limits. Anonymous workspaces can create, edit, and fork portfolios,
launch backtests, and use the programmatic agent/chat surface. Every optimization
operation—including genetic and systematic sweep launches, result reads,
reruns, promotion, and out-of-sample workflows—requires a registered API key.
Export the workspace's opaque token if the work must survive a new process:

```python
guest = NexusTradeClient()
guest.list_portfolios()
token = guest.export_workspace_session()

resumed = NexusTradeClient(workspace_session=token)
```

An expired explicit workspace token raises
`NexusTradeWorkspaceSessionExpiredError`; the SDK never creates a replacement
workspace that would make saved work appear deleted.

Registered users can create a key at
**[nexustrade.io/developers](https://nexustrade.io/developers)** (Profile → API
Keys). Keys start with `sk-` and are shown once. When both credentials are
provided, registered `Authorization` takes precedence and the workspace header
is not sent.

```python
client = NexusTradeClient(api_key="sk-...", base_url="https://nexustrade.io/api/v1")
# or set NEXUSTRADE_API_KEY / NEXUSTRADE_API_BASE_URL and:
client = NexusTradeClient.from_environment()
```

Both variables are also read from a **`.env` file** at or above the current
directory, so a local project works with no exports and no `python-dotenv`:

```bash
# .env
NEXUSTRADE_API_KEY=sk-...
NEXUSTRADE_API_BASE_URL=https://nexustrade.io/api/v1
```

The real environment always wins — a `.env` value is used only when the variable
is absent, so a stale file can never override what you exported. Nothing is
written back to `os.environ`. Opt out with `NEXUSTRADE_DISABLE_DOTENV=1`.

| Scope   | Grants                                                                                 |
| ------- | -------------------------------------------------------------------------------------- |
| `read`  | `get_backtest`, `get_optimization`, `get_walk_forward`, NL screens                     |
| `write` | `create_portfolio`, `create_backtest(s)`, `create_optimization`, `create_walk_forward` |

A key missing the scope gets `403 insufficient_scope`.

> **OAuth is not accepted here.** NexusTrade's OAuth flow serves the MCP server.
> These endpoints take `sk-` API keys only; a bearer JWT is rejected with
> `401 invalid_token`.

**Transport hardening.** HTTPS is required (except loopback). The client refuses
cross-origin redirects, so the credential cannot be replayed to another host, and
refuses to follow a redirect on any non-GET request, so a redirect can never
re-submit a paid job.

## Idempotency

Every mutation takes a key. Reusing the same key with the same request returns
the original resource instead of launching a second paid job — so a retry after
a network failure is free.

```python
client.create_backtest(handle, idempotency_key="momentum-2024-v1")
```

## Errors

```python
from nexustrade import NexusTradeApiError

try:
    client.create_backtest(handle, idempotency_key="run-1")
except NexusTradeApiError as error:
    if error.code == "rate_limit_exceeded":
        ...
    raise
```

| Status | Code                                   | Meaning                                                      |
| ------ | -------------------------------------- | ------------------------------------------------------------ |
| 401    | `invalid_token`                        | Missing, malformed, or expired key (or an OAuth JWT)         |
| 403    | `insufficient_scope`                   | Key lacks the required scope                                 |
| 400    | `invalid_request`, `invalid_portfolio` | Malformed input                                              |
| 400    | `invalid_idempotency_key`              | Must match `[A-Za-z0-9._:-]{1,160}`                          |
| 409    | `idempotency_conflict`                 | Key reused with a different payload                          |
| 409    | `idempotency_in_progress`              | Same key, first call still running or ended without a result. Check runs and orders, do not resubmit |
| 500    | `order_receipt_unsaved`                | Orders were placed or canceled, then the request failed. Check orders, do not resubmit |
| 404    | `not_found`, `operation_not_found`     | Unknown or not yours                                         |
| 429    | `rate_limit_exceeded`                  | Back off and retry                                           |
| 429    | `queue_full`                           | 10 messages already wait for a busy agent run; retry later   |

`status` is `0` when no HTTP status describes the failure: `transport_error`
(never reached the API), `unsafe_redirect`, or an `invalid_response` envelope
check on an otherwise-successful reply.

## Timeouts

`NexusTradeClient(request_timeout_seconds=...)` (default 30) sets the HTTP
transport's timeout, which is urllib's per-socket-operation timeout, so a
slow-but-progressing response is not cut off mid-stream. Raise it for large
`create_backtests` batches:

```python
client = NexusTradeClient.from_environment(request_timeout_seconds=120)
```

It is separate from the `timeout_seconds` argument of the `wait_for_*`
methods, which bounds how long a poll waits. Neither bounds how long a _job_
takes. A custom `transport=` configures its own timeout, so passing both raises
`ValueError`.

## Scope

Portfolio drafting, backtesting, optimization, walk-forward studies, and the
natural-language stock screener, versioned under `/api/v1/nexustrade`. Use the screener for stock data
and Hyperliquid research for wallet activity. Congressional disclosures come from `/api/political-disclosures` (see
[Congressional trades](#congressional-trades)). The full surface requires a
registered API key; anonymous workspaces are limited to portfolio
authoring/forking, backtests, and programmatic agent/chat calls. Creating a live
deployment remains outside this surface.
Orders are reachable, but a live order is only ever staged for human approval —
never submitted. `deploy` and `undeploy` act on whatever an existing id already
is, live included.

## Using this SDK with a coding agent

See **[AGENTS.md](AGENTS.md)** — the conventions, invariants, and recipes an
agent needs to write correct NexusTrade strategies on the first pass.

## Reproducible research models

The compute helpers keep evidence and arithmetic separate from investment judgment:

General `host.search(query)` keeps neutral research search terms. Use
`host.search(query, prefer_machine_readable=True)` for dataset/API discovery;
`host.queue_search` has the same neutral default.
The returned payload is unwrapped: read `result["candidates"]`. The durable
`host_results.jsonl` receipt has a separate `data` envelope; accessing
`result.get("data")` on the direct search result raises to prevent silent
loss of candidate URLs.

Native research investigators may call `host.search(query,
allow_broker_fallback=False)`. Pending or unavailable gateway work then raises
explicitly without replacing the primary executor's broker queue or exiting.
Return the unresolved query to the primary executor; it is not source absence.
Successful research calls still append shared durable receipt/cache rows.

- `nt.sec.resolved_fact(...)` selects a complete fact reconciliation with its
  filing provenance. Partial, ambiguous, and cumulative inputs remain unresolved.
- `nt.sec.fact_availability(frozen_notes_response, selectors)` inspects exact
  named selectors before calculation. It distinguishes selected, not queried,
  uncovered source, incomplete query, no match in the query, mismatched context,
  ambiguity and invalid values. It preserves query identity/coverage and returned
  contexts; no query result establishes issuer non-disclosure. Discover actual
  filing concepts first with `filed_concepts`, then inspect the original source
  when a required input remains unresolved. Never substitute zero or silently
  remove a required component because its selected tag did not match.
- `nt.sec.select_facts(frozen_notes_response, selectors)` binds named raw Notes
  facts by exact `tag`, `accession`, ISO `period_end`, `unit`, integer `quarters`
  and `dimensions` (`None` for consolidated facts). It preserves actual returned
  IDs and provenance, refuses truncation/ambiguity and reports all failures in
  `nt.sec.FactSelectionError.diagnostics`. Build retrieval `concepts` from the
  same selectors; an unrequested concept is distinct from a missing match.
  Optional `fact_id` narrows a reviewed context; select it from retained rows
  rather than transcribing an opaque hash. No accounting role is inferred.
- `nt.finance.amount(value, unit="USD", scale=1, provenance=...)` declares a
  JSON amount whose value times scale is in the exact base unit. Raw SEC amounts
  use scale 1; billions use scale 1,000,000,000. `nt.finance.align_amounts`
  normalizes a named batch to an explicit unit/scale, returning `values` for
  existing arithmetic and retaining original `inputs`. It refuses incompatible
  currencies/per-share units and never infers FX, accounting roles or periods.
- `nt.sec.latest_statement(annual, quarterly, as_of="2026-06-30",
  required_fields=["cash", "long_term_debt"])` selects the latest supplied period
  and publicly available amendment, retaining filing and share provenance. A
  missing current field raises instead of falling back to an older balance.
  Fetch both cadences first; this helper cannot discover an unfetched filing.
  Matching annual/derived-Q4 views of one filing resolve to the annual row.
- `nt.finance.operating_forecast_period(...)` calculates FCFF and rolls invested
  capital from the same operating inputs. Equity compensation stays expensed;
  additional cash investment and noncash capital changes are separate.
- `nt.finance.fcff_valuation_case(..., terminal_value=...)` accepts an end-of-forecast
  terminal enterprise value, including the NOPAT/RONIC helper's output. Supply
  either this value or `perpetual_growth_rate`, never both.
- Dated DCF/IRR: `present_value_cash_flows`, `enterprise_value_from_fcff`,
  `fcff_valuation_case` and `internal_rate_of_return` accept `valuation_date`
  and `cash_flow_dates` as ISO calendar dates. Dates cover future payments only
  (exclude IRR's initial outlay), use Actual/365, and place terminal value at the
  last payment. Supply remaining-period amounts, excluding elapsed cash flows;
  the helper cannot infer the current-year stub from a full-year forecast.
- `nt.finance.forecast_remainder(...)` exposes the remaining-period forecast
  implied by actuals to date. Align additive flows, fiscal periods and units.
- `nt.finance.balance_snapshot(value, balance_date=..., as_of=..., unit=...,
  scale=..., definition=..., provenance=...)` declares a dated stock, including a
  missing value explicitly. `balance_change(opening, closing, period_start=...,
  period_end=...)` requires the opening date immediately before the inclusive
  period and the closing date at its end, plus equal units/scales/definitions.
  An earlier observation requires a separately supported bridge, not proration.
  Missing amounts remain missing; zeros remain valid. Dates and arithmetic do not
  establish the accounting basis or reasonableness of a forecast.
- Optional `period_flow(...)` and `remaining_period_flow(...)` retain inclusive
  operating dates, information cutoff, units, accounting definition, and declared
  provenance. The composer rejects overlaps and incompatible definitions/units.
  An uncovered elapsed interval or missing amount returns `value=None`, never an
  automatic proration. A model estimate can fill an interval explicitly; its
  provenance stays attached. The raw numeric primitives remain available.
- `nt.finance.flow_basis(measure=..., origin=..., adjustments=[...])`, passed as
  `period_flow(..., basis=...)`, records what an amount IS beneath its label.
  `definition` is free text: giving a reported CFO-minus-capex proxy and a
  modeled NOPAT+D&A-capex-dNWC forecast the same definition string satisfies the
  composer's equality check while leaving the accounting gap untouched.
  `remaining_period_flow` returns `basis_reconciliation` with an `agreement` from
  `nt.finance.BASIS_AGREEMENTS` — `single-basis`, `differing-bases`,
  `no-elapsed-flow`, `undeclared` or `undeclared-by-all` — plus the declared
  adjustments and their total. **No value means the bridge holds**, deliberately:
  the gap is a difference between two measurements of one period and only one of
  them is in the record, so whether the adjustments explain it is a question for
  review rather than something a status can answer. There is nothing here to
  assert; a boolean was gamed by deleting a declaration, and a `bridged` status by
  declaring one adjustment worth zero.
- `nt.finance.elapsed_period_fraction(period_start=..., period_end=..., as_of=...)`
  counts INCLUSIVE elapsed days, the same convention `remaining_period_flow`
  uses: `as_of` is elapsed and the remainder begins the next day. A hand-written
  `(as_of - start).days` is one day short. Whether a flow may be prorated by
  time at all remains the analyst's call.
- `nt.finance.observation_as_of(rows, as_of=..., timestamp_field=...,
  value_field=...)` selects the latest observation whose CALENDAR DATE is on or
  before `as_of`, and returns the exact `observed_at` instant beside the value.
  A daily bar stamped `2026-09-04 20:00:00` is an observation for 2026-09-04 but
  is after the instant `2026-09-04`, so a `date <= "2026-09-04"` cutoff drops
  that whole day. Compare dates to dates, and select the row with this helper
  rather than reading a number out of console output. A timezone offset is converted, not discarded.
  On an exact timestamp tie the last such row in the supplied order wins.
- `nt.finance.price_comparison(intrinsic_value, market_price)` returns the
  discount, upside and premium together with `definitions` naming each
  denominator, and `fcff_valuation_case(..., market_price=...)` includes it.
  The three differ only in denominator, so a bare scalar labelled "discount"
  leaves a report writer guessing which one it is.
- `nt.finance.hurdle_comparison({"base": ..., "bull": ...}, wacc)` derives which
  cases clear a hurdle from the same numbers the table prints, so a sentence
  like "only the bull case clears" cannot survive a change to the numbers it
  describes. Equality is a miss.
- `report.ref("scenarios", "base", "per_share_value",
  provenance_path=("scenarios", "base", "provenance"))` binds a structured finding
  to the current model when `report.write(inputs=inputs, model=model)` runs.
  `model=` is reference resolution, not automatic model export. Every number
  intended for report prose or a report table must be an exact scalar reference
  stored at a semantically named input field with its unit, period, and definition
  alongside it. Broad references such as
  `statistics={"forecast": report.ref("forecast")}` preserve evidence for the
  grader, but their nested numeric arrays are deliberately unavailable to the
  report author because array position does not establish meaning. Preserve year
  labels, units and grid axes. Re-read the emitted JSON;
  a code appendix or chart does not supply omitted numerical series to the author.
  The host authors report prose from the resulting JSON.

For explicit citation linkage, pass `source_aliases={fetch_id: bibliography_id}`
to `report.write` (or `{}` when the namespaces intentionally match). This checks
references without rewriting durable fetch IDs. The host still verifies excerpts
against fetched bodies; a valid reference does not prove a claim is supported.

For example, a September valuation cannot subtract only first-half operations
from a full-year flow and value the entire second half as future cash:

```python
from nexustrade import finance, report

basis = dict(as_of="2027-09-04", unit="USD billions",
             definition="NOPAT plus D&A less capex less change in operating NWC")
annual = finance.period_flow(100, period_start="2027-01-01", period_end="2027-12-31",
                             status="forecast", **basis)
h1 = finance.period_flow(60, period_start="2027-01-01", period_end="2027-06-30",
                         status="derived", provenance={"sourceId": "filing-h1"}, **basis)
remaining = finance.remaining_period_flow(annual, [h1], valuation_date="2027-09-04")
assert remaining["value"] is None
assert remaining["missing_intervals"] == [
    {"period_start": "2027-07-01", "period_end": "2027-09-04"}
]
# Obtain or explicitly model that interval on the same accounting basis before
# using the remainder as a dated cash flow. No amount is estimated by this helper.
```

Keep whole `sec.resolved_fact` results in the model, including selected candidates,
filing identity, and status. Optional durable references serialize those records
alongside current values rather than discarding source meaning:

```python
model = {"remaining_fcff": remaining}
model_path = report.write_model(model)  # Compact UTF-8 JSON under /work/out.
inputs = {"statistics": {"remaining_fcff": report.ref(
    "remaining_fcff", "value", provenance_path=("remaining_fcff",)
)}}
report.write_inputs(inputs, model=model, preserve_references=True,
                    model_source=model_path)
```

`modelReferences` contains `inputPath`, `modelPath`, `modelSource`, and
the current `provenancePath`/`provenance` object for numeric claims. It refreshes
when the model changes. With `preserve_references=True`, references to numeric
values or digit-bearing strings require both `model_source` and
`provenance_path`; the SDK raises before writing incomplete reference metadata.
Unbound prose strings are assessed by semantic review. Paths are arrays of object
keys/list indices. Supply the actual saved artifact path. `write_inputs` checks
that file before replacing the handoff: it must be readable JSON, at most 4 MiB
in UTF-8 bytes, and exactly equal the emitted `calculationModel`. `write_model`
checks the same byte boundary before replacing a saved model. Keep raw evidence
in separate files and preserve its references in focused calculation data; do
not remove required research or outputs to fit. Regenerate the saved model and
handoff together after changing calculations. This is
executor-declared lineage, **not independently verified
source authority**. The host must still check source support and accounting
meaning. Omitting `preserve_references` keeps legacy JSON output unchanged.
For direct numeric assumptions outside the saved model, a
`provenance_manifest` path starts at the emitted `report_inputs.json` root. An
assumption at `inputs["statistics"]["discount_rate"]` has path
`statistics.discount_rate`; a bare path into the separate model is invalid. The
SDK resolves each manifest path before writing, so a missing or nonnumeric
target fails during authoring rather than at `sandbox_finish`.

## License

MIT

### Source passages for report evidence

Preserve every passage needed to support the report's claims. The host verifies
selected text against its authenticated source receipt; there is no excerpt-count
or character allowance to optimize against. Select separate contiguous passages
for distant claims, even when they use the same source. Never concatenate distant
spans into a quote or clip away a table's headers, units, or qualifications.

```python
from nexustrade import report

excerpts = report.source_excerpts(
    "fetch:annual", prepared_document["visible_text"],
    passages=["Year 2025. Revenue was 17 million.",
              "Year 2026. Revenue was 29 million."],
)
report.write_inputs({"sourceExcerpts": excerpts, "statistics": calculations})
```

The optional helper preserves the supplied passages, normalizes whitespace, and
reports missing or ambiguous matches. It does not choose facts or certify that a
claim follows from a quote. The host handles model request capacity separately;
research should not discard supported claims to satisfy a prompt-size allowance.

Report JSON uses a shared 4 MiB compact UTF-8 envelope and depth 128 in the SDK
and host. Every supported delivered claim is checked; there is no separate
2,500-node provenance cap. Over-envelope reports fail with a capacity error,
not a claim that their numeric references are unbound.


## Compositional trading controls (2.1)

Account rules compose the existing `PortfolioValue`, arithmetic, `IndicatorWindowAgo`,
`IndicatorAtCondition` and ordinary conditions. A conditional snapshot can retain
any numeric operand; it has no built-in gain thresholds or release policy.
Its `selection` is `First`, `Latest`, `Maximum` or `Minimum`. An initial value
is only a fallback before a capture (or after expiry), not part of the extrema.
For a second crossing within an hour, capture with `First` and use
`andThen(60, "Minute", crossing(), crossing())` as the condition, where
`crossing()` builds `CrossAbove(Price(asset), Value(level)) > 0`.
Staying above the level is not another crossing. The first capture remains
fixed on later crossings unless an expiry was configured.
`PositionEntryPrice`, `PositionPeakPrice` and `PositionMinutesSinceHigh` are
narrow position measurements. Reuse `MinutesSinceOrder` for purchase cadence.
Settlement accounting remains on the portfolio.

`short` (Python `short`) sells one stock to open a short of exactly the sized
shares; it defaults to `"number of assets"` and cannot be sized as a percent of
current positions. `cover` buys the short back; its default is 100 percent of
the open short, and every size is capped at the short, so it never goes long.
A Short is refused while the book is long that stock, is capped by Reg-T initial
margin, and is always whole shares. Backtests and paper books always support
them; a live book needs a brokerage that can short stock (Alpaca, Tradier,
TradeStation or Public, on a margin account).

`sellHoldings` (Python `sell_holdings`) is a Sell action with a candidate-bound
holding condition. Its strategy condition supplies the account/market gate;
only actual qualifying stock holdings are sold. Ordinary fixed-asset Sell
actions retain their existing behavior.

A Buy action can configure `funding`: candidate `condition`, `rankBy` indicator,
`direction` (Highest/Lowest), and source sale `amount` expressed as a percentage
of current positions. The strategy owns its pending workflow and every order.
It waits for actual fills and settlement and rechecks its current condition;
proposed proceeds never become cash. Symbol order breaks equal ranking scores.

Buy/Sell `executionPriority` is an integer: lower numbers execute first.
Funding sales may supply their own numeric priority, otherwise they inherit the
purchase priority. Untagged trading events keep FIFO order. Broker submission
ordering is scoped per portfolio; one account cannot delay another account's
orders through its priority settings. Already submitted broker orders cannot be
reordered. `pendingOrderPolicy: "WaitForTarget"` checks orders for the actual
target asset without cancellation; the default waits for portfolio orders.
Priority never changes a safety gate or chooses which holdings are weak.

The portfolio retains `cashSettlement: "T1"` and engine-owned actual-fill
settlement accounting. Configure it before deployment; edits to this setting
are restricted to undeployed drafts. Current integration supports stock/ETF
Buy/Sell actions, alerts and watchlist producers. Other asset/executor paths
remain explicitly rejected with T1 until integrated.

Public cash-only requests use `useMargin: false`. Live admission additionally
uses Public's cash-only withdrawal balance as a conservative cap, which can be
stricter than settled trading cash. Missing cash/calendar evidence blocks buys.
Other brokers need a live T1 evidence adapter. Existing owner approval and trade
limits apply. Native strategy/indicator runtime uses the existing checkpoint
path; its verification does not establish live broker execution.

`ConsecutiveTrue` measures elapsed time while its ordinary condition stays true.
`CountTrue` counts matching intervals inside a time lookback. For example, a
20 `TradingDay` lookback with `countInterval: {length: 5, interval: "Minute"}`
counts at most one match per five-minute interval across twenty exchange sessions.
Omitting `countInterval` means one unit of the lookback interval. Comparisons and
visit/crossing events belong in the ordinary `condition`, including `Then`.
There are no sampled-comparison, distinct, cadence-count or clock modes.

`PortfolioValue` keeps its existing cash-plus-positions semantics during warmup
and trading. Backtesting and paper trading do not depend on the selected pricing
broker. Live capability checks reject T1 when the adapter lacks verified settled
cash or cash-only submission support. Broker facts remain in the existing account
reconciliation path. Porting a T1 strategy preserves its settlement policy.

For conditional capture, expiry runs from the retained observation's capture
time. Minimum/Maximum with expiry is not a sliding-window minimum/maximum.
`IndicatorMinimum` and `IndicatorMaximum` provide rolling extrema of one numeric
operand. `CurrentValue(operand)` explicitly binds today's reference inside a
historical CountTrue condition; historical operands retain their observed values.
Outside that query it returns its operand. Bind the complete stateful operand,
rather than inserting a reference inside its recurrence.

`TradingDay` windows use observed exchange sessions, including holidays and early
closes. Elapsed Day/Hour/Minute windows keep their calendar meaning.
`IndicatorWindowAgo` with `TradingDay` reads the confirmed value at the end of the
reference session. Missing session evidence returns no value. `CurrentTimestamp`
returns the evaluation time in Unix seconds, for ordinary candle-age comparisons.
