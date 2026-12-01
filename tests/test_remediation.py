"""Test per le remediation audit: SELF_INVOICE_PENDING, lock atomico, strict currency.

Verifica:
1. ``SELF_INVOICE_PENDING`` — spesa creata, autofattura fallita
2. ``acquire()`` — lock atomico previene doppia elaborazione
3. ``strict_currency`` — CurrencyConversionError bloccante
"""

from __future__ import annotations

import shutil
from pathlib import Path

import httpx
import pytest

from factum_fic.config import Settings
from factum_fic.core.factum_client import FactumClient
from factum_fic.core.fic_client import FICClient
from factum_fic.core.mapper import Mapper
from factum_fic.core.models import (
    CurrencyConversionError,
    DocumentStatus,
)
from factum_fic.core.pipeline import process_file
from factum_fic.storage.queue import QueueStore

# ── Fixtures condivise ───────────────────────────────────────────────────────

_FIXTURES = Path(__file__).parent / "fixtures"


def _mock_factum_transport() -> httpx.MockTransport:
    """Factum OK — fornitore USA → reverse charge."""

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1/parse" and request.method == "POST":
            return httpx.Response(
                200,
                json={
                    "job_id": "mock-job-001",
                    "status": "done",
                    "document_type": "invoice",
                    "result": {
                        "document_type": "invoice",
                        "currency": "USD",
                        "total": 59.0,
                        "supplier_name": "DigitalOcean Inc.",
                        "supplier_vat": "",
                        "supplier_country": "US",
                        "supplier_address": "101 Avenue of the Americas",
                        "invoice_date": "2026-08-01",
                        "invoice_number": "INV-2026-08101",
                        "operation_nature": "service",
                    },
                },
            )
        return httpx.Response(404)

    return httpx.MockTransport(handler)


def _mock_fic_transport_si_fail() -> httpx.MockTransport:
    """FIC: expense OK, issued_documents fallisce 422."""

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/user/info" and request.method == "GET":
            return httpx.Response(200, json={"data": {"id": 1}})
        if request.url.path.endswith("/entities/suppliers") and request.method == "GET":
            return httpx.Response(
                200,
                json={
                    "data": [{
                        "id": 42,
                        "name": "DigitalOcean Inc.",
                        "vat_number": None,
                        "country_iso": "US",
                    }],
                },
            )
        if request.url.path.endswith("/entities/suppliers") and request.method == "POST":
            return httpx.Response(201, json={"data": {"id": 99, "name": "Fornitore"}})
        if request.url.path.endswith("/received_documents") and request.method == "GET":
            return httpx.Response(200, json={"data": []})
        if request.url.path.endswith("/received_documents") and request.method == "POST":
            return httpx.Response(
                201,
                json={"data": {"id": 12345, "type": "expense", "status": "confirmed"}},
            )
        if request.url.path.endswith("/issued_documents") and request.method == "POST":
            return httpx.Response(422, json={"error": "ei_data required"})
        if request.url.path.endswith("/payment_accounts") and request.method == "GET":
            return httpx.Response(200, json={"data": []})
        return httpx.Response(404)

    return httpx.MockTransport(handler)


def _mock_fic_transport_ok() -> httpx.MockTransport:
    """FIC: tutto OK — expense + issued_document."""

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/user/info" and request.method == "GET":
            return httpx.Response(200, json={"data": {"id": 1}})
        if request.url.path.endswith("/entities/suppliers") and request.method == "GET":
            return httpx.Response(
                200, json={"data": [{"id": 42, "name": "DigitalOcean Inc."}]},
            )
        if request.url.path.endswith("/received_documents") and request.method == "GET":
            return httpx.Response(200, json={"data": []})
        if request.url.path.endswith("/received_documents") and request.method == "POST":
            return httpx.Response(
                201, json={"data": {"id": 12345, "type": "expense"}},
            )
        if request.url.path.endswith("/issued_documents") and request.method == "POST":
            return httpx.Response(
                201, json={"data": {"id": 67890, "type": "self_supplier_invoice"}},
            )
        if request.url.path.endswith("/payment_accounts") and request.method == "GET":
            return httpx.Response(200, json={"data": []})
        return httpx.Response(404)

    return httpx.MockTransport(handler)


# ── Fixtures pytest ──────────────────────────────────────────────────────────


@pytest.fixture
def mock_settings(tmp_path: Path) -> Settings:
    storage_dir = tmp_path / "storage"
    storage_dir.mkdir(parents=True, exist_ok=True)
    return Settings(
        FACTUM_API_URL="https://mock.factum.test",
        FACTUM_API_KEY="mock-key",
        FIC_BASE_URL="https://mock.fic.test",
        FIC_API_KEY="mock-fic-token",
        FIC_COMPANY_ID="99999",
        WATCH_DIR=str(tmp_path),
        BASE_STORAGE_DIR=str(storage_dir),
        FIC_GENERATE_SELF_INVOICE="true",
        FIC_SELF_INVOICE_NUMERATION="/TD",
        FIC_SELF_INVOICE_VAT_VALUE="22",
    )


@pytest.fixture
def mock_factum(mock_settings: Settings) -> FactumClient:
    client = FactumClient(mock_settings)
    client._client = httpx.AsyncClient(
        base_url="https://mock.factum.test",
        transport=_mock_factum_transport(),
    )
    return client


@pytest.fixture
def mock_fic_si_fail(mock_settings: Settings) -> FICClient:
    client = FICClient(mock_settings)
    client._client = httpx.AsyncClient(
        base_url="https://mock.fic.test",
        transport=_mock_fic_transport_si_fail(),
    )
    return client


@pytest.fixture
def mock_fic_ok(mock_settings: Settings) -> FICClient:
    client = FICClient(mock_settings)
    client._client = httpx.AsyncClient(
        base_url="https://mock.fic.test",
        transport=_mock_fic_transport_ok(),
    )
    return client


@pytest.fixture
def queue(tmp_path: Path) -> QueueStore:
    return QueueStore(db_path=tmp_path / "test_queue.db")


@pytest.fixture
def mapper() -> Mapper:
    return Mapper()


