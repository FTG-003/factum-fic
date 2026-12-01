"""Supplier resolution: lookup-or-create con normalizzazione e cache.

Separato dal client FIC per isolare la logica di business
(aliasing, normalizzazione, ambiguità) dal trasporto HTTP.

Principi:
- Identificativi fiscali (VAT number) hanno priorità assoluta per il match.
- Il nome è usato solo come *candidatura*, mai come prova sufficiente.
- Suffissi societari e punteggiatura vengono rimossi per la normalizzazione,
  ma l'associazione è validata sull'identificativo fiscale.
- Più candidati plausibili → sospensione e richiesta revisione manuale.
- Cache lazy per company_id (RAM, singola run).
"""

from __future__ import annotations

import logging
import re
import unicodedata
from typing import Any

from factum_fic.core.fic_client import FICClient
from factum_fic.core.models import (
    FICCreateSupplierRequest,
)

logger = logging.getLogger(__name__)

# ── Pattern di normalizzazione ───────────────────────────────────────────────

# Suffissi societari comuni (ordinati per lunghezza decrescente per match greedy)
_COMPANY_SUFFIXES = (
    r" società per azioni| s\.?p\.?a\.?"
    r"| società a responsabilità limitata| s\.?r\.?l\.?| s\.?r\.?l\.?\s+s\.?"
    r"| limited liability company| l\.?l\.?c\.?"
    r"| incorporated| inc\.?"
    r"| corporation| corp\.?"
    r"| limited| ltd\.?"
    r"| gmbh| g\.m\.b\.h\.?"
    r"| ag\b"
    r"| llc"
    r"| plc"
    r"| s\.p\.a\.?"
    r"| s\.r\.l\.?"
    r"| s\.a\.s\.?"
    r"| s\.à\.r\.l\.?"
    r"| e\.u\.?"
    r"| n\.v\.?"
    r"| b\.v\.?"
    r"| co\."
    r"| \bgroup\b"
    r"| \bholding\b"
)

_RE_COMPANY_SUFFIX = re.compile(_COMPANY_SUFFIXES, re.IGNORECASE)
# Punteggiatura da rimuovere (dentro la stringa, non apostrofi)
_RE_PUNCTUATION = re.compile(r'[,\\.;:!?()\[\]{}"\'`´‘’""„“«»]')
# Spazi multipli
_RE_MULTISPACE = re.compile(r"\s+")


def normalize_name(raw: str) -> str:
    """Normalizza un nome fornitore per matching fuzzy deterministico.

    1. Unicode NFKC (compatibilità: ™ → tm, ² → 2, ﬁ → fi)
    2. Lowercase
    3. Rimozione suffissi societari (con punti interni: S.p.A., GmbH, Inc., LLC)
       PRIMA della punteggiatura generica, cosí ``S.p.A.`` viene rimosso
       e non lascia residui ``s p a``.
    4. Rimozione punteggiatura residua (virgole, trattini)
    5. Strip + spazi singoli

    Args:
        raw: Nome fornitore originale.

    Returns:
        Stringa normalizzata per matching, vuota se l'input è vuoto.
    """
    if not raw or not raw.strip():
        return ""
    # 1. Unicode NFKC — ™ → tm, ² → 2, ﬁ → fi
    s = unicodedata.normalize("NFKC", raw.strip())
    # 2. Lowercase
    s = s.lower()
    # 3. Rimozione suffissi societari (matcha sia "inc." che "s.p.a." che "gmbh")
    s = _RE_COMPANY_SUFFIX.sub(" ", s)
    # 4. Rimozione punteggiatura residua
    s = _RE_PUNCTUATION.sub(" ", s)
    # 5. Spazi multipli + strip
    s = _RE_MULTISPACE.sub(" ", s).strip()
    return s


def vat_normalized(vat: str | None) -> str:
    """Normalizza partita IVA: uppercase + rimozione spazi.

    Args:
        vat: Partita IVA raw (es. " ie9927329B  ").

    Returns:
        Stringa normalizzata (es. "IE9927329B") o stringa vuota.
    """
    if not vat:
        return ""
    return unicodedata.normalize("NFKC", vat.strip()).upper().replace(" ", "")


# ── Risultato della risoluzione ──────────────────────────────────────────────


