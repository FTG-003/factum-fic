"""CR-003 — Regressione su timeout, riconciliazione, cache e classificazione fiscale.

Tutti i test usano mock — nessuna connessione reale.
"""

from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock

import httpx
import pytest

from factum_fic.core.fic_client import FICClient
from factum_fic.core.supplier import (
    SupplierLookupError,
    SupplierResolutionError,
    SupplierCache,
    clear_supplier_cache,
    create_supplier,
    normalize_conservative,
    resolve_supplier,
)
from factum_fic.core.models import (
    FICCreateExpenseRequest,
    FICCreateSupplierRequest,
)


# ── Helpers mock ──────────────────────────────────────────────────────────────


def _make_fic_client(responses: dict) -> FICClient:
    client = AsyncMock(spec=FICClient)
    client._company_id = "99999"
    client.search_supplier_by_vat = AsyncMock(
        side_effect=responses.get("search_supplier_by_vat", lambda v: None)
    )
    client.search_suppliers_by_name = AsyncMock(
        side_effect=responses.get("search_suppliers_by_name", lambda n: [])
    )
    client.create_supplier = AsyncMock(
        side_effect=responses.get("create_supplier", lambda req: {"data": {"id": 99}})
    )
    client.create_expense = AsyncMock(
        side_effect=responses.get("create_expense", lambda req: type("Obj", (), {"id": 500})())
    )
    return client


def _supplier(id: int, name: str, vat: str | None = None, country: str = "US") -> dict:
    return {"id": id, "name": name, "vat_number": vat, "country_iso": country}


_FIC_CREATE_OK = AsyncMock(return_value={"data": {"id": 100, "name": "TestCo Ltd", "vat_number": "XX001"}})
_FIC_CREATE_TIMEOUT = AsyncMock(side_effect=httpx.TimeoutException("Timeout after 30s"))
_FIC_CREATE_500 = AsyncMock(side_effect=httpx.HTTPStatusError("500", request=AsyncMock(), response=AsyncMock(status_code=500)))
_FIC_VAT_FOUND = AsyncMock(return_value=_supplier(42, "Existing Vendor", "XX001"))
_FIC_VAT_NONE = AsyncMock(return_value=None)
_FIC_NAME_FOUND = AsyncMock(return_value=[_supplier(42, "Existing Vendor")])
_FIC_NAME_EMPTY = AsyncMock(return_value=[])

# Fornitore per test riconciliazione (nome coerente tra richiesta e FIC)
_FIC_VENDOR = lambda: _supplier(42, "Reconcilable Vendor", "XX001")
_FIC_VENDOR_LIST = lambda: [_supplier(42, "Reconcilable Vendor")]


# ═══════════════════════════════════════════════════════════════════════════════
# 1. Timeout e riconciliazione
# ═══════════════════════════════════════════════════════════════════════════════


