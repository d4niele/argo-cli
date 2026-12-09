#!/usr/bin/env python3
"""CLI per consultare voti e compiti da Argo DidUp Famiglia.

Usa le API non ufficiali dell'app (reverse engineering, vedi ``argo_api.py``),
senza dipendenze esterne. Le credenziali vanno fornite tramite
variabili d'ambiente (vedi README.md), mai passate come argomento da riga
di comando per non finire nella history della shell.
"""

from __future__ import annotations

import argparse
import contextlib
import io
import json
import html
import os
import re
import secrets
import string
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import date, datetime, timedelta
from pathlib import Path

from argo_api import ArgoAuthError, ArgoClient, ArgoError, Profilo

ENV_FILE = Path(__file__).parent / ".env.local"


def carica_env_locale() -> None:
    """Carica DIDUP_* da .env.local senza sovrascrivere variabili già impostate.

    Il file è letto sempre come UTF-8 (``utf-8-sig`` ignora l'eventuale BOM
    aggiunto da alcuni editor Windows), indipendentemente dalla codifica di
    sistema: altrimenti su Windows (cp1252) una password con lettere accentate
    verrebbe letta male e il login fallirebbe."""
    if not ENV_FILE.exists():
        return
    for riga in ENV_FILE.read_text(encoding="utf-8-sig").splitlines():
        riga = riga.strip()
        if not riga or riga.startswith("#") or "=" not in riga:
            continue
        chiave, _, valore = riga.partition("=")
        chiave = chiave.strip()
        valore = valore.strip().strip('"').strip("'")
        if chiave and valore and chiave not in os.environ:
            os.environ[chiave] = valore


def leggi_credenziali() -> tuple[str, str, str]:
    scuola = os.environ.get("DIDUP_SCUOLA")
    utente = os.environ.get("DIDUP_USERNAME")
    password = os.environ.get("DIDUP_PASSWORD")
    mancanti = [
        nome
        for nome, val in (
            ("DIDUP_SCUOLA", scuola),
            ("DIDUP_USERNAME", utente),
            ("DIDUP_PASSWORD", password),
        )
        if not val
    ]
    if mancanti:
        print(
            "Variabili d'ambiente mancanti: " + ", ".join(mancanti),
            file=sys.stderr,
        )
        print(
            "Imposta DIDUP_SCUOLA, DIDUP_USERNAME e DIDUP_PASSWORD "
            "(vedi README.md).",
            file=sys.stderr,
        )
        sys.exit(1)
    return scuola, utente, password  # type: ignore[return-value]


CALLMEBOT_URL = "https://api.callmebot.com/whatsapp.php"
# Il testo viaggia nella query string: oltre questa lunghezza si spezza in più messaggi.
CALLMEBOT_MAX_CARATTERI = 1000
CALLMEBOT_PAUSA_SECONDI = 3
CALLMEBOT_OK = re.compile(r"message\s+(queued|sent)", re.IGNORECASE)


def dividi_messaggio(testo: str, limite: int = CALLMEBOT_MAX_CARATTERI) -> list[str]:
    """Spezza ``testo`` in parti di al più ``limite`` caratteri, andando a capo
    tra una riga e l'altra quando possibile; con più parti aggiunge ``(i/n)``."""
    margine = len("(99/99)\n")
    limite_parte = max(limite - margine, 1)
    parti: list[str] = []
    corrente = ""
    for riga in testo.splitlines():
        while len(riga) > limite_parte:
            if corrente:
                parti.append(corrente)
                corrente = ""
            parti.append(riga[:limite_parte])
            riga = riga[limite_parte:]
        candidato = f"{corrente}\n{riga}" if corrente else riga
        if len(candidato) > limite_parte:
            parti.append(corrente)
            corrente = riga
        else:
            corrente = candidato
    if corrente or not parti:
        parti.append(corrente)
    if len(parti) == 1:
        return parti
    return [f"({i}/{len(parti)})\n{parte}" for i, parte in enumerate(parti, 1)]


def esito_callmebot(corpo: str, testo: str) -> str | None:
    """``None`` se la risposta di CallMeBot conferma l'invio, altrimenti il
    motivo (testo della pagina, senza HTML). CallMeBot risponde 200 anche in
    caso di errore (API key sbagliata, numero non attivato…), quindi conta
    solo la conferma "Message queued"/"Message sent" nel corpo."""
    pulito = html.unescape(re.sub(r"<[^>]+>", " ", corpo))
    # La pagina può ripetere il testo inviato: non deve contare come conferma.
    pulito = " ".join(pulito.replace(testo, " ").split())
    if CALLMEBOT_OK.search(pulito):
        return None
    return pulito[:300] or "risposta vuota"


