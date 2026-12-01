# Changelog

All notable changes to **factum-fic** are documented here.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [1.1.0] — 2026-12-03

### Added

- **SDI XML autofattura riconosciuta:** se l'XML importato contiene già un
  TipoDocumento TD16/TD17/TD18/TD19 (autofattura già emessa via SDI),
  il sistema salta la generazione e registra solo la spesa. (CR-005 P0)
- **Gate classificazione UNKNOWN:** se né partita IVA né paese del fornitore
  sono disponibili, il sistema blocca l'elaborazione e richiede revisione
  manuale, invece di defaultare a spesa diretta. (v1.1.0)
- **Controllo identità centralizzato:** nuova funzione
  `_check_identity_compatibility()` usata da tutti i 5 codepath
  (cache VAT, cache conservative, cache explorative, API VAT, API nome).
- **Credits:** contributo @devcaiada alla review CR-004/CR-005.

### Changed

- **CORRETTO (normativo N6.x):** Il mapping N6.x → operation_nature è stato
  rimosso. I codici Natura N6.1/6.2/6.3 hanno significati ufficiali
  (rottami, oro, subappalto edile) — nessuna correlazione con TD17/TD18/TD19.
  (CR-005 P0)
- **CORRETTO (sicurezza fiscale):** Un VAT mancante nell'anagrafica candidata
  NON è più considerato compatibile. Se il documento contiene un VAT ma il
  candidato in cache ne è privo, il sistema esegue lookup remoto prima di
  qualsiasi associazione. Stessa regola per cache esplorativa e risultati
  remoti. (CR-006)
- **CORRETTO (cache VAT):** Il cache hit per VAT verifica ora la compatibilità
  del nome conservativo e del paese. (CR-006)
- **Rimosso:** mapping euristico N6.x da `extractors.py`.
- **Rimosso:** euristica nomi vendor (`aws`, `amazon`, `github`, …) da
  `detect_document_type()` — senza paese o VAT, il sistema non indovina
  più la residenza del fornitore. (v1.1.0)
- **`_check_fic_exists`:** una ricerca duplicati FIC fallita (errore API)
  non viene più interpretata come "documento assente" — solleva
  eccezione e sospende l'elaborazione. (v1.1.0)

### Fixed

- **SDI XML autofattura duplicata:** file XML con TD16-TD19 non generano
  una seconda autofattura. (CR-005)
- **Regression test:** 24 test riscritti con verifica del flusso API reale;
  3 nuovi test XML SDI (già autofattura).
- **Test VAT protection:** copertura per supplier senza VAT in cache.
- **Test watcher:** 3 test sincroni passano in <1s.

### Security

- **VAT mancante = identità sconosciuta:** la cache non auto-associa più
  un fornitore senza VAT se la richiesta ne fornisce uno. Serve verifica
  remota API.
- **Cache VAT compatibilità:** il match su VAT in cache verifica ora anche
  nome conservativo e paese — conflitto → revisione manuale.
- **Classificazione incerta:** documento senza paese né VAT → status FAILED
  con `fic_status="classification_unknown"` e messaggio esplicito.

### Known limitations

- La cache fornitori è in memoria (RAM, singola run). Non ha TTL né
  limiti di dimensione. In esecuzione prolungata (watcher daemon), può
  crescere indefinitamente.
- `operation_nature` deve essere fornito dal Parse Engine o estratto
  dall'XML SDI. Se il Parse Engine non lo restituisce (default "unknown"),
  la generazione dell'autofattura richiede revisione manuale (ValueError).
- Solo codici N6.x presenti nell'XML SDI sono gestiti; altri codici Natura
  IVA passano inalterati e non influenzano la classificazione.
- La classificazione `UNKNOWN` richiede che l'utente inserisca manualmente
  la partita IVA o il paese del fornitore e rielabori il documento.

## [0.2.0] — 2026-08-17

### Added

- **Deterministic SDI XML parser** (`parse_sdi_xml`) — zero LLM calls, zero tokens, zero hallucinations.
  Parses CedentePrestatore, DatiGeneraliDocumento, DatiRiepilogo nativamente.
  Bypasses Factum Parse API entirely for `.xml` files.
