# CR-002 — Rapporto Finale di Code Review

**Branch**: `fix/supplier-resolution` (commits `6265d83`…`696198f`)
**Branch secondario**: `fix/reverse-charge-classification` (commit `b3fd921`)
**Stato suite test**: 258 passed, 0 failed (escluso `test_watcher.py`, fallimento preesistente)

---

## A. Riepilogo interventi

| Priorità | Descrizione | Commit | Difficoltà | Rischio |
|----------|-------------|--------|------------|---------|
| **P0**   | Classificazione reverse charge TD17/TD18/TD19 corretta | `b3fd921` | Media | Basso — allineato a fonte ufficiale |
| **P1**   | Identità fornitore: normalizzazione due livelli | `d743f8e` | Alta | Medio — cambia comportamento match |
| **P1**   | Timeout/concorrenza supplier + pipeline | `696198f` | Bassa | Basso — non rompe flusso esistente |
| **P2**   | Cache manutenibile: SupplierCache con doppio indice | `d743f8e` | Media | Basso — nessun cambiamento interfaccia |
| **P2**   | Workspace integrity: `.gitignore landing/` | `0c700f1` | Bassa | Nullo |
| **P2**   | Cache esplorativa in SupplierCache | `d743f8e` | Bassa | Basso |

---

## B. P0 — Classificazione reverse charge (Agenzia Entrate v1.9)

**Branch**: `fix/reverse-charge-classification`

### Variazione rispetto a CR-001

La classificazione SDI pre-CR-002 usava logica **VAT-based**:
- TD18: fornitore UE con P.IVA → servizi intra-UE (errato: TD18 è per BENI)
- TD19: fornitore UE senza P.IVA → servizi intra-UE (errato: TD19 è per BENI art. 17 c.2)
- TD17: fornitore extra-UE (corretto per servizi)

La guida Agenzia Entrate v1.9 (5 marzo 2024) è chiara:

| Codice | Oggetto | Uso corretto |
|--------|---------|-------------|
| TD17 | Acquisizione servizi da non residente (art. 7-ter DPR 633/72) | SERVIZI intra-UE ed extra-UE |
| TD18 | Acquisti intracomunitari beni (art. 46 DL 331/93) | BENI intra-UE |
| TD19 | Acquisti beni art. 17 c.2 DPR 633/72 | BENI già presenti in Italia |

### Modifiche

- **Nuovo** `NatureOperation` enum (`SERVICE`, `GOODS_INTRA_EU`, `GOODS_ART_17_C2`, `UNKNOWN`)
- **Nuovo** campo `FactumParseResult.operation_nature` per natura esplicita
- **Riscritto** `classify_self_invoice_type()` in `mapper.py`:
  1. Usa `operation_nature` esplicita se disponibile
  2. Per fornitori noti (SaaS/hosting cloud/pre-pagati), assegna `SERVICE`
  3. Se sconosciuto, solleva `ValueError` → file in `da_verificare/`
- **Pipeline** cattura `ValueError` e marca `self_invoice_pending`
- **Doc/README** riscritte con classificazione corretta
- **Aggiunto** 'stripe' ai fornitori noti (era nel mapping SaaS ma non nel classifier)

### Effetti su classificazioni

| Fornitore | CR-001 | CR-002 (corretto) | Note |
|-----------|--------|-------------------|------|
| Hetzner DE hosting | TD18 | TD17 | servizio, non bene |
| Stripe IE pagamenti | TD18 | TD17 | servizio, non bene |
| Vercel NL SaaS | TD19 | TD17 | servizio, non bene |
| AWS US | TD17 | TD17 | invariato (era già extra-UE) |
| Aruba IT | EXPENSE | EXPENSE | invariato |
| OpenAI / DigitalOcean | TD17 | TD17 | invariato |

### Rischio residuo

- Classificazione automatica per SaaS noti (7 vendor hardcoded). Nuovo servizio UE non catalogato → ValueError → da_verificare. Previsto, non difetto.

---

## C. P1 — Identità fornitore: normalizzazione due livelli

### Problema originale