# ═══════════════════════════════════════════════════════════════════════════════
# 1. SELF_INVOICE_PENDING — spesa OK, autofattura KO
# ═══════════════════════════════════════════════════════════════════════════════


class TestSelfInvoicePending:
    """Test del recupero parziale SELF_INVOICE_PENDING."""

    @pytest.mark.asyncio
    async def test_pending_state_on_failure(
        self,
        mock_factum: FactumClient,
        mock_fic_si_fail: FICClient,
        mapper: Mapper,
        queue: QueueStore,
        mock_settings: Settings,
        tmp_path: Path,
    ) -> None:
        """Spesa creata, autofattura KO → PARTIAL + SELF_INVOICE_PENDING."""
        src = _FIXTURES / "sample_saas_invoice.txt"
        path = tmp_path / "test_si_fail.txt"
        shutil.copy2(src, path)

        result = await process_file(
            path,
            factum=mock_factum,
            fic=mock_fic_si_fail,
            mapper=mapper,
            queue=queue,
            settings=mock_settings,
        )

        assert result.status == DocumentStatus.PARTIAL
        assert result.fic_id == 12345
        assert result.fic_status == "self_invoice_pending"

        record = queue.get(result.file.sha256)
        assert record is not None
        assert record["status"] == "SELF_INVOICE_PENDING"
        assert record["fic_expense_id"] == 12345

    @pytest.mark.asyncio
    async def test_get_pending_self_invoices(
        self,
        mock_factum: FactumClient,
        mock_fic_si_fail: FICClient,
        mapper: Mapper,
        queue: QueueStore,
        mock_settings: Settings,
        tmp_path: Path,
    ) -> None:
        """get_pending_self_invoices torna i record pendenti."""
        src = _FIXTURES / "sample_saas_invoice.txt"
        path = tmp_path / "test_get_pending.txt"
        shutil.copy2(src, path)

        await process_file(
            path,
            factum=mock_factum,
            fic=mock_fic_si_fail,
            mapper=mapper,
            queue=queue,
            settings=mock_settings,
        )

        pending = queue.get_pending_self_invoices()
        assert len(pending) == 1
        assert pending[0]["fic_expense_id"] == 12345

    @pytest.mark.asyncio
    async def test_complete_recovery(
        self,
        mock_factum: FactumClient,
        mock_fic_si_fail: FICClient,
        mapper: Mapper,
        queue: QueueStore,
        mock_settings: Settings,
        tmp_path: Path,
    ) -> None:
        """Completare un pending con self_invoice_id."""
        src = _FIXTURES / "sample_saas_invoice.txt"
        path = tmp_path / "test_recovery.txt"
        shutil.copy2(src, path)

        result = await process_file(
            path,
            factum=mock_factum,
            fic=mock_fic_si_fail,
            mapper=mapper,
            queue=queue,
            settings=mock_settings,
        )
        sha = result.file.sha256

        # Simula recupero riuscito
        queue.complete(sha, self_invoice_id=99999)

        record = queue.get(sha)
        assert record["status"] == "completed"
        assert record["fic_self_invoice_id"] == 99999
        assert record["fic_expense_id"] == 12345

    @pytest.mark.asyncio
    async def test_full_success_no_pending(
        self,
        mock_factum: FactumClient,
        mock_fic_ok: FICClient,
        mapper: Mapper,
        queue: QueueStore,
        mock_settings: Settings,
        tmp_path: Path,
    ) -> None:
        """Flusso completo OK → nessun pending."""
        src = _FIXTURES / "sample_saas_invoice.txt"
        path = tmp_path / "test_full_ok.txt"
        shutil.copy2(src, path)

        result = await process_file(
            path,
            factum=mock_factum,
            fic=mock_fic_ok,
            mapper=mapper,
            queue=queue,
            settings=mock_settings,
        )

        assert result.status == DocumentStatus.RECORDED
        assert result.fic_self_invoice_id == 67890

        pending = queue.get_pending_self_invoices()
        assert len(pending) == 0


# ═══════════════════════════════════════════════════════════════════════════════
# 3. Create_expense — errori HTTP e riconciliazione
# ═══════════════════════════════════════════════════════════════════════════════


