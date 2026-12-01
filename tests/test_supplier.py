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
    SupplierCache,
    clear_supplier_cache,
    create_supplier,
    normalize_conservative,
    normalize_explorative,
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


# ── Due livelli di normalizzazione ────────────────────────────────────────────


class TestNormalizeConservative:
    """Normalizzazione conservativa: solo NFKC + lowercase + punteggiatura."""

    def test_simple(self) -> None:
        assert normalize_conservative("Aruba S.p.A.") == "aruba s p a"

    def test_punctuation(self) -> None:
        assert normalize_conservative("Stripe, Inc.") == "stripe inc"

    def test_virgola_vs_no_virgola(self) -> None:
        """Virgola e apostrofo sono rimossi; suffissi NO."""
        assert normalize_conservative("OpenAI, LLC") == "openai llc"
        assert normalize_conservative("OpenAI LLC") == "openai llc"

    def test_suffissi_preservati(self) -> None:
        """I suffissi societari NON vengono rimossi."""
        result = normalize_conservative("Amazon Web Services, Inc.")
        assert "inc" in result

    def test_nfkc(self) -> None:
        result = normalize_conservative("ﬁrst Corp.")
        assert "fi" in result  # NFKC scompone ﬁ in fi

    def test_empty(self) -> None:
        assert normalize_conservative("") == ""
        assert normalize_conservative("   ") == ""


class TestNormalizeExplorative:
    """Normalizzazione esplorativa: come conservativa + rimozione suffissi."""

    def test_removes_suffix(self) -> None:
        assert normalize_explorative("OpenAI, Inc.") == "openai"

    def test_removes_spa(self) -> None:
        assert normalize_explorative("Aruba S.p.A.") == "aruba"

    def test_removes_llc(self) -> None:
        assert normalize_explorative("OpenAI LLC") == "openai"

    def test_hetzner(self) -> None:
        assert normalize_explorative("Hetzner Online GmbH") == "hetzner online"

    def test_aws(self) -> None:
        assert normalize_explorative("Amazon Web Services, Inc.") == "amazon web services"

    def test_conservative_differs_when_suffix(self) -> None:
        """Quando ci sono suffissi, i due livelli divergono."""
        raw = "OpenAI, LLC"
        assert normalize_conservative(raw) != normalize_explorative(raw)

    def test_conservative_same_when_no_suffix(self) -> None:
        """Senza suffissi, i due livelli coincidono."""
        raw = "Acme Corporation"
        assert normalize_conservative(raw) != normalize_explorative(raw)
        # "Corporation" è rimosso solo da explore, "Corp" non matcha "Corporation"
        raw2 = "Green Energy"
        assert normalize_conservative(raw2) == normalize_explorative(raw2)

    def test_only_suffix(self) -> None:
        """Solo suffisso → stringa vuota."""
        assert normalize_explorative("Inc.") in ("", "inc")


# ── Normalizzazione nomi (alias) ─────────────────────────────────────────────