`normalize_name()` rimuoveva suffissi societari (**Inc.**, **LLC**, **GmbH**, **S.p.A.**) prima di fare il match. Questo rendeva indistinguibili entità giuridiche diverse:
- "OpenAI OpCo LLC" e "OpenAI Global LLC" normalizzate entrambe a "openai"
- "Stripe Inc." e "Stripe Payments Europe Ltd" entrambe a "stripe"

### Soluzione

Separazione in **due livelli indipendenti** con semantica diversa:

```
                  normalize_conservative          normalize_explorative
                  ──────────────────────          ─────────────────────
NFKC + lowercase         ✓                                ✓
Punteggiatura           ✓                                ✓
Suffissi societari      ✗ (preservati)                    ✓ (rimossi)
```

- **Conservative** (`normalize_conservative`): per auto-associazione. Due nomi che coincidono dopo questa normalizzazione sono la stessa entità (es. "OpenAI, LLC" → "openai llc" e "OpenAI LLC" → "openai llc").
- **Explorative** (`normalize_explorative`): per espandere la ricerca. Trovare candidati ma **non** autorizzare l'associazione.
- `normalize_name()` mantenuto come alias di `normalize_explorative` per retrocompatibilità.

### Strategia `resolve_supplier()` a 5 passi

```
1. VAT number (priorità assoluta)
   │
2. Cache conservative match  → auto-associazione
   │
3. Cache explorative match   → verifica se conservative matcha
   │   ├─ 1 candidato con cons match → risolto
   │   ├─ 1 candidato solo expl      → ambiguità
   │   └─ 2+ candidati               → ambiguità
   │
4. API lookup per VAT        → conflitto se nome diverso
   │
5. API lookup per nome       → filtra:
      ├─ 1 conservative match → risolto
      ├─ 1+ solo explorative  → ambiguità
      └─ 0 candidati → not_found
```

### Casi d'uso

| Input | Cache/API | Risultato |
|-------|-----------|-----------|
| "OpenAI, LLC" + VAT | match esatto VAT con "OpenAI LLC" | Risolto (VAT) |
| "OpenAI LLC" (input) | cache: "OpenAI, LLC" | Risolto (conservative: "openai llc") |
| "Acme Inc." (input) | cache: "Acme Inc." | Risolto (conservative) |
| "Acme, Inc." (input) | cache: "Acme Inc." | Risolto (conservative: stessa punteggiatura) |
| "Acme LLC" (input) | API: "Acme Inc." | **Ambiguità** (solo esplorativo "acme") |
| "Stripe Inc." (input) | API: "Stripe Inc.", "Stripe Payments Europe Ltd" | **Risolto** (Stripe Inc. matcha conservative) |
| "Stripe LLC" (input) | API: "Stripe Inc.", "Stripe Payments Europe Ltd" | **Ambiguità** (solo esplorativo) |
| "OpenAI" (input) | API: "OpenAI OpCo LLC", "OpenAI Global LLC" | **Ambiguità** (entrambi "openai") |
| "Amazon Web Services Inc." + VAT="LU1234" | API: VAT su "AWS EMEA SARL" | **Conflitto** — VAT e nome divergono |

### Test

52 test nel file `test_supplier.py`:
- `TestNormalizeConservative`: 6 test
- `TestNormalizeExplorative`: 7 test
- `TestNormalizeName`: 1 test (alias)
- `TestVatNormalized`: 4 test
- `TestSupplierCache`: 10 test
- `TestResolveSupplier`: 24 test (tutti i rami decisionali)
- `TestSaaSClassification`: 4 test

---

## D. P1/P2 — Timeout e concorrenza

### Modifiche in `pipeline.py`

| Costante | Valore | Scopo |
|----------|--------|-------|
| `_PIPELINE_TIMEOUT` | 300s (5 min) | Timeout globale per l'intera elaborazione di un file |
| `_SUPPLIER_TIMEOUT` | 60s | Timeout per singola operazione supplier |
| `_SPESA_TIMEOUT` | 120s | (dichiarato, non ancora applicato) |
| `_SUPPLIER_SEMAPHORE` | `asyncio.Semaphore(3)` | Massimo 3 operazioni supplier concorrenti |

### Flusso errori