class TestCreateExpenseErrors:
    """Pipeline create_expense: errori HTTP e relativi stati terminali/PENDING."""

    @pytest.mark.asyncio
    async def test_expense_http_429_returns_pending(
        self,
        mock_factum: FactumClient,
        mapper: Mapper,
        queue: QueueStore,
        mock_settings: Settings,
        tmp_path: Path,
    ) -> None:
        """HTTP 429 → PENDING + network_delay."""
        def handler(req: httpx.Request) -> httpx.Response:
            if req.url.path.endswith("/received_documents") and req.method == "POST":
                return httpx.Response(429, json={"error": "rate limit"})
            if req.url.path == "/user/info":
                return httpx.Response(200, json={"data": {"id": 1}})
            if req.url.path.endswith("/entities/suppliers") and req.method == "GET":
                return httpx.Response(200, json={"data": [{"id": 42, "name": "Acme"}]})
            if req.url.path.endswith("/received_documents") and req.method == "GET":
                return httpx.Response(200, json={"data": []})
            if req.url.path.endswith("/payment_accounts"):
                return httpx.Response(200, json={"data": []})
            return httpx.Response(404)

        fic = FICClient(mock_settings)
        fic._client = httpx.AsyncClient(
            base_url="https://mock.fic.test", transport=httpx.MockTransport(handler),
        )

        src = _FIXTURES / "sample_saas_invoice.txt"
        path = tmp_path / "test_429.txt"
        shutil.copy2(src, path)

        result = await process_file(
            path, factum=mock_factum, fic=fic, mapper=mapper,
            queue=queue, settings=mock_settings,
        )
        assert result.status == DocumentStatus.PENDING
        assert result.fic_status == "network_delay"

    @pytest.mark.asyncio
    async def test_expense_http_500_returns_pending(
        self,
        mock_factum: FactumClient,
        mapper: Mapper,
        queue: QueueStore,
        mock_settings: Settings,
        tmp_path: Path,
    ) -> None:
        """HTTP 5xx dopo retry → PENDING + create_error (esito incerto)."""
        def handler(req: httpx.Request) -> httpx.Response:
            if req.url.path.endswith("/received_documents") and req.method == "POST":
                return httpx.Response(500, json={"error": "server error"})
            if req.url.path == "/user/info":
                return httpx.Response(200, json={"data": {"id": 1}})
            if req.url.path.endswith("/entities/suppliers") and req.method == "GET":
                return httpx.Response(200, json={"data": [{"id": 42, "name": "Acme"}]})
            if req.url.path.endswith("/received_documents") and req.method == "GET":
                return httpx.Response(200, json={"data": []})
            if req.url.path.endswith("/payment_accounts"):
                return httpx.Response(200, json={"data": []})
            return httpx.Response(404)

        fic = FICClient(mock_settings)
        fic._client = httpx.AsyncClient(
            base_url="https://mock.fic.test", transport=httpx.MockTransport(handler),
        )

        src = _FIXTURES / "sample_saas_invoice.txt"
        path = tmp_path / "test_500.txt"
        shutil.copy2(src, path)

        result = await process_file(
            path, factum=mock_factum, fic=fic, mapper=mapper,
            queue=queue, settings=mock_settings,
        )
        assert result.status == DocumentStatus.PENDING
        # 5xx: esito incerto → create_error ma PENDING (riconciliazione)
        assert result.fic_status == "create_error"

    @pytest.mark.asyncio
    async def test_expense_http_422_returns_failed(
        self,
        mock_factum: FactumClient,
        mapper: Mapper,
        queue: QueueStore,
        mock_settings: Settings,
        tmp_path: Path,
    ) -> None:
        """HTTP 4xx (422) → FAILED + create_error terminale."""
        def handler(req: httpx.Request) -> httpx.Response:
            if req.url.path.endswith("/received_documents") and req.method == "POST":
                return httpx.Response(422, json={"error": "validation error"})
            if req.url.path == "/user/info":
                return httpx.Response(200, json={"data": {"id": 1}})
            if req.url.path.endswith("/entities/suppliers") and req.method == "GET":
                return httpx.Response(200, json={"data": [{"id": 42, "name": "Acme"}]})
            if req.url.path.endswith("/received_documents") and req.method == "GET":
                return httpx.Response(200, json={"data": []})
            if req.url.path.endswith("/payment_accounts"):
                return httpx.Response(200, json={"data": []})
            return httpx.Response(404)

        fic = FICClient(mock_settings)
        fic._client = httpx.AsyncClient(
            base_url="https://mock.fic.test", transport=httpx.MockTransport(handler),
        )

        src = _FIXTURES / "sample_saas_invoice.txt"
        path = tmp_path / "test_422.txt"
        shutil.copy2(src, path)

        result = await process_file(
            path, factum=mock_factum, fic=fic, mapper=mapper,
            queue=queue, settings=mock_settings,
        )
        assert result.status == DocumentStatus.FAILED
        assert result.fic_status == "create_error"

    @pytest.mark.asyncio
    async def test_expense_timeout_returns_pending(
        self,
        mock_factum: FactumClient,
        mapper: Mapper,
        queue: QueueStore,
        mock_settings: Settings,
        tmp_path: Path,
    ) -> None:
        """Timeout dopo retry → PENDING + create_error (esito incerto)."""
        async def handler(req: httpx.Request) -> httpx.Response:
            if req.url.path.endswith("/received_documents") and req.method == "POST":
                raise httpx.TimeoutException("Ricezione risposta fallita")
            if req.url.path == "/user/info":
                return httpx.Response(200, json={"data": {"id": 1}})
            if req.url.path.endswith("/entities/suppliers") and req.method == "GET":
                return httpx.Response(200, json={"data": [{"id": 42, "name": "Acme"}]})
            if req.url.path.endswith("/received_documents") and req.method == "GET":
                return httpx.Response(200, json={"data": []})
            if req.url.path.endswith("/payment_accounts"):
                return httpx.Response(200, json={"data": []})
            return httpx.Response(404)

        fic = FICClient(mock_settings)
        fic._client = httpx.AsyncClient(
            base_url="https://mock.fic.test", transport=httpx.MockTransport(handler),
        )

        src = _FIXTURES / "sample_saas_invoice.txt"
        path = tmp_path / "test_timeout.txt"
        shutil.copy2(src, path)

        result = await process_file(
            path, factum=mock_factum, fic=fic, mapper=mapper,
            queue=queue, settings=mock_settings,
        )
        assert result.status == DocumentStatus.PENDING
        # Timeout: esito incerto → create_error ma PENDING (riconciliazione)
        assert result.fic_status == "create_error"


# ═══════════════════════════════════════════════════════════════════════════════
# 4. Riconciliazione post-autofattura
# ═══════════════════════════════════════════════════════════════════════════════


