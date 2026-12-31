"""Usage draws on the project's allowance first, the wallet pays the rest (gate #952 v9 §2.3).

AIH-TASK-312 (S4a). Rows of design §7 covered here (the expectations that depend on the scan, the AI
access check or the notifications are AIH-TASK-316, 317 and 319's):

- **正常路径** — allowance 100, a usage of 0.50: used 0.50, the wallet unchanged, no ledger row;
- **跨界拆分** — 0.25 left (an exact binary fraction instead of 0.20, see test_usage_billing.py),
  a usage of 0.50: 0.25 covered, the wallet −0.25, `exhausted_at` written;
- **一笔直接用完** — 75 % used, one usage uses it up: `warned_at` and `exhausted_at`, no 80 % event;
  reaching 80 % otherwise writes exactly one `ALLOWANCE_WARNING` (both published-value keys null);
  a period already ended when the usage is processed gets `warned_at` only;
- **项目隔离** — the customer's CRM project pays from the wallet, the Chatbot allowance untouched;
- **提前用下一期** — this period used up, the next one charged: the next one covers it, its
  total and end unchanged; **一个事件只用一个账期** — 0.25 left here, 0.50 comes: 0.25 here, 0.25
  from the wallet, the next period untouched; the following usage is the next period's;
- **收费前的晚到用量** — occurred before the next period was charged, processed after: the wallet;
- **晚到用量** — last period's usage processed after the new one started, also after the
  subscription ended: last period's allowance;
- **关户后的晚到用量** — fully covered, the tenant lock reads CLOSED: FAILED_FINAL / ACCOUNT_CLOSED,
  the allowance unchanged; a ledger conflict also leaves it unchanged;
- **事务中途失败** — a failure injected after each write (the ledger, the allowance, the 80 % event,
  the snapshot): everything rolls back; the rerun has exactly one effect;
- **并发用量** (MySQL) — 1.00 left, two usages of 0.80 at once (one held under the period lock while
  the other is seen waiting on the wallet, and both free-running): 1.00 covered, the wallet −0.60;
- **不回归** — internal metering and zero-cost events never touch a period; the lock order is
  wallet → period → tenant; `project_subscriptions` is never read; the existing billing tests run
  unchanged.

Subscriptions and periods are written directly (tests/backend/subscription_world.py). The MySQL
half needs `BILLING_TEST_DATABASE_URL`; it skips without it — **a skip is not a pass**, CI sets it.
"""

from __future__ import annotations

import datetime as dt
import threading
import time
from collections.abc import Callable
from decimal import Decimal

import pytest
from sqlalchemy import event as sa_event
from sqlalchemy import text, update
from sqlalchemy.orm import Session, object_session
from subscription_world import DAY, AllowanceWorld, PeriodSpec
from test_usage_billing import EVENT_AT, MAX_ATTEMPTS, NOW, OPENING, ZERO_TOKENS

from app.models.auth import DomainOutbox
from app.models.subscriptions import SubscriptionStatus
from app.models.tenancy import AccountStatus, BillingMode, Tenant
from app.models.usage import UsageEventStatus
from app.models.wallet import ReferenceType, TransactionType
from app.repositories import wallet as wallet_repository
from app.services import subscription_events, usage_billing
from app.services.subscription_events import EVENT_SUBSCRIPTION_CHANGED
from app.services.usage_billing import Outcome

# The period the events (EVENT_AT) fall in, and the next one, charged 24 hours ahead.
STARTS = dt.datetime(2026, 8, 30)
ENDS = dt.datetime(2026, 9, 30)
NEXT_ENDS = dt.datetime(2026, 10, 30)
CHARGED = ENDS - DAY
assert CHARGED <= EVENT_AT < ENDS
PROCESSED_AT = NOW.replace(microsecond=0)
AFTER_THE_END = ENDS + dt.timedelta(hours=1)

# publish_audio_fixed_myr: MYR 0.0625 a second.
HALF = Decimal("0.5")
QUARTER = Decimal("0.25")
SIXTEENTH = Decimal("0.0625")
SECONDS_FOR = {HALF: "8", QUARTER: "4", SIXTEENTH: "1"}
ZERO = Decimal(0)