def invia_whatsapp(testo: str) -> None:
    """Invia ``testo`` via CallMeBot (https://www.callmebot.com/blog/free-api-whatsapp-messages/).

    ``CALLMEBOT_PHONE`` e ``CALLMEBOT_APIKEY`` possono contenere più valori
    separati da virgola (uno per destinatario, nello stesso ordine)."""
    telefoni = [t.strip() for t in os.environ.get("CALLMEBOT_PHONE", "").split(",") if t.strip()]
    apikeys = [k.strip() for k in os.environ.get("CALLMEBOT_APIKEY", "").split(",") if k.strip()]
    if not telefoni or not apikeys:
        print(
            "Per --whatsapp imposta CALLMEBOT_PHONE e CALLMEBOT_APIKEY (vedi README.md).",
            file=sys.stderr,
        )
        sys.exit(1)
    if len(telefoni) != len(apikeys):
        print(
            "CALLMEBOT_PHONE e CALLMEBOT_APIKEY devono avere lo stesso numero di valori.",
            file=sys.stderr,
        )
        sys.exit(1)
    parti = dividi_messaggio(testo)
    falliti = 0
    for telefono, apikey in zip(telefoni, apikeys):
        for indice, parte in enumerate(parti):
            if indice:
                time.sleep(CALLMEBOT_PAUSA_SECONDI)
            query = urllib.parse.urlencode({"phone": telefono, "text": parte, "apikey": apikey})
            try:
                with urllib.request.urlopen(f"{CALLMEBOT_URL}?{query}", timeout=30) as risposta:
                    corpo = risposta.read().decode("utf-8", errors="replace")
            except (urllib.error.URLError, OSError) as exc:
                errore = str(exc)
            else:
                errore = esito_callmebot(corpo, parte)
            if errore:
                print(f"Invio WhatsApp a {telefono} fallito: {errore}", file=sys.stderr)
                falliti += 1
                break
        else:
            descrizione = f" ({len(parti)} parti)" if len(parti) > 1 else ""
            print(f"Messaggio WhatsApp inviato a {telefono}{descrizione}.", file=sys.stderr)
    if falliti:
        sys.exit(1)


def nome_alunno(alunno: dict) -> str:
    return alunno.get("nominativo") or f"{alunno.get('cognome', '')} {alunno.get('nome', '')}".strip()


def corrisponde(alunno: dict, cercato: str) -> bool:
    """Nome, nome e cognome in qualunque ordine o una sola parola del nominativo."""
    cercato = " ".join(cercato.split()).casefold()
    nome = alunno.get("nome", "").casefold()
    cognome = alunno.get("cognome", "").casefold()
    nominativo = " ".join(nome_alunno(alunno).split()).casefold()
    return bool(cercato) and (
        cercato in (nome, nominativo, f"{nome} {cognome}", f"{cognome} {nome}")
        or cercato in nominativo.split()
    )


def seleziona_alunno(client: ArgoClient, cercato: str) -> Profilo:
    """Restituisce il profilo dell'alunno ``cercato`` (deve essere uno solo)."""
    profili = client.profili()
    scelti = [p for p in profili if corrisponde(p.alunno, cercato)]
    if len(scelti) != 1:
        nomi = ", ".join(nome_alunno(p.alunno) for p in profili) or "nessuno"
        motivo = "nessun alunno" if not scelti else "più alunni"
        raise ArgoError(f"{motivo} corrisponde a '{cercato}' (alunni dell'account: {nomi})")
    return scelti[0]


def parse_data(testo: str) -> date | None:
    """Converte una data dell'API (``YYYY-MM-DD``, eventualmente con orario) in ``date``."""
    if not testo:
        return None
    try:
        return date.fromisoformat(testo[:10])
    except ValueError:
        return None


def fmt(giorno: date) -> str:
    return giorno.strftime("%d-%m-%Y")


def range_compiti(oggi: date) -> tuple[date, date]:
    """Da oggi alla domenica di questa settimana; se oggi è ven/sab/dom
    si estende alla domenica della settimana successiva."""
    giorno_settimana = oggi.weekday()  # lunedì=0 ... domenica=6
    fine = oggi + timedelta(days=6 - giorno_settimana)
    if giorno_settimana >= 4:  # venerdì, sabato, domenica
        fine += timedelta(days=7)
    return oggi, fine


def range_voti(oggi: date) -> tuple[date, date]:
    """Ultimi 7 giorni, oggi incluso."""
    return oggi - timedelta(days=6), oggi


def range_ultimo_mese(oggi: date) -> tuple[date, date]:
    """Ultimi 30 giorni, oggi incluso (per assenze e note, meno legate al ritmo settimanale)."""
    return oggi - timedelta(days=29), oggi


def data_da_argomento(testo: str) -> date:
    try:
        return datetime.strptime(testo, "%d-%m-%Y").date()
    except ValueError as exc:
        raise argparse.ArgumentTypeError(
            f"data non valida '{testo}': usa il formato DD-MM-YYYY"
        ) from exc


