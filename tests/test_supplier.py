"""Test del modulo supplier: normalizzazione, cache, risoluzione, ambiguità.

Tutti i test usano fixture sintetiche e mock — nessuna connessione reale.
"""

from __future__ import annotations

from unittest.mock import AsyncMock

import httpx
import pytest

from factum_fic.core.fic_client import FICClient
from factum_fic.core.supplier import (
    SupplierLookupError,
    SupplierResolutionError,
    clear_supplier_cache,
    create_supplier,
    normalize_name,
    resolve_supplier,
    vat_normalized,
)

# ── Helpers mock ──────────────────────────────────────────────────────────────


def _make_fic_client(responses: dict) -> FICClient:
    """Crea un FICClient con metodi mockati."""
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
    return client


def _supplier(id: int, name: str, vat: str | None = None, country: str = "US") -> dict:
    return {"id": id, "name": name, "vat_number": vat, "country_iso": country}


# ── Normalizzazione nomi ─────────────────────────────────────────────────────


class TestNormalizeName:
    def test_strip_inc(self) -> None:
        assert normalize_name("OpenAI, Inc.") == "openai"

    def test_strip_llc_comma(self) -> None:
        """OpenAI, LLC → openai (virgola rimossa, LLC rimosso)."""
        assert normalize_name("OpenAI, LLC") == "openai"

    def test_strip_llc_no_comma(self) -> None:
        """OpenAI LLC → openai."""
        assert normalize_name("OpenAI LLC") == "openai"

    def test_strip_ltd(self) -> None:
        assert normalize_name("Hetzner Online GmbH") == "hetzner online"

    def test_strip_spa(self) -> None:
        """Aruba S.p.A. → aruba (S.p.A. rimosso)."""
        assert normalize_name("Aruba S.p.A.") == "aruba"

    def test_strip_srl(self) -> None:
        assert normalize_name("Test S.r.l.") == "test"

    def test_strip_inc_vs_llc(self) -> None:
        """Società con nomi diversi dopo normalizzazione → diverse."""
        assert normalize_name("OpenAI, Inc.") != normalize_name("Anthropic, Inc.")

    def test_nfkc_compatibility(self) -> None:
        """NFKC: caratteri di compatibilità normalizzati (ﬁ → fi)."""
        result = normalize_name("ﬁrst Corp.")
        # ﬁ viene scomposto in 'fi' da NFKC, poi 'corp' rimosso
        assert "fi" in result  # almeno il componente fi è presente
        assert "corp" not in result  # suffisso rimosso

    def test_punctuation_removed(self) -> None:
        """Punteggiatura varia rimossa."""
        assert normalize_name("Stripe, Inc.") == "stripe"

    def test_amazon_web_services(self) -> None:
        """Amazon Web Services, Inc. → amazon web services (solo Inc. rimosso)."""
        assert normalize_name("Amazon Web Services, Inc.") == "amazon web services"

    def test_multispace(self) -> None:
        """Spazi multipli collassati."""
        assert normalize_name("GitHub   Inc.") == "github"

    def test_empty(self) -> None:
        assert normalize_name("") == ""
        assert normalize_name("   ") == ""

    def test_only_suffix(self) -> None:
        """Solo suffisso → stringa vuota."""
        result = normalize_name("Inc.")
        assert result == "" or result == "inc"


class TestVatNormalized:
    def test_ie_vat(self) -> None:
        assert vat_normalized("IE9927329B") == "IE9927329B"

    def test_de_vat_with_spaces(self) -> None:
        assert vat_normalized(" DE812542575 ") == "DE812542575"

    def test_empty(self) -> None:
        assert vat_normalized(None) == ""
        assert vat_normalized("") == ""

    def test_lowercase(self) -> None:
        assert vat_normalized("ie9927329b") == "IE9927329B"


# ── Cache Lazy (test asincroni) ──────────────────────────────────────────────