# Sessions waiting for a row lock on a table of this database (as in
# test_usage_billing_concurrency.py).
_WAITERS_ON_TABLE = text(
    "SELECT COUNT(DISTINCT w.REQUESTING_THREAD_ID) FROM performance_schema.data_lock_waits AS w"
    " JOIN performance_schema.data_locks AS l"
    " ON l.ENGINE = w.ENGINE AND l.ENGINE_LOCK_ID = w.REQUESTING_ENGINE_LOCK_ID"
    " WHERE l.OBJECT_SCHEMA = DATABASE() AND l.OBJECT_NAME = :table_name"
)
LOCK_WAIT_LIMIT_SECONDS = 20
POLL_SECONDS = 0.05


def this_period(granted: str, used: str = "0") -> PeriodSpec:
    return PeriodSpec(STARTS, ENDS, Decimal(granted), Decimal(used))


def next_period(granted: str, used: str = "0", usable_from: dt.datetime = CHARGED) -> PeriodSpec:
    return PeriodSpec(ENDS, NEXT_ENDS, Decimal(granted), Decimal(used), usable_from)


def _priced(world: AllowanceWorld, *, fund: Decimal | None = OPENING):
    world.publish_audio_fixed_myr()
    tenant = world.tenant()
    if fund is not None:
        world.fund(tenant, fund)
    return tenant


def _usage(world: AllowanceWorld, tenant, amount: Decimal, **kwargs) -> int:
    return world.event(tenant, seconds=SECONDS_FOR[amount], **kwargs)


def _ledger(world: AllowanceWorld, tenant) -> list[Decimal]:
    return [line.amount for line in world.usage_rows(tenant)]


def _assert_drawn(world: AllowanceWorld, event_id: int, period_id: int, covered: Decimal) -> None:
    row = world.row(event_id)
    assert row.status is UsageEventStatus.PROCESSED
    assert row.subscription_period_id == period_id
    assert row.allowance_covered_amount == covered


def _assert_not_drawn(world: AllowanceWorld, event_id: int) -> None:
    row = world.row(event_id)
    assert row.subscription_period_id is None
    assert row.allowance_covered_amount == 0


# --- 正常路径、跨界、80 % ------------------------------------------------------------------


def test_a_usage_inside_the_allowance_leaves_the_wallet_alone(allowance_world) -> None:
    world = allowance_world
    tenant = _priced(world)
    [period] = world.subscribe(tenant, this_period("100"))
    version = world.tenant_row(tenant).status_version
    event_id = _usage(world, tenant, HALF)

    assert world.bill().outcomes == {Outcome.PROCESSED: 1}

    _assert_drawn(world, event_id, period, HALF)
    row = world.row(event_id)
    # `billable_cost` is what the wallet paid; the full customer price is the sum.
    assert row.billable_cost == 0 and row.wallet_transaction_id is None
    assert row.billable_cost + row.allowance_covered_amount == HALF
    assert row.processed_at == PROCESSED_AT
    drawn = world.period(period)
    assert (drawn.allowance_used, drawn.warned_at, drawn.exhausted_at) == (HALF, None, None)
    assert _ledger(world, tenant) == []
    assert world.balance(tenant) == OPENING
    assert world.tenant_row(tenant).status_version == version
    assert world.subscription_events(tenant) == []
    assert world.verify(tenant) == []


def test_a_usage_across_the_end_of_the_allowance_is_split(allowance_world) -> None:
    world = allowance_world
    tenant = _priced(world)
    [period] = world.subscribe(tenant, this_period("1", "0.75"))
    event_id = _usage(world, tenant, HALF)

    world.bill()

    _assert_drawn(world, event_id, period, QUARTER)
    row = world.row(event_id)
    assert row.billable_cost == QUARTER
    [line] = world.usage_rows(tenant)
    assert line.amount == -QUARTER and row.wallet_transaction_id == line.id
    assert world.balance(tenant) == OPENING - QUARTER
    drawn = world.period(period)
    assert drawn.allowance_used == drawn.allowance_granted
    # From below 80 % straight to used up: `warned_at` as well, no 80 % event (the scan announces
    # the exhaustion).
    assert (drawn.warned_at, drawn.exhausted_at) == (PROCESSED_AT, PROCESSED_AT)
    assert world.subscription_events(tenant) == []
    assert world.verify(tenant) == []