- **Reverse charge detection** — distinguishes real reverse charge (N6.x codes / foreign supplier with
  zero VAT) from exempt/flat-rate regimes (N2.2, N4) that also have VAT=0 but are NOT reverse charge.
- **Nature tag audit trail** — `raw["nature"]` list in parser output for traceability.
- **Heuristic regex fallback for amounts** (`_fallback_amount_from_text`) — extracts totals from raw
  PDF text when Factum API returns null amounts. Multi-lingual patterns (EN/DE/IT).
- **Anti-zero circuit breaker** — blocks expense creation on FIC when `amount_net <= 0`.
- **Currency conversion via BCE** (`convert_currency`) — Frankfurter API with 6-hour in-memory cache.
- **Attachment upload to FIC** — PDF/PNG/JPG attached to expense in a single API call.

### Changed

- **Breaking:** `is_reverse_charge` no longer equals `vat_amount == 0.0`. Now uses N6.x codes +
  foreign supplier logic. VAT=0 is necessary but not sufficient.
- **Pipeline:** `.xml` files bypass Factum API entirely (local parsing only).
- **Archiver:** tree hierarchy `archiviate/YYYY/MM/` with collision-resilient naming.
- **Queue:** dual-ID tracking (`fic_expense_id` + `fic_self_invoice_id`) with automatic v1→v2 migration.

### Fixed

- Deduplication retry: `search_document` pre-check prevents double-creation on timeout/retry.
- FIC entity endpoints: correct `/entities/suppliers` sub-path.
- TD17 payload: exact amounts in `items_list` and `received_documents`.
- Company info payload: correct header propagation in `verify` command.

## [0.1.2] — 2026-12-02

### Changed

- **CORRETTO (breaking fiscale):** `classify_self_invoice_type()` ora RIFIUTA la
  classificazione basata sul nome del fornitore. Richiede SEMPRE
  `operation_nature` esplicita nel `FactumParseResult`. (CR-004)
  *Prima: euristica su nome fornitore (es. "AWS", "Stripe" → TD17 auto).
  Dopo: `operation_nature` deve essere "service", "goods_intra_eu" o
  "goods_art_17_c2". Valore "unknown" → ValueError (revisione manuale).*
- **Ottimizzazione cache supplier:** la cache nome conservativo NON associa
  se il VAT richiesto diverge da quello in cache — serve verifica API.
- **SDI XML parser:** estrae `operation_nature` dal codice Natura N6.x:
  N6.1 → service (TD17), N6.2 → goods_intra_eu (TD18), N6.3 → goods_art_17_c2 (TD19).

### Fixed

- **Regression test CR-003:** 20 test riscritti per verificare comportamento
  reale (non mock), inclusi test negativi che dimostrano fallimento senza
  protezione.
- **Watcher:** `on_moved` handler aggiunto, `_process()` implementato,
  test riscritti con polling sincrono (threading.Lock).
- **Brexit corretto:** "GB" rimosso da `_EU_COUNTRIES`.

## [0.1.1] — 2026-12-01

### Added

- **Una tantum:** riconoscimento `vercel` tra i fornitori SaaS noti (CR-002, P0).
- **Una tantum:** riconciliazione supplier dopo timeout — il retry cerca via VAT/nome
  prima di ripetere il POST (CR-003).
- **SupplierCache** con doppia indicizzazione: conservativa (auto-associazione)
  ed esplorativa (espansione ricerca) — CR-002 P1.
- **Timeout globali pipeline:** 5 min per file, 60s per supplier, 120s per spesa,
  semaforo max 3 supplier concorrenti — CR-002 P1/P2.
- **Regression test CR-003:** 11 test su timeout/riconciliazione/cache/classificazione.

### Changed

- **CORRETTO (breaking):** Classificazione SDI allineata a Guida Agenzia Entrate v1.9
  (5 marzo 2024). TD17 = servizi da non residente (anche intra-UE).
  TD18 = beni intracomunitari. TD19 = beni art. 17 c.2. (CR-002 P0).
  *Prima: TD18 per servizi UE con VAT, TD19 per servizi UE senza VAT — entrambi errati.*