class TestSupplierCache:
    @pytest.fixture(autouse=True)
    def _setup(self) -> None:
        clear_supplier_cache()

    @pytest.mark.asyncio
    async def test_cache_miss_by_vat(self) -> None:
        """Cache vuota + VAT non trovato via API → not_found (no errore)."""
        fic = _make_fic_client({
            "search_supplier_by_vat": AsyncMock(return_value=None),
            "search_suppliers_by_name": AsyncMock(return_value=[]),
        })
        # Fornitore sconosciuto ma con dati validi → not_found, non errore
        result = await resolve_supplier(fic, "99999", "Unknown Ltd",
                                        vat_number="XX123")
        assert result.status == "not_found"

    @pytest.mark.asyncio
    async def test_cache_miss_by_name(self) -> None:
        """Cache vuota → nessun hit per nome → not_found."""
        fic = _make_fic_client({
            "search_suppliers_by_name": AsyncMock(return_value=[]),
        })
        result = await resolve_supplier(fic, "99999", "Unknown Vendor")
        assert result.status == "not_found"

    @pytest.mark.asyncio
    async def test_cache_hit_after_create(self) -> None:
        """Dopo create_supplier, resolve trova il fornitore via cache."""
        fic = _make_fic_client({
            "search_supplier_by_vat": AsyncMock(return_value=None),
            "search_suppliers_by_name": AsyncMock(return_value=[]),
            "create_supplier": AsyncMock(
                return_value={"data": {"id": 100, "name": "Nuovo Vendor",
                                        "vat_number": "XX999"}}
            ),
        })
        # Prima crea
        created = await create_supplier(fic, "99999", "Nuovo Vendor",
                                         vat_number="XX999")
        assert created.status == "created"

        # Poi risolvi senza chiamate API (cache deve funzionare)
        fic2 = _make_fic_client({
            "search_supplier_by_vat": AsyncMock(),
            "search_suppliers_by_name": AsyncMock(),
        })
        resolved = await resolve_supplier(fic2, "99999", "Nuovo Vendor",
                                           vat_number="XX999")
        assert resolved.status == "resolved"
        assert resolved.entity_id == 100
        fic2.search_supplier_by_vat.assert_not_called()
        fic2.search_suppliers_by_name.assert_not_called()

    @pytest.mark.asyncio
    async def test_cache_company_isolation(self) -> None:
        """Cache isolata tra company_id diversi.

        Fornitore creato su company 11111: quando si cerca su company 22222,
        la cache non deve restituire hit. La ricerca via API fallisce
        (nessun fornitore), quindi anche name lookup viene fatto.
        """
        # Crea su company 11111
        fic_creator = _make_fic_client({
            "search_supplier_by_vat": AsyncMock(return_value=None),
            "search_suppliers_by_name": AsyncMock(return_value=[]),
            "create_supplier": AsyncMock(
                return_value={"data": {"id": 100, "name": "VendorA",
                                        "vat_number": "XX001"}}
            ),
        })
        await create_supplier(fic_creator, "11111", "VendorA", vat_number="XX001")

        # Altro company_id non deve trovare in cache
        fic2 = _make_fic_client({
            "search_supplier_by_vat": AsyncMock(return_value=None),
            "search_suppliers_by_name": AsyncMock(return_value=[]),
        })
        result = await resolve_supplier(fic2, "22222", "VendorA",
                                         vat_number="XX001")
        assert result.status == "not_found", (
            f"Fornitore non dovrebbe essere in cache per company diversa, "
            f"status={result.status}"
        )
        # VAT lookup: chiamato (non in cache). Name lookup: chiamato
        # (VAT non trovato su questa company).
        fic2.search_supplier_by_vat.assert_called_once()
        fic2.search_suppliers_by_name.assert_called_once()

    @pytest.mark.asyncio
    async def test_cache_updated_after_api_create(self) -> None:
        """Nuovo fornitore trovato via API → cache aggiornata."""
        fic = _make_fic_client({
            "search_supplier_by_vat": AsyncMock(return_value=None),
            "search_suppliers_by_name": AsyncMock(return_value=[
                _supplier(200, "Vendor B", "CH200", "CH"),
            ]),
        })
        resolved = await resolve_supplier(fic, "99999", "Vendor B",
                                           vat_number="CH200")
        assert resolved.status == "resolved"
        assert resolved.entity_id == 200

        # Secondo lookup → cache hit
        fic2 = _make_fic_client({
            "search_supplier_by_vat": AsyncMock(),
            "search_suppliers_by_name": AsyncMock(),
        })
        resolved2 = await resolve_supplier(fic2, "99999", "Vendor B",
                                            vat_number="CH200")
        assert resolved2.status == "resolved"
        assert resolved2.entity_id == 200
        fic2.search_supplier_by_vat.assert_not_called()


# ── Risoluzione fornitori ─────────────────────────────────────────────────────