def test_one_usage_from_below_80_percent_to_used_up_writes_no_warning(allowance_world) -> None:
    world = allowance_world
    tenant = _priced(world)
    [period] = world.subscribe(tenant, this_period("1", "0.75"))
    event_id = _usage(world, tenant, QUARTER)

    world.bill()

    _assert_drawn(world, event_id, period, QUARTER)
    drawn = world.period(period)
    assert (drawn.allowance_used, drawn.warned_at, drawn.exhausted_at) == (
        Decimal(1),
        PROCESSED_AT,
        PROCESSED_AT,
    )
    assert _ledger(world, tenant) == []
    assert world.subscription_events(tenant) == []


def test_reaching_80_percent_writes_one_warning(allowance_world) -> None:
    world = allowance_world
    tenant = _priced(world)
    [period] = world.subscribe(tenant, this_period("1", "0.75"))
    _usage(world, tenant, SIXTEENTH)

    world.bill()

    drawn = world.period(period)
    assert drawn.allowance_used == Decimal("0.8125")
    assert (drawn.warned_at, drawn.exhausted_at) == (PROCESSED_AT, None)
    [payload] = world.subscription_events(tenant)
    assert set(payload) == {
        "notice",
        "project_id",
        "allowance_available",
        "balance",
        "status_version",
    }
    assert payload["notice"] == "ALLOWANCE_WARNING"
    assert payload["project_id"] == tenant.project_public_id
    # The usage path does not read the subscription row: no published value, no version.
    assert (payload["allowance_available"], payload["status_version"]) == (None, None)
    assert Decimal(payload["balance"]) == OPENING
    assert (
        world.count(
            DomainOutbox,
            DomainOutbox.event_type == EVENT_SUBSCRIPTION_CHANGED,
            DomainOutbox.aggregate_type == "tenant",
            DomainOutbox.created_at == PROCESSED_AT,
        )
        == 1
    )

    # Past 80 % already: the next usage writes nothing more.
    _usage(world, tenant, SIXTEENTH)
    world.bill(NOW + dt.timedelta(minutes=1))

    again = world.period(period)
    assert again.allowance_used == Decimal("0.875")
    assert again.warned_at == PROCESSED_AT
    assert len(world.subscription_events(tenant)) == 1


def test_a_warning_after_the_period_ended_writes_only_warned_at(allowance_world) -> None:
    world = allowance_world
    tenant = _priced(world)
    [period] = world.subscribe(tenant, this_period("1", "0.75"))
    _usage(world, tenant, SIXTEENTH)

    world.bill(AFTER_THE_END)

    drawn = world.period(period)
    assert drawn.allowance_used == Decimal("0.8125")
    assert drawn.warned_at == AFTER_THE_END
    assert world.subscription_events(tenant) == []


# --- 隔离、下一期、晚到 ----------------------------------------------------------------------


def test_another_project_of_the_customer_pays_from_the_wallet(allowance_world) -> None:
    world = allowance_world
    chatbot = _priced(world)
    [period] = world.subscribe(chatbot, this_period("100"))
    crm = world.project(chatbot.public_id, "CRM")
    event_id = _usage(world, crm, HALF)

    world.bill()

    _assert_not_drawn(world, event_id)
    assert world.row(event_id).billable_cost == HALF
    assert world.used(period) == 0
    assert _ledger(world, chatbot) == [-HALF]
    assert world.balance(chatbot) == OPENING - HALF


def test_the_next_period_covers_once_this_one_is_used_up(allowance_world) -> None:
    world = allowance_world
    # The fee took the wallet to 0: billing does not need the money.
    tenant = _priced(world, fund=None)
    this, following = world.subscribe(tenant, this_period("1", "1"), next_period("100"))
    event_id = _usage(world, tenant, HALF)

    world.bill()

    _assert_drawn(world, event_id, following, HALF)
    drawn = world.period(following)
    assert drawn.allowance_used == HALF
    # Neither the total nor the end of the next period moves.
    assert (drawn.allowance_granted, drawn.starts_at, drawn.ends_at) == (
        Decimal(100),
        ENDS,
        NEXT_ENDS,
    )
    assert world.used(this) == 1
    assert _ledger(world, tenant) == []
    assert world.balance(tenant) == 0