- **CORRETTO (breaking):** Normalizzazione fornitori a due livelli:
  `normalize_conservative` (auto-associazione, preserva suffissi) e
  `normalize_explorative` (ricerca candidati, rimuove suffissi).
  *Prima: `normalize_name` rimuoveva anche Inc./LLC/GmbH, causando falsi match.*
- **Miglioramento:** SupplierCache ora indicizza per nome conservativo ed esplorativo
  separatamente; la cache esplorativa non autorizza auto-associazione.

### Fixed

- **CRITICO (fiscale):** Hetzner DE, Stripe IE, Vercel NL erano classificati TD18/TD19
  (beni) invece di TD17 (servizi). Chi ha generato autofatture con v0.1.0/0.2.0
  DEVE verificare e, se necessario, annullarle e rigenerarle.
- **Riconciliazione:** dopo timeout API, il retry non duplica fornitori o spese.
- **Conflitto VAT/nome:** se il VAT matcha un fornitore con nome diverso, blocco
  con richiesta revisione — nessuna auto-associazione erronea.
- **Cache esplorativa:** match solo esplorativo non autorizza auto-associazione.
- **Timeout:** `_pipeline_body` non bloccava mai oltre 300s totali.
- **.gitignore:** `landing/` non più tracciato.

### Security

- Nessuna modifica alla gestione chiavi API o dati sensibili.

## [0.1.0] — 2026-08-16

### Added

- **Deterministic SDI XML parser** (`parse_sdi_xml`) — zero LLM calls, zero tokens, zero hallucinations.
  Parses CedentePrestatore, DatiGeneraliDocumento, DatiRiepilogo nativamente.
  Bypasses Factum Parse API entirely for `.xml` files.
- **Reverse charge detection** — distinguishes real reverse charge (N6.x codes / foreign supplier with
  zero VAT) from exempt/flat-rate regimes (N2.2, N4) that also have VAT=0 but are NOT reverse charge.
- **Nature tag audit trail** — `raw["nature"]` list in parser output for traceability.
- **Heuristic regex fallback for amounts** (`_fallback_amount_from_text`) — extracts totals from raw
  PDF text when Factum API returns null amounts. Multi-lingual patterns (EN/DE/IT).
- **Anti-zero circuit breaker** — blocks expense creation on FIC when `amount_net <= 0`.
- **Currency conversion via BCE** (`convert_currency`) — Frankfurter API with 6-hour in-memory cache.
- **Attachment upload to FIC** — PDF/PNG/JPG attached to expense in a single API call.

### Changed

- **Breaking:** `is_reverse_charge` no longer equals `vat_amount == 0.0`. Now uses N6.x codes +
  foreign supplier logic. VAT=0 is necessary but not sufficient.
- **Pipeline:** `.xml` files bypass Factum API entirely (local parsing only).
- **Archiver:** tree hierarchy `archiviate/YYYY/MM/` with collision-resilient naming.
- **Queue:** dual-ID tracking (`fic_expense_id` + `fic_self_invoice_id`) with automatic v1→v2 migration.

### Fixed

- Deduplication retry: `search_document` pre-check prevents double-creation on timeout/retry.
- FIC entity endpoints: correct `/entities/suppliers` sub-path.
- TD17 payload: exact amounts in `items_list` and `received_documents`.
- Company info payload: correct header propagation in `verify` command.

## [0.1.0] — 2026-08-16

### Added

- Initial project scaffolding: CLI, config, Factum client, FIC client.
- End-to-end pipeline: file → SHA-256 → text extraction → Factum Parse → mapper → FIC registration.
- SDI self-invoice generation: TD17 (extra-UE), TD18 (intra-UE with VAT), TD19 (intra-UE without VAT).
- Watcher daemon: watchdog-based hotfolder monitoring.
- SQLite queue: SHA-256 deduplication, retry tracking, status dashboard.
- Interactive CLI setup wizard: bilingual (IT/EN) with API key validation.
- Zero-data-retention policy: Factum Parse receives text only, never stores invoices.
- Local text extraction via `pypdf` before sending to Factum Parse.
- Items list with `tax_deductibility=100`, `vat_deductibility=0` for Regime Forfettario.