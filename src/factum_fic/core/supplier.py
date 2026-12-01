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


def _normalize_base(raw: str) -> str:
    """Base comune a tutte le normalizzazioni: NFKC + lowercase + spazio unico."""
    if not raw or not raw.strip():
        return ""
    s = unicodedata.normalize("NFKC", raw.strip())
    s = s.lower()
    s = _RE_MULTISPACE.sub(" ", s)
    return s


def normalize_conservative(raw: str) -> str:
    """Normalizzazione conservativa: solo adattamenti innocui.

    1. Unicode NFKC (compatibilità: ™ → tm, ² → 2, ﬁ → fi)
    2. Lowercase
    3. Rimozione punteggiatura (virgole, punti interni — preserva apostrofi)
    4. Rimozione spazi multipli + strip

    NON rimuove suffissi societari. Questa normalizzazione è usata per
    l'auto-associazione: due nomi che matchano in modo conservativo sono
    considerati la stessa entità.

    Args:
        raw: Nome fornitore originale.

    Returns:
        Stringa normalizzata conservativamente, vuota se l'input è vuoto.
    """
    if not raw or not raw.strip():
        return ""
    s = unicodedata.normalize("NFKC", raw.strip())
    s = s.lower()
    s = _RE_PUNCTUATION.sub(" ", s)
    s = _RE_MULTISPACE.sub(" ", s).strip()
    return s


def normalize_explorative(raw: str) -> str:
    """Normalizzazione esplorativa: come conservativa + rimozione suffissi societari.

    1. Unicode NFKC
    2. Lowercase
    3. Rimozione suffissi societari (Inc., LLC, GmbH, S.p.A., ecc.)
       PRIMA della punteggiatura generica, cosí ``S.p.A.`` viene rimosso
       prima che i punti vengano rimossi.
    4. Rimozione punteggiatura residua
    5. Strip + spazi singoli

    Questa normalizzazione è usata per ESPANDERE la ricerca (trovare
    candidati), MA non è sufficiente per autorizzare un'associazione
    automatica: due nomi diversi ("Acme LLC" vs "Acme Inc") potrebbero
    normalizzarsi allo stesso valore ("acme") pur essendo entità diverse.

    Per l'auto-associazione serve SEMPRE la conferma via VAT number
    oppure la corrispondenza su ``normalize_conservative``.
    """
    if not raw or not raw.strip():
        return ""
    s = unicodedata.normalize("NFKC", raw.strip())
    s = s.lower()
    s = _RE_COMPANY_SUFFIX.sub(" ", s)
    s = _RE_PUNCTUATION.sub(" ", s)
    s = _RE_MULTISPACE.sub(" ", s).strip()
    return s


# Alias per retrocompatibilità
normalize_name = normalize_explorative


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
        self._stores: dict[int | str, dict[str, Any]] = {}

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

    def search_by_explorative_name(
        self, company_id: int | str, name_explorative: str
    ) -> list[dict[str, Any]]:
        """Cerca per nome esplorativo (con suffissi rimossi).

        Restituisce tutti i fornitori il cui nome esplorativo corrisponde.
        Questi sono candidati, ma l'associazione deve essere confermata
        tramite VAT o conservative match.
        """
        if not name_explorative:
            return []
        store = self._store(company_id)
        sids = store.get("_by_explorative", {}).get(name_explorative, [])
        by_id = store.get("_by_id", {})
        return [by_id[str(sid)] for sid in sids if str(sid) in by_id]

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

        # Indicizza per nome CONSERVATIVO (per auto-associazione)
        name_cons = normalize_conservative(supplier_data.get("name", ""))
        if name_cons:
            existing = store["_by_name"].setdefault(name_cons, [])
            if sid not in existing:
                existing.append(sid)

        # Indicizza per nome ESPLORATIVO (per espansione ricerca)
        name_expl = normalize_explorative(supplier_data.get("name", ""))
        if name_expl and name_expl != name_cons:
            existing_expl = store["_by_explorative"].setdefault(name_expl, [])
            if sid not in existing_expl:
                existing_expl.append(sid)

    def _ensure_store(self, company_id: int | str) -> dict:
        """Crea struttura store se non esiste, con tutti gli indici."""
        if company_id not in self._stores:
            self._stores[company_id] = {
                "_by_id": {},
                "_by_vat": {},
                "_by_name": {},
                "_by_explorative": {},
            }
        return self._stores[company_id]

    def _store(self, company_id: int | str) -> dict:
        return self._ensure_store(company_id)

    def clear(self, company_id: int | str) -> None:
        """Svuota la cache per un company_id."""
        self._stores.pop(company_id, None)

    @property
    def store_count(self) -> int:
        """Numero di company_id in cache."""
        return len(self._stores)


