# Matrice di Accettazione — v1.1.0

## Scenario: Riconciliazione dopo POST con esito incerto

La matrice verifica che ogni operazione di scrittura su FIC (fornitore, spesa,
autofattura) produca un esito deterministico e che gli esiti incerti vengano
gestiti senza perdita di dati né stati zombie.

| # | Scenario | Esito | Test | Note |
|---|----------|-------|------|------|
| A1 | **POST fornitore → 201** (creazione) | `resolved` / `created` | `test_create_supplier_success` | Fornitore creato e cache aggiornata |
| A2 | **POST fornitore → timeout** | `SupplierLookupError` → stato PENDING, ritentabile | `test_create_api_timeout` | Non terminale, riprova al ciclo successivo |
| A3 | **POST fornitore → 422** (dati invalidi) | `SupplierResolutionError` → FAILED + `da_verificare/` | — | Bloccante: revisione manuale |
| A4 | **POST spesa → 201** | `RECORDED` | `test_full_success_no_pending` | Cache, coda, file spostato |
| A5 | **POST spesa → 429** (rate limit) | `PENDING` + `network_delay` | — | Non terminale; `except httpx.HTTPStatusError` con 429 → PENDING |
| A6 | **POST spesa → 5xx** (server error) | `PENDING` + `network_delay` | — | Non terminale; 5xx dopo retry → PENDING, non FAILED |
| A7 | **POST spesa → timeout/rete** | `PENDING` + `network_delay` | — | Non terminale; `httpx.TimeoutException/ConnectError` → PENDING. Pattern analogo a A2 (fornitore) ma senza test dedicato — verifica implicita via test suite supplier |
| A8 | **POST autofattura → 201** | `RECORDED` + `self_invoice_id` | `test_full_success_no_pending` | Coda completa |
| A9 | **POST autofattura → 422** | `PARTIAL` + `SELF_INVOICE_PENDING` | `test_pending_state_on_failure` | Terminale per SDI, spesa OK |
| A10 | **POST autofattura → 401** | `PARTIAL` + `SELF_INVOICE_PENDING` | — | Come 422: auth separato |
| A11 | **Ricerca duplicati FIC → errore API** | `PENDING` + `search_document_error` | test regression (nuovo gate) | Non più silenziosa; sospensione |
| A12 | **Ricerca duplicati FIC → 200 (esiste già)** | `RECORDED` + `skipped` | `test_duplicato_sha256` | Nessuna doppia spesa |
| A13 | **POST spesa OK, autofattura KO → retry** | `PARTIAL` → retry → `RECORDED` | `test_get_pending_self_invoices` + `test_complete_recovery` | Recupero autonomo |
| A14 | **Fornitore: VAT cache hit, nome conflitto** | FAILED + `supplier_ambiguous` | `test_vat_conflitto_nome_diverso` | Bloccante: revisione manuale |
| A15 | **Fornitore: VAT cache hit, paese conflitto** | FAILED + `supplier_ambiguous` | `test_vat_conflitto_aws_emea` | Bloccante: revisione manuale |
| A16 | **Fornitore: VAT richiesto, candidato senza VAT** | FAILED + `supplier_ambiguous` | `test_supplier_in_cache_senza_vat_richiesta_con_vat` | Sicurezza fiscale CR-006 |
| A17 | **Fornitore: né paese né VAT** | FAILED + `classification_unknown` | — (gate UNKNOWN) | Bloccante: revisione manuale |
| A18 | **SDI XML con TD17 esistente** | `RECORDED` + `already_self_invoice` | `test_xml_sdi_gia_autofattura` | Nessuna duplicazione |
| A19 | **Cache esplorativa: 1 candidato solo non-conservative** | FAILED + `supplier_ambiguous` | `test_only_explorative_overlap_raises_ambiguity` | Suffisso non basta |
| A20 | **Cache esplorativa: 2+ candidati** | FAILED + `supplier_ambiguous` | `test_cache_explorative_two_candidates_ambiguous` | Ambiguità bloccante |
| A21 | **`riprova-autofatture` — spesa non è `self_invoice`** | Sospeso (verifica manuale) | — | Guardia v1.1.0: tipo != "self_invoice" → skip, non ritentare |
| A22 | **`riprova-autofatture` — spesa già trasmessa SDI** | Sospeso (verifica manuale) | — | Guardia v1.1.0: ei_data_sent_date non null → skip |

### Legenda stati FIC

| `fic_status` | Significato | Recuperabile |
|---|---|---|
| `resolved` | Fornitore associato | — |
| `created` | Fornitore creato su FIC | — |
| `not_found` | Fornitore da creare (passo successivo) | — |
| `supplier_ambiguous` | Conflitto identità/ambiguità | Manuale |
| `supplier_lookup_error` | API FIC non raggiungibile | Automatico (ciclo) |
| `supplier_timeout` | Timeout supplier | Automatico (ciclo) |
| `search_document_error` | Ricerca duplicati FIC fallita | Automatico (ciclo) |
| `classification_unknown` | Paese/VAT fornitore assenti | Manuale |
| `self_invoice_pending` | Spesa OK, autofattura KO | Automatico (`riprova-autofatture`) |
| `currency_error` | Valuta non convertibile (strict mode) | Manuale |
| `network_delay` | Errore transitorio API FIC | Automatico (ciclo) |