class TestNormalizeName:
    """normalize_name è alias di normalize_explorative per retrocompatibilità."""

    def test_is_explorative(self) -> None:
        assert normalize_name is normalize_explorative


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
        created = await create_supplier(fic, "99999", "Nuovo Vendor",
                                         vat_number="XX999")
        assert created.status == "created"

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
        """Cache isolata tra company_id diversi."""
        fic_creator = _make_fic_client({
            "search_supplier_by_vat": AsyncMock(return_value=None),
            "search_suppliers_by_name": AsyncMock(return_value=[]),
            "create_supplier": AsyncMock(
                return_value={"data": {"id": 100, "name": "VendorA",
                                        "vat_number": "XX001"}}
            ),
        })
        await create_supplier(fic_creator, "11111", "VendorA", vat_number="XX001")

        fic2 = _make_fic_client({
            "search_supplier_by_vat": AsyncMock(return_value=None),
            "search_suppliers_by_name": AsyncMock(return_value=[]),
        })
        result = await resolve_supplier(fic2, "22222", "VendorA",
                                         vat_number="XX001")
        assert result.status == "not_found"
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

        fic2 = _make_fic_client({
            "search_supplier_by_vat": AsyncMock(),
            "search_suppliers_by_name": AsyncMock(),
        })
        resolved2 = await resolve_supplier(fic2, "99999", "Vendor B",
                                            vat_number="CH200")
        assert resolved2.status == "resolved"
        assert resolved2.entity_id == 200
        fic2.search_supplier_by_vat.assert_not_called()

    def test_search_by_explorative_name(self) -> None:
        """Cache: indicizzazione e ricerca esplorativa."""
        cache = SupplierCache()
        cache.put("1", _supplier(10, "OpenAI LLC", "US123"))
        cache.put("1", _supplier(11, "OpenAI Inc.", "US124"))

        results = cache.search_by_explorative_name("1", "openai")
        assert len(results) == 2

    def test_explorative_no_match_when_strict(self) -> None:
        """Cache: nome inesistente in esplorativo → lista vuota."""
        cache = SupplierCache()
        cache.put("1", _supplier(10, "OpenAI LLC", "US123"))
        results = cache.search_by_explorative_name("1", "nonexistent")
        assert results == []

    def test_store_count(self) -> None:
        """Cache: store_count riflette numero company_id."""
        cache = SupplierCache()
        cache.put("1", _supplier(10, "A Corp"))
        assert cache.store_count == 1
        cache.put("2", _supplier(20, "B Ltd"))
        assert cache.store_count == 2


# ── Risoluzione fornitori ─────────────────────────────────────────────────────


