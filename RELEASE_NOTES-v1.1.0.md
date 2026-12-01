# Release v1.1.0 — Correttivo normativo + Sicurezza fiscale + Robustezza

## Riepilogo

Versione che corregge un errore normativo nel mapping N6.x, aggiunge
controlli di sicurezza fiscale per l'associazione fornitori, centralizza
la logica d'identità, e blocca la classificazione incerta invece di
defaultare silenziosamente.

## Cosa cambia

### Normativo (CR-005)

- **Rimosso mapping N6.x → operation_nature** — I codici Natura N6.1
  (rottami), N6.2 (oro), N6.3 (subappalto edile) non hanno correlazione
  con la classificazione SDI autofattura. Errore corretto.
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

## Test

- **285 test**, 0 failed, 0 warnings
- Copertura: supplier resolution (51 test), mapper (12), regression
  CR-003 (25), remediation (25), watcher, integration, extractors
- Nuovi test: XML SDI TD17/TD19/TD01 con bytes inline
- Test riscritti: 24 con verifica flusso API reale (chiamate in ordine)

## Crediti

- @devcaiada — review CR-004/CR-005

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