class SupplierResolution:
    """Esito della risoluzione di un fornitore.

    Attributes:
        entity_id: ID del fornitore su FIC, o None se non risolto.
        supplier_name: Nome fornitore (da FIC o dalla richiesta).
        status: "resolved", "created", "ambiguous", "insufficient".
        candidates: Lista candidati in caso di ambiguità.
        message: Messaggio descrittivo.
    """

    def __init__(
        self,
        entity_id: int | None = None,
        supplier_name: str = "",
        status: str = "resolved",
        candidates: list[dict[str, Any]] | None = None,
        message: str = "",
    ) -> None:
        self.entity_id = entity_id
        self.supplier_name = supplier_name
        self.status = status
        self.candidates = candidates or []
        self.message = message


class SupplierResolutionError(Exception):
    """Errore risolvibile: fornitore ambiguo, dati insufficienti, conflitto.

    Attributes:
        candidates: Lista di fornitori candidati (in caso di ambiguità).
    """

    def __init__(self, message: str, candidates: list[dict[str, Any]] | None = None) -> None:
        super().__init__(message)
        self.candidates = candidates or []


class SupplierLookupError(Exception):
    """Errore tecnico: API FIC non raggiungibile o timeout durante lookup."""


# ── Cache lazy fornitori ─────────────────────────────────────────────────────


class SupplierCache:
    """Cache lazy dei fornitori FIC per company_id (RAM, singola run).

    La cache NON precarica tutti i fornitori. Ogni company_id ha una cache
    separata. I fornitori vengono inseriti nella cache quando vengono
    incontrati per la prima volta (lazy). Dopo una creazione, il nuovo
    fornitore viene aggiunto alla cache.

    Metodi:
        get(company_id, supplier_id) → dict | None
        search_by_vat(company_id, vat_normalized) → dict | None
        search_by_normalized_name(company_id, name_normalized) → list[dict]
        put(company_id, supplier_data) → None
        clear(company_id) → None
    """

    def __init__(self) -> None:
        # company_id → { supplier_id: { ... }, _by_vat: { vat_norm: id }, _by_name: { name_norm: [id] } }
        self._stores: dict[int | str, dict[str, Any]] = {}

    def _store(self, company_id: int | str) -> dict[str, Any]:
        if company_id not in self._stores:
            self._stores[company_id] = {
                "_by_id": {},
                "_by_vat": {},
                "_by_name": {},
            }
        return self._stores[company_id]

    def get(self, company_id: int | str, supplier_id: int | str) -> dict[str, Any] | None:
        """Recupera un fornitore per ID dalla cache."""
        return self._store(company_id)["_by_id"].get(str(supplier_id))

    def search_by_vat(self, company_id: int | str, vat_norm: str) -> dict[str, Any] | None:
        """Cerca per partita IVA normalizzata. Match esatto."""
        if not vat_norm:
            return None
        sid = self._store(company_id)["_by_vat"].get(vat_norm)
        if sid:
            return self._store(company_id)["_by_id"].get(str(sid))
        return None

    def search_by_normalized_name(
        self, company_id: int | str, name_norm: str
    ) -> list[dict[str, Any]]:
        """Cerca per nome normalizzato. Restituisce tutti i candidati."""
        if not name_norm:
            return []
        sids = self._store(company_id)["_by_name"].get(name_norm, [])
        store = self._store(company_id)["_by_id"]
        return [store[str(sid)] for sid in sids if str(sid) in store]

    def put(self, company_id: int | str, supplier_data: dict[str, Any]) -> None:
        """Inserisce/aggiorna un fornitore nella cache."""
        sid = str(supplier_data.get("id"))
        if not sid:
            logger.warning("SupplierCache.put: supplier senza id, skip")
            return
        store = self._store(company_id)
        store["_by_id"][sid] = supplier_data

        # Indicizza per VAT
        vat = vat_normalized(supplier_data.get("vat_number"))
        if vat:
            store["_by_vat"][vat] = sid

        # Indicizza per nome normalizzato (accumula)
        name_norm = normalize_name(supplier_data.get("name", ""))
        if name_norm:
            existing = store["_by_name"].setdefault(name_norm, [])
            if sid not in existing:
                existing.append(sid)

    def clear(self, company_id: int | str) -> None:
        """Svuota la cache per un company_id."""
        self._stores.pop(company_id, None)


# Cache singleton (globale al processo, singola run)
_SUPPLIER_CACHE = SupplierCache()


# ── Funzione principale di risoluzione ────────────────────────────────────────


