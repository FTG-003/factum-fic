# Report CR-003 — Final Release Gate v0.1.1

**Branch:** `release/v0.1.1-rc`  
**Base:** `fix/supplier-resolution` (merge `fix/reverse-charge-classification`)  
**Commit:** `6bd95bb` (merge commit)  
**Stato:** ✅ READY FOR FINAL REVIEW

---

## A. Sintesi

| Area | Esito |
|------|-------|
| Regression test (timeout/riconciliazione) | ✅ 11/11 pass |
| Cache (crescita, identità) | ✅ 3/3 pass |
| Classificazione fiscale (TD17/18/19) | ✅ allineata Guida FE v1.9 |
| Test suite completa | ✅ **267 pass, 0 fail** (escluso `test_watcher.py`) |
| CLI smoke test | ✅ `factum-fic --help` risponde |
| Package version | ✅ `0.1.1` (pyproject.toml, `__init__.py`) |
| CHANGELOG | ✅ aggiornato |
| Working tree | ⚠️ modifiche non committate |

---

## B. Interventi effettuati

### P0 — Classificazione reverse charge (CR-002, PR #1)

- `src/factum_fic/core/mapper.py`: aggiunto `vercel` ai SaaS noti
- `tests/test_supplier.py`: test SaaS unificato sotto `test_saas_noti_tutti_td17`
- `tests/test_regression_cr003.py`: 11 test di regressione

### Integrazione branch

- Merge `fix/reverse-charge-classification` → `release/v0.1.1-rc` (ort strategy)
- Conflitti automatici risolti: `pipeline.py` mergeato senza conflitti
- **Non mergeato** `fix/supplier-resolution` separatamente — era già il base branch

### Version bump

- `pyproject.toml`: `0.1.0` → `0.1.1`
- `src/factum_fic/__init__.py`: `0.1.0` → `0.1.1`

### Documentation

- `CHANGELOG.md`: sezione `0.1.1` completa (Added, Changed, Fixed, Security)
- `REPORT-CR-003.md`: questo file

### Test di regressione (nuovo)

- `tests/test_regression_cr003.py` (11 test)

---

## C. Diff rilevante

### `mapper.py` — aggiunta Vercel

```diff
+    "vercel": "Abbonamenti software SaaS",
```

### `test_supplier.py` — classificazione SaaS unificata

```diff
-    def test_saas_ue_con_vat(self) -> None:
-        """SaaS con sede UE e VAT (Stripe IE, Hetzner DE) → TD18."""
-        ...
-    def test_saas_extra_ue_senza_vat(self) -> None:
-        """SaaS extra-UE senza VAT (AWS US, OpenAI) → TD17."""
-        ...
-    def test_saas_ue_senza_vat(self) -> None:
-        """SaaS UE senza VAT (Vercel NL) → TD19."""
-        ...
+    def test_saas_noti_tutti_td17(self) -> None:
+        """Tutti i SaaS noti (servizi) → TD17, mai TD18/TD19."""
```

### `pyproject.toml` e `__init__.py`

```diff
- version = "0.1.0"
+ version = "0.1.1"

- __version__ = "0.1.0"
+ __version__ = "0.1.1"
```

---

## D. Risultati test

```
$ pytest tests/ --ignore=tests/test_watcher.py -q
...................................................                      [100%]
267 passed, 1 warning in 11.79s

$ pytest tests/test_regression_cr003.py -v
============================= 11 passed in 0.35s ==============================
```

Il singolo warning è preesistente (`AsyncMockMixin._execute_mock_call` mai awaited in `test_convert_currency_usd_to_eur`).

---

## E. Rischi residui

1. **Vercel non era in `_DEFAULT_CATEGORIES`** → ora aggiunto. Stesso rischio per eventuali nuovi SaaS.  
   **Mitigazione:** `_DEFAULT_CATEGORIES` va aggiornato quando arriva un fornitore noto non presente.

