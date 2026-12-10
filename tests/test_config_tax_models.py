from __future__ import annotations

from collections.abc import Callable
from datetime import date
from decimal import Decimal
from pathlib import Path

import pytest

from saldeo_xero_bridge.config import load_settings
from saldeo_xero_bridge.errors import ConfigError, ValidationError
from saldeo_xero_bridge.models import Contractor, Direction, Document, LineItem, XeroDocumentType
from saldeo_xero_bridge.tax import normalize_vat_rate, tax_type_for
from tests.conftest import ENV


class TestConfig:
    def test_loads_a_valid_file(self, write_config: Callable[..., Path]) -> None:
        settings = load_settings(write_config(), env=dict(ENV))
        company = settings.companies[0]
        assert settings.saldeo.username == "api-user"
        assert settings.saldeo.api_token == ENV["SALDEO_API_TOKEN"]
        assert settings.xero.status == "DRAFT"
        assert company.base_currency == "PLN"
        assert company.tax_types["purchase"]["23"] == "INPUT23"
        assert company.category_accounts == {"Fuel": "449"}

    def test_paths_are_relative_to_the_config_file(self, write_config: Callable[..., Path], tmp_path: Path) -> None:
        settings = load_settings(write_config(), env=dict(ENV))
        assert settings.sync.state_file == tmp_path / "state" / "bridge.db"

    @pytest.mark.parametrize("missing", ["SALDEO_API_TOKEN", "XERO_CLIENT_ID", "XERO_CLIENT_SECRET"])
    def test_secrets_must_come_from_the_environment(self, write_config: Callable[..., Path], missing: str) -> None:
        env = {k: v for k, v in ENV.items() if k != missing}
        with pytest.raises(ConfigError, match=missing):
            load_settings(write_config(), env=env)

    def test_rejects_unknown_auth_mode(self, write_config: Callable[..., Path]) -> None:
        with pytest.raises(ConfigError, match=r"xero\.auth"):
            load_settings(write_config(auth="password"), env=dict(ENV))

    def test_rejects_missing_file_and_bad_yaml(self, tmp_path: Path) -> None:
        with pytest.raises(ConfigError, match="not found"):
            load_settings(tmp_path / "nope.yaml", env=dict(ENV))
        bad = tmp_path / "bad.yaml"
        bad.write_text("saldeo: [unclosed", encoding="utf-8")
        with pytest.raises(ConfigError, match="not valid YAML"):
            load_settings(bad, env=dict(ENV))

    def test_requires_companies_and_tax_tables(self, tmp_path: Path) -> None:
        path = tmp_path / "c.yaml"
        path.write_text("saldeo: {username: u}\ncompanies: []\n", encoding="utf-8")
        with pytest.raises(ConfigError, match="at least one"):
            load_settings(path, env=dict(ENV))
        path.write_text(
            "saldeo: {username: u}\ncompanies:\n  - {name: A, saldeo_company_id: '1', xero_tenant_id: t,"
            " base_currency: PLN, accounts: {purchase: '400', sale: '200'}, tax_types: {purchase: {}}}\n",
            encoding="utf-8",
        )
        with pytest.raises(ConfigError, match=r"tax_types\.purchase"):
            load_settings(path, env=dict(ENV))

    def test_rejects_duplicate_companies(self, write_config: Callable[..., Path]) -> None:
        extra = (
            "  - name: Copy\n"
            '    saldeo_company_id: "1001"\n'
            "    xero_tenant_id: tenant-2\n"
            "    base_currency: PLN\n"
            '    accounts: {purchase: "400", sale: "200"}\n'
            '    tax_types: {purchase: {"23": A}, sale: {"23": B}}\n'
        )
        with pytest.raises(ConfigError, match="only once"):
            load_settings(write_config(extra=extra), env=dict(ENV))


