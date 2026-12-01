# Release v1.1.0 — Correttivo normativo + Sicurezza fiscale + Robustezza

## ⚠️ Avviso per utenti di versioni precedenti

**Se hai usato factum-fic v0.1.0 o v0.2.0**, alcune autofatture generate
potrebbero essere classificate TD18 (beni intracomunitari) al posto di TD17
(servizi). Verifica le autofatture già trasmesse e, se necessario, annullale
e rigenerale.

La classificazione corretta è stata introdotta in v0.1.1 e consolidata in v1.1.0:
- TD17 = servizi da non residente (art. 7 DPR 633/72) — anche intra-UE
- TD18 = beni intracomunitari (art. 41 DL 331/95)
- TD19 = beni art. 17 c.2 (subappalto/cantieri edili)

Chi passa direttamente a v1.1.0 partendo da una versione pre-0.1.1
deve verificare le autofatture storiche.

## Riepilogo

Versione che corregge un errore normativo nel mapping N6.x, aggiunge
controlli di sicurezza fiscale per l'associazione fornitori, centralizza
la logica d'identità, e blocca la classificazione incerta invece di
defaultare silenziosamente.

## Cosa cambia

### Normativo (CR-005)

- **Rimosso mapping N6.x → operation_nature** — I codici Natura N6.1
  (rottami), N6.2 (oro), N6.3 (subappalto edile) non hanno correlazione
  con la classificazione SDI autofattura. Mapping introdotto e rimosso
  durante lo sviluppo della release, mai presente in una versione pubblicata.
- **Estratto `sdi_tipo_documento` dall'XML SDI originale** — Se il file
  contiene già un'autofattura (TD16-TD19), `operation_nature` viene
  impostato a `already_self_invoice` e la generazione automatica viene
  saltata.

### Sicurezza fiscale (CR-006)

- **VAT mancante = identità sconosciuta** — Se il documento specifica
  una partita IVA ma il candidato (cache o remoto) non ne ha, la
  verifica è bloccante. Servono API lookup prima di associare.
- **Cache hit per VAT verifica nome conservativo e paese** — Due
  fornitori con lo stesso VAT ma nome/paese diverso → conflitto →
  revisione manuale.
- **Retry sicuro** — `should_retry()` esclude esplicitamente
  `SELF_INVOICE_PENDING` (terminale). Il retry non bypassa
  `operation_nature`.

### Robustezza (v1.1.0 aggiunte finali)

- **Controllo identità centralizzato** — Nuova funzione
  `_check_identity_compatibility()` chiamata da tutti i 5 codepath
  (cache VAT, cache conservative, cache explorative, API VAT, API nome).
  Nessuna duplicazione di regole.
- **Gate classificazione UNKNOWN** — Se né partita IVA né paese del
  fornitore sono disponibili, il sistema blocca l'elaborazione con
  `status=FAILED` e `fic_status=classification_unknown`. Non indovina
  più la residenza tramite euristica nomi vendor.
- **Ricerca duplicati FIC sicura** — Un errore API durante la pre-verifica
  non viene più interpretato come "documento assente". Ora sospende
  l'elaborazione (PENDING) per riprovare.
- **Rimossa euristica nomi vendor in `detect_document_type`** — I nomi
  (`aws`, `amazon`, `github`, …) non bastano per decidere la residenza
  fiscale.
- **POST spesa: errori transitori → PENDING** — Rate limit (429), errori
  5xx e timeout di rete dopo retry automatici non generano più FAILED
  terminale. Il file resta in `da_elaborare/` per il ciclo successivo.
- **`riprova-autofatture` guardia di sicurezza** — Se la spesa remota
  non è più di tipo `self_invoice` o è già stata trasmessa via SDI
  (`ei_data_sent_date` non null), il recupero automatico viene sospeso
  e richiede verifica manuale.

## Test

- **285 test**, 0 failed, 0 warnings
- Copertura: supplier resolution (51 test), mapper (12), regression
  CR-003 (25), remediation (25), watcher, integration, extractors
- Nuovi test: XML SDI TD17/TD19/TD01 con bytes inline
- Test riscritti: 24 con verifica flusso API reale (chiamate in ordine)

## Crediti

- @devcaiada — contributo originale sulla gestione anagrafiche fornitori
  (matching conservative/explorative, cache con doppia indicizzazione)

## Limitazioni note (v1.1.0)

1. Cache fornitori in memoria (RAM, singola run). Nessun TTL né
   limite dimensione. In esecuzione prolungata (watcher daemon),
   può crescere indefinitamente.
2. `operation_nature` deve essere fornito dal Parse Engine o
   estratto dall'XML SDI. Default "unknown" → ValueError (revisione
   manuale).
3. Solo codici N6.x presenti nell'XML SDI sono gestiti; altri codici
   Natura IVA passano inalterati.
4. Classificazione `UNKNOWN`: richiede che l'utente inserisca
   manualmente la partita IVA o il paese del fornitore e rielabori
   il documento.
5. Breaking change: utenti che non forniscono `operation_nature`
   nel parsing riceveranno ValueError (già introdotto in v0.1.2).

## Installazione

```bash
pipx install git+https://github.com/FTG-003/factum-fic.git@v1.1.0
```

o per upgrade:

```bash
pipx upgrade factum-fic
```

## Compatibilità

- Python 3.12+
- Fatture in Cloud API v2
- Factum Parse Engine (opzionale per PDF; XML locale gratuito)