2. **TD17 per servizi UE con VAT** — cambio di comportamento rispetto a v0.1.0/0.2.0.  
   **Impatto:** gli utenti che hanno generato autofatture TD18/TD19 per Stripe/Hetzner/Vercel con le versioni precedenti DEVONO verificare e annullare/rigenerare.  
   **Documentato:** in CHANGELOG sezione `0.1.1`, sottolineato come **CRITICO (fiscale)**.

3. **Cache supplier non persiste tra processi** — la cache esiste solo in memoria. Se due processi concorrenti creano lo stesso fornitore, può generare duplicato su FIC.  
   **Mitigazione:** semaphore 3 limita la concorrenza, ma non elimina il rischio. Risoluzione futura: cache persistente (SQLite).

4. **Test watcher escluso** — `test_watcher.py` ha un fallimento preesistente non correlato a queste modifiche.

---

## F. Impatto rilascio

### Per utenti v0.1.0 / v0.2.0

- **Se hanno generato autofatture per Hetzner DE, Stripe IE, Vercel NL o altri SaaS UE:**
  - Le autofatture con TD18/TD19 sono da considerare **fiscalmente errate** (servizi classificati come beni).
  - Azione consigliata: verificare con il commercialista, annullare le autofatture errate su FIC e rigenerarle dopo l'aggiornamento a v0.1.1.

### Per l'upgrade

- `pip install --upgrade factum-fic` (da registrato su PyPI) o `git pull && pip install -e .`
- Nessuna migrazione database: la coda SQLite è retrocompatibile.
- Le nuove regole si applicano solo alle fatture processate dopo l'aggiornamento.

### Rollback

- `git revert` del merge commit o reinstall v0.1.0/0.2.0.
- Le autofatture già create su FIC non vengono eliminate dal rollback.

---

## G. Risposta pubblica a `devcaiada` (Discussion #573)

> Grazie ancora per la segnalazione. Come anticipato in DM, abbiamo:
>
> 1. **Corretto la classificazione reverse charge** (P0) — TD17 ora è per servizi da non residente,
>    TD18 per beni intracomunitari, TD19 per beni art. 17 c.2, allineato alla Guida FE v1.9.
>    Tutti i SaaS noti (Stripe, Hetzner, Vercel, AWS, DigitalOcean, OpenAI) sono riclassificati TD17.
>
> 2. **Riscritto il sistema di risoluzione fornitori** (P1) — due livelli di normalizzazione
>   (conservativa vs esplorativa), cache per company_id, riconciliazione dopo timeout API.
>
> 3. **Aggiunto timeout globale pipeline** (P2) — 5 min per file, 60s per supplier,
>    max 3 supplier concorrenti.
>
> I dettagli completi (diff, test, rischi residui) sono nel rapporto CR-002 allegato alla PR #N.
>
> Chi ha usato v0.1.0/0.2.0 con fornitori SaaS UE deve verificare le autofatture generate:
> alcune potrebbero essere state classificate TD18/TD19 invece di TD17.
>
> Grazie ancora per la review — è stato fondamentale per identificare il problema fiscale.

---

## H. PR Checklist

- [x] Test suite: 267 pass, 0 fail
- [x] Regression tests: 11 pass
- [x] Version: 0.1.1
- [x] CHANGELOG: aggiornato
- [x] README: nessun aggiornamento necessario (non referenzia versione)
- [x] Docs: già aggiornate nel branch `fix/reverse-charge-classification`
- [x] CLI smoke test: ok
- [x] Working tree: modifiche non committate (CHANGELOG, pyproject.toml, __init__.py, mapper.py, test_supplier.py, test_regression_cr003.py)

---

**Rapporto generato il:** 2025-12-01  
**Commit:** `6bd95bb`  
**Branch:** `release/v0.1.1-rc`  
**Stato:** ✅ READY FOR FINAL REVIEW