class TestResolveSupplier:
    @pytest.fixture(autouse=True)
    def _setup(self) -> None:
        clear_supplier_cache()

    @pytest.mark.asyncio
    async def test_openai_llc_vs_openai_llc_comma(self) -> None:
        """OpenAI, LLC vs OpenAI LLC → stesso nome normalizzato → match."""
        fic = _make_fic_client({
            "search_supplier_by_vat": AsyncMock(return_value=None),
            "search_suppliers_by_name": AsyncMock(return_value=[
                _supplier(42, "OpenAI LLC"),
            ]),
        })
        result = await resolve_supplier(fic, "99999", "OpenAI, LLC")
        assert result.status == "resolved"
        assert result.entity_id == 42
        # Deve aver cercato per nome (VAT non fornito)
        fic.search_suppliers_by_name.assert_called_once()
        fic.search_supplier_by_vat.assert_not_called()

    @pytest.mark.asyncio
    async def test_nomi_simili_identificativi_diversi(self) -> None:
        """Due fornitori con nome simile ma VAT diverso → conflitto.

        Il VAT 'LU1234' esiste su FIC ma è associato a 'AWS EMEA SARL',
        non a 'Amazon Web Services Inc.'. Il sistema rileva il conflitto
        e richiede revisione manuale (non matcha automaticamente).
        """
        fic = _make_fic_client({
            "search_supplier_by_vat": AsyncMock(
                return_value=_supplier(50, "AWS EMEA SARL", "LU1234", "LU")
            ),
        })
        with pytest.raises(SupplierResolutionError) as exc:
            await resolve_supplier(
                fic, "99999", "Amazon Web Services Inc.",
                vat_number="LU1234",
            )
        assert "conflitto" in str(exc.value).lower()

    @pytest.mark.asyncio
    async def test_stesso_dominio_entita_giuridiche_differenti(self) -> None:
        """Due entità con nome normalizzato uguale → ambiguità."""
        fic = _make_fic_client({
            "search_supplier_by_vat": AsyncMock(return_value=None),
            "search_suppliers_by_name": AsyncMock(return_value=[
                _supplier(60, "OpenAI OpCo LLC"),
                _supplier(61, "OpenAI Global LLC"),
            ]),
        })
        with pytest.raises(SupplierResolutionError) as exc:
            await resolve_supplier(fic, "99999", "OpenAI, LLC")
        assert "ambiguo" in str(exc.value).lower() or "2" in str(exc.value)

    @pytest.mark.asyncio
    async def test_fornitore_ue_con_vat(self) -> None:
        """Fornitore UE con VAT valido → match via VAT."""
        fic = _make_fic_client({
            "search_supplier_by_vat": AsyncMock(
                return_value=_supplier(70, "Hetzner Online GmbH",
                                        "DE812542575", "DE")
            ),
        })
        result = await resolve_supplier(
            fic, "99999", "Hetzner Online GmbH",
            vat_number="DE812542575",
        )
        assert result.status == "resolved"
        assert result.entity_id == 70
        # Name lookup non deve essere chiamato: VAT matcha
        fic.search_suppliers_by_name.assert_not_called()

    @pytest.mark.asyncio
    async def test_fornitore_extra_ue_senza_vat(self) -> None:
        """Fornitore extra-UE senza VAT → match via nome normalizzato."""
        fic = _make_fic_client({
            "search_supplier_by_vat": AsyncMock(return_value=None),
            "search_suppliers_by_name": AsyncMock(return_value=[
                _supplier(80, "DigitalOcean Inc."),
            ]),
        })
        result = await resolve_supplier(fic, "99999", "DigitalOcean Inc.")
        assert result.status == "resolved"
        assert result.entity_id == 80
        # VAT non fornito: nessuna chiamata VAT, solo nome
        fic.search_supplier_by_vat.assert_not_called()
        fic.search_suppliers_by_name.assert_called()

    @pytest.mark.asyncio
    async def test_piu_candidati_compatibili(self) -> None:
        """Più candidati con nome normalizzato uguale → ambiguità."""
        fic = _make_fic_client({
            "search_supplier_by_vat": AsyncMock(return_value=None),
            "search_suppliers_by_name": AsyncMock(return_value=[
                _supplier(90, "Stripe Inc."),
                _supplier(91, "Stripe Payments Europe Ltd"),
            ]),
        })
        with pytest.raises(SupplierResolutionError) as exc:
            await resolve_supplier(fic, "99999", "Stripe, Inc.")
        assert "ambiguo" in str(exc.value).lower()

    @pytest.mark.asyncio
    async def test_risultati_paginati(self) -> None:
        """Più candidati dalla paginazione FIC → ambiguità."""
        fic = _make_fic_client({
            "search_supplier_by_vat": AsyncMock(return_value=None),
            "search_suppliers_by_name": AsyncMock(return_value=[
                _supplier(100 + i, f"Vendor {i} LLC") for i in range(5)
            ]),
        })
        with pytest.raises(SupplierResolutionError) as exc:
            await resolve_supplier(fic, "99999", "Vendor")
        assert "ambiguo" in str(exc.value).lower()

    @pytest.mark.asyncio
    async def test_assenza_identificativi_sufficienti(self) -> None:
        """Nessun identificativo né nome valido → errore."""
        fic = _make_fic_client({})
        with pytest.raises(SupplierResolutionError) as exc:
            await resolve_supplier(fic, "99999", "", vat_number="")
        assert "insufficienti" in str(exc.value).lower()

    @pytest.mark.asyncio
    async def test_errore_api_durante_lookup(self) -> None:
        """Errore API (ConnectError) durante lookup → SupplierLookupError."""
        fic = _make_fic_client({
            "search_supplier_by_vat": AsyncMock(
                side_effect=httpx.ConnectError("Connection refused")
            ),
        })
        with pytest.raises(SupplierLookupError) as exc:
            await resolve_supplier(fic, "99999", "Test Vendor",
                                    vat_number="XX999")
        assert "API FIC non raggiungibile" in str(exc.value)

    @pytest.mark.asyncio
    async def test_timeout_durante_creazione_fornitore(self) -> None:
        """Timeout API durante create_supplier → SupplierLookupError."""
        fic = _make_fic_client({
            "create_supplier": AsyncMock(
                side_effect=httpx.TimeoutException("Timeout")
            ),
        })
        with pytest.raises(SupplierLookupError) as exc:
            await create_supplier(fic, "99999", "Test Vendor")
        assert "API FIC non raggiungibile" in str(exc.value)

    @pytest.mark.asyncio
    async def test_nome_vuoto_creazione(self) -> None:
        """Nome vuoto in create_supplier → errore."""
        fic = _make_fic_client({})
        with pytest.raises(SupplierResolutionError) as exc:
            await create_supplier(fic, "99999", "")
        assert "nome vuoto" in str(exc.value).lower()

    @pytest.mark.asyncio
    async def test_vat_conflitto_nome_diverso(self) -> None:
        """VAT matcha fornitore con nome diverso → conflitto."""
        fic = _make_fic_client({
            "search_supplier_by_vat": AsyncMock(
                return_value=_supplier(42, "Vendor Inc.", "XX001")
            ),
        })
        with pytest.raises(SupplierResolutionError) as exc:
            await resolve_supplier(fic, "99999", "Nome Completamente Diverso",
                                    vat_number="XX001")
        assert "conflitto" in str(exc.value).lower()


