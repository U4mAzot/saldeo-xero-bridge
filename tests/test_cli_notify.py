from __future__ import annotations

import json
from collections.abc import Callable
from pathlib import Path
from typing import Any

import httpx
import pytest

from saldeo_xero_bridge import cli
from saldeo_xero_bridge.config import NotifySettings, Settings
from saldeo_xero_bridge.models import Direction
from saldeo_xero_bridge.notify import build_message, send_notification, should_notify
from saldeo_xero_bridge.resilience import RunLock
from saldeo_xero_bridge.state import StateStore
from saldeo_xero_bridge.sync import Entry, Outcome, RunReport
from tests.conftest import ENV, document_xml
from tests.test_sync import DEC, FakeFx, FakeSaldeo, FakeXero


class _Closable:
    def __init__(self, inner: Any) -> None:
        self._inner = inner

    def __getattr__(self, name: str) -> Any:
        return getattr(self._inner, name)

    def close(self) -> None:
        pass


@pytest.fixture
def cli_env(monkeypatch: pytest.MonkeyPatch, write_config: Callable[..., Path]) -> dict[str, Any]:
    for key, value in ENV.items():
        monkeypatch.setenv(key, value)
    saldeo, xero = FakeSaldeo(), FakeXero()
    saldeo.add(DEC, Direction.PURCHASE, "1", document_xml("1"))
    monkeypatch.setattr(
        cli, "_clients", lambda settings: (_Closable(saldeo), _Closable(FakeFx()), None, _Closable(xero))
    )
    monkeypatch.setattr(cli, "SyncRunner", _runner_with_fixed_date())
    return {"config": write_config(), "saldeo": saldeo, "xero": xero}


def _runner_with_fixed_date() -> Any:
    from datetime import date

    from saldeo_xero_bridge.sync import SyncRunner

    class FixedRunner(SyncRunner):
        def __init__(self, *args: Any) -> None:
            super().__init__(*args, today=lambda: date(2026, 12, 10))

    return FixedRunner