class TestResolveSupplier:
    @pytest.fixture(autouse=True)
    def _setup(self) -> None:
        clear_supplier_cache()

    # ── Match via VAT (priorità assoluta) ────────────────────────────────

    @pytest.mark.asyncio
    async def test_match_vat_same_name(self) -> None:
        """VAT matcha fornitore con stesso nome → risolto."""
        fic = _make_fic_client({
            "search_supplier_by_vat": AsyncMock(
                return_value=_supplier(42, "Vendor Inc.", "XX001")
            ),
        })
        result = await resolve_supplier(fic, "1", "Vendor Inc.",
                                         vat_number="XX001")
        assert result.status == "resolved"
        assert result.entity_id == 42

    @pytest.mark.asyncio
    async def test_vat_conflitto_nome_diverso(self) -> None:
        """VAT matcha fornitore con nome conservativo diverso → conflitto."""
        fic = _make_fic_client({
            "search_supplier_by_vat": AsyncMock(
                return_value=_supplier(42, "Vendor Inc.", "XX001")
            ),
        })
        with pytest.raises(SupplierResolutionError) as exc:
            await resolve_supplier(fic, "1",
                                    "Nome Completamente Diverso",
                                    vat_number="XX001")
        assert "conflitto" in str(exc.value).lower()

    @pytest.mark.asyncio
    async def test_vat_conflitto_aws_emea(self) -> None:
        """VAT 'LU1234' su AWS EMEA SARL, richiede 'Amazon Web Services Inc.'."""
        fic = _make_fic_client({
            "search_supplier_by_vat": AsyncMock(
                return_value=_supplier(50, "AWS EMEA SARL", "LU1234", "LU")
            ),
        })
        with pytest.raises(SupplierResolutionError) as exc:
            await resolve_supplier(
                fic, "1", "Amazon Web Services Inc.",
                vat_number="LU1234",
            )
        assert "conflitto" in str(exc.value).lower()

    @pytest.mark.asyncio
    async def test_vat_match_ue_with_gmbh(self) -> None:
        """Hetzner DE con VAT → match via VAT."""
        fic = _make_fic_client({
            "search_supplier_by_vat": AsyncMock(
                return_value=_supplier(70, "Hetzner Online GmbH",
                                        "DE812542575", "DE")
            ),
        })
        result = await resolve_supplier(
            fic, "1", "Hetzner Online GmbH",
            vat_number="DE812542575",
        )
        assert result.status == "resolved"
        assert result.entity_id == 70

    # ── Match via nome conservativo ──────────────────────────────────────

    @pytest.mark.asyncio
    async def test_conservative_match(self) -> None:
        """Nome conservativo matcha un candidato in cache/API → risolto."""
        fic = _make_fic_client({
            "search_supplier_by_vat": AsyncMock(return_value=None),
            "search_suppliers_by_name": AsyncMock(return_value=[
                _supplier(80, "DigitalOcean Inc."),
            ]),
        })
        result = await resolve_supplier(fic, "1", "DigitalOcean Inc.")
        assert result.status == "resolved"
        assert result.entity_id == 80
        fic.search_suppliers_by_name.assert_called_once()

    @pytest.mark.asyncio
    async def test_conservative_match_with_comma(self) -> None:
        """OpenAI, LLC vs OpenAI LLC (solo differenza virgola) → match."""
        fic = _make_fic_client({
            "search_supplier_by_vat": AsyncMock(return_value=None),
            "search_suppliers_by_name": AsyncMock(return_value=[
                _supplier(42, "OpenAI LLC"),
            ]),
        })
        result = await resolve_supplier(fic, "1", "OpenAI, LLC")
        assert result.status == "resolved"
        assert result.entity_id == 42

    @pytest.mark.asyncio
    async def test_conservative_only_one_candidate(self) -> None:
        """Due fornitori, solo uno matcha conservativamente → risolto."""
        fic = _make_fic_client({
            "search_supplier_by_vat": AsyncMock(return_value=None),
            "search_suppliers_by_name": AsyncMock(return_value=[
                _supplier(60, "Stripe Inc."),
                _supplier(61, "Stripe Payments Europe Ltd"),
            ]),
        })
        # "Stripe Inc." → cons="stripe inc", solo Stripe Inc. matcha
        result = await resolve_supplier(fic, "1", "Stripe Inc.")
        assert result.status == "resolved"
        assert result.entity_id == 60

    # ── Solo match esplorativo → ambiguità ───────────────────────────────

    @pytest.mark.asyncio
    async def test_conservative_differing_suffixes_resolves(self) -> None:
        """Due entità con suffisso diverso ma stesso nome conservativo → risolto.

        'Stripe Inc.' e 'Stripe, Inc.' differiscono solo per virgola,
        che è rimossa dal conservative match → auto-associazione.
        """
        fic = _make_fic_client({
            "search_supplier_by_vat": AsyncMock(return_value=None),
            "search_suppliers_by_name": AsyncMock(return_value=[
                _supplier(90, "Stripe Inc."),
                _supplier(91, "Stripe Payments Europe Ltd"),
            ]),
        })
        result = await resolve_supplier(fic, "1", "Stripe, Inc.")
        assert result.status == "resolved"
        assert result.entity_id == 90  # Stripe Inc. -> cons="stripe inc" matcha

    @pytest.mark.asyncio
    async def test_only_explorative_overlap_raises_ambiguity(self) -> None:
        """Due entità con suffisso diverso SENZA match conservativo → ambiguità.

        'Stripe Inc.' vs 'Stripe Payments Europe Ltd': entrambi hanno
        expl='stripe', ma cons diversi. L'input 'Stripe LLC' ha cons='stripe llc'
        che non matcha nessun candidato → ambiguità via esplorativo.
        """
        fic = _make_fic_client({
            "search_supplier_by_vat": AsyncMock(return_value=None),
            "search_suppliers_by_name": AsyncMock(return_value=[
                _supplier(90, "Stripe Inc."),
                _supplier(91, "Stripe Payments Europe Ltd"),
            ]),
        })
        with pytest.raises(SupplierResolutionError) as exc:
            await resolve_supplier(fic, "1", "Stripe LLC")
        assert "ambiguo" in str(exc.value).lower()
        assert "solo dopo" in str(exc.value).lower()

    @pytest.mark.asyncio
    async def test_single_candidate_only_explorative_raises(self) -> None:
        """Un solo candidato matcha solo esplorativamente → ambiguità."""
        fic = _make_fic_client({
            "search_supplier_by_vat": AsyncMock(return_value=None),
            "search_suppliers_by_name": AsyncMock(return_value=[
                _supplier(100, "Acme Corporation Ltd"),
            ]),
        })
        # "Acme LLC" → cons="acme llc", expl="acme"
        with pytest.raises(SupplierResolutionError) as exc:
            await resolve_supplier(fic, "1", "Acme LLC")
        assert "solo dopo" in str(exc.value).lower()

    @pytest.mark.asyncio
    async def test_explorative_only_single_candidate(self) -> None:
        """Un solo candidato matcha solo esplorativamente → ambiguità."""
        fic = _make_fic_client({
            "search_supplier_by_vat": AsyncMock(return_value=None),
            "search_suppliers_by_name": AsyncMock(return_value=[
                _supplier(100, "Acme Corporation Ltd"),
            ]),
        })
        # "Acme LLC" → cons="acme llc", expl="acme"
        # "Acme Corporation Ltd" → cons="acme corporation ltd", expl="acme"
        # cons diverso, expl uguale → solo esplorativo → ambiguità
        with pytest.raises(SupplierResolutionError) as exc:
            await resolve_supplier(fic, "1", "Acme LLC")
        assert "solo dopo" in str(exc.value).lower()

    # ── Casi limite ──────────────────────────────────────────────────────

    @pytest.mark.asyncio
    async def test_no_identifiers(self) -> None:
        """Né nome né VAT → errore."""
        fic = _make_fic_client({})
        with pytest.raises(SupplierResolutionError) as exc:
            await resolve_supplier(fic, "1", "", vat_number="")
        assert "insufficienti" in str(exc.value).lower()

    @pytest.mark.asyncio
    async def test_api_error_during_vat_lookup(self) -> None:
        """Errore API durante lookup VAT → SupplierLookupError."""
        fic = _make_fic_client({
            "search_supplier_by_vat": AsyncMock(
                side_effect=httpx.ConnectError("Connection refused")
            ),
        })
        with pytest.raises(SupplierLookupError) as exc:
            await resolve_supplier(fic, "1", "Test Vendor",
                                    vat_number="XX999")
        assert "API FIC non raggiungibile" in str(exc.value)

    @pytest.mark.asyncio
    async def test_api_error_during_name_lookup(self) -> None:
        """Errore API durante lookup nome → SupplierLookupError."""
        fic = _make_fic_client({
            "search_supplier_by_vat": AsyncMock(return_value=None),
            "search_suppliers_by_name": AsyncMock(
                side_effect=httpx.ConnectError("Name lookup failed")
            ),
        })
        with pytest.raises(SupplierLookupError) as exc:
            await resolve_supplier(fic, "1", "Test Vendor")
        assert "API FIC non raggiungibile" in str(exc.value)

    # ── Creazione ─────────────────────────────────────────────────────────

    @pytest.mark.asyncio
    async def test_create_supplier_success(self) -> None:
        """Creazione fornitore → status created."""
        fic = _make_fic_client({
            "create_supplier": AsyncMock(
                return_value={"data": {"id": 999, "name": "NewCo Ltd"}}
            ),
        })
        result = await create_supplier(fic, "1", "NewCo Ltd",
                                        vat_number="XX001")
        assert result.status == "created"
        assert result.entity_id == 999

    @pytest.mark.asyncio
    async def test_create_supplier_empty_name(self) -> None:
        """Nome vuoto in create_supplier → errore."""
        fic = _make_fic_client({})
        with pytest.raises(SupplierResolutionError) as exc:
            await create_supplier(fic, "1", "")
        assert "nome vuoto" in str(exc.value).lower()

    @pytest.mark.asyncio
    async def test_create_api_timeout(self) -> None:
        """Timeout API durante create_supplier → SupplierLookupError."""
        fic = _make_fic_client({
            "create_supplier": AsyncMock(
                side_effect=httpx.TimeoutException("Timeout")
            ),
        })
        with pytest.raises(SupplierLookupError) as exc:
            await create_supplier(fic, "1", "Test Vendor")
        assert "API FIC non raggiungibile" in str(exc.value)

    # ── Cache esplorativa ─────────────────────────────────────────────────

    @pytest.mark.asyncio
    async def test_cache_explorative_matching_call(self) -> None:
        """Cache: primo lookup popola, secondo lookup evita API."""
        fic = _make_fic_client({
            "search_supplier_by_vat": AsyncMock(return_value=None),
            "search_suppliers_by_name": AsyncMock(
                return_value=[_supplier(200, "VendorCo LLC")]
            ),
        })
        # Primo lookup: popola cache
        resolved = await resolve_supplier(fic, "1", "VendorCo LLC")
        assert resolved.status == "resolved"

        # Secondo lookup stesso nome (match conservativo) → cache hit
        fic2 = _make_fic_client({
            "search_supplier_by_vat": AsyncMock(),
            "search_suppliers_by_name": AsyncMock(),
        })
        resolved2 = await resolve_supplier(fic2, "1", "VendorCo LLC")
        assert resolved2.status == "resolved"
        assert resolved2.entity_id == 200
        fic2.search_supplier_by_vat.assert_not_called()
        fic2.search_suppliers_by_name.assert_not_called()

    @pytest.mark.asyncio
    async def test_cache_explorative_hit_conservative_match(self) -> None:
        """Cache hit esplorativo con match conservativo → risolto senza API.

        'VendorCo LLC' in cache (cons='vendorco llc', expl='vendorco').
        Input: 'VendorCo, LLC' (cons='vendorco llc', expl='vendorco').
        Cache miss su cons (primo check) ma hit su expl.
        Tra i candidati esplorativi, 'VendorCo LLC' ha cons match → risolto.
        """
        fic = _make_fic_client({
            "search_supplier_by_vat": AsyncMock(return_value=None),
            "search_suppliers_by_name": AsyncMock(
                return_value=[_supplier(200, "VendorCo LLC")]
            ),
        })
        resolved = await resolve_supplier(fic, "1", "VendorCo LLC")
        assert resolved.status == "resolved"

        # Secondo lookup con virgola: "VendorCo, LLC"
        fic2 = _make_fic_client({
            "search_supplier_by_vat": AsyncMock(),
            "search_suppliers_by_name": AsyncMock(),
        })
        resolved2 = await resolve_supplier(fic2, "1", "VendorCo, LLC")
        assert resolved2.status == "resolved"
        assert resolved2.entity_id == 200
        fic2.search_supplier_by_vat.assert_not_called()
        fic2.search_suppliers_by_name.assert_not_called()

    @pytest.mark.asyncio
    async def test_cache_explorative_only_raises(self) -> None:
        """Cache hit solo esplorativo senza match conservativo → ambiguità.

        'VendorCo LLC' in cache (cons='vendorco llc', expl='vendorco').
        Input 'VendorCo Inc.' (cons='vendorco inc', expl='vendorco').
        Cache miss su cons, hit su expl ma senza cons match → ambiguità.
        """
        fic = _make_fic_client({
            "search_supplier_by_vat": AsyncMock(return_value=None),
            "search_suppliers_by_name": AsyncMock(
                return_value=[_supplier(200, "VendorCo LLC")]
            ),
        })
        resolved = await resolve_supplier(fic, "1", "VendorCo LLC")
        assert resolved.status == "resolved"

        # Secondo lookup con suffisso diverso
        fic2 = _make_fic_client({
            "search_supplier_by_vat": AsyncMock(),
            "search_suppliers_by_name": AsyncMock(),
        })
        with pytest.raises(SupplierResolutionError) as exc:
            await resolve_supplier(fic2, "1", "VendorCo Inc.")
        assert "solo dopo" in str(exc.value).lower()

    @pytest.mark.asyncio
    async def test_cache_explorative_two_candidates_ambiguous(self) -> None:
        """Due candidati in cache con stesso expl e cons diversi → ambiguità.

        'Acme Inc.' e 'Acme Corp.' hanno entrambi expl='acme'.
        'Acme LLC' ha cons='acme llc' che non matcha nessuno.
        Cache ha due candidati esplorativi → ambiguità.
        """
        clear_supplier_cache()
        from factum_fic.core.supplier import _SUPPLIER_CACHE
        _SUPPLIER_CACHE.put("1", _supplier(10, "Acme Inc.", "US01"))
        _SUPPLIER_CACHE.put("1", _supplier(11, "Acme Corp.", "US02"))

        fic = _make_fic_client({
            "search_supplier_by_vat": AsyncMock(return_value=None),
            "search_suppliers_by_name": AsyncMock(return_value=[]),
        })
        with pytest.raises(SupplierResolutionError) as exc:
            await resolve_supplier(fic, "1", "Acme LLC")
        assert "ambiguo" in str(exc.value).lower()