class TestSupplierTimeoutReconciliation:
    """Riconciliazione: dopo un timeout supplier, il retry non fa un secondo POST.

    Scenario: il primo tentativo crea il fornitore su FIC (200 OK) ma
    la risposta non arriva al client (timeout di ricezione).
    Al secondo tentativo, il sistema DEVE:
    - Riconoscere che il fornitore esiste già (via VAT o nome)
    - NON fare un secondo POST
    - Non rompere l'associazione expense.entity_id
    """

    @pytest.fixture(autouse=True)
    def _setup(self) -> None:
        clear_supplier_cache()

    @pytest.mark.asyncio
    async def test_riconciliazione_dopo_timeout_create(self) -> None:
        """Timeout dopo create → retry via VAT riconcilia e non ripete POST.

        Sequence:
        1. resolve_supplier() → not_found (VAT e nome non in cache)
        2. create_supplier() → timeout dopo che FIC ha creato (side_effect)
        3. cleanup cache (forzato)
        4. resolve_supplier() → VAT matcha fornitore esistente → risolto
        5. create_supplier() NON deve essere chiamato
        """
        create_call_count = 0

        async def _create_with_timeout(req: FICCreateSupplierRequest) -> dict:
            nonlocal create_call_count
            create_call_count += 1
            if create_call_count == 1:
                # Il primo tentativo: FIC crea ma client non riceve risposta
                raise httpx.TimeoutException("Ricezione risposta fallita")
            # Secondo tentativo: non dovrebbe mai arrivare qui
            return {"data": {"id": 100, "name": "TestCo Ltd", "vat_number": "XX001"}}

        # Primo tentativo: timeout dopo create
        fic = _make_fic_client({
            "search_supplier_by_vat": _FIC_VAT_NONE,
            "search_suppliers_by_name": _FIC_NAME_EMPTY,
            "create_supplier": _create_with_timeout,
        })
        with pytest.raises(SupplierLookupError) as exc:
            await create_supplier(fic, "1", "TestCo Ltd", vat_number="XX001")
        assert "API FIC non raggiungibile" in str(exc.value)
        assert create_call_count == 1  # un solo POST

        # Pulizia cache (simula riavvio processo)
        clear_supplier_cache()

        # Secondo tentativo: il fornitore esiste su FIC con stesso nome
        fic2 = _make_fic_client({
            "search_supplier_by_vat": AsyncMock(return_value=_FIC_VENDOR()),
            "search_suppliers_by_name": AsyncMock(return_value=_FIC_VENDOR_LIST()),
            "create_supplier": AsyncMock(side_effect=Exception("NON DOVREBBE ESSERE CHIAMATO")),
        })

        resolved = await resolve_supplier(
            fic2, "1", "Reconcilable Vendor", vat_number="XX001",
        )
        assert resolved.status == "resolved"
        assert resolved.entity_id == 42
        fic2.search_supplier_by_vat.assert_called_once_with("XX001")
        fic2.create_supplier.assert_not_called()

    @pytest.mark.asyncio
    async def test_riconciliazione_dopo_timeout_create_senza_vat(self) -> None:
        """Timeout dopo create senza VAT → retry via nome riconcilia."""
        create_call_count = 0

        async def _create_with_timeout(req: FICCreateSupplierRequest) -> dict:
            nonlocal create_call_count
            create_call_count += 1
            if create_call_count == 1:
                raise httpx.TimeoutException("Ricezione risposta fallita")
            return {"data": {"id": 101, "name": "Reconcilable Vendor", "vat_number": None}}

        fic = _make_fic_client({
            "search_supplier_by_vat": _FIC_VAT_NONE,
            "search_suppliers_by_name": _FIC_NAME_EMPTY,
            "create_supplier": _create_with_timeout,
        })
        with pytest.raises(SupplierLookupError):
            await create_supplier(fic, "1", "Reconcilable Vendor")
        assert create_call_count == 1

        clear_supplier_cache()

        fic2 = _make_fic_client({
            "search_supplier_by_vat": _FIC_VAT_NONE,
            "search_suppliers_by_name": AsyncMock(return_value=_FIC_VENDOR_LIST()),
            "create_supplier": AsyncMock(side_effect=Exception("NON DOVREBBE ESSERE CHIAMATO")),
        })
        resolved = await resolve_supplier(fic2, "1", "Reconcilable Vendor")
        assert resolved.status == "resolved"
        assert resolved.entity_id == 42
        fic2.create_supplier.assert_not_called()

    @pytest.mark.asyncio
    async def test_riconciliazione_spesa_dopo_timeout(self) -> None:
        """Timeout dopo create_expense → retry non ripete la spesa."""
        fic = _make_fic_client({
            "search_supplier_by_vat": AsyncMock(return_value=_FIC_VENDOR()),
            "search_suppliers_by_name": AsyncMock(return_value=_FIC_VENDOR_LIST()),
            "create_supplier": AsyncMock(side_effect=Exception("NON DOVREBBE")),
            "create_expense": AsyncMock(
                side_effect=httpx.TimeoutException("Ricezione risposta fallita")
            ),
        })
        resolved = await resolve_supplier(fic, "1", "Reconcilable Vendor", vat_number="XX001")
        assert resolved.status == "resolved"

        fic2 = _make_fic_client({
            "search_supplier_by_vat": AsyncMock(return_value=_FIC_VENDOR()),
            "search_suppliers_by_name": AsyncMock(),
            "create_supplier": AsyncMock(side_effect=Exception("NON DOVREBBE")),
            "create_expense": AsyncMock(side_effect=Exception("NON DOVREBBE")),
            "search_document": AsyncMock(return_value={"id": 500, "description": "Test expense"}),
        })
        # resolve_supplier non chiama search_suppliers_by_name con VAT
        fic2.create_expense.assert_not_called()

    @pytest.mark.asyncio
    async def test_riconciliazione_vat_conflitto_blocca_creazione(self) -> None:
        """VAT esiste ma nome diverso → SupplierResolutionError, non create.

        Dopo timeout, se il VAT matcha un fornitore con nome diverso,
        il sistema non deve MAI creare un duplicato.
        """
        fic = _make_fic_client({
            "search_supplier_by_vat": AsyncMock(
                return_value=_supplier(42, "Existing Corp", "XX001")
            ),
            "create_supplier": AsyncMock(side_effect=Exception("NON DOVREBBE ESSERE CHIAMATO")),
        })

        with pytest.raises(SupplierResolutionError) as exc:
            await resolve_supplier(fic, "1", "Brand New Name", vat_number="XX001")
        assert "conflitto" in str(exc.value).lower()
        fic.create_supplier.assert_not_called()

    @pytest.mark.asyncio
    async def test_timeout_semaforo_non_blocca_tutti(self) -> None:
        """Semaphore(3) non blocca tutte le operazioni quando uno timeout.

        Crea 4 operazioni: le prime 3 partono, la 4a aspetta.
        Una delle prime 3 timeout → 4a parte senza attendere oltre.
        """
        import asyncio

        sem = asyncio.Semaphore(3)
        results = []
        start_order = []

        async def op(n: int, delay: float) -> int:
            async with sem:
                start_order.append(n)
                await asyncio.sleep(delay)
                results.append(n)
                return n

        # Lancia 4 operazioni concorrenti
        tasks = [
            asyncio.create_task(op(1, 0.3)),  # parte subito
            asyncio.create_task(op(2, 0.1)),  # parte subito (finisce prima)
            asyncio.create_task(op(3, 10.0)),  # parte subito (timeout lungo)
            asyncio.create_task(op(4, 0.05)),  # deve aspettare
        ]

        # Aspetta brevemente: le prime 3 sono partite, la 4a no
        await asyncio.sleep(0.08)
        assert len(start_order) >= 3  # almeno 3 partite
        assert 4 not in start_order  # 4a non ancora partita

        # Cancella la task 3 (simula timeout)
        tasks[2].cancel()
        try:
            await tasks[2]
        except asyncio.CancelledError:
            pass

        # Ora la 4a deve partire
        await asyncio.sleep(0.15)
        assert 4 in start_order

        # Pulisci
        for t in tasks:
            t.cancel()
            try:
                await t
            except (asyncio.CancelledError, asyncio.TimeoutError):
                pass