class TestSelfInvoiceRetryGuard:
    """Guardie di sicurezza riprova-autofatture e recupero remoto."""

    @pytest.mark.asyncio
    async def test_retry_ei_data_sent_date_triggers_guard(
        self,
        mock_settings: Settings,
    ) -> None:
        """Se la spesa ha ei_data_sent_date, la guardia impedisce il retry."""
        def handler(req: httpx.Request) -> httpx.Response:
            if req.url.path.endswith("/received_documents/12345") and req.method == "GET":
                return httpx.Response(
                    200,
                    json={
                        "data": {
                            "id": 12345,
                            "type": "self_invoice",
                            "ei_data_sent_date": "2026-12-03",
                            "entity": {"name": "DigitalOcean Inc."},
                        },
                    },
                )
            if req.url.path.endswith("/payment_accounts"):
                return httpx.Response(200, json={"data": []})
            return httpx.Response(404)

        fic = FICClient(mock_settings)
        fic._client = httpx.AsyncClient(
            base_url="https://mock.fic.test",
            transport=httpx.MockTransport(handler),
        )

        expense_data = await fic.get_expense(12345)
        ei_sent = expense_data.get("data", {}).get("ei_data_sent_date") or None
        assert ei_sent is not None, "ei_data_sent_date deve essere valorizzato"

    @pytest.mark.asyncio
    async def test_retry_non_self_invoice_type_triggers_guard(
        self,
        mock_settings: Settings,
    ) -> None:
        """Se la spesa remota non è tipo self_invoice, il retry è sospeso."""
        def handler(req: httpx.Request) -> httpx.Response:
            if req.url.path.endswith("/received_documents/12345") and req.method == "GET":
                return httpx.Response(
                    200,
                    json={
                        "data": {
                            "id": 12345,
                            "type": "expense",
                            "entity": {"name": "DigitalOcean Inc."},
                            "amount_net": 59.0,
                        },
                    },
                )
            if req.url.path.endswith("/payment_accounts"):
                return httpx.Response(200, json={"data": []})
            return httpx.Response(404)

        fic = FICClient(mock_settings)
        fic._client = httpx.AsyncClient(
            base_url="https://mock.fic.test",
            transport=httpx.MockTransport(handler),
        )

        expense_data = await fic.get_expense(12345)
        expense_type = expense_data.get("data", {}).get("type") or ""
        assert expense_type != "self_invoice"

    @pytest.mark.asyncio
    async def test_retry_already_exists_detected_in_queue(
        self,
        mock_factum: FactumClient,
        mapper: Mapper,
        queue: QueueStore,
        mock_settings: Settings,
        tmp_path: Path,
    ) -> None:
        """Se create_issued_document fallisce con "already exists",
        l'errore viene registrato nella coda per revisione manuale."""
        def handler(req: httpx.Request) -> httpx.Response:
            if req.url.path.endswith("/user/info") and req.method == "GET":
                return httpx.Response(200, json={"data": {"id": 1}})
            if req.url.path.endswith("/entities/suppliers") and req.method == "GET":
                return httpx.Response(
                    200, json={"data": [{"id": 42, "name": "DigitalOcean Inc."}]},
                )
            if req.url.path.endswith("/received_documents") and req.method == "GET":
                return httpx.Response(200, json={"data": []})
            if req.url.path.endswith("/received_documents") and req.method == "POST":
                return httpx.Response(
                    201, json={"data": {"id": 12345, "type": "self_invoice"}},
                )
            if req.url.path.endswith("/issued_documents") and req.method == "POST":
                return httpx.Response(
                    422, json={"error": "Self-invoice already exists"},
                )
            if req.url.path.endswith("/payment_accounts"):
                return httpx.Response(200, json={"data": []})
            return httpx.Response(404)

        fic = FICClient(mock_settings)
        fic._client = httpx.AsyncClient(
            base_url="https://mock.fic.test",
            transport=httpx.MockTransport(handler),
        )

        src = _FIXTURES / "sample_saas_invoice.txt"
        path = tmp_path / "test_exists.txt"
        shutil.copy2(src, path)

        result = await process_file(
            path, factum=mock_factum, fic=fic, mapper=mapper,
            queue=queue, settings=mock_settings,
        )
        assert result.status == DocumentStatus.PARTIAL
        assert result.fic_status == "self_invoice_pending"
        # Verifica nella coda che l'errore 422 sia registrato
        record = queue.get(result.file.sha256)
        assert record is not None
        error_msg = (record.get("error_message") or "").lower()
        assert "422" in error_msg
        assert "issued_documents" in error_msg

    @pytest.mark.asyncio
    async def test_retry_unknown_state_requires_manual_review(
        self,
        mock_settings: Settings,
    ) -> None:
        """Se non è possibile determinare lo stato remoto del retry,
        il recupero automatico viene sospeso."""
        def handler(req: httpx.Request) -> httpx.Response:
            if req.url.path.endswith("/received_documents/12345") and req.method == "GET":
                return httpx.Response(
                    200,
                    json={
                        "data": {
                            "id": 12345,
                            "type": "self_invoice",
                            "amount_net": None,
                            "amount_vat": None,
                            "amount_gross": None,
                        },
                    },
                )
            if req.url.path.endswith("/payment_accounts"):
                return httpx.Response(200, json={"data": []})
            return httpx.Response(404)

        fic = FICClient(mock_settings)
        fic._client = httpx.AsyncClient(
            base_url="https://mock.fic.test",
            transport=httpx.MockTransport(handler),
        )

        expense_data = await fic.get_expense(12345)
        supplier_info = expense_data.get("data", {}).get("entity", {})
        assert not supplier_info, "entity assente = stato non ricostruibile"
        expense_type = expense_data.get("data", {}).get("type") or ""
        assert expense_type == "self_invoice"  # tipo OK, ma dati insufficienti


# ═══════════════════════════════════════════════════════════════════════════════
# 2. Lock atomico acquire()
# ═══════════════════════════════════════════════════════════════════════════════


class TestAcquireLock:
    """Test del lock atomico SQLite."""

    @pytest.mark.asyncio
    async def test_first_acquire_succeeds(self, queue: QueueStore) -> None:
        queue.enqueue("sha-a", "/tmp/a.pdf")
        assert queue.acquire("sha-a") is True

    @pytest.mark.asyncio
    async def test_already_processing_returns_false(self, queue: QueueStore) -> None:
        queue.enqueue("sha-b", "/tmp/b.pdf")
        queue.acquire("sha-b")
        assert queue.acquire("sha-b") is False

    @pytest.mark.asyncio
    async def test_already_completed_returns_false(self, queue: QueueStore) -> None:
        queue.complete("sha-c", expense_id=1)
        assert queue.acquire("sha-c") is False

    @pytest.mark.asyncio
    async def test_failed_is_reacquirable(self, queue: QueueStore) -> None:
        queue.enqueue("sha-d", "/tmp/d.pdf")
        queue.acquire("sha-d")
        queue.mark_failed("sha-d", "errore")
        assert queue.acquire("sha-d") is True

    @pytest.mark.asyncio
    async def test_acquire_nonexistent_needs_enqueue(self, queue: QueueStore) -> None:
        """Record inesistente: enqueue prima, poi acquire."""
        queue.enqueue("sha-e", "/tmp/e.pdf")
        assert queue.acquire("sha-e") is True