PLURALI = {"materia": "materie", "docente": "docenti", "categoria": "categorie"}
# "docenti coinvolti", ma "materie/categorie coinvolte".
COINVOLTI = {"docente": "coinvolti"}


def costruisci_sezione(
    inizio: date,
    fine: date,
    voci: list[tuple[date, str, str]],
    per_gruppo: bool,
    campo: str = "materia",
) -> dict:
    """``campo`` è il nome (singolare) della seconda colonna di ``voci``
    (es. ``"materia"`` per compiti/voti, ``"docente"`` per i promemoria)."""
    chiave_plurale = PLURALI[campo]
    valori = sorted({v for _, v, _ in voci})

    if per_gruppo:
        per_valore: dict[str, list[tuple[date, str]]] = {}
        for giorno, valore, testo in voci:
            per_valore.setdefault(valore, []).append((giorno, testo))
        for lista in per_valore.values():
            lista.sort(key=lambda coppia: coppia[0])
        gruppi = [
            {
                "etichetta": valore,
                "voci": [
                    {"data": fmt(giorno), "testo": testo}
                    for giorno, testo in per_valore[valore]
                ],
            }
            for valore in valori
        ]
    else:
        per_giorno: dict[date, list[tuple[str, str]]] = {}
        for giorno, valore, testo in voci:
            per_giorno.setdefault(giorno, []).append((valore, testo))
        for lista in per_giorno.values():
            lista.sort(key=lambda coppia: coppia[0])
        gruppi = [
            {
                "etichetta": fmt(giorno),
                "voci": [
                    {campo: valore, "testo": testo}
                    for valore, testo in per_giorno[giorno]
                ],
            }
            for giorno in sorted(per_giorno)
        ]

    return {
        "dal": fmt(inizio),
        "al": fmt(fine),
        f"numero_{chiave_plurale}": len(valori),
        chiave_plurale: valori,
        "ordinamento": campo if per_gruppo else "giorno",
        "gruppi": gruppi,
    }


def stampa_sezione_testo(
    titolo: str, sezione: dict, campo: str = "materia", nota: str = ""
) -> None:
    """``nota`` si aggiunge all'intervallo nell'intestazione (es. per la bacheca,
    che può includere voci precedenti a ``dal`` ancora in sospeso)."""
    chiave_plurale = PLURALI[campo]
    valori = sezione[chiave_plurale]
    if not valori:
        return
    print(f"\n=== {titolo} (dal {sezione['dal']} al {sezione['al']}{nota}) ===")
    print(f"{sezione[f'numero_{chiave_plurale}']} {chiave_plurale} {COINVOLTI.get(campo, 'coinvolte')}: {', '.join(valori)}\n")
    for gruppo in sezione["gruppi"]:
        print(f"{gruppo['etichetta']}:")
        for voce in gruppo["voci"]:
            chiave_secondaria = voce.get("data") or voce.get(campo)
            print(f"  - {chiave_secondaria}: {voce['testo']}")
        print()


def raccogli_compiti(registro: list, inizio: date, fine: date) -> list[tuple[date, str, str]]:
    voci = []
    for lezione in registro:
        for compito in lezione.compiti:
            giorno = parse_data(compito.data_consegna)
            if giorno is not None and inizio <= giorno <= fine:
                voci.append((giorno, lezione.materia, compito.compito))
    return voci


def raccogli_voti(voti: list, inizio: date, fine: date) -> list[tuple[date, str, str]]:
    voci = []
    for v in voti:
        giorno = parse_data(v.dat_giorno)
        if giorno is None or not (inizio <= giorno <= fine):
            continue
        valore = v.valore if v.valore is not None else v.descrizione_voto
        testo = f"{valore}"
        if v.descrizione_prova:
            testo += f" ({v.descrizione_prova})"
        testo += f" — {v.docente}"
        if v.des_commento:
            testo += f" [{v.des_commento}]"
        voci.append((giorno, v.des_materia, testo))
    return voci


def raccogli_promemoria(promemoria: list, inizio: date, fine: date) -> list[tuple[date, str, str]]:
    voci = []
    for p in promemoria:
        if not p.flg_visibile_famiglia:
            continue
        giorno = parse_data(p.dat_giorno)
        if giorno is None or not (inizio <= giorno <= fine):
            continue
        testo = p.des_annotazioni
        if p.ora_inizio and p.ora_fine and (p.ora_inizio[:5], p.ora_fine[:5]) != ("00:00", "00:00"):
            testo += f" [{p.ora_inizio[:5]}-{p.ora_fine[:5]}]"
        voci.append((giorno, p.docente, testo))
    return voci