def test_one_usage_draws_on_one_period_only(allowance_world) -> None:
    world = allowance_world
    tenant = _priced(world, fund=None)
    this, following = world.subscribe(tenant, this_period("1", "0.75"), next_period("100"))
    first = _usage(world, tenant, HALF)
    second = _usage(world, tenant, HALF)

    world.bill()

    # 0.25 from this period, 0.25 from the wallet: never split onto the next period.
    _assert_drawn(world, first, this, QUARTER)
    assert world.row(first).billable_cost == QUARTER
    # The next usage is the next period's, entirely.
    _assert_drawn(world, second, following, HALF)
    assert world.row(second).billable_cost == 0
    assert (world.used(this), world.used(following)) == (Decimal(1), HALF)
    assert _ledger(world, tenant) == [-QUARTER]
    assert world.balance(tenant) == -QUARTER
    assert world.verify(tenant) == []


def test_usage_before_the_charge_processed_after_it_leaves_the_next_period_alone(
    allowance_world,
) -> None:
    world = allowance_world
    tenant = _priced(world)
    # The scan charged late: the next period is usable only from the charge.
    charged = EVENT_AT.replace(microsecond=0) + dt.timedelta(minutes=30)
    assert EVENT_AT < charged <= NOW
    this, following = world.subscribe(
        tenant, this_period("1", "1"), next_period("100", usable_from=charged)
    )
    event_id = _usage(world, tenant, HALF)

    world.bill()

    _assert_not_drawn(world, event_id)
    assert (world.used(this), world.used(following)) == (Decimal(1), ZERO)
    assert _ledger(world, tenant) == [-HALF]


def test_late_usage_of_the_last_period_uses_what_is_left_there(allowance_world) -> None:
    world = allowance_world
    tenant = _priced(world)
    this, following = world.subscribe(tenant, this_period("100"), next_period("100"))
    event_id = _usage(world, tenant, HALF)

    world.bill(AFTER_THE_END)

    _assert_drawn(world, event_id, this, HALF)
    assert (world.used(this), world.used(following)) == (HALF, ZERO)
    assert _ledger(world, tenant) == []


@pytest.mark.parametrize("status", [SubscriptionStatus.PAST_DUE, SubscriptionStatus.ENDED])
def test_late_usage_after_the_subscription_left_active_uses_the_paid_period(
    allowance_world, status: SubscriptionStatus
) -> None:
    world = allowance_world
    tenant = _priced(world)
    [period] = world.subscribe(tenant, this_period("100"), status=status)
    event_id = _usage(world, tenant, HALF)

    world.bill(AFTER_THE_END)

    _assert_drawn(world, event_id, period, HALF)
    assert _ledger(world, tenant) == []


# --- 不回归：内部计量、零计价 ----------------------------------------------------------------


def test_an_internal_metered_customer_never_uses_the_allowance(allowance_world) -> None:
    world = allowance_world
    tenant = _priced(world, fund=None)
    [period] = world.subscribe(tenant, this_period("100"))
    world.set_billing_mode(tenant, BillingMode.INTERNAL_METERED_ONLY)
    event_id = _usage(world, tenant, HALF)

    world.bill()

    _assert_not_drawn(world, event_id)
    row = world.row(event_id)
    assert (row.billable_cost, row.reference_customer_price) == (0, HALF)
    assert world.used(period) == 0
    assert _ledger(world, tenant) == []


def test_a_zero_cost_event_never_uses_the_allowance(allowance_world) -> None:
    world = allowance_world
    world.publish_markup_usd()
    tenant = world.tenant()
    world.fund(tenant, OPENING)
    [period] = world.subscribe(tenant, this_period("100"))
    event_id = world.event(tenant, tokens=ZERO_TOKENS)

    world.bill()

    _assert_not_drawn(world, event_id)
    assert world.row(event_id).status is UsageEventStatus.PROCESSED
    assert world.used(period) == 0
    assert _ledger(world, tenant) == []


def _recorded(monkeypatch, calls: list[str]) -> None:
    def wrap(module, name: str) -> None:
        original = getattr(module, name)

        def call(*args, **kwargs):
            calls.append(name)
            return original(*args, **kwargs)

        monkeypatch.setattr(module, name, call)

    wrap(usage_billing.wallet_repository, "lock_wallet")
    wrap(usage_billing.subscription_repository, "lock_usable_periods")
    wrap(usage_billing.wallet_repository, "lock_tenant")
    wrap(usage_billing, "post_transaction")