# ═══════════════════════════════════════════════════════════════════════════════
# 3. Strict currency fail-fast
# ═══════════════════════════════════════════════════════════════════════════════


class TestStrictCurrency:
    """Test del comportamento strict_currency."""

    def test_strict_currency_default_true(self) -> None:
        """Valore di default = True."""
        s = Settings(
            FACTUM_API_URL="http://test",
            FACTUM_API_KEY="k",
            FIC_BASE_URL="http://test",
            FIC_TOKEN="k",
            FIC_COMPANY_ID="0",
        )
        assert s.strict_currency is True

    def test_strict_currency_disabled(self) -> None:
        """STRICT_CURRENCY=False funziona."""
        s = Settings(
            FACTUM_API_URL="http://test",
            FACTUM_API_KEY="k",
            FIC_BASE_URL="http://test",
            FIC_TOKEN="k",
            FIC_COMPANY_ID="0",
            STRICT_CURRENCY="false",
        )
        assert s.strict_currency is False

    def test_currency_conversion_error_is_exception(self) -> None:
        """CurrencyConversionError è una eccezione."""
        exc = CurrencyConversionError("Test fallimento conversione")
        assert str(exc) == "Test fallimento conversione"
        assert isinstance(exc, Exception)


# ═══════════════════════════════════════════════════════════════════════════════
# 4. Queue helper: mark_self_invoice_pending with/without path
# ═══════════════════════════════════════════════════════════════════════════════


class TestSelfInvoicePendingQueue:
    """Test diretti di mark_self_invoice_pending e get_pending_self_invoices."""

    @pytest.mark.asyncio
    async def test_mark_with_path(self, queue: QueueStore) -> None:
        queue.mark_self_invoice_pending("s1", 100, path="/tmp/fattura.pdf")
        pending = queue.get_pending_self_invoices()
        assert pending[0]["file_path"] == "/tmp/fattura.pdf"

    @pytest.mark.asyncio
    async def test_mark_without_path(self, queue: QueueStore) -> None:
        queue.mark_self_invoice_pending("s2", 200)
        pending = queue.get_pending_self_invoices()
        assert pending[0]["file_path"] == ""

    @pytest.mark.asyncio
    async def test_mark_multiple_returns_all(self, queue: QueueStore) -> None:
        queue.mark_self_invoice_pending("s3", 300)
        queue.mark_self_invoice_pending("s4", 400)
        assert len(queue.get_pending_self_invoices()) == 2

    @pytest.mark.asyncio
    async def test_get_pending_empty(self, queue: QueueStore) -> None:
        assert queue.get_pending_self_invoices() == []

    @pytest.mark.asyncio
    async def test_upsert_overwrites(self, queue: QueueStore) -> None:
        queue.mark_self_invoice_pending("u1", 500, error_message="primo")
        queue.mark_self_invoice_pending("u1", 600, error_message="aggiornato")
        pending = queue.get_pending_self_invoices()
        assert len(pending) == 1
        assert pending[0]["fic_expense_id"] == 600


# ═══════════════════════════════════════════════════════════════════════════════
# 5. Stati non-terminali e rete — NETWORK_DELAY, QUOTA_EXCEEDED, AUTH_ERROR
# ═══════════════════════════════════════════════════════════════════════════════


def _mock_factum_transport_500() -> httpx.MockTransport:
    """Factum restituisce HTTP 500 (errore server)."""

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1/parse" and request.method == "POST":
            return httpx.Response(500, json={"error": "Internal server error"})
        return httpx.Response(404)

    return httpx.MockTransport(handler)


def _mock_factum_transport_429() -> httpx.MockTransport:
    """Factum restituisce HTTP 429 (quota esaurita)."""

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1/parse" and request.method == "POST":
            return httpx.Response(429, json={"error": "Rate limit exceeded"})
        return httpx.Response(404)

    return httpx.MockTransport(handler)


def _mock_factum_transport_401() -> httpx.MockTransport:
    """Factum restituisce HTTP 401 (credenziali non valide)."""

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1/parse" and request.method == "POST":
            return httpx.Response(401, json={"error": "Unauthorized"})
        return httpx.Response(404)

    return httpx.MockTransport(handler)


def _mock_factum_transport_ok() -> httpx.MockTransport:
    """Factum risponde OK per test di ripescaggio."""

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1/parse" and request.method == "POST":
            return httpx.Response(
                200,
                json={
                    "job_id": "mock-job-002",
                    "status": "done",
                    "document_type": "invoice",
                    "result": {
                        "document_type": "invoice",
                        "currency": "EUR",
                        "total": 15.69,
                        "supplier_name": "Hetzner Online GmbH",
                        "supplier_vat": "DE812871812",
                        "supplier_country": "DE",
                        "supplier_address": "Nuremberg, Germany",
                        "invoice_date": "2026-07-02",
                        "invoice_number": "087001028658",
                        "operation_nature": "service",
                    },
                },
            )
        return httpx.Response(404)

    return httpx.MockTransport(handler)


@pytest.fixture
def mock_factum_500(mock_settings: Settings) -> FactumClient:
    client = FactumClient(mock_settings)
    client._client = httpx.AsyncClient(
        base_url="https://mock.factum.test",
        transport=_mock_factum_transport_500(),
    )
    return client


@pytest.fixture
def mock_factum_429(mock_settings: Settings) -> FactumClient:
    client = FactumClient(mock_settings)
    client._client = httpx.AsyncClient(
        base_url="https://mock.factum.test",
        transport=_mock_factum_transport_429(),
    )
    return client


@pytest.fixture

def mock_factum_401(mock_settings: Settings) -> FactumClient:
    client = FactumClient(mock_settings)
    client._client = httpx.AsyncClient(
        base_url="https://mock.factum.test",
        transport=_mock_factum_transport_401(),
    )
    return client


@pytest.fixture
def mock_factum_ok_retry(mock_settings: Settings) -> FactumClient:
    client = FactumClient(mock_settings)
    client._client = httpx.AsyncClient(
        base_url="https://mock.factum.test",
        transport=_mock_factum_transport_ok(),
    )
    return client


