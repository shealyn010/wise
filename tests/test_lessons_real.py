"""The budget and isolation of the real-model lesson calibration. No network, no money."""
import json
from datetime import datetime, timezone

import httpx
import pytest

from evals.lessons import real

NIGHT = datetime(2026, 12, 28, 20, tzinfo=timezone.utc)
PEAK = datetime(2026, 12, 28, 7, tzinfo=timezone.utc)  # a Monday
WEEKEND = datetime(2026, 12, 26, 7, tzinfo=timezone.utc)


def test_prices_follow_the_model_and_the_hour():
    assert real.cost("deepseek-v4-pro", 0, 1_000_000, 0, NIGHT) == pytest.approx(0.66)
    assert real.cost("deepseek-v4-flash", 1_000_000, 0, 1_000_000, NIGHT) == pytest.approx(0.603)
    assert real.cost("deepseek-v4-pro", 0, 1_000_000, 0, PEAK) == pytest.approx(1.32)
    assert real.rates("deepseek-v4-pro", WEEKEND) == real.rates("deepseek-v4-pro", NIGHT)


def client(gate):
    return httpx.AsyncClient(transport=gate)


BODY = {"model": "deepseek-v4-flash", "messages": [{"role": "system", "content": "hi"}]}


async def test_a_call_that_could_pass_the_budget_is_never_sent(tmp_path):
    sent = []

    def model(gate, role, body):
        sent.append(role)
        return real.fake_model(gate, role, body)
    worst = real.cost("deepseek-v4-flash", 0, 200, real.MAX_TOKENS, datetime.now(timezone.utc))
    ledger = real.Ledger(tmp_path / "l.db", worst)
    gate = real.Gate(ledger, "A", model)
    async with client(gate) as c:
        assert (await c.post("https://api.deepseek.com/chat/completions", json=BODY)).status_code == 200
        assert 0 < ledger.spent() < worst  # settled at the real price, far below what was reserved
        other = real.Ledger(tmp_path / "l.db", worst)  # another process holds nearly all that is left
        other.reserve(worst - ledger.spent() - 1e-9, arm="B", turn="", role="agent", asked="x")
        with pytest.raises(real.BudgetStop):
            await c.post("https://api.deepseek.com/chat/completions", json=BODY)
    assert len(sent) == 1 and gate.stopped and ledger.spent() <= worst


async def test_the_made_up_outage_costs_nothing_and_spares_the_reflection(tmp_path):
    ledger = real.Ledger(tmp_path / "l.db", 1)
    gate = real.Gate(ledger, "A", real.fake_model)
    gate.start("model_down", outage=True)
    async with client(gate) as c:
        url = "https://api.deepseek.com/chat/completions"
        assert (await c.post(url, json=BODY)).status_code == 200
        before = ledger.spent()
        assert (await c.post(url, json=BODY)).status_code == 503 and ledger.spent() == before
        reflect = {**BODY, "messages": [{"role": "system", "content": "SELF-REFLECTION. x"}]}
        assert "lesson" in json.dumps((await c.post(url, json=reflect)).json())


async def test_only_the_made_up_page_answers(monkeypatch):
    for owner, name in ((httpx.AsyncHTTPTransport, "handle_async_request"), (httpx.HTTPTransport, "handle_request"),
                        (real.socket, "getaddrinfo")):
        monkeypatch.setattr(owner, name, getattr(owner, name))  # put back afterwards
    real.close_network()
    monkeypatch.setattr(real.Site, "up", True)
    async with httpx.AsyncClient() as c:
        assert "99.93" in (await c.get(f"https://{real.SITE}/uptime")).text
        with pytest.raises(httpx.ConnectError):
            await c.get("https://example.com")
    for host in ("imap.qq.com", b"imap.qq.com"):
        with pytest.raises(OSError):
            real.socket.getaddrinfo(host, 993)
    monkeypatch.setattr(real, "real_lookup", lambda host, *a, **k: "looked up")
    assert real.socket.getaddrinfo(real.API, 443) == real.socket.getaddrinfo(real.API.encode(), 443) == "looked up"


async def test_a_call_that_never_connected_is_given_back(tmp_path, monkeypatch):
    async def refuse(self, request):
        raise httpx.ConnectError("no route")

    async def lose(self, request):
        raise httpx.ReadTimeout("no answer")
    ledger = real.Ledger(tmp_path / "l.db", 1)
    async with client(real.Gate(ledger, "A")) as c:
        monkeypatch.setattr(real, "real_async", refuse)
        with pytest.raises(httpx.ConnectError):
            await c.post("https://api.deepseek.com/chat/completions", json=BODY)
        assert ledger.spent() == 0
        monkeypatch.setattr(real, "real_async", lose)  # it may have been answered and billed: keep the reservation
        with pytest.raises(httpx.ReadTimeout):
            await c.post("https://api.deepseek.com/chat/completions", json=BODY)
        assert ledger.spent() > 0


def test_an_answer_with_both_totals_is_left_to_a_person():
    check = real.hours("5", "7")
    assert check("一共 5 小时") is True and check("一共 7 个小时") is False and check("合计 1.5 小时") is False
    assert check("含暂定 7 小时，不含 5 小时") is None


async def test_each_turn_records_where_its_help_came_from(tmp_path, monkeypatch):
    """Memory and lessons are told apart by what reached the model, so one isn't credited with the other's work."""
    for owner, name in ((httpx.AsyncHTTPTransport, "handle_async_request"), (httpx.HTTPTransport, "handle_request"),
                        (real.socket, "getaddrinfo")):
        monkeypatch.setattr(owner, name, getattr(owner, name))
    real.close_network()

    def model(gate, role, body):
        out = real.fake_model(gate, role, body)
        if gate.turn == "hours_week+reply" and gate.sent == 1:  # it saves what the user just said
            args = {"content": "标题里带“暂定”的会议不该算进会议时长。", "kind": "preference", "keys": ["会议", "时长"]}
            out["choices"][0]["message"] = {"role": "assistant", "content": "", "tool_calls": [
                {"id": "m1", "type": "function", "function": {"name": "memory_write", "arguments": json.dumps(args)}}]}
        return out
    gate = real.Gate(real.Ledger(tmp_path / "l.db", 1), "C1", model)
    rows = {r["id"]: r for r in await real.play("C1", True, gate, tmp_path, "hours_week,hours_next")}
    taught, later = rows["hours_week"], rows["hours_next"]
    assert [m["content"] for m in taught["memories_written"]] == ["标题里带“暂定”的会议不该算进会议时长。"]
    assert taught["learned"] and taught["context"] == [] and taught["verdicts"]
    kinds = {n["kind"]: n["text"] for n in later["context"]}
    assert "暂定" in kinds["memory"] and "暂定" in kinds["lesson"]
    assert "injected" in {e["action"] for e in later["memory_events"]}
    (tmp_path / "2").mkdir()
    gate = real.Gate(real.Ledger(tmp_path / "l2.db", 1), "C1", model)
    gate.no_memory = True
    rows = {r["id"]: r for r in await real.play("C1", True, gate, tmp_path / "2", "hours_week,hours_next")}
    assert rows["hours_week"]["memories_written"] == [] and [n["kind"] for n in rows["hours_next"]["context"]] == ["lesson"]