@pytest.mark.parametrize(
    ("spec", "expected"),
    [
        (None, ["lock_wallet", "lock_usable_periods", "post_transaction"]),
        (this_period("100"), ["lock_wallet", "lock_usable_periods", "lock_tenant"]),
        (this_period("1", "0.75"), ["lock_wallet", "lock_usable_periods", "post_transaction"]),
    ],
    ids=["no-subscription", "fully-covered", "split"],
)
def test_the_lock_order_is_wallet_period_tenant_without_the_subscription_row(
    allowance_world, monkeypatch, spec: PeriodSpec | None, expected: list[str]
) -> None:
    world = allowance_world
    tenant = _priced(world)
    if spec is not None:
        world.subscribe(tenant, spec)
    _usage(world, tenant, HALF)
    [claim] = world.claim()
    calls: list[str] = []
    _recorded(monkeypatch, calls)
    statements: list[str] = []
    engine = world.factory.kw["bind"]

    def seen(conn, cursor, statement, parameters, context, executemany) -> None:
        statements.append(statement.lower())

    sa_event.listen(engine, "before_cursor_execute", seen)
    try:
        outcome = usage_billing.process_event(
            world.factory, claim, max_attempts=MAX_ATTEMPTS, clock=world.clock
        )
    finally:
        sa_event.remove(engine, "before_cursor_execute", seen)

    assert outcome is Outcome.PROCESSED
    assert calls == expected
    assert not [statement for statement in statements if "project_subscriptions" in statement]


# --- 账本冲突、关户 -----------------------------------------------------------------------------


def test_a_ledger_conflict_leaves_the_allowance_untouched(allowance_world) -> None:
    world = allowance_world
    tenant = _priced(world)
    [period] = world.subscribe(tenant, this_period("1", "0.75"))
    event_id = _usage(world, tenant, HALF)
    with world.factory() as session:
        wallet_repository.post_transaction(
            session,
            tenant_id=tenant.id,
            transaction_type=TransactionType.AI_USAGE,
            amount=-SIXTEENTH,
            reference_type=ReferenceType.USAGE_EVENT,
            reference_id=world.row(event_id).event_id,
            now=STARTS,
        )
        session.commit()

    world.bill()

    row = world.row(event_id)
    assert (row.status, row.error_code) == (UsageEventStatus.FAILED_FINAL, "LEDGER_CONFLICT")
    _assert_not_drawn(world, event_id)
    drawn = world.period(period)
    assert (drawn.allowance_used, drawn.warned_at, drawn.exhausted_at) == (
        Decimal("0.75"),
        None,
        None,
    )
    assert _ledger(world, tenant) == [-SIXTEENTH]


def test_a_closure_seen_only_under_the_tenant_lock_leaves_the_allowance_untouched(
    allowance_world, monkeypatch
) -> None:
    """② reads the account open; by ⑧'s tenant lock it is CLOSED (here: written in the same
    transaction right after the periods were locked). Fully covered, so no `post_transaction`."""
    world = allowance_world
    tenant = _priced(world)
    [period] = world.subscribe(tenant, this_period("100"))
    event_id = _usage(world, tenant, HALF)
    calls: list[str] = []
    _recorded(monkeypatch, calls)
    locking = usage_billing.subscription_repository.lock_usable_periods

    def closing(session: Session, **kwargs):
        periods = locking(session, **kwargs)
        statement = update(Tenant).where(Tenant.id == tenant.id)
        session.execute(statement.values(account_status=AccountStatus.CLOSED))
        return periods

    monkeypatch.setattr(usage_billing.subscription_repository, "lock_usable_periods", closing)

    assert world.bill().outcomes == {Outcome.FAILED_FINAL: 1}

    assert calls == ["lock_wallet", "lock_usable_periods", "lock_tenant"]
    row = world.row(event_id)
    assert (row.status, row.error_code) == (UsageEventStatus.FAILED_FINAL, "ACCOUNT_CLOSED")
    assert row.billable_cost is None and row.processed_at is None
    _assert_not_drawn(world, event_id)
    assert world.used(period) == 0
    assert _ledger(world, tenant) == []
    assert world.balance(tenant) == OPENING


