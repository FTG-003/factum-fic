# Factum FIC — Documentazione

> Automazione contabile deterministica e sincronizzazione con Fatture in Cloud.

---

## Architettura del progetto

Factum FIC è un tool CLI/daemon scritto in Python che automatizza il ciclo
di vita di una fattura digitale: dal file (PDF o XML FatturaPA SDI) alla
registrazione contabile su **Fatture in Cloud v2**.

```
┌──────────────────────────────────────────────────────────┐
│                     factum-fic CLI                        │
│                                                          │
│  inbox/                                                   │
│   ├── fattura_12345.xml   ───→  parse_sdi_xml()          │
│   │                            (locale, deterministico)  │
│   │                                                      │
│   ├── fattura_2026-07.pdf ───→  Factum Parse API (LLM)   │
│   │                            solo per PDF non XML      │
│   │                                                      │
│   └── scontrino.pdf      ───→  Regex fallback amounts    │
│                                                          │
│              │                                           │
│              ▼                                           │
│   ┌──────────────────┐    ┌─────────────────────────┐   │
│   │  Mapper          │───→│  Fatture in Cloud v2    │   │
│   │  TD17/18/19      │    │  Expense + Self-Invoice  │   │
│   │  Reverse charge  │    │  + PDF allegato         │   │
│   └──────────────────┘    └─────────────────────────┘   │
│              │                                           │
│              ▼                                           │
│   ┌──────────────────┐                                   │
│   │  Archiver        │                                   │
│   │  archiviate/     │                                   │
│   │  YYYY/MM/        │                                   │
│   └──────────────────┘                                   │
└──────────────────────────────────────────────────────────┘
```

### Componenti principali

| Componente | Ruolo | Linguaggio |
|---|---|---|
| **CLI** (`src/factum_fic/cli/`) | Entrypoint Typer con alias italiani | Python |
| **Parser XML SDI** (`extractors.py`) | Parsing deterministico XML FatturaPA v1.2 | Python `xml.etree` |
| **Parser PDF** (`factum_client.py`) | Chiamata API Factum Parse per estrazione testo | HTTP Async |
| **Mapper** (`mapper.py`) | Logica di classificazione e costruzione payload FIC | Python |
| **Archiver** (`archiver.py`) | Spostamento file in albero `archiviate/YYYY/MM/` | Python |
| **FIC Client** (`fic_client.py`) | Wrapper asincrono per API Fatture in Cloud v2 | HTTPX |
| **Queue** (`queue.py`) | Coda SQLite per tracciamento elaborazioni | SQLite |
| **Watcher** (`daemon.py`) | Monitoraggio hotfolder in tempo reale | watchdog |

### Flusso di elaborazione

1. **Rilevamento tipo file**: l'estensione `.xml` attiva il parser locale SDI;
   `.pdf` e altri formati usano l'API Factum Parse (LLM).
2. **Estrazione dati**: campi strutturati (fornitore, importi, IVA, data).
3. **Classificazione**: `detect_document_type()` decide se è una spesa (fornitore
   italiano) o un'autofattura (fornitore estero).
4. **Reverse charge**: logica N6.x + fornitore estero per SDI; `iva_totale == 0.0`
   per PDF.
5. **Registrazione FIC**: crea `Expense` + eventuale `Self-Invoice` (TD17/18/19).
6. **Archiviazione**: sposta il file in `archiviate/YYYY/MM/`.
7. **Tracciamento**: registra l'esito su coda SQLite per deduplicazione.

---

## Guida di avvio rapido

### Prerequisiti