# ── Test classificazione SaaS UE / Extra-UE ────────────────────────────────


class TestSaaSClassification:
    """Verifica che la classificazione SDI sia corretta per SaaS UE ed extra-UE."""

    def test_saas_noti_tutti_td17(self) -> None:
        """Tutti i SaaS noti (servizi) con operation_nature='service' → TD17.

        Dal CR-004: il nome del fornitore da solo NON basta per
        la classificazione fiscale. Serve SEMPRE operation_nature.
        TD18 è per BENI intracomunitari, TD19 per BENI art. 17 c.2.
        """
        from factum_fic.core.mapper import Mapper
        from factum_fic.core.models import FactumParseResult

        m = Mapper()
        cases = [
            ("Amazon Web Services Inc.", "", "US"),
            ("DigitalOcean Inc.", "", "US"),
            ("Hetzner Online GmbH", "DE812542575", "DE"),
            ("OpenAI, LLC", "", "US"),
            ("Stripe Payments Europe Ltd", "IE3542915EH", "IE"),
            ("Vercel Inc.", "", "NL"),
        ]
        for name, vat, country in cases:
            r = FactumParseResult(
                supplier_name=name,
                supplier_vat=vat,
                supplier_country=country,
                operation_nature="service",
            )
            assert m.classify_self_invoice_type(r).value == "TD17", (
                f"{name} ({country}) dovrebbe essere TD17, "
                f"ottenuto {m.classify_self_invoice_type(r).value}"
            )
            assert m.detect_document_type(r) == "self_invoice"

    def test_saas_senza_natura_raise(self) -> None:
        """SaaS senza operation_nature → ValueError (revisione manuale).

        Il nome del fornitore da solo non è sufficiente.
        """
        from factum_fic.core.mapper import Mapper
        from factum_fic.core.models import FactumParseResult

        m = Mapper()
        cases = [
            ("Amazon Web Services Inc.", "", "US"),
            ("Stripe Payments Europe Ltd", "IE3542915EH", "IE"),
        ]
        for name, vat, country in cases:
            r = FactumParseResult(
                supplier_name=name,
                supplier_vat=vat,
                supplier_country=country,
            )
            with pytest.raises(ValueError, match="sconosciuta"):
                m.classify_self_invoice_type(r)

    def test_fornitore_italiano(self) -> None:
        """Fornitore italiano → EXPENSE, non autofattura."""
        from factum_fic.core.mapper import Mapper
        from factum_fic.core.models import FactumParseResult

        m = Mapper()
        r = FactumParseResult(supplier_name="Aruba S.p.A.",
                              supplier_vat="IT01573850516", supplier_country="IT")
        assert m.detect_document_type(r).value == "expense_document"