class TestTax:
    @pytest.mark.parametrize(
        ("raw", "expected"),
        [
            ("23", "23"),
            ("23%", "23"),
            ("23.00", "23"),
            ("0,08", "8"),
            ("0.23", "23"),
            ("ZW", "zw"),
            ("zw.", "zw"),
            ("NP", "np"),
            ("o.o.", "oo"),
            ("reverse charge", "oo"),
            ("0", "0"),
            (" 5 % ", "5"),
        ],
    )
    def test_normalises_rates(self, raw: str, expected: str) -> None:
        assert normalize_vat_rate(raw) == expected

    def test_maps_a_configured_rate(self) -> None:
        mapping = {"purchase": {"23": "INPUT23"}, "sale": {}}
        assert tax_type_for("23%", "purchase", mapping) == "INPUT23"

    def test_never_guesses_an_unmapped_rate(self) -> None:
        with pytest.raises(ValidationError, match="no Xero tax type"):
            tax_type_for("5", "purchase", {"purchase": {"23": "INPUT23"}})


def make_document(**overrides: object) -> Document:
    values: dict[str, object] = {
        "company_id": "1001",
        "source_id": "501",
        "direction": Direction.PURCHASE,
        "number": "FV/1/2026",
        "issue_date": date(2026, 11, 14),
        "sale_date": None,
        "due_date": None,
        "currency": "PLN",
        "gross_total": Decimal("1230.00"),
        "contractor": Contractor("Dostawca", "PL5250000000"),
        "lines": (LineItem("IT", Decimal("1000.00"), Decimal("230.00"), "23"),),
    }
    values.update(overrides)
    return Document(**values)  # type: ignore[arg-type]


class TestModels:
    def test_normalises_vat_numbers(self) -> None:
        assert Contractor("A", "PL 525-000-00-00").normalized_vat_number == "5250000000"
        assert Contractor("A", "DE123456789").normalized_vat_number == "DE123456789"
        assert Contractor("A", None).normalized_vat_number is None

    @pytest.mark.parametrize(
        ("direction", "correction", "total", "expected"),
        [
            (Direction.PURCHASE, False, "100", XeroDocumentType.BILL),
            (Direction.SALE, False, "100", XeroDocumentType.SALES_INVOICE),
            (Direction.PURCHASE, True, "-100", XeroDocumentType.BILL_CREDIT_NOTE),
            (Direction.SALE, True, "-100", XeroDocumentType.SALES_CREDIT_NOTE),
            (Direction.PURCHASE, True, "50", XeroDocumentType.BILL),  # correction that raises the amount
        ],
    )
    def test_chooses_the_xero_type(
        self, direction: Direction, correction: bool, total: str, expected: XeroDocumentType
    ) -> None:
        document = make_document(direction=direction, is_correction=correction, gross_total=Decimal(total))
        assert document.xero_type is expected

    def test_tax_point_prefers_the_sale_date(self) -> None:
        assert make_document(sale_date=date(2026, 11, 2)).tax_point == date(2026, 11, 2)
        assert make_document().tax_point == date(2026, 11, 14)

    def test_fingerprint_tracks_accounting_content_only(self) -> None:
        base = make_document()
        assert base.fingerprint() == make_document(source_url="https://other").fingerprint()
        assert base.fingerprint() != make_document(gross_total=Decimal("1231.00")).fingerprint()
        assert base.key == "1001:purchase:501"


def test_the_shipped_example_config_is_valid() -> None:
    example = Path(__file__).resolve().parents[1] / "config.example.yaml"
    settings = load_settings(example, env=dict(ENV))
    company = settings.companies[0]
    assert company.tax_types["purchase"]["oo"] == "RRINPUT"
    assert company.category_accounts == {"Paliwo": "449"}


def test_the_n8n_template_is_valid_json() -> None:
    import json

    template = Path(__file__).resolve().parents[1] / "n8n" / "saldeo-xero-bridge.workflow.json"
    workflow = json.loads(template.read_text(encoding="utf-8"))
    names = {node["name"] for node in workflow["nodes"]}
    assert set(workflow["connections"]) <= names
