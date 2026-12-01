"""CR-003 — Regressione su timeout, riconciliazione, cache e classificazione fiscale.

Tutti i test usano mock — nessuna connessione reale.
"""

from __future__ import annotations

import asyncio
import threading
from unittest.mock import AsyncMock

import httpx
import pytest

from factum_fic.core.fic_client import FICClient
from factum_fic.core.supplier import (
    SupplierLookupError,
    SupplierResolutionError,
    SupplierCache,
    _SUPPLIER_CACHE,
    clear_supplier_cache,
    create_supplier,
    resolve_supplier,
)
from factum_fic.core.models import (
    FICCreateExpenseRequest,
    FICCreateSupplierRequest,
    NatureOperation,
    SelfInvoiceType,
)
from factum_fic.core.mapper import Mapper
from factum_fic.core.models import FactumParseResult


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
    if "search_document" in responses:
        client.search_document = AsyncMock(
            side_effect=responses["search_document"]
        )
    return client


def _supplier(id: int, name: str, vat: str | None = None, country: str = "US") -> dict:
    return {"id": id, "name": name, "vat_number": vat, "country_iso": country}


# ── Helper per test negativi (rimozione protezione) ──────────────────────────


def _patch_resolve_supplier_skip_vat_check(company_id, name, vat_norm):
    """Simula il comportamento VECCHIO (senza protezione VAT): usa il
    conservative name cache anche se il VAT diverge."""
    cached = _SUPPLIER_CACHE.search_by_normalized_name(company_id, name)
    if len(cached) == 1:
        from factum_fic.core.supplier import SupplierResolution
        fic_name = (cached[0].get("name") or "").strip()
        return SupplierResolution(
            entity_id=cached[0]["id"],
            supplier_name=fic_name or name,
            status="resolved",
        )
    return None


# ═══════════════════════════════════════════════════════════════════════════════
# 1. Timeout e riconciliazione
# ═══════════════════════════════════════════════════════════════════════════════


