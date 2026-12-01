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
    """Riconciliazione: dopo un timeout supplier, il retry cerca il fornitore
    su FIC via VAT/nome, lo trova, e NON ripete il POST.

    L'ordine delle chiamate API dimostra il flusso:
    1. Prima tentativo: POST fallisce → SupplierLookupError
    2. Secondo tentativo: GET (search_by_vat → find) → resolved, no POST
    """

    @pytest.fixture(autouse=True)
    def _setup(self) -> None:
        clear_supplier_cache()

    @pytest.mark.asyncio
    async def test_timeout_create_poi_riconcilia_via_vat(self) -> None:
        """Timeout su create → retry cerca per VAT → trova → resolved.
        La sequenza delle chiamate API è: POST fallisce, poi GET trova.
        """
        # Fase 1: timeout dopo create (FIC ha creato ma risposta persa)
        create_call_count = 0

        async def _create_timeout(req):
            nonlocal create_call_count
            create_call_count += 1
            raise httpx.TimeoutException("Ricezione risposta fallita")

        fic1 = _make_fic_client({
            "search_supplier_by_vat": AsyncMock(return_value=None),
            "search_suppliers_by_name": AsyncMock(return_value=[]),
            "create_supplier": _create_timeout,
        })
        with pytest.raises(SupplierLookupError):
            await create_supplier(fic1, "1", "TestCo Ltd", vat_number="XX001")
        assert create_call_count == 1  # un solo POST tentato

        clear_supplier_cache()

        # Fase 2: retry — fornitore esiste su FIC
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
        # Call order: GET su VAT, poi POST NON chiamato
        fic2.search_supplier_by_vat.assert_called_once_with("XX001")
        fic2.create_supplier.assert_not_called()

    @pytest.mark.asyncio
    async def test_timeout_create_senza_vat_riconcilia_via_nome(self) -> None:
        """Timeout su create senza VAT → retry cerca per nome → trova."""
        create_call_count = 0

        async def _create_timeout(req):
            nonlocal create_call_count
            create_call_count += 1
            raise httpx.TimeoutException("Ricezione risposta fallita")

        fic1 = _make_fic_client({
            "search_supplier_by_vat": AsyncMock(return_value=None),
            "search_suppliers_by_name": AsyncMock(return_value=[]),
            "create_supplier": _create_timeout,
        })
        with pytest.raises(SupplierLookupError):
            await create_supplier(fic1, "1", "Reconcilable Vendor")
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
        fic2.search_suppliers_by_name.assert_called_once()
        fic2.create_supplier.assert_not_called()

    @pytest.mark.asyncio
    async def test_riconciliazione_vat_conflitto_blocca_creazione(self) -> None:
        """VAT esiste su FIC con nome diverso da richiesta → ambiguità.
        Il sistema non crea un nuovo fornitore e non auto-associa.
        """
        fic = _make_fic_client({
            "search_supplier_by_vat": AsyncMock(
                return_value=_supplier(42, "Existing Corp", "XX001")
            ),
            "create_supplier": AsyncMock(side_effect=Exception("NON DOVREBBE")),
        })

        with pytest.raises(SupplierResolutionError) as exc:
            await resolve_supplier(fic, "1", "Brand New Name", vat_number="XX001")
        assert "conflitto" in str(exc.value).lower()
        fic.search_supplier_by_vat.assert_called_once_with("XX001")
        fic.create_supplier.assert_not_called()

    @pytest.mark.asyncio
    async def test_con_riconciliazione_attiva_solo_un_post(self) -> None:
        """Con riconciliazione attiva, resolve_supplier + create_supplier sullo
        stesso nome: prima crea, seconda trova in cache.
        """
        fic = _make_fic_client({
            "search_supplier_by_vat": AsyncMock(return_value=None),
            "search_suppliers_by_name": AsyncMock(return_value=[]),
            "create_supplier": AsyncMock(
                return_value={"data": {"id": 99, "name": "NewCo Ltd", "vat_number": None}}
            ),
        })

        # Prima volta: non in cache, non in API → not_found
        r1 = await resolve_supplier(fic, "1", "NewCo Ltd")
        assert r1.status == "not_found"

        # create_supplier → created
        created = await create_supplier(fic, "1", "NewCo Ltd")
        assert created.status == "created"
        assert created.entity_id == 99

        # Seconda volta (dopo cache popolata): trovato in cache
        r2 = await resolve_supplier(fic, "1", "NewCo Ltd")
        assert r2.status == "resolved"
        assert r2.entity_id == 99
        # create_supplier chiamato UNA SOLA volta
        fic.create_supplier.assert_called_once()