def raccogli_bacheca(
    bacheca: list, inizio: date, fine: date, in_sospeso_al: date | None = None
) -> list[tuple[date, str, str]]:
    """Comunicazioni pubblicate tra ``inizio`` e ``fine`` (``c.data`` è la data di
    pubblicazione, quindi nel passato).

    Con ``in_sospeso_al`` include anche quelle pubblicate prima di ``inizio`` ma
    ancora in sospeso a quella data: presa visione richiesta e non data, oppure
    scadenza non ancora passata."""
    voci = []
    for c in bacheca:
        giorno = parse_data(c.data)
        if giorno is None or giorno > fine:
            continue
        if giorno < inizio:
            scadenza = parse_data(c.data_scadenza or "")
            in_sospeso = in_sospeso_al is not None and (
                (c.pv_richiesta and not c.is_presa_visione)
                or (scadenza is not None and scadenza >= in_sospeso_al)
            )
            if not in_sospeso:
                continue
        testo = c.messaggio
        if c.autore:
            testo += f" — {c.autore}"
        if c.data_scadenza:
            scadenza = parse_data(c.data_scadenza)
            if scadenza is not None:
                testo += f" (scadenza {fmt(scadenza)})"
        if c.pv_richiesta and not c.is_presa_visione:
            testo += " [presa visione richiesta]"
        voci.append((giorno, c.categoria or "Generale", testo))
    return voci


def raccogli_assenze(assenze: list, inizio: date, fine: date) -> list[tuple[date, str, str]]:
    voci = []
    for a in assenze:
        giorno = parse_data(a.data)
        if giorno is None or not (inizio <= giorno <= fine):
            continue
        extra = []
        if a.da_giustificare:
            extra.append("da giustificare")
        elif a.is_giustificata:  # ``giustificata`` è la stringa "S"/"N": "N" sarebbe vera
            extra.append("giustificata")
        if a.nota:
            extra.append(a.nota)
        testo = "; ".join(extra) if extra else a.descrizione or "—"
        if a.docente:
            testo += f" — {a.docente}"
        voci.append((giorno, a.descrizione or "Evento", testo))
    return voci


def raccogli_note(note: list, inizio: date, fine: date) -> list[tuple[date, str, str]]:
    voci = []
    for n in note:
        giorno = parse_data(n.data)
        if giorno is None or not (inizio <= giorno <= fine):
            continue
        voci.append((giorno, n.docente, n.descrizione))
    return voci


def raccogli_fuori_classe(fuori_classe: list, inizio: date, fine: date) -> list[tuple[date, str, str]]:
    voci = []
    for f in fuori_classe:
        giorno = parse_data(f.data)
        if giorno is None or not (inizio <= giorno <= fine):
            continue
        testo = f.descrizione
        if f.nota:
            testo += f" ({f.nota})"
        if f.frequenza_on_line:
            testo += " [online]"
        voci.append((giorno, f.docente or "—", testo))
    return voci


def raccogli_bacheca_alunno(
    bacheca_alunno: list, inizio: date, fine: date, in_sospeso: bool = False
) -> list[tuple[date, str, str]]:
    """Allegati pubblicati tra ``inizio`` e ``fine``; con ``in_sospeso`` anche
    quelli precedenti ancora da scaricare."""
    voci = []
    for f in bacheca_alunno:
        giorno = parse_data(f.data)
        if giorno is None or giorno > fine:
            continue
        if giorno < inizio and not (
            in_sospeso and f.flg_download_genitore and not f.is_presa_visione
        ):
            continue
        testo = f.messaggio if f.messaggio else f.nome_file
        if f.flg_download_genitore and not f.is_presa_visione:
            testo += " [da scaricare]"
        voci.append((giorno, "Allegato", testo))
    return voci


def _nome_docente(docente) -> str:
    if docente is None:
        return "—"
    return f"{docente.des_cognome} {docente.des_nome}".strip() or "—"


def _descrivi_slot(slot) -> str:
    testo = ""
    if slot.ora_inizio:
        testo = slot.ora_inizio[:5]
        if slot.ora_fine:
            testo += f"-{slot.ora_fine[:5]}"
    if slot.des_luogo_ricevimento:
        testo += f", {slot.des_luogo_ricevimento}" if testo else slot.des_luogo_ricevimento
    if slot.online:
        testo += " [online]"
    if slot.des_nota:
        testo += f" ({slot.des_nota})"
    return testo.strip(", ") or "—"


def _sei_il(n: int) -> str:
    """"sei il 2°", ma "sei l'8°" e "sei l'11°" (ottavo, undicesimo...)."""
    articolo = "l'" if str(n).startswith("8") or n == 11 else "il "
    return f"sei {articolo}{n}°"