# ── Test classificazione SaaS UE / Extra-UE ────────────────────────────────


class TestSaaSClassification:
    """Verifica che la classificazione SDI sia corretta per SaaS UE ed extra-UE."""

    def test_saas_ue_con_vat(self) -> None:
        """SaaS con sede UE e VAT (Stripe IE, Hetzner DE) → TD18."""
        from factum_fic.core.mapper import Mapper
        from factum_fic.core.models import FactumParseResult

        m = Mapper()
        r = FactumParseResult(supplier_name="Stripe Payments Europe Ltd",
                              supplier_vat="IE3542915EH", supplier_country="IE")
        assert m.classify_self_invoice_type(r).value == "TD18"
        assert m.detect_document_type(r) == "self_invoice"

        r2 = FactumParseResult(supplier_name="Hetzner Online GmbH",
                               supplier_vat="DE812542575", supplier_country="DE")
        assert m.classify_self_invoice_type(r2).value == "TD18"

    def test_saas_extra_ue_senza_vat(self) -> None:
        """SaaS extra-UE senza VAT (AWS US, OpenAI) → TD17."""
        from factum_fic.core.mapper import Mapper
        from factum_fic.core.models import FactumParseResult

        m = Mapper()
        r = FactumParseResult(supplier_name="Amazon Web Services Inc.",
                              supplier_vat="", supplier_country="US")
        assert m.classify_self_invoice_type(r).value == "TD17"
        assert m.detect_document_type(r) == "self_invoice"

    def test_saas_ue_senza_vat(self) -> None:
        """SaaS UE senza VAT (Vercel NL) → TD19."""
        from factum_fic.core.mapper import Mapper
        from factum_fic.core.models import FactumParseResult

        m = Mapper()
        r = FactumParseResult(supplier_name="Vercel Inc.",
                              supplier_vat="", supplier_country="NL")
        assert m.classify_self_invoice_type(r).value == "TD19"

    def test_fornitore_italiano(self) -> None:
        """Fornitore italiano → EXPENSE, non autofattura."""
        from factum_fic.core.mapper import Mapper
        from factum_fic.core.models import FactumParseResult

        m = Mapper()
        r = FactumParseResult(supplier_name="Aruba S.p.A.",
                              supplier_vat="IT01573850516", supplier_country="IT")
        assert m.detect_document_type(r).value == "expense_document"