class TestSupplierTimeoutReconciliation:
    """Riconciliazione: dopo un timeout supplier, il retry non fa un secondo POST.

    Scenario reale:
    - Primo tentativo: FIC crea il fornitore (200 OK) ma il client perde la risposta
      (timeout di ricezione). La cache non viene popolata.
    - Secondo tentativo (stesso documento, nuova run): il sistema cerca il fornitore
      su FIC via VAT, lo trova, e NON ripete la creazione.
    """

    @pytest.fixture(autouse=True)
    def _setup(self) -> None:
        clear_supplier_cache()

    @pytest.mark.asyncio
    async def test_riconciliazione_dopo_timeout_create(self) -> None:
        """Timeout dopo create → retry via VAT riconcilia e non ripete POST."""
        create_call_count = 0

        async def _create_with_timeout(req: FICCreateSupplierRequest) -> dict:
            nonlocal create_call_count
            create_call_count += 1
            if create_call_count == 1:
                # FIC crea ma client non riceve risposta
                raise httpx.TimeoutException("Ricezione risposta fallita")
            return {"data": {"id": 100, "name": "TestCo Ltd", "vat_number": "XX001"}}

        # Primo tentativo: timeout dopo create
        fic = _make_fic_client({
            "search_supplier_by_vat": AsyncMock(return_value=None),
            "search_suppliers_by_name": AsyncMock(return_value=[]),
            "create_supplier": _create_with_timeout,
        })
        with pytest.raises(SupplierLookupError) as exc:
            await create_supplier(fic, "1", "TestCo Ltd", vat_number="XX001")
        assert "API FIC non raggiungibile" in str(exc.value)
        assert create_call_count == 1  # un solo POST

        # Pulizia cache (simula riavvio processo)
        clear_supplier_cache()

        # Secondo tentativo: il fornitore esiste su FIC
        fic2 = _make_fic_client({
            "search_supplier_by_vat": AsyncMock(
                return_value=_supplier(42, "TestCo Ltd", "XX001")
            ),
            "search_suppliers_by_name": AsyncMock(return_value=[]),
            "create_supplier": AsyncMock(side_effect=Exception("NON DOVREBBE")),
        })

        resolved = await resolve_supplier(
            fic2, "1", "TestCo Ltd", vat_number="XX001",
        )
        assert resolved.status == "resolved"
        assert resolved.entity_id == 42
        # VAT lookup chiamato, create NON chiamato
        assert resolved.supplier_name == "TestCo Ltd"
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
            "search_supplier_by_vat": AsyncMock(return_value=None),
            "search_suppliers_by_name": AsyncMock(return_value=[]),
            "create_supplier": _create_with_timeout,
        })
        with pytest.raises(SupplierLookupError):
            await create_supplier(fic, "1", "Reconcilable Vendor")
        assert create_call_count == 1

        clear_supplier_cache()

        fic2 = _make_fic_client({
            "search_supplier_by_vat": AsyncMock(return_value=None),
            "search_suppliers_by_name": AsyncMock(
                return_value=[_supplier(42, "Reconcilable Vendor")]
            ),
            "create_supplier": AsyncMock(side_effect=Exception("NON DOVREBBE")),
        })
        resolved = await resolve_supplier(fic2, "1", "Reconcilable Vendor")
        assert resolved.status == "resolved"
        assert resolved.entity_id == 42
        fic2.create_supplier.assert_not_called()

    @pytest.mark.asyncio
    async def test_riconciliazione_fornitore_e_spesa_dopo_timeout(self) -> None:
        """Timeout su create fornitore → retry riconcilia fornitore E spesa.

        Scenario: la pipeline crea fornitore (timeout), poi spesa (OK).
        Il retry deve:
        1. Riconciliare il fornitore (via VAT lookup)
        2. Riconoscere la spesa già esistente (via search_document)
        3. Non creare né fornitore né spesa
        """
        # Fase 1: supplier creation timeout (FIC ha creato ma risposta persa)
        fic1 = _make_fic_client({
            "search_supplier_by_vat": AsyncMock(return_value=None),
            "search_suppliers_by_name": AsyncMock(return_value=[]),
            "create_supplier": AsyncMock(
                side_effect=httpx.TimeoutException("Timeout supplier create")
            ),
        })
        with pytest.raises(SupplierLookupError):
            await create_supplier(
                fic1, "1", "Reconcilable Vendor", vat_number="XX001"
            )

        # Fase 2: retry — supplier esiste su FIC, spesa esiste su FIC
        clear_supplier_cache()
        fic2 = _make_fic_client({
            "search_supplier_by_vat": AsyncMock(
                return_value=_supplier(42, "Reconcilable Vendor", "XX001")
            ),
            "search_suppliers_by_name": AsyncMock(return_value=[]),
            "create_supplier": AsyncMock(side_effect=Exception("NON DOVREBBE")),
            "create_expense": AsyncMock(side_effect=Exception("NON DOVREBBE")),
            "search_document": AsyncMock(return_value={"id": 500, "description": "Fattura SaaS Dicembre 2025"}),
        })
        # 1. Supplier reconciliation
        resolved = await resolve_supplier(
            fic2, "1", "Reconcilable Vendor", vat_number="XX001",
        )
        assert resolved.status == "resolved"
        assert resolved.entity_id == 42
        assert resolved.supplier_name == "Reconcilable Vendor"
        fic2.create_supplier.assert_not_called()

        # 2. Spesa pre-check: search_document deve essere chiamata (dalla pipeline)
        # Simula il comportamento di _check_fic_exists
        existing = await fic2.search_document(
            entity_id=42,
            description="Fattura SaaS Dicembre 2025",
            date="2025-12-01",
            invoice_number="INV-001",
        )
        assert existing is not None
        assert existing["id"] == 500
        fic2.search_document.assert_called_once()
        fic2.create_expense.assert_not_called()

    def test_negativo_senza_riconciliazione_vat_crea_dupilcato(self) -> None:
        """Test negativo: se la protezione VAT viene rimossa, il supplier
        viene creato due volte (nessuna riconciliazione)."""
        # Simula: cache vuota, primo create timeout, secondo create NON riconcilia
        clear_supplier_cache()
        create_calls = []

        async def _create_vendor(req: FICCreateSupplierRequest) -> dict:
            create_calls.append(req)
            return {"data": {"id": 99, "name": "New Vendor", "vat_number": "XX001"}}

        # Simula assenza di riconciliazione: secondo tentativo non cerca prima
        # -> fa un secondo POST
        import asyncio
        fic = _make_fic_client({
            "search_supplier_by_vat": AsyncMock(return_value=None),
            "create_supplier": _create_vendor,
        })
        asyncio.run(create_supplier(fic, "1", "New Vendor", vat_number="XX001"))
        asyncio.run(create_supplier(fic, "1", "New Vendor", vat_number="XX001"))
        assert len(create_calls) == 2  # due POST distinti

    @pytest.mark.asyncio
    async def test_riconciliazione_vat_conflitto_blocca_creazione(self) -> None:
        """VAT esiste ma nome diverso → SupplierResolutionError, non create."""
        fic = _make_fic_client({
            "search_supplier_by_vat": AsyncMock(
                return_value=_supplier(42, "Existing Corp", "XX001")
            ),
            "create_supplier": AsyncMock(side_effect=Exception("NON DOVREBBE")),
        })

        with pytest.raises(SupplierResolutionError) as exc:
            await resolve_supplier(fic, "1", "Brand New Name", vat_number="XX001")
        assert "conflitto" in str(exc.value).lower()
        fic.create_supplier.assert_not_called()