def raccogli_ricevimenti_prenotati(
    prenotazioni: list, inizio: date, fine: date
) -> list[tuple[date, str, str]]:
    """Colloqui già prenotati con data del ricevimento tra ``inizio`` e ``fine``."""
    voci = []
    for p in prenotazioni:
        slot = p.disponibilita
        if slot is None or p.operazione.upper() == "D":  # annullata
            continue
        giorno = parse_data(slot.dat_disponibilita)
        if giorno is None or not (inizio <= giorno <= fine):
            continue
        testo = _descrivi_slot(slot)
        if p.prenotazione is not None and p.prenotazione.num_prenotazione is not None:
            # Il numero di prenotazione è l'ordine in cui si è prenotato lo slot.
            testo += f" — {_sei_il(p.prenotazione.num_prenotazione)}"
            if p.prenotazione.num_max is not None:
                testo += f" di {p.prenotazione.num_max}"
        voci.append((giorno, _nome_docente(p.docente or slot.docente), testo))
    return voci


def corrisponde_docente(docente, cercato: str) -> bool:
    """Come ``corrisponde`` per gli alunni: cognome, nome e cognome in qualunque
    ordine o una sola parola del nominativo, maiuscole indifferenti."""
    if docente is None:
        return False
    persona = {
        "nome": docente.des_nome,
        "cognome": docente.des_cognome,
        "nominativo": f"{docente.des_cognome} {docente.des_nome}",
    }
    return corrisponde(persona, cercato)


def filtra_ricevimenti_per_docente(ricevimenti, cercato: str) -> tuple[list, list]:
    """Solo prenotazioni e slot del docente ``cercato``: (prenotazioni, slot)."""
    prenotazioni = [
        p for p in ricevimenti.prenotazioni
        if corrisponde_docente(p.docente, cercato)
        or (p.disponibilita is not None and corrisponde_docente(p.disponibilita.docente, cercato))
    ]
    slot = [s for s in ricevimenti.disponibilita if corrisponde_docente(s.docente, cercato)]
    return prenotazioni, slot


# Dopo un colloquio con un docente, i suoi altri slot entro questi giorni
# (prima o dopo) non si mostrano tra i disponibili.
GIORNI_ESCLUSIONE_DOCENTE = 30


def _chiave_docente(docente) -> str | None:
    """Identifica il docente: ``pk`` se c'è, altrimenti cognome e nome."""
    if docente is None:
        return None
    if docente.pk:
        return f"pk:{docente.pk}"
    nome = " ".join(f"{docente.des_cognome} {docente.des_nome}".split()).casefold()
    return f"nome:{nome}" if nome else None


def _colloqui_per_docente(prenotazioni: list) -> dict[str, list[date]]:
    """Date dei colloqui prenotati (non annullati), per docente."""
    colloqui: dict[str, list[date]] = {}
    for p in prenotazioni:
        slot = p.disponibilita
        if slot is None or p.operazione.upper() == "D":
            continue
        giorno = parse_data(slot.dat_disponibilita)
        if giorno is None:
            continue
        for docente in (p.docente, slot.docente):
            chiave = _chiave_docente(docente)
            if chiave:
                colloqui.setdefault(chiave, []).append(giorno)
    return colloqui


def raccogli_ricevimenti_disponibili(
    slot: list,
    inizio: date,
    fine: date,
    oggi: date | None = None,
    prenotazioni: list = (),
) -> list[tuple[date, str, str]]:
    """Slot attivi, con posti liberi e (se ``oggi`` è dato) non ancora scaduti.

    Esclude gli slot dei docenti con cui c'è già un colloquio prenotato entro
    ``GIORNI_ESCLUSIONE_DOCENTE`` giorni (lo slot prenotato compreso)."""
    colloqui = _colloqui_per_docente(prenotazioni)
    voci = []
    for s in slot:
        if not s.flg_attivo or s.posti_liberi == 0:
            continue
        giorno = parse_data(s.dat_disponibilita)
        if giorno is None or not (inizio <= giorno <= fine):
            continue
        prenotati = colloqui.get(_chiave_docente(s.docente) or "", [])
        if any(abs((giorno - g).days) <= GIORNI_ESCLUSIONE_DOCENTE for g in prenotati):
            continue
        scadenza = parse_data(s.dat_scadenza)
        if oggi is not None and scadenza is not None and scadenza < oggi:
            continue
        testo = _descrivi_slot(s)
        if s.posti_liberi is not None:
            testo += f" — posti liberi {s.posti_liberi}/{s.num_max}"
        if scadenza is not None:
            testo += f" (prenotabile fino al {fmt(scadenza)})"
        voci.append((giorno, _nome_docente(s.docente), testo))
    return voci


def stampa_periodi(periodi: list, media_generale: float | None) -> None:
    if not periodi and media_generale is None:
        return
    print("\n=== Periodi scolastici ===")
    if media_generale is not None:
        print(f"Media generale: {media_generale:.2f}\n")
    for p in periodi:
        _di = parse_data(p.data_inizio)
        _df = parse_data(p.data_fine)
        inizio = fmt(_di) if _di else "?"
        fine = fmt(_df) if _df else "?"
        riga = f"  {p.descrizione} ({inizio} – {fine})"
        if p.media_scrutinio is not None:
            riga += f"  media scrutinio: {p.media_scrutinio:.2f}"
        print(riga)