# --- 事务中途失败：每个写入点 ---------------------------------------------------------------


class Injected(RuntimeError):
    """The failure injected after a write."""


def _after(original: Callable, session_of: Callable[..., Session | None], failed: list[str]):
    """Call `original`, flush what it wrote, then fail — once."""

    def call(*args, **kwargs):
        result = original(*args, **kwargs)
        if not failed:
            failed.append(original.__name__)
            session = session_of(*args, **kwargs)
            assert session is not None
            session.flush()
            raise Injected
        return result

    return call


def _session_argument(session: Session, *args, **kwargs) -> Session:
    return session


def _event_session(event, *args, **kwargs) -> Session | None:
    return object_session(event)


@pytest.mark.parametrize(
    ("point", "used", "expected_used", "ledger", "warnings"),
    [
        ("ledger", "0.75", Decimal(1), [-QUARTER], 0),
        ("allowance", "0.75", Decimal(1), [-QUARTER], 0),
        ("warning", "0.75", Decimal("0.8125"), [], 1),
        ("snapshot", "0.75", Decimal(1), [-QUARTER], 0),
    ],
)
def test_a_failure_after_each_write_rolls_back_and_the_rerun_counts_once(
    allowance_world,
    monkeypatch,
    point: str,
    used: str,
    expected_used: Decimal,
    ledger: list[Decimal],
    warnings: int,
) -> None:
    world = allowance_world
    tenant = _priced(world)
    [period] = world.subscribe(tenant, this_period("1", used))
    # The warning point needs a usage that reaches 80 % without using it up; the others a split.
    event_id = _usage(world, tenant, SIXTEENTH if point == "warning" else HALF)
    failed: list[str] = []
    if point == "ledger":
        target, name, session_of = usage_billing, "post_transaction", _session_argument
    elif point == "allowance":
        target, name, session_of = usage_billing, "_use_allowance", _session_argument
    elif point == "warning":
        target, name, session_of = (
            subscription_events,
            "add_subscription_changed",
            _session_argument,
        )
    else:
        target, name, session_of = usage_billing, "_write_snapshot", _event_session
    monkeypatch.setattr(target, name, _after(getattr(target, name), session_of, failed))
    version = world.tenant_row(tenant).status_version

    assert world.bill().outcomes == {Outcome.FAILED: 1}

    assert failed
    row = world.row(event_id)
    assert (row.status, row.error_code) == (UsageEventStatus.FAILED_RETRYABLE, "UNEXPECTED_ERROR")
    _assert_not_drawn(world, event_id)
    drawn = world.period(period)
    assert (drawn.allowance_used, drawn.warned_at, drawn.exhausted_at) == (
        Decimal(used),
        None,
        None,
    )
    assert _ledger(world, tenant) == []
    assert world.balance(tenant) == OPENING
    assert world.subscription_events(tenant) == []
    assert world.tenant_row(tenant).status_version == version

    # The rerun (the injection fires only once) has exactly one effect.
    assert row.next_attempt_at is not None
    assert world.bill(row.next_attempt_at).outcomes == {Outcome.PROCESSED: 1}
    assert world.bill(row.next_attempt_at + dt.timedelta(hours=1)).claimed == 0

    assert world.used(period) == expected_used
    assert _ledger(world, tenant) == ledger
    assert len(world.subscription_events(tenant)) == warnings
    assert world.row(event_id).subscription_period_id == period
    assert world.verify(tenant) == []


# --- 并发用量（MySQL）：两个 0.80 抢剩下的 1.00 --------------------------------------------------


def _two_usages_of_080(world: AllowanceWorld):
    """MYR 0.10 a second, 1.00 left of 100: two events of 8 seconds (0.80 each), both claimed."""
    world.price({"AUDIO_SECOND": "0.03125"}, currency="MYR", unit="1")
    world.rule(rates={"AUDIO_SECOND": "0.1"}, unit="1")
    tenant = world.tenant()
    world.fund(tenant, OPENING)
    [period] = world.subscribe(tenant, this_period("100", "99"))
    events = [world.event(tenant, seconds="8"), world.event(tenant, seconds="8")]
    claims = world.claim()
    assert [claim.id for claim in claims] == events
    return tenant, period, events, claims