async def resolve_supplier(
    fic: FICClient,
    company_id: int | str,
    supplier_name: str,
    vat_number: str | None = None,
    country_iso: str = "",
    address: str = "",
) -> SupplierResolution:
    """Risolve un fornitore su FIC: lookup-or-create con normalizzazione e cache.

    Strategia:
    1. **VAT number**: se fornito, match esatto (normalizzato) — priorità assoluta.
       Se il VAT matcha un fornitore diverso dal nome, è un conflitto → ambiguità.
    2. **Nome normalizzato**: se non c'è VAT, cerca per nome normalizzato.
       - 0 candidati → fornitore non trovato (procedi a creazione)
       - 1 candidato → risolto
       - 2+ candidati → ambiguità (richiede revisione manuale)
    3. **Nessun identificativo** → dati insufficienti (blocca, richiede revisione)

    Errori API (timeout, 5xx) sollevano SupplierLookupError — mai interpretati
    come "fornitore assente".

    Args:
        fic: Client FIC inizializzato.
        company_id: ID azienda FIC.
        supplier_name: Nome fornitore (dall'estrazione).
        vat_number: Partita IVA / VAT number (opzionale).
        country_iso: Codice ISO paese fornitore (opzionale).
        address: Indirizzo fornitore (opzionale).

    Returns:
        SupplierResolution con entity_id e supplier_name risolti.

    Raises:
        SupplierResolutionError: Se il fornitore è ambiguo o dati insufficienti.
        SupplierLookupError: Se le API FIC non sono raggiungibili.
    """
    # ── Passo 0: dati minimi ──────────────────────────────────────────────
    raw_name = (supplier_name or "").strip()
    raw_vat = (vat_number or "").strip()
    if not raw_name and not raw_vat:
        raise SupplierResolutionError(
            "Dati insufficienti per identificare il fornitore: "
            "né nome né partita IVA disponibili."
        )

    # ── Passo 1: cache check ──────────────────────────────────────────────
    vat_norm = vat_normalized(raw_vat)
    name_norm = normalize_name(raw_name)

    if vat_norm:
        cached = _SUPPLIER_CACHE.search_by_vat(company_id, vat_norm)
        if cached:
            logger.debug("Cache HIT (VAT): %s → id=%s", vat_norm, cached.get("id"))
            fic_name = (cached.get("name") or "").strip()
            return SupplierResolution(
                entity_id=cached["id"],
                supplier_name=fic_name or raw_name,
                status="resolved",
            )

    if name_norm:
        cached_list = _SUPPLIER_CACHE.search_by_normalized_name(company_id, name_norm)
        if len(cached_list) == 1:
            cached = cached_list[0]
            logger.debug(
                "Cache HIT (name): %s → id=%s", name_norm, cached.get("id")
            )
            fic_name = (cached.get("name") or "").strip()
            return SupplierResolution(
                entity_id=cached["id"],
                supplier_name=fic_name or raw_name,
                status="resolved",
            )
        if len(cached_list) > 1:
            logger.warning(
                "Cache AMBIGUOUS: %s → %d candidati",
                name_norm, len(cached_list),
            )
            raise SupplierResolutionError(
                f"Fornitore ambiguo: '{raw_name}' corrisponde a {len(cached_list)} "
                f"fornitori in cache. Revisione manuale richiesta.",
                candidates=cached_list,
            )

    # ── Passo 2: lookup per VAT number (sempre, anche se già fallito in cache) ──
    if vat_norm:
        try:
            fic_result = await fic.search_supplier_by_vat(vat_norm)
        except Exception as exc:
            raise SupplierLookupError(
                f"API FIC non raggiungibile durante lookup VAT '{vat_norm}': {exc}"
            ) from exc

        if fic_result:
            # Verifica che il nome normalizzato sia compatibile
            fic_name = (fic_result.get("name") or "").strip()
            fic_name_norm = normalize_name(fic_name)
            if name_norm and fic_name_norm and name_norm != fic_name_norm:
                # Conflitto: il VAT matcha ma il nome è completamente diverso
                logger.warning(
                    "VAT CONFLICT: '%s' (VAT=%s) ha nome FIC '%s' (norm='%s') "
                    "diverso dal nome richiesto '%s' (norm='%s')",
                    raw_name, vat_norm, fic_name, fic_name_norm,
                    raw_name, name_norm,
                )
                raise SupplierResolutionError(
                    f"Conflitto identificativo: il VAT '{vat_norm}' è associato "
                    f"a '{fic_name}' su FIC, ma il documento indica '{raw_name}'. "
                    f"Revisione manuale richiesta.",
                )
            _SUPPLIER_CACHE.put(company_id, fic_result)
            return SupplierResolution(
                entity_id=fic_result["id"],
                supplier_name=fic_name or raw_name,
                status="resolved",
            )

    # ── Passo 3: lookup per nome normalizzato ─────────────────────────────
    if name_norm:
        try:
            fic_results = await fic.search_suppliers_by_name(name_norm)
        except Exception as exc:
            raise SupplierLookupError(
                f"API FIC non raggiungibile durante lookup nome '{raw_name}': {exc}"
            ) from exc

        if len(fic_results) == 1:
            supplier = fic_results[0]
            _SUPPLIER_CACHE.put(company_id, supplier)
            fic_name = (supplier.get("name") or "").strip()
            logger.info("Supplier '%s' risolto per nome: id=%s", raw_name, supplier["id"])
            return SupplierResolution(
                entity_id=supplier["id"],
                supplier_name=fic_name or raw_name,
                status="resolved",
            )

        if len(fic_results) > 1:
            # Più candidati con nomi normalizzati identici → ambiguità
            logger.warning(
                "Supplier AMBIGUOUS: '%s' (norm='%s') → %d candidati: %s",
                raw_name, name_norm, len(fic_results),
                [f"id={s.get('id')} name={s.get('name')}" for s in fic_results],
            )
            raise SupplierResolutionError(
                f"Fornitore ambiguo: '{raw_name}' corrisponde a {len(fic_results)} "
                f"fornitori su FIC. Revisione manuale richiesta.",
                candidates=fic_results,
            )

    # ── Passo 4: dati insufficienti ───────────────────────────────────────
    if not vat_norm and not name_norm:
        raise SupplierResolutionError(
            f"Dati insufficienti per identificare '{raw_name}': "
            f"nessun identificativo fiscale e nome non normalizzabile."
        )

    # ── Passo 5: non trovato, pronto per creazione ────────────────────────
    return SupplierResolution(
        entity_id=None,
        supplier_name=raw_name,
        status="not_found",
        message=f"Fornitore '{raw_name}' non trovato su FIC. Creazione necessaria.",
    )