def stampa_docenti(docenti: list) -> None:
    if not docenti:
        return
    print("\n=== Docenti ===")
    for d in sorted(docenti, key=lambda x: x.des_cognome):
        nome = f"{d.des_cognome} {d.des_nome}".strip()
        materie = ", ".join(d.materie) if d.materie else "—"
        riga = f"  {nome}  →  {materie}"
        if d.des_email:
            riga += f"  <{d.des_email}>"
        print(riga)


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Consulta voti e compiti su Argo DidUp Famiglia."
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Stampa il risultato come JSON invece che come testo leggibile.",
    )
    parser.add_argument(
        "--dal",
        type=data_da_argomento,
        metavar="DD-MM-YYYY",
        help="Inizio intervallo personalizzato per voti e compiti (richiede anche --al).",
    )
    parser.add_argument(
        "--al",
        type=data_da_argomento,
        metavar="DD-MM-YYYY",
        help="Fine intervallo personalizzato per voti e compiti (richiede anche --dal).",
    )
    parser.add_argument(
        "--domani",
        action="store_true",
        help="Mostra solo i compiti di domani (più i promemoria se usato con --promemoria). Non combinabile con --dal/--al.",
    )
    parser.add_argument(
        "--whatsapp",
        action="store_true",
        help="Invia l'output anche via WhatsApp (CallMeBot; vedi README.md).",
    )
    parser.add_argument(
        "--per-materia",
        action="store_true",
        help="Raggruppa e ordina l'output per materia/docente invece che per giorno (default: per giorno).",
    )
    parser.add_argument(
        "--promemoria",
        action=argparse.BooleanOptionalAction,
        default=None,
        help=(
            "Includi i promemoria dei docenti (es. verifiche/interrogazioni programmate). "
            "Attivo di default, tranne con --domani; usa --no-promemoria per escluderli."
        ),
    )
    parser.add_argument(
        "--bacheca",
        action="store_true",
        help="Includi le comunicazioni di bacheca scuola-famiglia.",
    )
    parser.add_argument(
        "--assenze",
        action="store_true",
        help="Includi assenze, ritardi e uscite anticipate (default: ultimi 30 giorni).",
    )
    parser.add_argument(
        "--note",
        action="store_true",
        help="Includi le note disciplinari (default: ultimi 30 giorni).",
    )
    parser.add_argument(
        "--ricevimenti",
        action="store_true",
        help=(
            "Includi i colloqui con i docenti: quelli prenotati e gli slot ancora "
            "prenotabili (default: da oggi ai prossimi 30 giorni). Sola lettura."
        ),
    )
    parser.add_argument(
        "--docente",
        metavar="NOME",
        help=(
            "Mostra solo i ricevimenti di questo docente (cognome, nome e cognome o una "
            "sola parola, maiuscole indifferenti). Attiva --ricevimenti e mostra tutti "
            "i suoi slot, anche se hai già un colloquio con lui. Non filtra le altre sezioni."
        ),
    )
    parser.add_argument(
        "--alunno",
        metavar="NOME",
        help=(
            "Per gli account genitore con più figli: nome dell'alunno da consultare "
            "(default: variabile DIDUP_ALUNNO, altrimenti il primo profilo)."
        ),
    )
    parser.add_argument(
        "--elenco-alunni",
        action="store_true",
        help="Elenca gli alunni collegati all'account ed esce.",
    )
    parser.add_argument(
        "--all",
        action="store_true",
        help=(
            "Mostra tutto: compiti, voti, promemoria, bacheca, assenze, note, "
            "ricevimenti, fuori classe, bacheca alunno, periodi, media e docenti."
        ),
    )
    args = parser.parse_args()

    promemoria_esplicito = bool(args.promemoria)
    if args.promemoria is None:
        # Nessuna scelta esplicita: attivi di default (anche con --all), non con --domani.
        args.promemoria = not args.domani

    if args.all:
        args.bacheca = True
        args.assenze = True
        args.note = True
        args.ricevimenti = True
    if args.docente is not None:
        if not args.docente.strip():
            parser.error("--docente richiede un nome")
        args.ricevimenti = True

    if args.domani:
        if args.all:
            parser.error("--domani non è combinabile con --all")
        if args.dal or args.al:
            parser.error("--domani non è combinabile con --dal/--al")
        args.dal = args.al = date.today() + timedelta(days=1)
        args.all = args.bacheca = args.assenze = args.note = False
        args.promemoria = promemoria_esplicito

    if bool(args.dal) != bool(args.al):
        parser.error("--dal e --al vanno usati insieme")
    if args.dal and args.al and args.dal > args.al:
        parser.error("--dal deve essere precedente o uguale a --al")

    if args.whatsapp:
        buffer = io.StringIO()
        with contextlib.redirect_stdout(buffer):
            esegui(args)
        testo = buffer.getvalue().strip()
        print(testo)
        invia_whatsapp(testo)
    else:
        esegui(args)