class TestCli:
    def test_sync_and_status(self, cli_env: dict[str, Any], tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
        report_file = tmp_path / "report.json"
        code = cli.main(["-c", str(cli_env["config"]), "sync", "--report", str(report_file)])
        assert code == 0
        assert "created: 1" in capsys.readouterr().out
        assert json.loads(report_file.read_text())["entries"][0]["outcome"] == "created"
        assert cli.main(["-c", str(cli_env["config"]), "status"]) == 0
        assert "synced: 1" in capsys.readouterr().out

    def test_dry_run_lists_planned_documents(self, cli_env: dict[str, Any], capsys: pytest.CaptureFixture[str]) -> None:
        assert cli.main(["-c", str(cli_env["config"]), "sync", "--dry-run"]) == 0
        out = capsys.readouterr().out
        assert "Dry run" in out
        assert "planned" in out
        assert cli_env["xero"].created == []

    def test_attention_exit_code_and_retry(self, cli_env: dict[str, Any], capsys: pytest.CaptureFixture[str]) -> None:
        cli_env["saldeo"].xml["1"] = document_xml("1", total="1.00")
        assert cli.main(["-c", str(cli_env["config"]), "sync"]) == 1
        assert cli.main(["-c", str(cli_env["config"]), "status"]) == 1
        assert "needs_attention" in capsys.readouterr().out
        assert cli.main(["-c", str(cli_env["config"]), "retry", "--all"]) == 0
        assert "1 document(s) will be retried" in capsys.readouterr().out
        assert cli.main(["-c", str(cli_env["config"]), "retry"]) == 0

    def test_refuses_to_run_twice_at_the_same_time(self, cli_env: dict[str, Any]) -> None:
        lock_file = Path(cli_env["config"]).parent / "state" / "bridge.lock"
        with RunLock(lock_file):
            assert cli.main(["-c", str(cli_env["config"]), "sync"]) == 3

    def test_configuration_errors_exit_with_3(self, tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
        assert cli.main(["-c", str(tmp_path / "missing.yaml"), "status"]) == 3
        assert "Configuration error" in capsys.readouterr().err


def _report(*outcomes: Outcome, aborted: str | None = None) -> RunReport:
    report = RunReport(aborted=aborted)
    for i, outcome in enumerate(outcomes):
        report.add(Entry("Contoso", f"k{i}", f"FV/{i}", outcome, "details"))
    return report


class TestNotify:
    def test_when_to_notify(self) -> None:
        url = "https://hooks.example/secret-token"
        ok, bad = _report(Outcome.CREATED), _report(Outcome.FAILED)
        assert not should_notify(NotifySettings(None, "always"), bad)
        assert not should_notify(NotifySettings(url, "failures"), ok)
        assert should_notify(NotifySettings(url, "failures"), bad)
        assert should_notify(NotifySettings(url, "failures"), _report(aborted="Xero down"))
        assert should_notify(NotifySettings(url, "always"), ok)
        assert not should_notify(NotifySettings(url, "never"), bad)

    def test_message_lists_problems(self) -> None:
        message = build_message(_report(Outcome.CREATED, Outcome.NEEDS_ATTENTION))
        assert "FV/1: needs_attention" in str(message["text"])
        assert message["exit_code"] == 1

    def test_sends_json(self) -> None:
        received: list[httpx.Request] = []
        client = httpx.Client(transport=httpx.MockTransport(lambda r: received.append(r) or httpx.Response(200)))
        assert send_notification(NotifySettings("https://hooks.example/x", "failures"), _report(Outcome.FAILED), client)
        assert "text" in json.loads(received[0].content)

    def test_a_failing_webhook_never_breaks_the_run(self) -> None:
        client = httpx.Client(transport=httpx.MockTransport(lambda r: httpx.Response(500)))
        assert not send_notification(NotifySettings("https://hooks.example/x", "always"), _report(), client)


def test_state_store_works_with_cli_paths(settings: Settings) -> None:
    store = StateStore(settings.sync.state_file)
    store.close()
    assert settings.sync.state_file.exists()


class _CheckXero:
    def __init__(self, tax: set[str], accounts: set[str], currencies: set[str]) -> None:
        self._tax, self._accounts, self._currencies = tax, accounts, currencies

    def tax_types(self, tenant_id: str) -> set[str]:
        return self._tax

    def account_codes(self, tenant_id: str) -> set[str]:
        return self._accounts

    def currencies(self, tenant_id: str) -> set[str]:
        return self._currencies

    def close(self) -> None:
        pass


class _CheckFx:
    def rate_before(self, currency: str, day: object) -> None:
        return None

    def close(self) -> None:
        pass


ALL_TAX = {
    "INPUT23",
    "INPUT8",
    "ZERORATEDINPUT",
    "EXEMPTEXPENSES",
    "NONE",
    "OUTPUT23",
    "OUTPUT8",
    "ZERORATEDOUTPUT",
    "EXEMPTOUTPUT",
}


class TestCheckCommand:
    def _run(self, monkeypatch: pytest.MonkeyPatch, write_config: Callable[..., Path], xero: _CheckXero) -> int:
        for key, value in ENV.items():
            monkeypatch.setenv(key, value)
        monkeypatch.setattr(cli, "_clients", lambda s: (_Closable(FakeSaldeo()), _CheckFx(), None, xero))
        return cli.main(["-c", str(write_config()), "check"])

    def test_passes_when_xero_matches_the_config(
        self, monkeypatch: pytest.MonkeyPatch, write_config: Callable[..., Path], capsys: pytest.CaptureFixture[str]
    ) -> None:
        assert self._run(monkeypatch, write_config, _CheckXero(ALL_TAX, {"400", "200", "449"}, {"PLN"})) == 0
        assert "Everything looks good" in capsys.readouterr().out

    def test_reports_every_mismatch(
        self, monkeypatch: pytest.MonkeyPatch, write_config: Callable[..., Path], capsys: pytest.CaptureFixture[str]
    ) -> None:
        assert self._run(monkeypatch, write_config, _CheckXero({"INPUT23"}, {"400"}, {"EUR"})) == 1
        out = capsys.readouterr().out
        assert "tax type 'OUTPUT23'" in out
        assert "account '200' does not exist" in out
        assert "base currency PLN not enabled" in out


class TestAuthCommand:
    def test_lists_organisations_for_a_custom_connection(
        self, monkeypatch: pytest.MonkeyPatch, write_config: Callable[..., Path], capsys: pytest.CaptureFixture[str]
    ) -> None:
        for key, value in ENV.items():
            monkeypatch.setenv(key, value)
        monkeypatch.setattr(cli.TokenProvider, "connections", lambda self: [{"tenantId": "t-1", "tenantName": "Acme"}])
        assert cli.main(["-c", str(write_config()), "auth"]) == 0
        assert "t-1  Acme" in capsys.readouterr().out

    def test_refresh_token_flow_rejects_a_wrong_state(
        self, monkeypatch: pytest.MonkeyPatch, write_config: Callable[..., Path]
    ) -> None:
        for key, value in ENV.items():
            monkeypatch.setenv(key, value)
        monkeypatch.setattr("builtins.input", lambda prompt="": "http://localhost:8080/callback?code=c&state=forged")
        assert cli.main(["-c", str(write_config(auth="refresh_token")), "auth"]) == 3

    def test_refresh_token_flow_exchanges_the_code(
        self, monkeypatch: pytest.MonkeyPatch, write_config: Callable[..., Path]
    ) -> None:
        for key, value in ENV.items():
            monkeypatch.setenv(key, value)
        monkeypatch.setattr(cli.TokenProvider, "authorize_url", lambda self, uri: ("https://login", "s1"))
        exchanged: list[str] = []
        monkeypatch.setattr(cli.TokenProvider, "exchange_code", lambda self, code, uri: exchanged.append(code))
        monkeypatch.setattr(cli.TokenProvider, "connections", lambda self: [])
        monkeypatch.setattr("builtins.input", lambda prompt="": "http://localhost:8080/callback?code=abc&state=s1")
        assert cli.main(["-c", str(write_config(auth="refresh_token")), "auth"]) == 0
        assert exchanged == ["abc"]