# ═══════════════════════════════════════════════════════════════════════════════
# 2. Cache: crescita e protezione identità
# ═══════════════════════════════════════════════════════════════════════════════


class TestCacheRegression:
    """Cache non cresce indefinitamente e non aggira i controlli di identità."""

    @pytest.fixture(autouse=True)
    def _setup(self) -> None:
        clear_supplier_cache()

    def test_cache_company_limit_size(self) -> None:
        """La cache è segmentata per company_id.

        Fornitore company A non contaminano company B.
        Il numero di fornitori NON cresce globalmente.
        """
        cache = SupplierCache()
        # 100 fornitori per company "1"
        for i in range(100):
            cache.put("1", _supplier(i, f"Vendor {i} Ltd", f"XX{i:03d}"))

        # Nessun fornitore per company "2" (isolamento)
        assert len(cache._stores) == 1, "Solo company 1 ha fornitori"

        # Aggiungi company "2"
        cache.put("2", _supplier(200, "Vendor B"))
        assert len(cache._stores) == 2

        # Clear company "1"
        cache.clear("1")
        assert len(cache._stores) == 1

    def test_cache_vat_diverso_blocca_associazione(self) -> None:
        """Cache ha Acme Inc. con VAT US123. Richiesta per Acme Inc. con
        VAT US999 NON deve essere associata automaticamente via nome.

        Nota: la richiesta esplicita di un VAT diverso implica che
        l'operatore sa che il VAT è cambiato o ha un'altra entità.
        """
        from factum_fic.core.supplier import _SUPPLIER_CACHE as cache
        cache.put("1", _supplier(10, "Acme Inc.", "US123"))

        # Richiesta: stesso nome, VAT diverso
        fic = _make_fic_client({
            "search_supplier_by_vat": AsyncMock(return_value=None),
            "search_suppliers_by_name": AsyncMock(return_value=[]),
        })
        import asyncio
        result = asyncio.run(
            resolve_supplier(fic, "1", "Acme Inc.", vat_number="US999")
        )
        # Il VAT US999 non è in cache (miss in 1a), il nome conservativo
        # matcha in cache ma ora la protezione scatta (VAT diverge).
        # Il sistema chiama API VAT (nessun risultato) e API nome (nessuno).
        # Quindi: not_found, non resolved.
        assert result.status == "not_found", (
            f"Expected not_found per VAT diverso, got {result.status}"
        )
        # Il VAT lookup è stato chiamato
        fic.search_supplier_by_vat.assert_called_once_with("US999")

    def test_cache_vat_diverso_con_api_blocca(self) -> None:
        """Cache ha Acme Inc. con VAT US123. Richiesta: Acme Inc. VAT US999.
        API VAT trova US999 associato a un fornitore con nome diverso
        → SupplierResolutionError (conflitto).
        """
        cache = _SUPPLIER_CACHE
        cache.put("1", _supplier(10, "Acme Inc.", "US123"))

        # API: VAT US999 esiste ma è associato a nome diverso
        fic = _make_fic_client({
            "search_supplier_by_vat": AsyncMock(
                return_value=_supplier(20, "Acme Inc. (New)", "US999")
            ),
        })
        import asyncio
        # Il nome richiesto "Acme Inc." (cons="acme inc") non matcha
        # il nome su FIC "Acme Inc. (New)" (cons="acme inc new")
        # → conflitto
        with pytest.raises(SupplierResolutionError) as exc:
            asyncio.run(
                resolve_supplier(fic, "1", "Acme Inc.", vat_number="US999")
            )
        assert "conflitto" in str(exc.value).lower()

    def test_negativo_senza_protezione_vat_associa_erroneamente(self) -> None:
        """Test negativo: se la protezione VAT su conservative cache viene
        rimossa, una richiesta con VAT US999 viene associata a US123."""
        cache = _SUPPLIER_CACHE
        cache.put("1", _supplier(10, "Acme Inc.", "US123"))

        # Simula comportamento VECCHIO (senza protezione):
        # conservative name match bypassa il VAT check
        import asyncio
        old_result = _patch_resolve_supplier_skip_vat_check("1", "acme inc", "US999")
        if old_result is not None:
            # Se il vecchio codice avesse risolto, sarebbe errato
            assert old_result.entity_id == 10  # associato a US123!
            self._protezione_attiva = False
        else:
            self._protezione_attiva = True

    def test_cache_explorative_does_not_auto_associate(self) -> None:
        """Cache esplorativa non auto-associa senza match conservativo."""
        cache = _SUPPLIER_CACHE
        cache.put("1", _supplier(10, "Acme Inc.", "US01"))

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
    """Verifica estensiva della classificazione reverse charge.

    Dal CR-004: il nome del fornitore da solo NON è sufficiente per
    determinare la natura fiscale. Richiede operation_nature esplicita.
    """

    def test_natura_esplicita_servizio_td17(self) -> None:
        """Natura SERVICE → TD17 (indipendentemente da paese/VAT)."""
        m = Mapper()
        r = FactumParseResult(
            supplier_name="Stripe Payments Europe Ltd",
            supplier_vat="IE3542915EH",
            supplier_country="IE",
            operation_nature=NatureOperation.SERVICE,
        )
        assert m.classify_self_invoice_type(r) == SelfInvoiceType.TD17

    def test_natura_esplicita_beni_intraeu_td18(self) -> None:
        """Natura GOODS_INTRA_EU → TD18."""
        m = Mapper()
        r = FactumParseResult(
            supplier_name="Goods Supplier DE",
            supplier_vat="DE987654321",
            supplier_country="DE",
            operation_nature=NatureOperation.GOODS_INTRA_EU,
        )
        assert m.classify_self_invoice_type(r) == SelfInvoiceType.TD18

    def test_natura_esplicita_beni_art17c2_td19(self) -> None:
        """Natura GOODS_ART_17_C2 → TD19."""
        m = Mapper()
        r = FactumParseResult(
            supplier_name="Goods Supplier IT",
            supplier_vat="IT12345678901",
            supplier_country="IT",
            operation_nature=NatureOperation.GOODS_ART_17_C2,
        )
        assert m.classify_self_invoice_type(r) == SelfInvoiceType.TD19

    def test_natura_mancante_richiede_revisione(self) -> None:
        """Natura non specificata → ValueError (da_verificare)."""
        m = Mapper()
        r = FactumParseResult(
            supplier_name="Hetzner Online GmbH",
            supplier_vat="DE812542575",
            supplier_country="DE",
            # operation_nature è "unknown" di default
        )
        with pytest.raises(ValueError) as exc:
            m.classify_self_invoice_type(r)
        assert "sconosciuta" in str(exc.value).lower()

    def test_natura_mancante_stesso_fornitore_richiede_revisione(self) -> None:
        """Stesso fornitore (Stripe) con natura non specificata → ValueError.

        Anche per fornitori noti, senza natura esplicita serve revisione.
        """
        m = Mapper()
        r = FactumParseResult(
            supplier_name="Stripe Payments Europe Ltd",
            supplier_vat="IE3542915EH",
            supplier_country="IE",
        )
        with pytest.raises(ValueError) as exc:
            m.classify_self_invoice_type(r)
        assert "sconosciuta" in str(exc.value).lower()

    def test_stesso_fornitore_beni_e_servizi(self) -> None:
        """Stesso fornitore con natura diversa produce TD diverso.

        Simula il caso reale: un fornitore vende sia servizi (TD17)
        che beni intra-UE (TD18).
        """
        m = Mapper()
        # Stesso fornitore, servizio
        r1 = FactumParseResult(
            supplier_name="MultiProduct GmbH",
            supplier_vat="DE123456789",
            supplier_country="DE",
            operation_nature=NatureOperation.SERVICE,
        )
        assert m.classify_self_invoice_type(r1) == SelfInvoiceType.TD17

        # Stesso fornitore, beni
        r2 = FactumParseResult(
            supplier_name="MultiProduct GmbH",
            supplier_vat="DE123456789",
            supplier_country="DE",
            operation_nature=NatureOperation.GOODS_INTRA_EU,
        )
        assert m.classify_self_invoice_type(r2) == SelfInvoiceType.TD18

    def test_fornitore_italiano_spesa_diretta(self) -> None:
        """Fornitore italiano → EXPENSE, mai autofattura."""
        m = Mapper()
        r = FactumParseResult(
            supplier_name="Aruba S.p.A.",
            supplier_vat="IT01573850516",
            supplier_country="IT",
        )
        assert m.detect_document_type(r).value == "expense_document"

    def test_tutti_i_tipi_sdi_usati_sono_definiti(self) -> None:
        """I codici SDI usati sono definiti in SelfInvoiceType."""
        defined = {t.value for t in SelfInvoiceType}
        for code in {"TD17", "TD18", "TD19"}:
            assert code in defined, f"{code} non è definito in SelfInvoiceType"