def esegui(args: argparse.Namespace) -> None:
    carica_env_locale()
    scuola, utente, password = leggi_credenziali()
    args.alunno = args.alunno or os.environ.get("DIDUP_ALUNNO")

    try:
        client = ArgoClient(scuola, utente, password)
        client.login()
        if args.elenco_alunni:
            for profilo in client.profili():
                print(nome_alunno(profilo.alunno))
            return
        voce = None
        if args.alunno:
            profilo = seleziona_alunno(client, args.alunno)
            voce = profilo.voce
            print(f"Alunno: {nome_alunno(profilo.alunno)}", file=sys.stderr)
        dashboard = client.dashboard(voce)
        ricevimenti = None
        if args.ricevimenti:
            try:
                ricevimenti = client.ricevimenti(voce, dashboard.pk)
            except ArgoAuthError:
                raise
            except ArgoError as exc:
                # Endpoint separato dalla dashboard: se fallisce, il resto si mostra comunque.
                print(f"Ricevimenti non disponibili: {exc}", file=sys.stderr)
    except ArgoAuthError:
        print("Credenziali non valide o accesso rifiutato.", file=sys.stderr)
        sys.exit(1)
    except ArgoError as exc:
        print(f"Errore nella comunicazione con Argo: {exc}", file=sys.stderr)
        sys.exit(1)

    registro = dashboard.registro
    voti = [] if args.domani else dashboard.voti
    promemoria = dashboard.promemoria if args.promemoria else []
    bacheca = dashboard.bacheca if args.bacheca else []
    assenze = dashboard.appello if args.assenze else []
    note = dashboard.note_disciplinari if args.note else []
    if args.all:
        fuori_classe_raw = dashboard.fuori_classe
        bacheca_alunno_raw = dashboard.bacheca_alunno
        docenti_raw = dashboard.lista_docenti_classe
        periodi_raw = dashboard.lista_periodi
        media_generale = dashboard.media_generale
    else:
        fuori_classe_raw = bacheca_alunno_raw = docenti_raw = periodi_raw = []
        media_generale = None

    oggi = date.today()

    if args.dal and args.al:
        inizio_settimanale, fine_settimanale = args.dal, args.al
        inizio_mensile, fine_mensile = args.dal, args.al
    else:
        inizio_settimanale, fine_settimanale = range_compiti(oggi)
        inizio_mensile, fine_mensile = range_ultimo_mese(oggi)

    if args.dal and args.al:
        inizio_prom, fine_prom = args.dal, args.al
    else:
        inizio_prom, fine_prom = oggi, oggi + timedelta(days=30)

    inizio_voti, fine_voti = (args.dal, args.al) if (args.dal and args.al) else range_voti(oggi)

    # Bacheca: ultimi 30 giorni come assenze/note (le comunicazioni hanno date
    # passate); senza --dal/--al si aggiungono quelle più vecchie ancora in sospeso.
    in_sospeso_al = None if (args.dal and args.al) else oggi

    sezioni: list[tuple[str, dict, str]] = []

    # Ricevimenti: come i promemoria guardano avanti (da oggi ai prossimi 30 giorni).
    inizio_ric, fine_ric = inizio_prom, fine_prom

    sezioni.append((
        "Compiti",
        costruisci_sezione(
            inizio_settimanale,
            fine_settimanale,
            raccogli_compiti(registro, inizio_settimanale, fine_settimanale),
            args.per_materia,
            "materia",
        ),
        "materia",
    ))
    if not args.domani:
        sezioni.append((
            "Voti",
            costruisci_sezione(
                inizio_voti,
                fine_voti,
                raccogli_voti(voti, inizio_voti, fine_voti),
                args.per_materia,
                "materia",
            ),
            "materia",
        ))
    if args.promemoria:
        sezioni.append((
            "Promemoria",
            costruisci_sezione(
                inizio_prom,
                fine_prom,
                raccogli_promemoria(promemoria, inizio_prom, fine_prom),
                args.per_materia,
                "docente",
            ),
            "docente",
        ))
    if args.bacheca:
        sezioni.append((
            "Bacheca",
            costruisci_sezione(
                inizio_mensile,
                fine_mensile,
                raccogli_bacheca(bacheca, inizio_mensile, fine_mensile, in_sospeso_al),
                args.per_materia,
                "categoria",
            ),
            "categoria",
        ))
    if args.assenze:
        sezioni.append((
            "Assenze/ritardi",
            costruisci_sezione(
                inizio_mensile,
                fine_mensile,
                raccogli_assenze(assenze, inizio_mensile, fine_mensile),
                args.per_materia,
                "categoria",
            ),
            "categoria",
        ))
    if args.note:
        sezioni.append((
            "Note disciplinari",
            costruisci_sezione(
                inizio_mensile,
                fine_mensile,
                raccogli_note(note, inizio_mensile, fine_mensile),
                args.per_materia,
                "docente",
            ),
            "docente",
        ))
    if ricevimenti is not None:
        prenotazioni_ric = ricevimenti.prenotazioni
        slot_ric = ricevimenti.disponibilita
        # Prenotazioni usate per nascondere i docenti già prenotati: non con
        # --docente, dove si vuole vedere tutto di quel docente.
        esclusioni_ric = prenotazioni_ric
        if args.docente:
            prenotazioni_ric, slot_ric = filtra_ricevimenti_per_docente(ricevimenti, args.docente)
            esclusioni_ric = []
            if not prenotazioni_ric and not slot_ric:
                print(f"Nessun docente dei ricevimenti corrisponde a '{args.docente}'.", file=sys.stderr)
        sezioni.append((
            "Colloqui prenotati",
            costruisci_sezione(
                inizio_ric,
                fine_ric,
                raccogli_ricevimenti_prenotati(prenotazioni_ric, inizio_ric, fine_ric),
                args.per_materia,
                "docente",
            ),
            "docente",
        ))
        sezioni.append((
            "Ricevimenti disponibili",
            costruisci_sezione(
                inizio_ric,
                fine_ric,
                raccogli_ricevimenti_disponibili(
                    slot_ric, inizio_ric, fine_ric, oggi, esclusioni_ric
                ),
                args.per_materia,
                "docente",
            ),
            "docente",
        ))
    if fuori_classe_raw:
        sezioni.append((
            "Fuori classe",
            costruisci_sezione(
                inizio_mensile,
                fine_mensile,
                raccogli_fuori_classe(fuori_classe_raw, inizio_mensile, fine_mensile),
                args.per_materia,
                "docente",
            ),
            "docente",
        ))
    if bacheca_alunno_raw:
        sezioni.append((
            "Bacheca alunno",
            costruisci_sezione(
                inizio_mensile,
                fine_mensile,
                raccogli_bacheca_alunno(
                    bacheca_alunno_raw, inizio_mensile, fine_mensile, in_sospeso_al is not None
                ),
                args.per_materia,
                "categoria",
            ),
            "categoria",
        ))

    if args.json:
        chiave_json = {
            "Compiti": "compiti",
            "Voti": "voti",
            "Promemoria": "promemoria",
            "Bacheca": "bacheca",
            "Assenze/ritardi": "assenze",
            "Note disciplinari": "note",
            "Colloqui prenotati": "ricevimenti_prenotati",
            "Ricevimenti disponibili": "ricevimenti_disponibili",
            "Fuori classe": "fuori_classe",
            "Bacheca alunno": "bacheca_alunno",
        }
        output: dict = {chiave_json[titolo]: sezione for titolo, sezione, _ in sezioni}
        if media_generale is not None:
            output["media_generale"] = media_generale
        if periodi_raw:
            output["periodi"] = [
                {
                    "descrizione": p.descrizione,
                    "dal": fmt(_di) if (_di := parse_data(p.data_inizio)) else None,
                    "al": fmt(_df) if (_df := parse_data(p.data_fine)) else None,
                    "media_scrutinio": p.media_scrutinio,
                    "scrutinio_finale": p.is_scrutinio_finale,
                }
                for p in periodi_raw
            ]
        if docenti_raw:
            output["docenti"] = [
                {
                    "cognome": d.des_cognome,
                    "nome": d.des_nome,
                    "email": d.des_email or None,
                    "materie": d.materie,
                }
                for d in sorted(docenti_raw, key=lambda x: x.des_cognome)
            ]
        print(json.dumps(output, ensure_ascii=False, indent=2))
    else:
        if all(not sezione[PLURALI[campo]] for _, sezione, campo in sezioni):
            print("Nessun elemento trovato nell'intervallo richiesto.")
        # Senza --dal/--al bacheca e bacheca alunno includono anche voci più vecchie
        # ancora in sospeso: l'intestazione lo dice, altrimenti "dal" sembrerebbe sbagliato.
        nota_sospesi = {
            "Bacheca": ", più quelle precedenti ancora in sospeso",
            "Bacheca alunno": ", più quelli precedenti ancora da scaricare",
        }
        for titolo, sezione, campo in sezioni:
            nota = nota_sospesi.get(titolo, "") if in_sospeso_al is not None else ""
            stampa_sezione_testo(titolo, sezione, campo, nota)
        # Periodi, media e docenti non dipendono dall'intervallo: si stampano sempre se presenti.
        if periodi_raw or media_generale is not None:
            stampa_periodi(periodi_raw, media_generale)
        if docenti_raw:
            stampa_docenti(docenti_raw)


if __name__ == "__main__":
    main()