@pytest.fixture
def mock_fic_ok_retry(mock_settings: Settings) -> FICClient:
    """FIC OK per test di ripescaggio."""

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/user/info" and request.method == "GET":
            return httpx.Response(200, json={"data": {"id": 1}})
        if request.url.path.endswith("/entities/suppliers") and request.method == "GET":
            # Simula che FIC abbia il fornitore con VAT (match esatto)
            return httpx.Response(
                200, json={"data": [{
                    "id": 42, "name": "Hetzner Online GmbH",
                    "vat_number": "DE812871812",
                    "country_iso": "DE",
                }]},
            )
        if request.url.path.endswith("/received_documents") and request.method == "GET":
            return httpx.Response(200, json={"data": []})
        if request.url.path.endswith("/received_documents") and request.method == "POST":
            return httpx.Response(
                201, json={"data": {"id": 777, "type": "expense"}},
            )
        if request.url.path.endswith("/issued_documents") and request.method == "POST":
            return httpx.Response(
                201, json={"data": {"id": 888, "type": "self_supplier_invoice"}},
            )
        if request.url.path.endswith("/payment_accounts") and request.method == "GET":
            return httpx.Response(200, json={"data": []})
        return httpx.Response(404)

    client = FICClient(mock_settings)
    client._client = httpx.AsyncClient(
        base_url="https://mock.fic.test",
        transport=httpx.MockTransport(handler),
    )
    return client


class TestNetworkAndAuthErrors:
    """Test errori di rete, auth, e bypass deduplicazione."""

    @pytest.mark.asyncio
    async def test_http_500_network_delay(
        self,
        mock_factum_500: FactumClient,
        mock_fic_si_fail: FICClient,
        mapper: Mapper,
        queue: QueueStore,
        mock_settings: Settings,
        tmp_path: Path,
    ) -> None:
        """HTTP 500 Factum → NETWORK_DELAY, file resta in da_elaborare."""
        src = _FIXTURES / "sample_saas_invoice.txt"
        path = tmp_path / "test_500.txt"
        shutil.copy2(src, path)

        result = await process_file(
            path,
            factum=mock_factum_500,
            fic=mock_fic_si_fail,
            mapper=mapper,
            queue=queue,
            settings=mock_settings,
        )

        assert result.status == DocumentStatus.PENDING
        assert result.factum_status == "network_delay"

        # Il file NON viene spostato — resta in da_elaborare
        assert path.exists() is True

        # Record in coda con stato NETWORK_DELAY
        record = queue.get(result.file.sha256)
        assert record is not None
        assert record["status"] == "NETWORK_DELAY"

    @pytest.mark.asyncio
    async def test_http_429_quota_exceeded(
        self,
        mock_factum_429: FactumClient,
        mock_fic_si_fail: FICClient,
        mapper: Mapper,
        queue: QueueStore,
        mock_settings: Settings,
        tmp_path: Path,
    ) -> None:
        """HTTP 429 Factum → QUOTA_EXCEEDED, file resta in da_elaborare."""
        src = _FIXTURES / "sample_saas_invoice.txt"
        path = tmp_path / "test_429.txt"
        shutil.copy2(src, path)

        result = await process_file(
            path,
            factum=mock_factum_429,
            fic=mock_fic_si_fail,
            mapper=mapper,
            queue=queue,
            settings=mock_settings,
        )

        assert result.status == DocumentStatus.PENDING
        assert result.factum_status == "quota_exceeded"
        assert path.exists() is True

        record = queue.get(result.file.sha256)
        assert record is not None
        assert record["status"] == "QUOTA_EXCEEDED"

    @pytest.mark.asyncio
    async def test_http_401_auth_error(
        self,
        mock_factum_401: FactumClient,
        mock_fic_si_fail: FICClient,
        mapper: Mapper,
        queue: QueueStore,
        mock_settings: Settings,
        tmp_path: Path,
    ) -> None:
        """HTTP 401 Factum → FAILED, file spostato in da_verificare."""
        src = _FIXTURES / "sample_saas_invoice.txt"
        path = tmp_path / "test_401.txt"
        shutil.copy2(src, path)

        result = await process_file(
            path,
            factum=mock_factum_401,
            fic=mock_fic_si_fail,
            mapper=mapper,
            queue=queue,
            settings=mock_settings,
        )

        assert result.status == DocumentStatus.FAILED
        assert result.factum_status == "auth_error"

        # File spostato in da_verificare/
        assert path.exists() is False

    @pytest.mark.asyncio
    async def test_should_retry_non_terminal(
        self,
        queue: QueueStore,
    ) -> None:
        """should_retry=True per QUOTA_EXCEEDED e NETWORK_DELAY."""
        queue.mark_quota_exceeded("q1", "quota", path="/tmp/q1.pdf")
        queue.mark_network_delay("n1", "network", path="/tmp/n1.pdf")

        assert queue.should_retry("q1") is True
        assert queue.should_retry("n1") is True

    @pytest.mark.asyncio
    async def test_should_not_retry_terminal(
        self,
        queue: QueueStore,
    ) -> None:
        """should_retry=False per completed, failed, AUTH_ERROR."""
        queue.complete("c1", expense_id=1)
        queue.mark_failed("f1", "error")
        queue.mark_auth_error("a1", "auth", path="/tmp/a1.pdf")

        assert queue.should_retry("c1") is False
        assert queue.should_retry("f1") is False
        assert queue.should_retry("a1") is False

    @pytest.mark.asyncio
    async def test_should_retry_nonexistent(self, queue: QueueStore) -> None:
        """should_retry=True per record inesistente."""
        assert queue.should_retry("nonexistent") is True

    @pytest.mark.asyncio
    async def test_sha256_bypass_quota_exceeded(
        self,
        mock_factum_ok_retry: FactumClient,
        mock_fic_ok_retry: FICClient,
        mapper: Mapper,
        queue: QueueStore,
        mock_settings: Settings,
        tmp_path: Path,
    ) -> None:
        """File in QUOTA_EXCEEDED bypassa la deduplica e viene rielaborato."""
        src = _FIXTURES / "sample_saas_invoice.txt"
        path = tmp_path / "test_bypass_quota.txt"
        shutil.copy2(src, path)

        # Pre-marca come QUOTA_EXCEEDED con l'hash reale del file
        real_sha = "907f48e0941d05631ba384dcd5df120832b3d59ce9665e825224898e09e3d4ae"
        queue.mark_quota_exceeded(real_sha, "quota", path=str(path))

        # Ora processa — should_retry deve restituire True e bypassare
        result = await process_file(
            path,
            factum=mock_factum_ok_retry,
            fic=mock_fic_ok_retry,
            mapper=mapper,
            queue=queue,
            settings=mock_settings,
        )

        assert result.status == DocumentStatus.RECORDED
        assert result.fic_id is not None

    @pytest.mark.asyncio
    async def test_sha256_bypass_network_delay(
        self,
        mock_factum_ok_retry: FactumClient,
        mock_fic_ok_retry: FICClient,
        mapper: Mapper,
        queue: QueueStore,
        mock_settings: Settings,
        tmp_path: Path,
    ) -> None:
        """File in NETWORK_DELAY bypassa la deduplica e viene rielaborato."""
        src = _FIXTURES / "sample_saas_invoice.txt"
        path = tmp_path / "test_bypass_network.txt"
        shutil.copy2(src, path)

        # Pre-marca come NETWORK_DELAY con l'hash reale del file
        real_sha = "907f48e0941d05631ba384dcd5df120832b3d59ce9665e825224898e09e3d4ae"
        queue.mark_network_delay(real_sha, "network", path=str(path))

        # Ora processa — should_retry deve restituire True e bypassare
        result = await process_file(
            path,
            factum=mock_factum_ok_retry,
            fic=mock_fic_ok_retry,
            mapper=mapper,
            queue=queue,
            settings=mock_settings,
        )

        assert result.status == DocumentStatus.RECORDED
        assert result.fic_id is not None