# Cache singleton (globale al processo, singola run)
_SUPPLIER_CACHE = SupplierCache()


# ── Helper di compatibilità identità ────────────────────────────────────────


def _check_identity_compatibility(
    candidate: dict[str, Any],
    *,
    vat_norm: str,
    name_cons: str,
    country_iso: str,
) -> tuple[str, str]:
    """Verifica la compatibilità tra un candidato fornitore e i dati richiesti.

    Centralizza tutti i controlli d'identità (VAT, nome conservativo, paese)
    per garantire che cache e lookup remoto adottino le stesse regole.

    Args:
        candidate: Dizionario fornitore (cache o remoto).
        vat_norm: VAT richiesto normalizzato (stringa vuota se non fornito).
        name_cons: Nome richiesto normalizzato conservativamente.
        country_iso: Paese richiesto (stringa vuota se non fornito).

    Returns:
        (status, message) dove status è:
        - "ok": identità compatibile
        - "conflict_name": VAT matcha ma nome conservativo diverge
        - "conflict_country": VAT matcha ma paese diverge
        - "unknown_vat": VAT richiesto ma candidato senza VAT → serve verifica
        - "vat_mismatch": VAT richiesto diverso dal VAT candidato
        - "no_vat": nessun VAT né richiesto né in candidato, solo nome matcha
    """
    c_vat = vat_normalized(candidate.get("vat_number"))
    c_name_cons = normalize_conservative(candidate.get("name", ""))
    c_country = (candidate.get("country_iso") or "").strip().upper()
    req_country = country_iso.strip().upper() if country_iso else ""

    # 1. Se VAT richiesto e candidato ha VAT: devono coincidere
    if vat_norm and c_vat:
        if c_vat != vat_norm:
            return ("vat_mismatch",
                    f"VAT candidato '{c_vat}' ≠ richiesto '{vat_norm}'")
        # VAT matcha → verifica nome
        if name_cons and c_name_cons and c_name_cons != name_cons:
            return ("conflict_name",
                    f"VAT '{vat_norm}' associato a '{candidate.get("name")}' "
                    f"(cons='{c_name_cons}'), ma richiesto '{name_cons}'")
        # Verifica paese
        if req_country and c_country and c_country != req_country:
            return ("conflict_country",
                    f"VAT '{vat_norm}' ha paese '{c_country}' ma richiesto '{req_country}'")
        return ("ok", "VAT match + nome/paese compatibili")

    # 2. VAT richiesto ma candidato SENZA VAT → identità sconosciuta
    if vat_norm and not c_vat:
        return ("unknown_vat",
                f"VAT richiesto '{vat_norm}' ma candidato senza partita IVA")

    # 3. Nessun VAT richiesto: verifica nome conservativo
    if name_cons and c_name_cons:
        if c_name_cons != name_cons:
            # Nome diverso — non può essere lo stesso fornitore
            return ("conflict_name",
                    f"Nome candidato '{candidate.get("name")}' (cons='{c_name_cons}') "
                    f"≠ richiesto '{name_cons}'")
        # Nome matcha — verifica paese se fornito
        if req_country and c_country and c_country != req_country:
            return ("conflict_country",
                    f"Fornitore '{candidate.get("name")}' ha paese '{c_country}' "
                    f"ma richiesto '{req_country}'")
        return ("no_vat",
                f"Solo nome conservativo matcha (nessun VAT)")

    # 4. Nessun identificativo utile
    return ("conflict_name", "Nessun dato compatibile")


