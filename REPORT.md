# t_910b206e — Riassunti di compressione in EN-telegrafato

## Cosa è cambiato

`agent/context_compressor.py` → `_SECTION_INSTRUCTIONS[*]["language"]` — la sola direttiva di
stile del summarizer (chiavi True/False per presenza di turni utente). Sezioni/template intoccati.

**Prima (variante con turni utente):**
> Write the summary in the same language the user was using in the conversation — do not translate or switch to English.

**Dopo:**
> Write the summary in telegraphic English: nominal phrases, no articles or filler words. Preserve verbatim — never translate or paraphrase: identifiers, file paths, commands, user decisions, and negative constraints (e.g. 'do not touch X').

**Prima (variante senza turni utente):**
> This session contains no user-authored turns. Write the summary in the dominant language of the source turns; if they are mixed, use the language of the most recent natural-language assistant turn. Do not translate, invent a user, or attribute any request to a user.

**Dopo:**
> This session contains no user-authored turns. Write the summary in telegraphic English: nominal phrases, no articles or filler words. Preserve verbatim — never translate or paraphrase: identifiers, file paths, commands, and negative constraints (e.g. 'do not touch X'). Do not invent a user, or attribute any request to a user.

I vincoli negativi sono elencati esplicitamente tra le cose da preservare (colonna discriminante
dello studio interno: 63/63). La regola `constraints` del template già richiede quoting VERBATIM
delle sicurezza/safety — coerente, non toccata.

## Costo/beneficio

- Costo: direttiva +121/+61 caratteri una volta per chiamata summarizer (~31/~16 token).
- Beneficio: il blocco-summary viene riletto a OGNI chiamata successiva della sessione;
  -35% misurato (studio 72 run Qwen-27B, successo identico).

## Token del blocco summary su compressione reale (agent.log)

Compressione reale unica nel log (`session 93ca89ed…`, 2026-11-17 17:56–17:59, attempt
`7251cdab`): `tokens_before=78411 → tokens_after=24514`, `protected_tail_tokens=16780`,
`protected_head_tokens=0` → blocco summary ≈ **7.7k token** (24514 − 16780), input summarizer
`summary_input_chars=31593`, `aux_prompt_tokens=10920`.
A −35%: ~5.0k token di blocco → **risparmio ~2.7k token per ogni chiamata successiva** della
sessione, si compone su tutte le chiamate post-compressione.

## Test

- Nessun test fissa il testo delle regole `language` (grep su tests/: zero match sulle stringhe).
  L'unico assert sul prompt (`test_session_mutation_compress.py`) fissa il preambolo, invariato.
- `scripts/run_tests.sh` scope compression (7 file: test_context_compressor*.py,
  test_compress_focus.py, tests/gateway/test_session_mutation_compress.py): stessi conteggi
  per-file prima/dopo la patch (base-run vs patched: 188+13+9+2+2+2+2 identici). I fallimenti
  sono preesistenti su questa macchina (home-IO guard su `~/.hermes/manifest.json`), non introdotti.
- Verifica di rendering: `_build_summary_prompt` produce la nuova regola in entrambe le varianti,
  sezioni del template (`## Completed Actions`, `## Active State`, …) intatte.

## Branch

`trench/t_910b206e` da `2bd378ed1b8` (HEAD corrente), un commit su `agent/context_compressor.py`,
niente push.