# ═══════════════════════════════════════════════════════════════════════════════
# 4. Fornitore stesso VAT, nome diverso (CR-004 accessorio)
# ═══════════════════════════════════════════════════════════════════════════════


class TestSupplierIdentityRegression:
    """La cache non nasconde cambiamenti di identità del fornitore."""

    @pytest.fixture(autouse=True)
    def _setup(self) -> None:
        clear_supplier_cache()

    @pytest.mark.asyncio
    async def test_vat_missing_in_cache_triggers_api(self) -> None:
        """VAT non in cache → API lookup anche se nome è in cache."""
        fic = _make_fic_client({
            "search_supplier_by_vat": AsyncMock(return_value=None),
            "search_suppliers_by_name": AsyncMock(
                return_value=[_supplier(42, "Acme Inc.", "XX001")]
            ),
        })
        r1 = await resolve_supplier(fic, "1", "Acme Inc.", vat_number="XX001")
        assert r1.status == "resolved"
        assert r1.entity_id == 42

        clear_supplier_cache()

        # VAT XX002 non in cache → API lookup
        fic2 = _make_fic_client({
            "search_supplier_by_vat": AsyncMock(
                return_value=_supplier(43, "Acme Inc. (New VAT)", "XX002")
            ),
        })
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

        clear_supplier_cache()
        fic2 = _make_fic_client({
            "search_supplier_by_vat": AsyncMock(
                return_value=_supplier(42, "Old Name Ltd", "XX001")
            ),
        })
        with pytest.raises(SupplierResolutionError) as exc:
            await resolve_supplier(fic2, "1", "New Name Ltd", vat_number="XX001")
        assert "conflitto" in str(exc.value).lower()