- **Timeout supplier**: file marcato `PENDING`, riprovato al prossimo ciclo
- **Timeout pipeline**: file marcato `PENDING`, riprovato al prossimo ciclo
- **SupplierLookupError** (errore di rete): `PENDING`
- **SupplierResolutionError** (ambiguità/dati insufficienti): `FAILED` → `da_verificare/`

### Refactoring

`_pipeline_body()` estratta per separare la logica di timeout dal corpo — evita di includere il pattern matching iniziale (`is_temp_file`) nel timeout.

---

## E. P2 — Cache manutenibile

### SupplierCache

Cache lazy per `company_id`, indicizzata su 3 assi:
- `_by_id`: supplier_id → dati
- `_by_vat`: VAT normalizzato → supplier_id
- `_by_name`: nome conservativo → [supplier_id] (accumula)
- `_by_explorative`: nome esplorativo → [supplier_id] (accumula)

Proprietà:
- Isolata per `company_id`
- Aggiornata dopo ogni creazione/lookup API
- Non ha precaricamento (`load_all`) — scelta consapevole
- `clear(company_id)` supporta clear selettivo

### Mancata implementazione (documentata)

- **Dominio internet come identificativo**: ritenuto fragile e con manutenzione esterna
- **Precaricamento API**: per batch piccoli (pochi file/run) la cache lazy è più efficiente
- **Lock API su creazione**: FIC non garantisce idempotenza; con worker multipli è possibile creare duplicati

---

## F. Test suite

```
258 passed, 0 failed in 11.53s
```

Ripartizione:
- `test_mapper.py`: classificazione fiscale + mapping
- `test_supplier.py`: 52 test (normalizzazione, cache, risoluzione, SaaS)
- `test_integration.py`: pipeline con mock
- `test_fic_client.py`: client FIC
- `test_verify.py`: verifica configurazione
- (escluso: `test_watcher.py` — fallimento preesistente non correlato)

---

## G. Riepilogo file

| File | Commit | Rigohe +/− | Impatto |
|------|--------|------------|---------|
| `src/factum_fic/core/supplier.py` | `d743f8e` | +646 righe (nuovo) | Nuovo |
| `tests/test_supplier.py` | `d743f8e` | +674 righe (nuovo) | Nuovo |
| `src/factum_fic/core/pipeline.py` | `696198f` | +85/-2 | Medio (refactoring) |
| `.gitignore` | `0c700f1` | +3 | Basso |
| `src/factum_fic/core/fic_client.py` | `6265d83` | +75/-59 | Medio (nuovi metodi) |
| `tests/test_integration.py` | `6265d83` | +84/- | Basso (mock) |
| `src/factum_fic/core/models.py` | `b3fd921` | +30/- | Basso (enum) |
| `src/factum_fic/core/mapper.py` | `b3fd921` | +100/-60 | Alto (logica) |
| `docs/index.md` | `b3fd921` | +50/-15 | Documentazione |
| `README.md` | `b3fd921` | +15/- | Documentazione |

---

## H. Rischi residui e osservazioni finali

1. **Falsi positivi su conflitto VAT/nome**: "AWS EMEA SARL" vs "Amazon Web Services Inc." con stesso VAT blocca l'elaborazione. Nella pratica AWS fattura sempre come "Amazon Web Services LLC" o "Amazon Web Services EMEA SARL" — il conflitto è reale e deve essere risolto dall'utente.

2. **Due worker simultanei possono creare lo stesso fornitore**: FIC non ha endpoint idempotente per create_supplier. La cache parziale mitiga (se un worker ha già risolto e messo in cache, l'altro lo vede). Rischio basso per uso tipico (un worker).

3. **Natura dell'operazione (beni/servizi) non disponibile in fattura**: Factum Parse non estrae la natura; la classificazione per SaaS noti è hardcoded. Nuovi servizi richiedono aggiornamento del mapping o revisione manuale.

5. **Match esplorativo di singolo candidato → ambiguità**: Per "Acme Inc." in cache, "Acme LLC" in input → ambiguità. Potrebbe essere troppo conservativo se l'utente sa che è lo stesso fornitore. Soluzione: whitelist locale delle conversioni note (LLC ↔ Inc.).

---

*Report generato il 1 dicembre 2025 — da sottoporre a revisione incrociata prima del merge.*