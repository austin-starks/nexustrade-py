# AGENTS.md — NexusTrade Python SDK

Instructions for coding agents (Claude Code, Cursor, Codex, and friends) writing
NexusTrade strategies with this package. Humans: [README.md](README.md) is the
friendlier read.

## What this package is

A typed client plus ~170 **generated** builders for authoring trading
strategies. The builders are generated from the engine's indicator specification.
They describe draft payloads; the API still validates complete portfolios and
their conditions. A builder's existence does not guarantee support for every
trading method. Read the [option selection and execution limits](README.md#option-selection-and-execution-limits)
before claiming exact option timing, expiration selection, or rolling behavior.

```
author a portfolio  →  submit a job  →  poll until terminal  →  read result
```

## Setup

```bash
pip install nexustrade
export NEXUSTRADE_API_KEY=sk-...
export NEXUSTRADE_API_BASE_URL=https://nexustrade.io/api/v1
```

```python
import nexustrade as nt
client = nt.NexusTradeClient.from_environment()
```

Keys come from https://nexustrade.io/developers. Never hardcode one into a file
you write; read it from the environment.

## Rules that matter

**1. Use the builders. Never hand-write the JSON.**

```python
# Right — validated shape, correct wire names
nt.buy(nt.stock_asset("SPY"), 100)

# Wrong — silently diverges from the engine's schema
{"type": "Buy", "targetAsset": {"symbol": "SPY"}, "amount": 100}
```

If you cannot find a builder, list them (`nt.__all__`) rather than inventing a
dict. A hand-written payload that the API accepts can still mean something
different from what you intended.

**2. Every mutation needs an idempotency key, and it must be deterministic.**

Jobs cost money. A retry with the *same* key returns the original operation; a
retry with a new key launches a second paid job.

```python
# Right — same logical run reuses the key across retries
client.create_backtest(handle, idempotency_key="momentum-2024-v1")

# Wrong — every retry is a new billable job
client.create_backtest(handle, idempotency_key=f"run-{time.time()}")
```

Reusing a key with a *different* payload is a `409 idempotency_conflict`. Version
the key when the request changes: `momentum-2024-v2`.

**3. `create_*` does not wait. Poll.**

```python
operation = client.create_backtest(handle, idempotency_key="k")
# operation["result"] is ABSENT here — the job has not run yet.
finished = client.wait_for_backtest(operation["id"])
print(finished["result"])
```

A timeout does not cancel the job. Call the waiter again with the same id;
do not resubmit.

**4. Batch when you have several.**

```python
operations = client.create_backtests([h1, h2, h3], idempotency_key="sweep-v1")
results = client.wait_for_backtests(operations)
```

One request, one key, one rate-limit slot — instead of three of each.

**5. Percent semantics.** `buy(asset, 100)` is **100% of portfolio**, not 100
shares. Deployment and allocation parameters are percentages unless a builder
says otherwise.

**6. Credentials come from the environment, or a `.env` file.** Both
`NEXUSTRADE_API_KEY` and `NEXUSTRADE_API_BASE_URL` are read from the process
environment first, then from a `.env` at or above the working directory. Never
hardcode a key into a file you write, and never print one. Exported values win
over the file, so a `.env` cannot silently override a deployment's real config.

**7. The base install is stdlib-only.** `nt.spec_curve` and friends need
`pip install 'nexustrade[stats]'`; PDF inspection,
OCR, and schema-bound extraction need `[documents]`. Missing extras raise an
`AttributeError` that names the extra to install — read it rather than guessing.

The same public modules are installed in NexusTrade compute. Use
`nt.extract_pdfs` or `nt.extract_rows` first with an explicit schema grounded in
the request and documented source fields. Use `nt.inspect_document` afterward
only for exact pages or documents flagged by batch diagnostics, then repeat
extraction with a corrected schema when evidence is missing or ambiguous. Regex
is not a substitute for OCR plus schema-bound extraction and must not classify
model-produced asset identities.
`nt.extract_pdfs` accepts PDF bytes or successful `host.fetch` result objects;
do not manually hydrate every receipt. Search results are candidate leads, not a
complete inventory. Use the publisher's own inventory boundary and, when its
metadata does not prove membership, extract the minimal document identity needed
to exclude unrelated documents before row projection.

For fetched HTML, pass the successful `host.read_results()` rows directly to
`nt.extract_web_pages(..., instructions=..., schema=...)`. It reads the staged
bodies without copying raw HTML into agent context, removes page chrome, uses
strict Luna extraction, and returns one result or explicit error per source id.
The schema describes one page result; do not include the host-owned `source_id`
field.

Successful Markdown fetch receipts use the same web helpers, including rendered
fallbacks. Their `document.visible_text` preserves the returned Markdown and
`content_type` identifies the representation. Do not treat it as origin HTML or
infer publisher metadata from the URL.

For deterministic source-text inspection and report excerpts, use
`nt.prepare_web_pages(fetch_results)`. It uses the same HTML projection as
extraction and host quote verification, with no model call. Select contiguous
quotes from each result's `document.visible_text`; metadata is separate and must
not be prepended to a quote. An over-budget page returns an explicit error rather
than joined head/tail text. Do not rebuild HTML text with regex.

For a material semantic decision that already has a positive condition,
proposed outcome, reason, and record-local RFC 6901 citations, use
`nt.verify_semantic_citations(...)` before trusting the proposal. The host
resolves the citations, exposes the complete same-record scalar evidence to an
independent native-Luna verifier, and rejects changed identities or cross-record
evidence. The verifier reports support, contradiction, or insufficiency; it
does not rewrite the decision or invent task criteria.

**8. Your own data belongs in ONE series.** `create_custom_indicator` mints a
new series every time it is called with a fresh idempotency key. Recurring
collection must `append_custom_indicator_points` onto the id it created the
first time — a new series per run splits the history into fragments no strategy
can read. Persist the id; never re-create by name.

```python
# Right — one series, appended forever
client.append_custom_indicator_points(series_id, todays_points,
                                  idempotency_key=f"mentions-{today}")

# Wrong — a new, disconnected series every run
client.create_custom_indicator({"name": "Mentions", "points": todays_points},
                           idempotency_key=f"mentions-{today}")
```

Point batches are unlimited in size; the SDK sends them inline or uploads them.
Do not chunk by hand.

Declare `point_kind="observation"` for point-in-time samples so date-only rows
retain same-day UTC availability on both inline and large-upload paths. Use
`period_aggregate` plus `aggregate_period` for closed periods, or `disclosed`
with per-row publication times.

`client.list_orders(portfolio_id=..., statuses=..., page=..., limit=...)` lists owned orders with a read key. `client.cancel_orders(order_ids, idempotency_key=..., portfolio_id=...)` cancels explicit IDs with a trade key. Inspect both `canceled` and `rejected`, and reuse the same key/payload for retries. Defaults and status gates are documented in README.

## Recipes

<details open>
<summary><b>Buy and hold</b></summary>

```python
import nexustrade as nt

book = nt.portfolio("Buy and hold SPY", [
    nt.strategy("Buy", nt.always(), nt.buy(nt.stock_asset("SPY"), 100)),
])
```
</details>

<details>
<summary><b>Condition on an indicator</b></summary>

Indicators support Python comparison operators; the result is a `Condition`.

```python
oversold = nt.RSI(nt.stock_asset("AAPL"), 14) < 30

book = nt.portfolio("Dip buyer", [
    nt.strategy("Buy the dip", oversold, nt.buy(nt.stock_asset("AAPL"), 25)),
    nt.strategy(
        "Take profit",
        nt.PositionPercentChange(nt.stock_asset("AAPL")) > 10,
        nt.sell(nt.stock_asset("AAPL"), 100),
    ),
])
```

Combine with `nt.multi`, `nt.at_least`, `nt.at_most`, `nt.exactly`.
</details>

<details>
<summary><b>Sequence two events, and freeze a level at entry</b></summary>

`nt.andThen(length, interval, *conditions)` fires when the LAST condition is true
now and the one before it was true at a **strictly earlier** tick inside the
window. `&` is the simultaneous form. The interval is required and has no
default, because a silent `Day` fallback kills an intraday setup.

`nt.IndicatorAtEntry(operand, asset, side)` freezes what `operand` read at the
most recent filled entry. A rolling window keeps moving, so a stop written
straight against `nt.MinimumPrice(spy, 5, "Minute")` is a **trailing** stop and
the R-multiple measured off it is measured against a moving risk.

```python
spy = nt.stock_asset("SPY")
entry = nt.LastOrderPrice(spy, "Buy", "Filled")
stop_level = nt.IndicatorAtEntry(nt.MinimumPrice(spy, 5, "Minute"), spy, "Buy")

book = nt.portfolio("Break and hold", [
    nt.strategy(
        "Red 15m candle, then a break of its high",
        (nt.PositionValue(spy) == 0)
        & nt.andThen(
            30,
            "Minute",
            nt.IndicatorWindowAgo(nt.PriceRateOfChange(spy, 15, "Minute"), 15, "Minute") < 0,
            nt.CrossAbove(
                nt.Price(spy),
                nt.IndicatorWindowAgo(nt.MaximumPrice(spy, 15, "Minute"), 15, "Minute"),
            ) > 0,
        ),
        nt.buy(spy, 100, "percent of buying power"),
    ),
    nt.strategy(
        "Stop under the low that was there at entry",
        (nt.PositionValue(spy) > 0) & (nt.Price(spy) < stop_level),
        nt.sell(spy, 100, "percent of current positions"),
    ),
    nt.strategy(
        "Take profit at 2.5R off the risk actually taken",
        (nt.PositionValue(spy) > 0)
        & (nt.Price(spy) >= entry + (entry - stop_level) * 2.5),
        nt.sell(spy, 100, "percent of current positions"),
    ),
])
```

The stop and the target now reference the same frozen number, so the reward is
measured against the risk actually taken. Write the scalar on the RIGHT of the
operator — `(entry - stop_level) * 2.5`, never `2.5 * (entry - stop_level)` —
because `Indicator` implements the left-hand operators only.

`IndicatorAtEntry` reads order state, so a strategy using it cannot be
materialised columnar. `nt.LastOrderPrice` already carries that cost, but it is
a real reason not to reach for either casually.
</details>

<details>
<summary><b>Rank and rotate a universe</b></summary>

`CANDIDATE` is the placeholder for "each name being evaluated". Use it inside a
pipeline; use a concrete asset outside one.

```python
book = nt.portfolio("Momentum", [
    nt.strategy("Rotate", nt.always(), nt.dynamic_rebalance(
        universe_config=nt.universe("SP500"),
        pipeline=[
            nt.filter(nt.Price(nt.CANDIDATE) > nt.SMA(nt.CANDIDATE, 200)),
            nt.select_top(nt.RSI(nt.CANDIDATE, 14), 10),
        ],
        weight_indicator=nt.RSI(nt.CANDIDATE, 14),
        limit=10,
        deployment_percent=nt.Value(80),
    )),
], initial_value=100_000)
```

`deployment_percent=nt.Value(80)` invests 80% of the portfolio across the selection and
leaves the rest in cash. It is a **total** cap, not a per-name one.
</details>

<details>
<summary><b>Backtest, optimize, walk forward</b></summary>

```python
bt = nt.backtest(book, start_date="2024-01-01", end_date="2024-12-31")

opt = nt.optimization(book, start_date="2022-01-01", end_date="2024-12-31")

wf = nt.walk_forward(book, global_start_date="2022-01-01",
                     global_end_date="2024-12-31", fold_count=4)
```

Note walk-forward uses `global_start_date` / `global_end_date` / `fold_count`,
not `start_date` / `end_date`. Each handle goes to its matching
`create_*` + `wait_for_*` pair.
</details>

<details>
<summary><b>Screen stocks in plain language</b></summary>

```python
screen = nt.nl.screen_stocks("large cap biotech with positive free cash flow")
if screen.outcome == "ROWS":
    for row in screen.rows:
        ...
elif screen.needs_clarification:
    print(screen.clarification)
```

For Hyperliquid wallets use `research_hyperliquid` with an explicit dataset.
</details>

<details>
<summary><b>Run an agent</b></summary>

Agents are the one job kind that is NOT fire-and-poll. Three states —
`pending_plan_approval`, `pending_action_approval`, `awaiting_user_input` — are
ones the run cannot leave on its own, so the caller is the approver.

```python
run = client.create_agent("Find momentum names in the S&P 500",
                          idempotency_key="momentum-scan-v1")

for event in run:
    print(event.text)
    if event.needs_approval:
        run.approve()          # or run.reject()
    elif event.needs_input:
        run.say("focus on semis")

print(run.status)
```

Iterating blocks. If you never answer a blocked run, iteration raises
`agent_awaiting_input` rather than spinning silently — the run keeps going
server-side, so reattach with `client.attach_agent(run.id)`.

Approving can place orders, so it needs the `trade` scope; everything else
needs `write`.
</details>

## Errors

All failures raise `NexusTradeApiError` with a stable `.status`, `.code`, and
`.message`. Branch on `.code`, never on message text.

| Code | What to do |
| --- | --- |
| `invalid_token` | Key missing/expired, or an OAuth JWT was used. Only `sk-` keys work here. |
| `insufficient_scope` | The key lacks the required scope. Do not retry. |
| `invalid_portfolio` | The book is malformed — fix the builders, do not retry as-is. |
| `idempotency_conflict` | Same key, different payload. Version the key. |
| `idempotency_in_progress` | Same key, first call still running or ended without a result. Check runs and orders; never resubmit. |
| `order_receipt_unsaved` | Orders were placed or canceled, then the request failed. Check the orders; never resubmit. |
| `rate_limit_exceeded` | Back off and retry. |
| `queue_full` | A busy agent run already holds 10 waiting messages. Retry once it reads them. |
| `operation_timeout` | Job still running. Re-poll the same id; never resubmit. |

`status == 0` means no HTTP status applies: the request never reached the API
(`transport_error`), or the reply failed an envelope check.

## What is and is not here

**Deploying a portfolio IS supported.** `book.save(...)` persists it and
`book.deploy(...)` starts paper trading it; `client.deploy(portfolio_id)` does
the same from an id. `save` and `deploy` return *different* ids — deploying
mints a portfolio rather than converting the draft.

**`deploy` is not always paper.** A portfolio this SDK creates is always paper:
the portfolio spec has no deployment field, so there is no way to ask for a
live one. But `deploy(portfolio_id)` accepts the id of a portfolio that is
*already deployed*, and then it reactivates that portfolio as whatever it
already is. Hand it the id of a paused **live** portfolio — `list_portfolios`
will return one under `include_live=True` — and it resumes live trading against
the connected brokerage. `undeploy` is the same in reverse. Read
`deploymentType` on the response to know which one you got, and treat any id
you did not create in this session as possibly live.

**Stock screens use the screener.** `nt.nl.screen_stocks("...")` answers a
plain-language stock screen and returns the rows. Use `research_hyperliquid` for wallet activity. `EMPTY` is an answer (every filter ran, nothing cleared them
all), and `CLARIFICATION` means the question was ambiguous: answer it rather
than rephrasing blindly. Only `GENERATION_FAILED` is worth a retry. Screening
spends LLM credits.

Check `screen.used_fallback_tables` before you trust which tables were read.
When the screener cannot narrow its sources first it falls back to all of them,
so a `True` here means "verify `screen.tables` is what you expected": the rows
can look perfectly reasonable and come from the wrong table. Attributes are
snake_case: the camelCase spellings in the JSON envelope (`usedFallbackTables`,
`rowCount`, `asOfDate`) are the wire format and raise `AttributeError` on the
object.

Row keys vary with the question. Probe `screen.rows[0]` for `ticker` / `symbol`
/ `asset` / `targetAsset` rather than indexing a fixed key, which raises
`KeyError` on a screen that returned an aggregate.

Not in this SDK. Do not attempt to reach them through it:

- **Submitting a live order** — impossible from anywhere, not just here. Live
  orders are staged `PENDING_USER_APPROVAL` and a human approves them in the
  UI; the brokerage boundary refuses an unapproved live order regardless of
  caller. `create_orders` stages them, it does not send them.
- **Minting a live portfolio, and connecting a brokerage** — both happen in the
  web app. No route under the SDK prefix creates a live deployment; see above
  for reactivating a live portfolio that already exists.

The complete method list — every client and handle method, including the ones
without a worked example above — is the **Complete method reference** table in
[README.md](README.md#complete-method-reference). A test fails if any public
method is missing from it, so it is exhaustive by construction rather than by
maintenance.

## Verifying your work

```python
# Assemble the book and inspect the JSON before spending money on a backtest.
import json
print(json.dumps(book, indent=2))
```

If you are editing this repository rather than consuming it:

```bash
PYTHONPATH=. python3 -m unittest discover -s tests -t .
```

For valuations inside a fiscal year, use only cash flows remaining after the
valuation date. The finance PV, enterprise-value, FCFF-case and IRR helpers accept
`valuation_date` and `cash_flow_dates` (ISO dates, future payments only, Actual/365).
Discount terminal value on the final payment date. Reconcile first-period revenue,
profit, capex and cash-flow assumptions to available actuals with
`forecast_remainder`; a revenue-only check does not validate capital spending.
Count an elapsed stub with `finance.elapsed_period_fraction`, whose inclusive day
count matches `remaining_period_flow`; subtracting dates by hand is a day short.

A quote or any other time series is selected with
`finance.observation_as_of(rows, as_of=..., timestamp_field=..., value_field=...)`,
and the returned `observed_at` goes into the model beside the value. A daily bar
stamped `2026-09-04 20:00:00` is an observation FOR 2026-09-04 that a
`date <= "2026-09-04"` comparison excludes, because that compares against
midnight; compare calendar dates when a cutoff is a calendar day. Never retype a number printed by an earlier command into a
producer: read it from the row you selected.

Keep retrieval in its own producer that writes what it fetched to a file, and
keep calculation and report producers pure over that file. A producer that
fetches and computes together re-fetches on every edit, and the repeated work
does not show up in the output for a reviewer to see.

Emit a metric with the expression that produced it. `finance.price_comparison`
returns discount, upside and premium with their denominators named, and
`fcff_valuation_case(..., market_price=...)` carries them. A comparison stated in
prose — which cases clear the cost of capital, which do not — is derived with
`finance.hurdle_comparison` from the same values the table prints, never written
separately. When two flows are supposed to be the same measurement, say so with
`finance.flow_basis` rather than by making their `definition` strings match: an
equal label is one edit away and reconciles nothing.