async def create_supplier(
    fic: FICClient,
    company_id: int | str,
    name: str,
    vat_number: str | None = None,
    country_iso: str = "",
    address: str = "",
) -> SupplierResolution:
    """Crea un fornitore su FIC e aggiorna la cache.

    Args:
        fic: Client FIC.
        company_id: ID azienda.
        name: Nome fornitore.
        vat_number: Partita IVA (opzionale).
        country_iso: Codice ISO paese.
        address: Indirizzo (opzionale).

    Returns:
        SupplierResolution con entity_id e status "created".

    Raises:
        SupplierResolutionError: Se la creazione fallisce per dati invalidi.
        SupplierLookupError: Se l'API non è raggiungibile.
    """
    if not name or not name.strip():
        raise SupplierResolutionError(
            "Impossibile creare fornitore: nome vuoto."
        )

    req = FICCreateSupplierRequest(
        name=name.strip(),
        vat_number=vat_number.strip() if vat_number else None,
        country_iso=country_iso.strip().upper() if country_iso else "XX",
        address=address.strip() if address else None,
        entity_type="company",
    )

    try:
        created = await fic.create_supplier(req)
    except Exception as exc:
        raise SupplierLookupError(
            f"API FIC non raggiungibile durante creazione fornitore "
            f"'{name}': {exc}"
        ) from exc

    supplier_data = created.get("data", {})
    supplier_id = supplier_data.get("id")
    if not supplier_id:
        raise SupplierResolutionError(
            f"FIC ha risposto alla creazione di '{name}' ma senza id: "
            f"{str(created)[:200]}"
        )

    _SUPPLIER_CACHE.put(company_id, supplier_data)
    logger.info("Supplier '%s' creato su FIC: id=%s", name, supplier_id)
    return SupplierResolution(
        entity_id=supplier_id,
        supplier_name=name.strip(),
        status="created",
        message=f"Fornitore '{name}' creato con id={supplier_id}.",
    )


def clear_supplier_cache(company_id: int | str | None = None) -> None:
    """Svuota la cache fornitori.

    Args:
        company_id: Se specificato, svuota solo per quel company_id.
                    Se None, svuota tutta la cache.
    """
    if company_id is not None:
        _SUPPLIER_CACHE.clear(company_id)
    else:
        _SUPPLIER_CACHE._stores.clear()