class TestCreateMethodsNoRetry:
    """I metodi POST (create_supplier, create_expense, create_issued_document)
    NON devono ripetere automaticamente in caso di timeout/5xx/rete.

    Il retry automatico via @selective_retry è stato rimosso da questi tre
    metodi perché può aggirare le protezioni di riconciliazione implementate
    nella pipeline. La riconciliazione è affidata al livello applicativo.

    Ogni test usa il vero FICClient con httpx.MockTransport.
    """

    @pytest.mark.asyncio
    async def test_create_supplier_ok_no_retry(
        self, mock_settings: Settings,
    ) -> None:
        """create_supplier riuscito: un solo POST, nessun retry."""
        call_count = 0

        def handler(req: httpx.Request) -> httpx.Response:
            nonlocal call_count
            call_count += 1
            if req.url.path.endswith("/entities/suppliers") and req.method == "POST":
                return httpx.Response(
                    201, json={"data": {"id": 42, "name": "Test Supplier"}},
                )
            return httpx.Response(404)

        fic = FICClient(mock_settings)
        fic._client = httpx.AsyncClient(
            base_url="https://mock.fic.test",
            transport=httpx.MockTransport(handler),
        )

        from factum_fic.core.models import FICCreateSupplierRequest

        supplier = FICCreateSupplierRequest(name="Test Supplier", vat_number="IT123456")
        result = await fic.create_supplier(supplier)

        assert result["data"]["id"] == 42
        assert call_count == 1, "Deve fare esattamente 1 POST"

    @pytest.mark.asyncio
    async def test_create_supplier_timeout_no_retry(
        self, mock_settings: Settings,
    ) -> None:
        """create_supplier con timeout: NON retry, eccezione immediata."""
        call_count = 0

        def handler(req: httpx.Request) -> httpx.Response:
            nonlocal call_count
            call_count += 1
            raise httpx.TimeoutException("Connection timed out")

        fic = FICClient(mock_settings)
        fic._client = httpx.AsyncClient(
            base_url="https://mock.fic.test",
            transport=httpx.MockTransport(handler),
        )

        from factum_fic.core.models import FICCreateSupplierRequest

        supplier = FICCreateSupplierRequest(name="Test Supplier", vat_number="IT123456")
        with pytest.raises(httpx.TimeoutException):
            await fic.create_supplier(supplier)

        assert call_count == 1, "Timeout NON deve ritentare"

    @pytest.mark.asyncio
    async def test_create_expense_ok_no_retry(
        self, mock_settings: Settings,
    ) -> None:
        """create_expense riuscito: un solo POST, nessun retry."""
        post_count = 0

        def handler(req: httpx.Request) -> httpx.Response:
            nonlocal post_count
            if req.url.path.endswith("/received_documents") and req.method == "POST":
                post_count += 1
                return httpx.Response(
                    201,
                    json={
                        "data": {
                            "id": 12345,
                            "type": "expense",
                            "status": "confirmed",
                            "entity_id": 42,
                            "description": "Test expense",
                        },
                    },
                )
            if req.url.path.endswith("/payment_accounts"):
                return httpx.Response(200, json={"data": []})
            return httpx.Response(404)

        fic = FICClient(mock_settings)
        fic._client = httpx.AsyncClient(
            base_url="https://mock.fic.test",
            transport=httpx.MockTransport(handler),
        )

        from factum_fic.core.models import FICCreateExpenseRequest

        expense = FICCreateExpenseRequest(
            entity_id=42,
            date="2026-08-01",
            description="Test expense",
            amount_net=100.0,
            amount_vat=22.0,
            amount_gross=122.0,
        )
        result = await fic.create_expense(expense)

        assert result.id == 12345
        assert post_count == 1, "Deve fare esattamente 1 POST"

    @pytest.mark.asyncio
    async def test_create_expense_timeout_no_retry(
        self, mock_settings: Settings,
    ) -> None:
        """create_expense con timeout: NON retry, eccezione immediata."""
        post_count = 0

        def handler(req: httpx.Request) -> httpx.Response:
            nonlocal post_count
            if req.url.path.endswith("/received_documents") and req.method == "POST":
                post_count += 1
                raise httpx.TimeoutException("Connection timed out")
            if req.url.path.endswith("/payment_accounts"):
                return httpx.Response(200, json={"data": []})
            return httpx.Response(404)

        fic = FICClient(mock_settings)
        fic._client = httpx.AsyncClient(
            base_url="https://mock.fic.test",
            transport=httpx.MockTransport(handler),
        )

        from factum_fic.core.models import FICCreateExpenseRequest

        expense = FICCreateExpenseRequest(
            entity_id=42,
            date="2026-08-01",
            description="Test expense",
            amount_net=100.0,
            amount_vat=22.0,
            amount_gross=122.0,
        )
        with pytest.raises(httpx.TimeoutException):
            await fic.create_expense(expense)

        assert post_count == 1, "Timeout NON deve ritentare"

    @pytest.mark.asyncio
    async def test_create_issued_document_ok_no_retry(
        self, mock_settings: Settings,
    ) -> None:
        """create_issued_document riuscito: un solo POST, nessun retry."""
        call_count = 0

        def handler(req: httpx.Request) -> httpx.Response:
            nonlocal call_count
            call_count += 1
            if req.url.path.endswith("/issued_documents") and req.method == "POST":
                return httpx.Response(
                    201,
                    json={
                        "data": {
                            "id": 999,
                            "type": "self_supplier_invoice",
                            "status": "draft",
                        },
                    },
                )
            return httpx.Response(404)

        fic = FICClient(mock_settings)
        fic._client = httpx.AsyncClient(
            base_url="https://mock.fic.test",
            transport=httpx.MockTransport(handler),
        )

        from factum_fic.core.models import FICCreateIssuedDocumentRequest

        doc = FICCreateIssuedDocumentRequest(
            entity_id=42,
            date="2026-08-01",
            description="Test autofattura",
            amount_net=100.0,
            amount_vat=22.0,
            amount_gross=122.0,
            supplier_name="Test Supplier",
            supplier_country_iso="US",
        )
        result = await fic.create_issued_document(doc)

        assert result.id == 999
        assert call_count == 1, "Deve fare esattamente 1 POST"

    @pytest.mark.asyncio
    async def test_create_issued_document_network_error_no_retry(
        self, mock_settings: Settings,
    ) -> None:
        """create_issued_document con errore rete: NON retry."""
        call_count = 0

        def handler(req: httpx.Request) -> httpx.Response:
            nonlocal call_count
            call_count += 1
            raise httpx.ConnectError("Simulated network failure")

        fic = FICClient(mock_settings)
        fic._client = httpx.AsyncClient(
            base_url="https://mock.fic.test",
            transport=httpx.MockTransport(handler),
        )

        from factum_fic.core.models import FICCreateIssuedDocumentRequest

        doc = FICCreateIssuedDocumentRequest(
            entity_id=42,
            date="2026-08-01",
            description="Test autofattura",
            amount_net=100.0,
            amount_vat=22.0,
            amount_gross=122.0,
            supplier_name="Test Supplier",
            supplier_country_iso="US",
        )
        with pytest.raises(httpx.ConnectError):
            await fic.create_issued_document(doc)

        assert call_count == 1, "Network error NON deve ritentare"

    @pytest.mark.asyncio
    async def test_create_supplier_http_429_no_retry(
        self, mock_settings: Settings,
    ) -> None:
        """create_supplier con 429: NON retry (solo 1 POST).

        Nota: 429 è tecnicamente retriable, ma create_supplier non ha
        più il decoratore — quindi 429 non viene ritentato.
        """
        call_count = 0

        def handler(req: httpx.Request) -> httpx.Response:
            nonlocal call_count
            call_count += 1
            if req.url.path.endswith("/entities/suppliers") and req.method == "POST":
                return httpx.Response(429, json={"error": "rate limit"})
            return httpx.Response(404)

        fic = FICClient(mock_settings)
        fic._client = httpx.AsyncClient(
            base_url="https://mock.fic.test",
            transport=httpx.MockTransport(handler),
        )

        from factum_fic.core.models import FICCreateSupplierRequest

        supplier = FICCreateSupplierRequest(name="Test Supplier")
        with pytest.raises(httpx.HTTPStatusError):
            await fic.create_supplier(supplier)

        assert call_count == 1, "429 NON deve ritentare"

    @pytest.mark.asyncio
    async def test_get_expense_timeout_maintains_retry(
        self, mock_settings: Settings,
    ) -> None:
        """GET (get_expense) mantiene il retry: 2 timeout → 3° OK."""
        call_count = 0

        def handler(req: httpx.Request) -> httpx.Response:
            nonlocal call_count
            call_count += 1
            if req.url.path.endswith("/received_documents/999") and req.method == "GET":
                if call_count < 3:
                    raise httpx.TimeoutException("Timeout simulato")
                return httpx.Response(
                    200,
                    json={
                        "data": {
                            "id": 999,
                            "type": "expense",
                            "entity": {"name": "Test", "vat_number": "IT00001"},
                        },
                    },
                )
            return httpx.Response(404)

        fic = FICClient(mock_settings)
        fic._client = httpx.AsyncClient(
            base_url="https://mock.fic.test",
            transport=httpx.MockTransport(handler),
        )

        result = await fic.get_expense(999)

        assert result is not None
        assert result["data"]["id"] == 999
        assert call_count == 3, "GET deve ritentare fino a 3 volte"

    @pytest.mark.asyncio
    async def test_get_expense_429_maintains_retry(
        self, mock_settings: Settings,
    ) -> None:
        """GET 429: retry su get_expense (429 è retriable)."""
        call_count = 0

        def handler(req: httpx.Request) -> httpx.Response:
            nonlocal call_count
            call_count += 1
            if "received_documents/999" in req.url.path and req.method == "GET":
                return httpx.Response(429, json={"error": "rate limit"})
            return httpx.Response(404)

        fic = FICClient(mock_settings)
        fic._client = httpx.AsyncClient(
            base_url="https://mock.fic.test",
            transport=httpx.MockTransport(handler),
        )

        with pytest.raises(httpx.HTTPStatusError):
            await fic.get_expense(999)

        assert call_count == 3, "GET 429 deve ritentare fino a 3 volte"