async def resolve_supplier(
    fic: FICClient,
    company_id: int | str,
    supplier_name: str,
    vat_number: str | None = None,
    country_iso: str = "",
    address: str = "",
) -> SupplierResolution:
    """Risolve un fornitore su FIC: lookup-or-create con normalizzazione e cache.

    Strategia in ordine di priorità:
    1. **VAT number**: se fornito, match esatto (normalizzato) — priorità assoluta.
       Se il VAT matcha un fornitore con nome diverso, è un conflitto → ambiguità.
    2. **Nome conservativo**: cache check (no suffissi rimossi). Se matcha
       esattamente, auto-associazione sicura.
    3. **Nome esplorativo**: cache check (suffissi rimossi). Se matcha,
       richiede verifica aggiuntiva (VAT o country check).
    4. **API lookup per VAT**: se non in cache, cerca su FIC per VAT.
    5. **API lookup per nome (esplorativo)**: cerca candidati su FIC.
       - 1 candidato con conservative match → risolto.
       - 1 candidato solo esplorativo → ambiguità (richiede revisione).
       - 2+ candidati → ambiguità.
    6. **Nessun identificativo** → dati insufficienti.

    Errori API (timeout, 5xx) sollevano SupplierLookupError — mai interpretati
    come "fornitore assente".

    Args:
        fic: Client FIC inizializzato.
        company_id: ID azienda FIC.
        supplier_name: Nome fornitore.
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

    # ── Preparazione normalizzazioni ──────────────────────────────────────
    vat_norm = vat_normalized(raw_vat)
    name_cons = normalize_conservative(raw_name)
    name_expl = normalize_explorative(raw_name)

    # ── Passo 1: cache check (tutti i controlli usano _check_identity_compatibility) ──
    # 1a. Cache per VAT (priorità assoluta)
    if vat_norm:
        cached = _SUPPLIER_CACHE.search_by_vat(company_id, vat_norm)
        if cached:
            status_ident, msg = _check_identity_compatibility(
                cached, vat_norm=vat_norm, name_cons=name_cons, country_iso=country_iso,
            )
            if status_ident == "ok":
                logger.debug("Cache HIT (VAT): %s → id=%s", vat_norm, cached.get("id"))
                fic_name = (cached.get("name") or "").strip()
                return SupplierResolution(
                    entity_id=cached["id"],
                    supplier_name=fic_name or raw_name,
                    status="resolved",
                )
            # Conflitti sul VAT cache hit sono bloccanti
            logger.warning("VAT CONFLICT (cache): %s (%s)", msg, raw_name)
            raise SupplierResolutionError(
                f"Conflitto identificativo: {msg}. "
                f"Revisione manuale richiesta.",
            )

    # 1b. Cache per nome CONSERVATIVO
    if name_cons:
        cached_list = _SUPPLIER_CACHE.search_by_normalized_name(company_id, name_cons)
        if len(cached_list) == 1:
            cached = cached_list[0]
            status_ident, msg = _check_identity_compatibility(
                cached, vat_norm=vat_norm, name_cons=name_cons, country_iso=country_iso,
            )
            if status_ident in ("ok", "no_vat"):
                # ok: VAT matcha (nome già verificato da _check_identity)
                # no_vat: né richiesto né candidato hanno VAT, solo nome matcha
                logger.debug(
                    "Cache HIT (conservative): %s → id=%s (status=%s)",
                    name_cons, cached.get("id"), status_ident,
                )
                fic_name = (cached.get("name") or "").strip()
                return SupplierResolution(
                    entity_id=cached["id"],
                    supplier_name=fic_name or raw_name,
                    status="resolved",
                )
            # unknown_vat / vat_mismatch / conflict_* → procedi con API
            logger.debug(
                "Cache conservative HIT ma %s (%s). Procedo con API.",
                status_ident, msg,
            )
        elif len(cached_list) > 1:
            logger.warning(
                "Cache AMBIGUOUS (conservative): %s → %d candidati",
                name_cons, len(cached_list),
            )
            raise SupplierResolutionError(
                f"Fornitore ambiguo: '{raw_name}' corrisponde a {len(cached_list)} "
                f"fornitori in cache. Revisione manuale richiesta.",
                candidates=cached_list,
            )

    # 1c. Cache per nome ESPLORATIVO (solo candidatura, non auto-associazione)
    if name_expl and (not name_cons or name_expl != name_cons):
        cached_expl_list = _SUPPLIER_CACHE.search_by_explorative_name(company_id, name_expl)
        if len(cached_expl_list) >= 1:
            matched = []
            for c in cached_expl_list:
                c_name_cons = normalize_conservative(c.get("name", ""))
                if name_cons and c_name_cons == name_cons:
                    status_ident, msg = _check_identity_compatibility(
                        c, vat_norm=vat_norm, name_cons=name_cons, country_iso=country_iso,
                    )
                    if status_ident in ("ok", "no_vat"):
                        matched.append(c)
                    else:
                        logger.debug(
                            "Cache explorative: skip '%s' per %s",
                            c.get("name", "?"), status_ident,
                        )
            if len(matched) == 1:
                m = matched[0]
                logger.debug(
                    "Cache HIT (explorative→conservative): %s → id=%s",
                    name_expl, m.get("id"),
                )
                fic_name = (m.get("name") or "").strip()
                return SupplierResolution(
                    entity_id=m["id"],
                    supplier_name=fic_name or raw_name,
                    status="resolved",
                )
            if vat_norm:
                logger.debug(
                    "Cache explorative: %d candidati ma nessun VAT matcha %s. "
                    "Procedo con API lookup.",
                    len(cached_expl_list), vat_norm,
                )
            elif len(cached_expl_list) == 1:
                logger.warning(
                    "Cache EXPLORATIVE ONLY: '%s' matcha solo esplorativamente "
                    "'%s' (conservative non matcha). Richiesta revisione.",
                    raw_name, cached_expl_list[0].get("name", "?"),
                )
                raise SupplierResolutionError(
                    f"Fornitore ambiguo: '{raw_name}' corrisponde "
                    f"a '{cached_expl_list[0].get('name')}' solo dopo "
                    f"rimozione suffissi societari. Revisione manuale richiesta.",
                    candidates=cached_expl_list,
                )
            else:
                logger.warning(
                    "Cache AMBIGUOUS (explorative): %s → %d candidati: %s",
                    name_expl, len(cached_expl_list),
                    [f"id={c.get('id')} name={c.get('name')}" for c in cached_expl_list],
                )
                raise SupplierResolutionError(
                    f"Fornitore ambiguo: '{raw_name}' corrisponde a "
                    f"{len(cached_expl_list)} fornitori in cache "
                    f"(dopo normalizzazione suffissi). Revisione manuale richiesta.",
                    candidates=cached_expl_list,
                )

    # ── Passo 2: lookup per VAT number su FIC ────────────────────────────
    if vat_norm:
        try:
            fic_result = await fic.search_supplier_by_vat(vat_norm)
        except Exception as exc:
            raise SupplierLookupError(
                f"API FIC non raggiungibile durante lookup VAT '{vat_norm}': {exc}"
            ) from exc

        if fic_result:
            status_ident, msg = _check_identity_compatibility(
                fic_result, vat_norm=vat_norm, name_cons=name_cons, country_iso=country_iso,
            )
            if status_ident != "ok":
                logger.warning(
                    "VAT CONFLICT (API): %s per VAT=%s, nome richiesto=%s",
                    msg, vat_norm, raw_name,
                )
                raise SupplierResolutionError(
                    f"Conflitto identificativo: {msg}. "
                    f"Revisione manuale richiesta.",
                )
            _SUPPLIER_CACHE.put(company_id, fic_result)
            fic_name = (fic_result.get("name") or "").strip()
            return SupplierResolution(
                entity_id=fic_result["id"],
                supplier_name=fic_name or raw_name,
                status="resolved",
            )

    # ── Passo 3: lookup per nome esplorativo su FIC ───────────────────────
    if name_expl:
        try:
            fic_results = await fic.search_suppliers_by_name(name_expl)
        except Exception as exc:
            raise SupplierLookupError(
                f"API FIC non raggiungibile durante lookup nome '{raw_name}': {exc}"
            ) from exc

        # Filtra candidati: tieni solo quelli che matchano conservativamente
        # (se abbiamo un nome conservativo) oppure tutti (se non c'è)
        cons_candidates = []
        expl_candidates = []
        for s in fic_results:
            s_name = (s.get("name") or "").strip()
            s_cons = normalize_conservative(s_name)
            s_expl = normalize_explorative(s_name)
            if name_cons and s_cons == name_cons:
                cons_candidates.append(s)
            elif s_expl == name_expl:
                expl_candidates.append(s)

        # 3a: match conservativo esatto → auto-associazione
        if len(cons_candidates) == 1:
            supplier = cons_candidates[0]
            status_ident, msg = _check_identity_compatibility(
                supplier, vat_norm=vat_norm, name_cons=name_cons, country_iso=country_iso,
            )
            if status_ident not in ("ok", "no_vat"):
                # unknown_vat / vat_mismatch / conflict_* → revisione
                logger.warning(
                    "Supplier '%s' matcha conservative ma %s: %s",
                    raw_name, status_ident, msg,
                )
                raise SupplierResolutionError(
                    f"Fornitore '{raw_name}' trovato su FIC ma {msg}. "
                    f"Revisione manuale richiesta.",
                )
            _SUPPLIER_CACHE.put(company_id, supplier)
            fic_name = (supplier.get("name") or "").strip()
            logger.info(
                "Supplier '%s' risolto per nome (conservative): id=%s",
                raw_name, supplier["id"],
            )
            return SupplierResolution(
                entity_id=supplier["id"],
                supplier_name=fic_name or raw_name,
                status="resolved",
            )

        if len(cons_candidates) > 1:
            logger.warning(
                "Supplier AMBIGUOUS (conservative): '%s' → %d candidati: %s",
                raw_name, len(cons_candidates),
                [f"id={s.get('id')} name={s.get('name')}" for s in cons_candidates],
            )
            raise SupplierResolutionError(
                f"Fornitore ambiguo: '{raw_name}' corrisponde a "
                f"{len(cons_candidates)} fornitori su FIC. "
                f"Revisione manuale richiesta.",
                candidates=cons_candidates,
            )

        # 3b: solo match esplorativo → ambiguità (non auto-associa)
        if len(expl_candidates) >= 1:
            logger.warning(
                "Supplier EXPLORATIVE ONLY: '%s' matcha %d candidati "
                "solo dopo rimozione suffissi. Revisione manuale richiesta.",
                raw_name, len(expl_candidates),
            )
            # Se un singolo candidato ha anche VAT match, potrebbe essere risolvibile
            # ma per sicurezza richiediamo revisione
            raise SupplierResolutionError(
                f"Fornitore ambiguo: '{raw_name}' corrisponde a "
                f"{len(expl_candidates)} fornitori su FIC solo dopo "
                f"normalizzazione suffissi. Revisione manuale richiesta.",
                candidates=expl_candidates,
            )

    # ── Passo 4: dati insufficienti ───────────────────────────────────────
    if not vat_norm and not name_cons and not name_expl:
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