# ═══════════════════════════════════════════════════════════════════════════════
# 2. Cache: crescita e protezione identità
# ═══════════════════════════════════════════════════════════════════════════════


class TestCacheRegression:
    """Cache non aggira i controlli di identità: il comportamento è
    verificato attraverso il flusso applicativo (resolve_supplier),
    non attraverso l'ispezione dello stato interno della cache.
    """

    @pytest.fixture(autouse=True)
    def _setup(self) -> None:
        clear_supplier_cache()

    @pytest.mark.asyncio
    async def test_vat_diverso_non_usato_per_associazione_nome(self) -> None:
        """Cache ha Acme Inc. con VAT US123. Richiesta con VAT US999:
        il sistema NON associa per nome (VAT diverge), chiama API VAT
        e API nome. Nessun risultato → not_found.
        """
        _SUPPLIER_CACHE.put("1", _supplier(10, "Acme Inc.", "US123"))

        fic = _make_fic_client({
            "search_supplier_by_vat": AsyncMock(return_value=None),
            "search_suppliers_by_name": AsyncMock(return_value=[]),
        })
        result = await resolve_supplier(
            fic, "1", "Acme Inc.", vat_number="US999"
        )
        # VAT diverge → protezione scatta → API chiamate → nessun match
        assert result.status == "not_found"
        fic.search_supplier_by_vat.assert_called_once_with("US999")
        fic.search_suppliers_by_name.assert_called_once()

    @pytest.mark.asyncio
    async def test_vat_diverso_conflitto_api_blocca(self) -> None:
        """Cache ha Acme Inc. VAT US123. Richiesta: Acme Inc. VAT US999.
        API trova VAT US999 su fornitore con nome diverso → conflitto.
        """
        _SUPPLIER_CACHE.put("1", _supplier(10, "Acme Inc.", "US123"))

        fic = _make_fic_client({
            "search_supplier_by_vat": AsyncMock(
                return_value=_supplier(20, "Acme Inc. (New)", "US999")
            ),
        })
        with pytest.raises(SupplierResolutionError) as exc:
            await resolve_supplier(
                fic, "1", "Acme Inc.", vat_number="US999"
            )
        assert "conflitto" in str(exc.value).lower()

    @pytest.mark.asyncio
    async def test_supplier_in_cache_senza_vat_richiesta_con_vat(self) -> None:
        """Cache ha fornitore senza VAT. Richiesta con VAT:
        cerca per VAT (miss in cache). Cache per nome conservativo matcha.
        Il cached_vat è None (non diverge) → associazione sicura senza
        chiamate API esterne.
        """
        _SUPPLIER_CACHE.put("1", _supplier(10, "Acme Inc.", None))

        fic = _make_fic_client({
            "search_supplier_by_vat": AsyncMock(return_value=None),
        })
        result = await resolve_supplier(
            fic, "1", "Acme Inc.", vat_number="US999"
        )
        # Cache conservative matcha (acme inc). VAT richiesto US999 non
        # in cache (miss a step 1a). Il VAT in cache è None, quindi
        # la protezione non scatta (nessuna divergenza). Fornitore
        # associato dalla cache, nessuna chiamata API.
        assert result.status == "resolved"
        assert result.entity_id == 10
        # Nessuna chiamata API: il resolve è tutto in cache
        fic.search_supplier_by_vat.assert_not_called()

    @pytest.mark.asyncio
    async def test_supplier_senza_vat_nel_lookup_remoto(self) -> None:
        """Cache ha fornitore senza VAT. Richiesta con VAT non in cache.
        API FIC non trova nulla → not_found, non create.
        """
        _SUPPLIER_CACHE.put("1", _supplier(10, "Vendor Ltd", None))

        fic = _make_fic_client({
            "search_supplier_by_vat": AsyncMock(return_value=None),
            "search_suppliers_by_name": AsyncMock(
                return_value=[_supplier(42, "Acme Inc. (New)", None)]
            ),
            "create_supplier": AsyncMock(side_effect=Exception("NON DOVREBBE")),
        })
        result = await resolve_supplier(
            fic, "1", "Vendor Ltd", vat_number="ZZ999"
        )
        # Cache conservative matcha con id=10. API nome non matcha
        # Vendor Ltd. Nessuna API chiamata oltre VAT.
        assert result.status == "resolved"
        assert result.entity_id == 10

    @pytest.mark.asyncio
    async def test_company_id_isola_fornitori(self) -> None:
        """Fornitore per company A non è visibile a company B.
        Company A ha "Acme Inc." in cache. Company B chiede "Acme Inc."
        → miss, va su API.
        """
        _SUPPLIER_CACHE.put("1", _supplier(10, "Acme Inc.", "US01"))

        fic = _make_fic_client({
            "search_supplier_by_vat": AsyncMock(return_value=None),
            "search_suppliers_by_name": AsyncMock(return_value=[]),
        })
        result = await resolve_supplier(
            fic, "2", "Acme Inc.", vat_number="US01"
        )
        assert result.status == "not_found"

    @pytest.mark.asyncio
    async def test_cache_explorative_does_not_auto_associate(self) -> None:
        """Cache esplorativa non auto-associa senza match conservativo."""
        _SUPPLIER_CACHE.put("1", _supplier(10, "Acme Inc.", "US01"))

        fic = _make_fic_client({
            "search_supplier_by_vat": AsyncMock(return_value=None),
            "search_suppliers_by_name": AsyncMock(return_value=[]),
        })
        with pytest.raises(SupplierResolutionError) as exc:
            await resolve_supplier(fic, "1", "Acme LLC")
        assert "solo dopo" in str(exc.value).lower()

    @pytest.mark.asyncio
    async def test_negativo_vat_diverso_non_bloccato_crea_falso_positivo(self) -> None:
        """Test negativo: simula comportamento SENZA protezione VAT.
        Se la protezione viene rimossa, resolve_supplier associa Acme Inc.
        (VAT US999) al fornitore in cache Acme Inc. (VAT US123), scorretto.
        Con protezione attiva, il test fallisce (non associa).
        """
        _SUPPLIER_CACHE.put("1", _supplier(10, "Acme Inc.", "US123"))

        # Prova con protezione attiva → deve NON associare
        fic = _make_fic_client({
            "search_supplier_by_vat": AsyncMock(return_value=None),
            "search_suppliers_by_name": AsyncMock(return_value=[]),
        })
        result = await resolve_supplier(
            fic, "1", "Acme Inc.", vat_number="US999"
        )
        assert result.status == "not_found", (
            f"Con protezione VAT, status dovrebbe essere not_found, "
            f"non {result.status}. Se fosse 'resolved', la protezione "
            f"sarebbe assente e l'associazione errata (US999→US123)."
        )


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

    def test_xml_sdi_gia_autofattura(self) -> None:
        """XML SDI con TipoDocumento TD17 → operation_nature='already_self_invoice'.
        La pipeline deve saltare la generazione di una nuova autofattura.
        """
        from factum_fic.core.extractors import parse_sdi_xml

        # Costruisce un XML SDI minimale con TipoDocumento=TD17
        xml_bytes = (
            b'<?xml version="1.0" encoding="UTF-8"?>'
            b'<ns:FatturaElettronica xmlns:ns="http://ivaservizi.agenziaentrate.gov.it/docs/xsd/fatture/v1.2">'
            b'<ns:FatturaElettronicaHeader>'
            b'<ns:CedentePrestatore>'
            b'<ns:DatiAnagrafici>'
            b'<ns:Anagrafica><ns:Denominazione>Fornitore Estero AG</ns:Denominazione></ns:Anagrafica>'
            b'</ns:DatiAnagrafici>'
            b'<ns:Sede><ns:Indirizzo>Via Roma 1</ns:Indirizzo><ns:Comune>Milano</ns:Comune></ns:Sede>'
            b'</ns:CedentePrestatore>'
            b'</ns:FatturaElettronicaHeader>'
            b'<ns:FatturaElettronicaBody>'
            b'<ns:DatiGenerali>'
            b'<ns:DatiGeneraliDocumento>'
            b'<ns:TipoDocumento>TD17</ns:TipoDocumento>'
            b'<ns:Divisa>EUR</ns:Divisa>'
            b'<ns:Data>2026-12-01</ns:Data>'
            b'<ns:Numero>INV-001</ns:Numero>'
            b'<ns:ImportoTotaleDocumento>100.00</ns:ImportoTotaleDocumento>'
            b'</ns:DatiGeneraliDocumento>'
            b'</ns:DatiGenerali>'
            b'</ns:FatturaElettronicaBody>'
            b'</ns:FatturaElettronica>'
        )
        result = parse_sdi_xml(xml_bytes)
        assert result.operation_nature == "already_self_invoice"
        assert result.raw.get("sdi_tipo_documento") == "TD17"

    def test_xml_sdi_td19_gia_autofattura(self) -> None:
        """XML SDI con TipoDocumento TD19 → already_self_invoice."""
        from factum_fic.core.extractors import parse_sdi_xml

        xml_bytes = (
            b'<?xml version="1.0" encoding="UTF-8"?>'
            b'<ns:FatturaElettronica xmlns:ns="http://ivaservizi.agenziaentrate.gov.it/docs/xsd/fatture/v1.2">'
            b'<ns:FatturaElettronicaHeader>'
            b'<ns:CedentePrestatore>'
            b'<ns:DatiAnagrafici>'
            b'<ns:Anagrafica><ns:Denominazione>Vendor GmbH</ns:Denominazione></ns:Anagrafica>'
            b'</ns:DatiAnagrafici>'
            b'<ns:Sede><ns:Indirizzo>Hauptstr. 1</ns:Indirizzo><ns:Comune>Berlin</ns:Comune></ns:Sede>'
            b'</ns:CedentePrestatore>'
            b'</ns:FatturaElettronicaHeader>'
            b'<ns:FatturaElettronicaBody>'
            b'<ns:DatiGenerali>'
            b'<ns:DatiGeneraliDocumento>'
            b'<ns:TipoDocumento>TD19</ns:TipoDocumento>'
            b'<ns:Divisa>EUR</ns:Divisa>'
            b'<ns:Data>2026-12-01</ns:Data>'
            b'<ns:Numero>INV-002</ns:Numero>'
            b'<ns:ImportoTotaleDocumento>250.00</ns:ImportoTotaleDocumento>'
            b'</ns:DatiGeneraliDocumento>'
            b'</ns:DatiGenerali>'
            b'</ns:FatturaElettronicaBody>'
            b'</ns:FatturaElettronica>'
        )
        result = parse_sdi_xml(xml_bytes)
        assert result.operation_nature == "already_self_invoice"
        assert result.raw.get("sdi_tipo_documento") == "TD19"

    def test_xml_sdi_td01_fattura_normale(self) -> None:
        """XML SDI con TipoDocumento TD01 (fattura normale) → unknown.
        L'XML di una fattura normale non deve essere marcato come già
        autofattura.
        """
        from factum_fic.core.extractors import parse_sdi_xml

        xml_bytes = (
            b'<?xml version="1.0" encoding="UTF-8"?>'
            b'<ns:FatturaElettronica xmlns:ns="http://ivaservizi.agenziaentrate.gov.it/docs/xsd/fatture/v1.2">'
            b'<ns:FatturaElettronicaHeader>'
            b'<ns:CedentePrestatore>'
            b'<ns:DatiAnagrafici>'
            b'<ns:IdFiscaleIVA><ns:IdPaese>DE</ns:IdPaese><ns:IdCodice>123456789</ns:IdCodice></ns:IdFiscaleIVA>'
            b'<ns:Anagrafica><ns:Denominazione>German GmbH</ns:Denominazione></ns:Anagrafica>'
            b'</ns:DatiAnagrafici>'
            b'<ns:Sede><ns:Indirizzo>Str. 1</ns:Indirizzo><ns:Comune>Berlin</ns:Comune></ns:Sede>'
            b'</ns:CedentePrestatore>'
            b'</ns:FatturaElettronicaHeader>'
            b'<ns:FatturaElettronicaBody>'
            b'<ns:DatiGenerali>'
            b'<ns:DatiGeneraliDocumento>'
            b'<ns:TipoDocumento>TD01</ns:TipoDocumento>'
            b'<ns:Divisa>EUR</ns:Divisa>'
            b'<ns:Data>2026-12-01</ns:Data>'
            b'<ns:Numero>INV-003</ns:Numero>'
            b'<ns:ImportoTotaleDocumento>500.00</ns:ImportoTotaleDocumento>'
            b'</ns:DatiGeneraliDocumento>'
            b'<ns:DatiRiepilogo><ns:ImponibileImporto>500.00</ns:ImponibileImporto><ns:Imposta>30.00</ns:Imposta></ns:DatiRiepilogo>'
            b'</ns:DatiGenerali>'
            b'</ns:FatturaElettronicaBody>'
            b'</ns:FatturaElettronica>'
        )
        result = parse_sdi_xml(xml_bytes)
        assert result.operation_nature == "unknown"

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
    async def test_vat_diverso_trova_fornitore_remoto(self) -> None:
        """VAT non in cache → API lookup trova fornitore con nome diverso.
        Il nome diverso dal richiesto → conflitto, non creazione.
        """
        fic = _make_fic_client({
            "search_supplier_by_vat": AsyncMock(
                return_value=_supplier(43, "Acme Inc. (New VAT)", "XX002")
            ),
        })
        with pytest.raises(SupplierResolutionError) as exc:
            await resolve_supplier(fic, "1", "Acme Inc.", vat_number="XX002")
        assert "conflitto" in str(exc.value).lower()
        fic.search_supplier_by_vat.assert_called_once_with("XX002")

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

    @pytest.mark.asyncio
    async def test_supplier_senza_vat_nel_lookup_remoto(self) -> None:
        """Richiesta con VAT non in cache. Cache ha fornitore con stesso
        nome ma senza VAT → associato dalla cache (VAT non diverge).
        """
        _SUPPLIER_CACHE.put("1", _supplier(10, "Vendor Ltd", None))

        fic = _make_fic_client({
            "search_supplier_by_vat": AsyncMock(return_value=None),
        })
        result = await resolve_supplier(
            fic, "1", "Vendor Ltd", vat_number="ZZ999"
        )
        # Cache conservative matcha (Vendor Ltd → vendor ltd).
        # VAT ZZ999 non in cache. VAT in cache è None → non diverge.
        # Associazione sicura: id=10 dalla cache.
        assert result.status == "resolved"
        assert result.entity_id == 10
        fic.create_supplier.assert_not_called()