- Python 3.12+
- `uv` (consigliato) o `pip`
- Un account [Fatture in Cloud](https://www.fattureincloud.it/) con API Key
- Una API Key per [Factum Parse](https://factum.pyragogy.org) (solo per PDF)

### Installazione

```bash
# Con uv
uv tool install factum-fic

# Oppure da sorgente
git clone https://github.com/FTG-003/factum-fic.git
cd factum-fic
uv sync --dev
```

### Configurazione

```bash
# Setup interattivo — guida passo-passo
factum-fic configura

# Oppure configurazione manuale: copia .env.example in .env
# e modifica le credenziali
cp .env.example .env
```

### Permessi minimi del token FIC

Per generare il Personal Access Token su Fatture in Cloud, assicurati di
abilitare almeno questi permessi:

| Area | Permesso | Necessario per |
|---|---|---|
| **Acquisti / Spese** | Lettura e Scrittura | Creare e allegare spese |
| **Documenti Emessi** | Lettura e Scrittura | Generare autofatture TD17/18/19 |
| **Impostazioni / Azienda** | Sola Lettura | Rilevare P.IVA e regime fiscale |

> ⚠️ **Senza i permessi di scrittura su "Documenti Emessi", le autofatture
> per fornitori esteri (reverse charge) non possono essere generate.**

### Utilizzo base

```bash
# Crea la cartella inbox e copia le fatture
mkdir -p da_elaborare
cp ~/Downloads/fattura_12345.xml ./da_elaborare/

# Elabora tutti i file
factum-fic sync

# Elabora un singolo file
factum-fic sync ~/Downloads/fattura_2026-07.pdf

# Avvia il monitoraggio automatico (hotfolder)
factum-fic watch ~/Downloads
```

### Struttura delle directory

```
.
├── da_elaborare/          ← Metti qui i file da processare
├── archiviate/            ← Elaborati con successo (YYYY/MM/)
│   └── 2026/
│       └── 08/
│           ├── Hetzner_4AUT.xml
│           └── Hetzner_087001028658.pdf
├── da_verificare/         ← File con errori (esame manuale)
├── .env                   ← Credenziali (NON committare)
├── config.yaml            ← Mappatura categorie (opzionale)
└── factum-fic.db          ← Coda SQLite (NON committare)
```

---

## Reverse charge e natura SDI

La corretta gestione del reverse charge è fondamentale per la contabilità IVA.

**Fonte primaria:** Agenzia delle Entrate — Guida compilazione FE ed
esterometro v1.9 (5 marzo 2024), pagg. 11 (TD17), 13 (TD18), 15 (TD19).

### Quando si applica il reverse charge

Il reverse charge si applica agli acquisti da fornitore non residente
(privo di stabile organizzazione in Italia) ai sensi dell'art. 17 c. 2
del DPR 633/1972. La **natura dell'operazione** (beni vs servizi)
determina la classificazione SDI, NON la presenza/assenza di P.IVA.

### Tipi di autofattura SDI

| Codice | Natura operazione | Riferimento normativo |
|---|---|---|
| **TD17** | **Servizi** da fornitore non residente (intra-UE ed extra-UE) | Art. 17 c. 2 DPR 633/72 |
| **TD18** | **Beni** intracomunitari (acquisto da cedente UE) | Art. 46 DL 331/1993 |
| **TD19** | **Beni** art. 17 c. 2 (già presenti in Italia, da fornitore non residente UE o extra-UE) | Art. 17 c. 2 DPR 633/72 |

### Esempi pratici per SaaS/hosting/cloud

| Fornitore | Paese | P.IVA | Natura | TD Corretto |
|---|---|---|---|---|
| Hetzner Online GmbH | DE | DE812542575 | Servizi hosting | **TD17** |
| Stripe Payments Europe Ltd | IE | IE3542915EH | Servizi pagamenti | **TD17** |
| AWS Inc. | US | — | Servizi cloud | **TD17** |
| DigitalOcean Inc. | US | — | Servizi cloud | **TD17** |
| OpenAI | US | — | Servizi SaaS | **TD17** |
| Vercel Inc. | NL | — | Servizi SaaS | **TD17** |

> **Importante:** TD18 NON è per servizi intra-UE con P.IVA. TD18 è
> SOLO per acquisti intracomunitari di **beni materiali**.
> TD19 NON è per servizi intra-UE senza P.IVA. TD19 è per **beni**
> già presenti in Italia (art. 17 c. 2).

### Come Factum-FIC determina la natura

Factum-FIC usa tre strategie in ordine di priorità:

1. **operation_nature esplicita**: se il parsing restituisce
   ``operation_nature: service|goods_intra_eu|goods_art_17_c2``,
   viene usata direttamente.
2. **Euristica per fornitori noti**: se il nome del fornitore
   matcha una categoria di servizi nota (SaaS, hosting, cloud),
   viene assunto ``service`` → TD17.
3. **Revisione manuale**: se la natura è sconosciuta e il fornitore
   non è in categorie note, il file viene sospeso in ``da_verificare/``
   perché il sistema non può distinguere TD17 (servizi) da TD18/TD19 (beni).

### Rilevamento spesa vs autofattura

| Scenario | Paese | IVA | Reverse charge | Documento |
|---|---|---|---|---|
| Fornitore IT, forfettario | IT | 0,00 | ❌ No | Spesa diretta |
| Fornitore IT, esente art.10 | IT | 0,00 | ❌ No | Spesa diretta |
| Fornitore IT, inversione contabile | IT | 0,00 | ✅ Sì | Autofattura TD16 |
| Fornitore DE con P.IVA, IVA≠0 | DE | 3,45 | ❌ No | Spesa diretta (compilativa) |
| Fornitore DE con P.IVA, IVA=0, servizi | DE | 0,00 | ✅ Sì | Autofattura **TD17** |
| Fornitore NL senza P.IVA, servizi | NL | 0,00 | ✅ Sì | Autofattura **TD17** |
| Fornitore USA, servizi cloud | US | 0,00 | ✅ Sì | Autofattura **TD17** |

### Codici Natura (FatturaPA)

I codici Natura nel campo `<Natura>` dei `<DatiRiepilogo>` determinano la
classificazione IVA:

| Codice | Significato | RC? |
|---|---|---|
| N1 | Escluse ex art. 15 | ❌ |
| N2.1 | Non soggette — UE | ❌ |
| **N2.2** | **Non soggette — Regime Forfettario** | ❌ |
| N3 | Non imponibili | ❌ |
| N4 | Esenti | ❌ |
| N5 | Margine | ❌ |
| **N6.x** | **Inversione contabile (reverse charge)** | ✅ |
| N7 | IVA assolta in altro stato UE | ❌ |

---

## Licenza

Factum FIC è rilasciato sotto **GNU AGPL-3.0**. Vedi il file [LICENSE](../LICENSE)
per il testo completo.

Le API Factum Parse (https://factum.pyragogy.org) sono un servizio SaaS separato
e non coperte da questa licenza.

---

## Riferimenti

- [Fatture in Cloud API v2](https://developers.fatturincloud.it)
- [Fattura PA — Specifica tecnica v1.2](https://www.finanze.gov.it/fattura-elettronica/)
- [Normativa reverse charge — DPR 633/72, art. 17 c. 2 e c. 5](https://www.normativa.it/DPR-633-1972-art17)