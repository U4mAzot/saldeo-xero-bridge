# saldeo-xero-bridge

[![CI](https://github.com/U4mAzot/saldeo-xero-bridge/actions/workflows/ci.yml/badge.svg)](https://github.com/U4mAzot/saldeo-xero-bridge/actions/workflows/ci.yml)
[![Security](https://github.com/U4mAzot/saldeo-xero-bridge/actions/workflows/security.yml/badge.svg)](https://github.com/U4mAzot/saldeo-xero-bridge/actions/workflows/security.yml)
![Python](https://img.shields.io/badge/python-3.11%20%7C%203.12%20%7C%203.13-3776AB?logo=python&logoColor=white)
![Coverage](https://img.shields.io/badge/coverage-%E2%89%A590%25-brightgreen)
[![License: MIT](https://img.shields.io/badge/license-MIT-green.svg)](LICENSE)

**[Polski](#polski) | [English](#english)**

```text
 KSeF  ──►  SaldeoSMART  ──►  saldeo-xero-bridge  ──►  Xero
(e-faktury)   (biuro rachunkowe)   VAT · kursy NBP · failover   (centrala za granicą)
```

---

## Polski

Most między **KSeF/SaldeoSMART** a **Xero** dla polskich spółek, których księgi prowadzi zagraniczna
centrala w Xero. Faktury trafiają do KSeF, biuro rachunkowe pracuje na nich w Saldeo, a narzędzie
przenosi je do Xero: **faktury kosztowe (Bills), sprzedażowe (Invoices) i korekty (Credit Notes)**,
z poprawnym VAT, kursem NBP i oryginałem PDF w załączniku.

### Co robi

- pobiera dokumenty kosztowe i sprzedażowe z Saldeo (bieżący i poprzednie miesiące),
- zamienia polskie stawki VAT (23, 8, 5, 0, zw, np, oo) na typy podatku Twojej organizacji w Xero,
- przelicza waluty **kursem średnim NBP z dnia roboczego poprzedzającego** dzień powstania obowiązku
  podatkowego (z obsługą weekendów, świąt i tabeli B), w formacie wymaganym przez Xero,
- dopasowuje kontrahentów po NIP, potem po nazwie, a gdy ich nie ma, zakłada nowych,
- korektę zmniejszającą zamienia na Credit Note, a zwiększającą na dodatkową fakturę,
- dołącza oryginalny plik z Saldeo do dokumentu w Xero,
- działa dla wielu spółek naraz (wiele organizacji Xero).

### Failover, czyli co się dzieje, gdy coś pójdzie nie tak

| Sytuacja | Zachowanie |
|---|---|
| Timeout, zerwane połączenie, HTTP 5xx | ponowienie z wykładniczym backoffem i jitterem |
| Limit zapytań (429) | czeka tyle, ile każe `Retry-After`; dzienny limit Xero odkłada na kolejny przebieg |
| Saldeo/Xero/NBP leży | circuit breaker kończy przebieg, a nieobsłużone dokumenty czekają na następny |
| Jedna faktura z błędem | trafia do kolejki „needs attention”, reszta idzie dalej |
| Sumy się nie zgadzają, nieznana stawka VAT | **niczego nie zgaduje**, dokument czeka na człowieka |
| Księgowa poprawi dokument w Saldeo | zostaje wykryty po odcisku treści i wysłany automatycznie |
| Awaria w trakcie zapisu | przed utworzeniem szuka dokumentu w Xero + nagłówek `Idempotency-Key`, więc nie powstanie duplikat |
| Dokument zmieniony po wysłaniu do Xero | oznaczony do przejrzenia, a nie zdublowany |
| Dwa przebiegi naraz (cron) | blokada pliku na poziomie systemu, którą system zwalnia nawet po awarii procesu |
| Wygasły token Xero | automatyczne odświeżenie; nowy refresh token jest zapisywany atomowo **przed** użyciem |
| Brak kursu NBP | dokument czeka albo (opcjonalnie) Xero używa swojego kursu |
| Nie udało się wgrać PDF-a | faktura zostaje, a załącznik jest dosyłany przy kolejnym przebiegu |
| Nie działa webhook z powiadomieniem | błąd jest logowany, ale nie psuje przebiegu |

Stan synchronizacji jest trzymany w SQLite (tryb WAL), a każdy dokument jest zapisywany osobno.

### Szybki start

```bash
pip install git+https://github.com/U4mAzot/saldeo-xero-bridge.git
cp config.example.yaml config.yaml     # uzupełnij spółki, konta i typy VAT
export SALDEO_API_TOKEN=... XERO_CLIENT_ID=... XERO_CLIENT_SECRET=...

saldeo-xero-bridge auth                # pokaże tenant id organizacji Xero
saldeo-xero-bridge check               # sprawdzi połączenia, typy VAT, konta i waluty w Xero
saldeo-xero-bridge sync --dry-run      # pokaże, co zostałoby wysłane, niczego nie zmieniając
saldeo-xero-bridge sync                # właściwa synchronizacja
saldeo-xero-bridge status              # co czeka na człowieka
saldeo-xero-bridge retry --all         # ponów zaparkowane dokumenty po poprawce konfiguracji
```

Domyślnie dokumenty trafiają do Xero jako **DRAFT**, żeby księgowa zatwierdzała je w Xero.

### Docker i harmonogram

```bash
cp .env.example .env && cp config.example.yaml config.yaml
docker compose run --rm bridge check
docker compose run --rm bridge sync
```

Kontener działa jako użytkownik bez uprawnień roota, z systemem plików tylko do odczytu i bez
dodatkowych uprawnień jądra. Uruchamiaj go z crona, z Kubernetes CronJob albo z
**n8n**: gotowy szablon jest w [`n8n/`](n8n/saldeo-xero-bridge.workflow.json) i wysyła maila do
księgowości, gdy coś wymaga uwagi.

Kody wyjścia: `0` wszystko OK, `1` część dokumentów czeka na człowieka, `2` przebieg przerwany
(awaria usługi lub odrzucone dane logowania), `3` błąd konfiguracji albo trwa inny przebieg.

### Uwagi

- Nazwy pól XML Saldeo pochodzą ze specyfikacji API SaldeoSMART w wersji zaimplementowanej przez
  otwarty klient [saldeosmart-mcp](https://github.com/piotrlinski/saldeosmart-mcp). Przed
  produkcją uruchom `sync --dry-run` na swoim koncie.
- Narzędzie nie zastępuje księgowego: domyślny status DRAFT zostawia ostatnie słowo człowiekowi.

---

## English

A bridge between **Poland's KSeF e-invoicing / SaldeoSMART** and **Xero**, for Polish subsidiaries whose
books are kept in Xero by a foreign parent company. Invoices arrive through KSeF, the accounting office
works on them in Saldeo, and this tool moves them to Xero as **bills, sales invoices and credit notes**,
with correct Polish VAT, official NBP exchange rates and the original PDF attached.

### Highlights

- Polish VAT rates (23/8/5/0/zw/np/oo) mapped to your Xero organisation's tax types, with no guessing:
  an unmapped rate parks the document for review.
- NBP table A/B rate from the last business day before the tax point, converted to Xero's
  `CurrencyRate` convention (document units per 1 unit of base currency).
- Contacts matched by VAT number, then by name, and created when missing.
- Lowering corrections become credit notes; raising corrections become additional bills/invoices.
- Multiple companies / Xero organisations in one configuration.
- **Failover everywhere it matters:** retries with backoff and `Retry-After`, rate limiting below the
  documented limits, circuit breakers, a crash-safe run lock, per-document state in SQLite, a
  dead-letter queue retried by later runs, duplicate protection (lookup + `Idempotency-Key`),
  atomic OAuth refresh-token rotation and non-fatal attachment and notification failures.
- Dry-run mode, a JSON run report, webhook notifications (Slack, Teams, n8n) and clear exit codes.

### Quality and security

Every push runs:

- **CI:** Ruff, strict mypy, 180+ pytest tests on Python 3.11 to 3.13 with a coverage gate,
  a published test report, and a Docker build smoke test that also checks the image never runs as root;
- **Security:** CodeQL (security-extended) and Bandit SAST, `pip-audit` dependency audit,
  gitleaks secret scanning of the full history, a Trivy container scan with results in the Security tab,
  and a dedicated security test suite (XXE and entity-expansion attacks, secret redaction in logs,
  TLS verification, injection in Xero `where` filters and attachment names, token file permissions).
  The security workflow also runs weekly, to catch new CVEs in unchanged code.

```bash
pip install -e ".[dev]"
ruff check src tests && mypy && pytest --cov
```

### Configuration

See [`config.example.yaml`](config.example.yaml). Secrets come only from environment variables
(`SALDEO_API_TOKEN`, `XERO_CLIENT_ID`, `XERO_CLIENT_SECRET`, `BRIDGE_WEBHOOK_URL`), so the configuration
file can be versioned safely.

## License

[MIT](LICENSE)
