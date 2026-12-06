from datetime import UTC, datetime, timedelta

from billing_agent.mcp.client import CallJournal, CallLogEntry

T0 = datetime(2026, 12, 6, 7, 0, tzinfo=UTC)


def entry(tool: str, args: dict[str, str], minute: int, status: str = "ok") -> CallLogEntry:
    return CallLogEntry(
        at=T0 + timedelta(minutes=minute),
        tool=tool,
        arguments=args,
        status=status,  # type: ignore[arg-type]
        duration_ms=50,
        attempt=1,
    )


def test_repeated_polls_collapse_into_one_line() -> None:
    j = CallJournal()
    j.add(entry("create_invoice", {"tag": "A"}, 0))
    for m in range(1, 101):
        j.add(entry("get_invoice", {"id": "in-1"}, m))
        j.add(entry("get_invoice", {"id": "in-2"}, m))
    assert [e.tool for e in j.entries] == ["create_invoice", "get_invoice", "get_invoice"]
    last = j.entries[-1]
    assert last.count == 100
    assert last.first_at == T0 + timedelta(minutes=1)
    assert last.at == T0 + timedelta(minutes=100)


def test_writes_survive_long_polling() -> None:
    j = CallJournal(max_entries=10)
    j.add(entry("create_refund", {"amount": "1500.00"}, 0))
    for m in range(1, 1000):
        j.add(entry("get_invoice", {"id": "in-1"}, m))
    assert "create_refund" in [e.tool for e in j.entries]


def test_writes_and_errors_are_never_collapsed() -> None:
    j = CallJournal()
    j.add(entry("create_invoice", {"tag": "A"}, 0))
    j.add(entry("create_invoice", {"tag": "A"}, 1))
    j.add(entry("get_invoice", {"id": "in-1"}, 2, status="transport_error"))
    j.add(entry("get_invoice", {"id": "in-1"}, 3, status="transport_error"))
    assert len(j.entries) == 4
    assert all(e.count == 1 for e in j.entries)


def test_poll_moves_to_the_top_with_latest_time() -> None:
    j = CallJournal()
    j.add(entry("get_invoice", {"id": "in-1"}, 0))
    j.add(entry("create_refund", {"amount": "1500.00"}, 1))
    j.add(entry("get_invoice", {"id": "in-1"}, 2))
    assert [e.tool for e in j.entries] == ["create_refund", "get_invoice"]
    assert j.entries[-1].count == 2


def test_old_repeat_outside_window_starts_a_new_line() -> None:
    j = CallJournal(collapse_window=3)
    j.add(entry("get_invoice", {"id": "in-1"}, 0))
    for m in range(1, 5):
        j.add(entry("get_receipts", {"payment_id": f"p{m}"}, m))
    j.add(entry("get_invoice", {"id": "in-1"}, 6))
    assert [e.tool for e in j.entries].count("get_invoice") == 2


def test_listeners_see_every_call() -> None:
    seen: list[CallLogEntry] = []
    j = CallJournal(listeners=[seen.append])
    for m in range(5):
        j.add(entry("get_invoice", {"id": "in-1"}, m))
    assert len(seen) == 5
    assert len(j.entries) == 1