def _process(world: AllowanceWorld, claim, outcomes: dict[int, object]) -> threading.Thread:
    def run() -> None:
        try:
            outcomes[claim.id] = usage_billing.process_event(
                world.factory, claim, max_attempts=MAX_ATTEMPTS, clock=world.clock
            )
        except BaseException as error:  # pragma: no cover - reported by the assertion
            outcomes[claim.id] = error

    return threading.Thread(target=run)


def _wait_until_waiting_on(world: AllowanceWorld, table: str) -> None:
    engine = world.factory.kw["bind"]
    deadline = time.monotonic() + LOCK_WAIT_LIMIT_SECONDS
    with engine.connect() as connection:
        while True:
            waiting = connection.execute(_WAITERS_ON_TABLE, {"table_name": table}).scalar_one()
            connection.rollback()
            if waiting:
                return
            assert time.monotonic() < deadline, f"nobody was seen waiting on {table}"
            time.sleep(POLL_SECONDS)


def _assert_one_point_zero_covered(world: AllowanceWorld, tenant, period: int, events) -> None:
    rows = [world.row(event_id) for event_id in events]
    assert {row.status for row in rows} == {UsageEventStatus.PROCESSED}
    assert sum(row.allowance_covered_amount for row in rows) == Decimal("1.00")
    assert sum(row.billable_cost for row in rows) == Decimal("0.60")
    assert sorted(row.allowance_covered_amount for row in rows) == [
        Decimal("0.20"),
        Decimal("0.80"),
    ]
    assert world.used(period) == Decimal(100)
    assert world.period(period).exhausted_at == PROCESSED_AT
    assert _ledger(world, tenant) == [Decimal("-0.60")]
    assert world.balance(tenant) == OPENING - Decimal("0.60")
    assert world.verify(tenant) == []


def test_two_usages_of_080_for_100_left_one_waits_on_the_wallet(
    allowance_mysql_world, monkeypatch
) -> None:
    world = allowance_mysql_world
    tenant, period, events, (first, second) = _two_usages_of_080(world)
    held, release = threading.Event(), threading.Event()
    locking = usage_billing.subscription_repository.lock_usable_periods

    def holding(session: Session, **kwargs):
        periods = locking(session, **kwargs)
        if not held.is_set():
            # The first one holds the wallet and the period here.
            held.set()
            release.wait(timeout=60)
        return periods

    monkeypatch.setattr(usage_billing.subscription_repository, "lock_usable_periods", holding)
    outcomes: dict[int, object] = {}
    holder, waiter = _process(world, first, outcomes), _process(world, second, outcomes)
    holder.start()
    try:
        assert held.wait(timeout=30)
        waiter.start()
        # The second one waits on the wallet, before it could read the period.
        _wait_until_waiting_on(world, "wallets")
    finally:
        release.set()
        holder.join(timeout=60)
        if waiter.ident is not None:
            waiter.join(timeout=60)

    assert outcomes == {first.id: Outcome.PROCESSED, second.id: Outcome.PROCESSED}
    _assert_one_point_zero_covered(world, tenant, period, events)
    # The holder took 0.80; the waiter read the period after it committed: 0.20 and 0.60.
    assert (world.row(first.id).allowance_covered_amount, world.row(first.id).billable_cost) == (
        Decimal("0.80"),
        ZERO,
    )
    assert (world.row(second.id).allowance_covered_amount, world.row(second.id).billable_cost) == (
        Decimal("0.20"),
        Decimal("0.60"),
    )


def test_two_usages_of_080_for_100_left_running_freely(allowance_mysql_world) -> None:
    world = allowance_mysql_world
    tenant, period, events, claims = _two_usages_of_080(world)
    outcomes: dict[int, object] = {}
    barrier = threading.Barrier(len(claims))

    def run(claim) -> None:
        barrier.wait(timeout=30)
        outcomes[claim.id] = usage_billing.process_event(
            world.factory, claim, max_attempts=MAX_ATTEMPTS, clock=world.clock
        )

    threads = [threading.Thread(target=run, args=(claim,)) for claim in claims]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=60)

    assert outcomes == {claim.id: Outcome.PROCESSED for claim in claims}
    _assert_one_point_zero_covered(world, tenant, period, events)