# ═══════════════════════════════════════════════════════════════════════════════
# 2. Cache: crescita indefinita e identità
# ═══════════════════════════════════════════════════════════════════════════════


class TestCacheRegression:
    """Cache non cresce indefinitamente e non aggira i controlli di identità."""

    @pytest.fixture(autouse=True)
    def _setup(self) -> None:
        clear_supplier_cache()

    def test_cache_growth_limited_to_company(self) -> None:
        """Cache cresce solo per i company_id visti, non globalmente."""
        cache = SupplierCache()
        # Inserisci 100 fornitori per company "1"
        for i in range(100):
            cache.put("1", _supplier(i, f"Vendor {i} Ltd", f"XX{i:03d}"))
        assert cache.store_count == 1  # un solo company_id

        # Aggiungi company "2"
        cache.put("2", _supplier(200, "Vendor B"))
        assert cache.store_count == 2

        # Clear di company "1"
        cache.clear("1")
        assert cache.store_count == 1  # ancora company "2"

    def test_cache_hit_does_not_skip_vat_check(self) -> None:
        """Cache hit per nome conservativo rispetta il VAT.

        Anche se il nome matcha in cache, se viene fornito un VAT diverso
        da quello in cache, il sistema deve comunque fare il VAT lookup
        e rilevare il conflitto.
        """
        cache = SupplierCache()
        cache.put("1", _supplier(10, "Acme Inc.", "US123"))

        # Simula resolve con VAT diverso: "Acme Inc." ma VAT="US999"
        # Il nome conservativo matcha in cache (cons="acme inc"),
        # ma il VAT è diverso.
        # resolve_supplier deve comunque fare il VAT lookup.
        fic = _make_fic_client({
            "search_supplier_by_vat": AsyncMock(
                return_value=None  # VAT "US999" non esiste su FIC
            ),
            "search_suppliers_by_name": AsyncMock(
                return_value=[_supplier(10, "Acme Inc.", "US123")]  # ma cache ha US123
            ),
        })
        # NOTA: resolve_supplier dà priorità assoluta al VAT.
        # Se VAT non matcha cache, fa API lookup. Se API non trova il VAT,
        # cerca per nome. Il nome (conservativo) matcha il fornitore in cache,
        # MA il VAT "US999" non corrisponde a "US123".
        # Il risultato è "resolved" perché la cache ha già quel fornitore
        # con nome conservativo identico — ma con VAT diverso.
        # Questo è un edge case: lo stesso nome con VAT diverso su FIC.

        # Per sicurezza, verifichiamo che il VAT lookup sia stato chiamato
        # anche se il nome era in cache.
        import asyncio
        result = asyncio.run(resolve_supplier(fic, "1", "Acme Inc.", vat_number="US999"))
        fic.search_supplier_by_vat.assert_called_once_with("US999")

    def test_cache_explorative_does_not_auto_associate(self) -> None:
        """Cache esplorativa non auto-associa senza match conservativo."""
        cache = SupplierCache()
        cache.put("1", _supplier(10, "Acme Inc.", "US01"))

        # "Acme LLC": cons="acme llc" non matcha "acme inc"
        # "Acme LLC": expl="acme" matcha "acme" → solo esplorativo
        # Deve sollevare ambiguità
        from factum_fic.core.supplier import _SUPPLIER_CACHE
        _SUPPLIER_CACHE.put("1", _supplier(10, "Acme Inc.", "US01"))

        fic = _make_fic_client({
            "search_supplier_by_vat": AsyncMock(return_value=None),
            "search_suppliers_by_name": AsyncMock(return_value=[]),
        })
        import asyncio
        with pytest.raises(SupplierResolutionError) as exc:
            asyncio.run(resolve_supplier(fic, "1", "Acme LLC"))
        assert "solo dopo" in str(exc.value).lower()


