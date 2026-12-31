"""Home Assistant text: the shared tools word some refusals in Italian, HA gets English (pure)."""
import re
import sys


HA_ENGLISH = (  # the shared tools still word some refusals in Italian (the app maps them); HA gets English
    (r"^(\w+) su (\S+): ", r"\1 on \2: "),
    (r"esito non osservato: usa recheck, nessun reinvio automatico", "outcome not observed: run recheck, nothing is resent"),
    (r"Comando luce non partito", "Light command not sent"),
    (r"Comando non partito: nessun reinvio automatico, riprova con una chiave nuova", "Command not sent: nothing is resent, try again"),
    (r"Comando non partito", "Command not sent"),
    (r"Collegamento diretto con (\S+) non disponibile", r"No direct link to \1"),
    (r"(\S+) non connessa: movimento rifiutato", r"\1 is not connected"),
    (r"(\S+) ancora disconnessa: blocco mantenuto", r"\1 is still disconnected"),
    (r"(\S+) nello stato (\S+)", r"\1 is in state \2"),
    (r"AMS (\S+) sta alimentando la stampa: rileggi a stampa finita", r"AMS \1 is feeding the print: read it again when the print ends"),
    (r"idempotency_key mancante: stringa di 8-128 caratteri", "idempotency key missing"),
    (r"idempotency_key gia' usata per un comando diverso", "idempotency key already used for another command"),
    (r"Profilo di (\S+) mancante o non valido: comando rifiutato", r"The profile of \1 is missing or invalid: command refused"),
    (r"Limite (\S+) senza valore o fonte nel profilo: comando rifiutato", r"Limit \1 has no value or source in the profile: command refused"),
    (r"Token di conferma mancante", "Confirmation token missing"),
    (r"Token di conferma non valido, scaduto o per un altro comando", "Confirmation token invalid, expired or for another command"),
    (r"token mancante o scaduto: rifai prepare_\.\.\.", "Token missing or expired: prepare the command again"),
    (r"Temperatura fuori limite: massimo (\S+) gradi per (\S+)", r"Temperature out of range: \2 maximum is \1 degrees"),
    (r"heater deve essere nozzle o bed", "heater must be nozzle or bed"),
    (r"target deve essere un intero in gradi Celsius", "target must be a whole number in degrees Celsius"),
    (r"level deve essere un intero tra 1 e 4", "level must be a whole number from 1 to 4"),
    (r"fan deve essere part, aux o chamber", "fan must be part, aux or chamber"),
    (r"percent deve essere un intero tra 0 e 100", "percent must be a whole number from 0 to 100"),
    (r"module deve essere un modulo xcam valido", "module must be a valid xcam module"),
    (r"enabled deve essere true o false", "enabled must be true or false"),
    (r"on deve essere true o false", "on must be true or false"),
    (r"light deve essere una stringa", "light must be a string"),
    (r"sensitivity deve essere low, medium o high", "sensitivity must be low, medium or high"),
    (r"mode deve essere auto, on o off", "mode must be auto, on or off"),
    (r"process deve essere il nome di un profilo di stampa", "process must be the name of a print profile"),
    (r"option deve essere un'opzione di stampa valida", "option must be a valid print option"),
    (r"slot deve essere da A1 a D4 o da HT1 a HT9", "slot must be A1 to D4 or HT1 to HT9"),
    (r"\s*\u00b0C", " C"),
)


# Words that only Italian text has: a refusal still carrying one is not English yet.
ITALIAN_WORDS = re.compile(r"\b(non|deve|essere|stato|stampa|stampante|comando|mancante|rifiutat\w*|disponibile|nello|senza|fuori|ancora|"
                           r"gia|una|degli|della|chiave|riprova|usa|prima|solo|trovat\w*)\b", re.I)


def ha_english(text, action=None):
    """A refusal as Home Assistant sees it: English and ASCII. Text no table entry covers is logged and replaced
    by a generic line that still names the action."""
    out = text
    for pattern, repl in HA_ENGLISH:
        out = re.sub(pattern, repl, out)
    if out.isascii() and not ITALIAN_WORDS.search(out):
        return out
    print(f"warning: ha: untranslated refusal for {action or 'command'}: {text}", file=sys.stderr, flush=True)
    return f"{action or 'command'} refused by Pygmy"