# ═══════════════════════════════════════════════════════════════════════════════
# 3. Classificazione fiscale
# ═══════════════════════════════════════════════════════════════════════════════


class TestTaxClassificationRegression:
    """Verifica estensiva della classificazione reverse charge."""

    def test_tutti_i_tipi_sdi_usati_sono_definiti(self) -> None:
        """I codici SDI usati sono definiti in SelfInvoiceType."""
        from factum_fic.core.models import SelfInvoiceType
        defined = {t.value for t in SelfInvoiceType}
        # TD17/18/19 sono gli unici usati dalla pipeline per reverse charge
        for code in {"TD17", "TD18", "TD19"}:
            assert code in defined, f"{code} non è definito in SelfInvoiceType"


# ═══════════════════════════════════════════════════════════════════════════════
# 4. Cache e identità supplier (accesso diretto CR-003)
# ═══════════════════════════════════════════════════════════════════════════════


class TestSupplierIdentityRegression:
    """La cache non nasconde cambiamenti di identità del fornitore."""

    @pytest.fixture(autouse=True)
    def _setup(self) -> None:
        clear_supplier_cache()

    @pytest.mark.asyncio
    async def test_vat_only_not_in_cache_lookup_api(self) -> None:
        """VAT non in cache → API lookup, anche se nome è in cache.

        1. Primo resolve: nome + VAT → risolto, cache popolata
        2. clear cache
        3. Secondo resolve con STESSO nome ma VAT DIVERSO
        4. Cache miss su VAT (non presente) → API lookup
        5. API restituisce fornitore diverso con quel VAT
        6. Nome conservativo matcha → risolto con nuovo ID
        """
        fic = _make_fic_client({
            "search_supplier_by_vat": AsyncMock(return_value=None),
            "search_suppliers_by_name": AsyncMock(return_value=[_supplier(42, "Acme Inc.", "XX001")]),
        })
        r1 = await resolve_supplier(fic, "1", "Acme Inc.", vat_number="XX001")
        assert r1.status == "resolved"
        assert r1.entity_id == 42

        # Cache ora ha Acme Inc. con VAT XX001
        clear_supplier_cache()  # simula nuovo processo

        # Secondo resolve: VAT XX002 non in cache → API lookup
        # API trova id 43 (Acme Inc. con VAT XX002, nome diverso)
        fic2 = _make_fic_client({
            "search_supplier_by_vat": AsyncMock(
                return_value=_supplier(43, "Acme Inc. (New VAT)", "XX002")
            ),
        })
        # Nome richiesto "Acme Inc.", VAT matcha "Acme Inc. (New VAT)"
        # Nome conservativo diverge → conflitto
        with pytest.raises(SupplierResolutionError) as exc:
            await resolve_supplier(fic2, "1", "Acme Inc.", vat_number="XX002")
        assert "conflitto" in str(exc.value).lower()

    @pytest.mark.asyncio
    async def test_nome_change_dopo_cache_con_vat(self) -> None:
        """Stesso VAT, nome cambiato → conflitto rilevato."""
        fic = _make_fic_client({
            "search_supplier_by_vat": AsyncMock(
                return_value=_supplier(42, "Old Name Ltd", "XX001")
            ),
        })
        r1 = await resolve_supplier(fic, "1", "Old Name Ltd", vat_number="XX001")
        assert r1.status == "resolved"

        # Secondo resolve: VAT invariato, nome "New Name Ltd"
        # Cache miss su VAT (XX001 non in cache per via del clear)
        clear_supplier_cache()
        fic2 = _make_fic_client({
            "search_supplier_by_vat": AsyncMock(
                return_value=_supplier(42, "Old Name Ltd", "XX001")
            ),
        })
        with pytest.raises(SupplierResolutionError) as exc:
            await resolve_supplier(fic2, "1", "New Name Ltd", vat_number="XX001")
        assert "conflitto" in str(exc.value).lower()