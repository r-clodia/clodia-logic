"""Proxy umano→gateway per l'approvazione dei GATE (M-gate, sostituisce sudo).

La webUI/PWA mostra le richieste di gate pending; l'utente loggato **nel
contesto** approva/nega. L'approvazione conia una capability `ccap1`
(cap=gate:<verb>) — prova crittografica del consenso — e la registra nel
gateway.

Chi ha titolo a decidere dipende da COSA il gate attraversa (voce 23, emendata
dalla 26), non dal verbo in sé:

  - i gate **system** cambiano le regole della macchina e li decide un admin;
  - i gate **walls** e **outward** attraversano il confine di uno scope, e li
    decide l'**owner di quello scope** (voce 24). Un admin non lo sostituisce:
    se lo facesse, l'autorità dell'owner sarebbe decorativa.

Resta il vincolo di sempre: non puoi delegare ciò che non hai.
"""
from __future__ import annotations

import asyncio
import logging
import os

import requests
from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from ..colony import pki
from . import admin, topics_client
from .agents import _principal_from_request

LOG = logging.getLogger("agent-server.api.gate")
router = APIRouter()

_TOKEN_TTL = 120
_HTTP_TIMEOUT = 15


def _post_outcome(chat: str | None, principal: str, text: str) -> None:
    if not chat or not chat.startswith("chan:"):
        return
    parts = chat.split(":")
    if len(parts) < 3:
        return
    try:
        topics_client.post_message(parts[1], parts[2], principal, text, kind="human")
    except Exception as e:  # noqa: BLE001
        LOG.warning("post esito gate in chat %s fallito: %s", chat, e)


#: Chiave di gate di `copybrain.assume` e durata massima del suo consenso
#: (clodia-platform#393). La fine vera è la fine dello spawn.
COPYBRAIN_PREFIX = "copybrain:"
COPYBRAIN_MINUTES = 24 * 60


def release_spawn_loans(agent: str, instance: str) -> list[str]:
    """Ritira i prestiti `copybrain` di uno spawn che termina. Best-effort:
    chiamata dalla chiusura della sessione, non deve mai impedirla. Se il
    gateway non risponde resta il tetto di 24 ore della capability."""
    if not agent or not instance or instance == "-":
        return []
    try:
        r = _gw("POST", "/revoke_instance", agent, {"agent": agent, "instance": instance})
        if r.status_code == 200:
            revocati = (r.json() or {}).get("revoked") or []
            if revocati:
                LOG.info("copybrain: fine spawn %s@%s, revocati %s", agent, instance, revocati)
            return revocati
        LOG.warning("copybrain: revoca di fine spawn %s@%s → HTTP %s",
                    agent, instance, r.status_code)
    except Exception as e:  # noqa: BLE001
        LOG.warning("copybrain: revoca di fine spawn %s@%s non riuscita: %s", agent, instance, e)
    return []


def _gw_base() -> str:
    mcp = os.environ.get("CLODIA_TOOLS_MCP_URL", "http://clodia-tools:7849/mcp/")
    base = mcp.rstrip("/")
    if base.endswith("/mcp"):
        base = base[: -len("/mcp")]
    return f"{base}/internal/gate"


def _gw(method: str, path: str, principal: str, json: dict | None = None):
    # The agent-server's OWN call: the gateway requires the signed service role
    # on its internal routes (clodia-platform#584) — an agent's runtime token,
    # which carries `agent: clodia` too, no longer passes.
    token = pki.mint_session_token("clodia", ttl_seconds=_TOKEN_TTL, principal=principal,
                                   role=pki.ROLE_AGENT_SERVER)
    r = requests.request(method, f"{_gw_base()}{path}",
                         headers={"Authorization": f"Bearer {token}"},
                         json=json, timeout=_HTTP_TIMEOUT)
    return r


def _scope_of(chat: str | None) -> tuple[str, str] | None:
    """`chan:<tier>:<name>:...` → (tier, name). Fuori da una stanza: None."""
    if not chat or not chat.startswith("chan:"):
        return None
    p = chat.split(":")
    return (p[1], p[2]) if len(p) >= 3 else None


def _is_scope_owner(principal: str, scope: tuple[str, str]) -> bool:
    """Fail-closed: se non riusciamo a leggere il topic, NON siamo owner.

    Degradare ad «autorizzato» su un errore di lettura trasformerebbe un guasto
    in un permesso — è il difetto che è costato tre giri il 6 agosto, quando un
    500 del gateway è arrivato travestito da rifiuto di permesso.
    """
    try:
        meta = (topics_client.open_topic(scope[0], scope[1]) or {}).get("meta") or {}
    except Exception as e:  # noqa: BLE001
        LOG.warning("owner di %s/%s illeggibile: %s", scope[0], scope[1], e)
        return False
    return bool(principal) and principal == meta.get("owner")


def _standing(req: dict) -> tuple[str, str, str]:
    """Chi ha titolo su QUESTO gate: `(chi, cosa attraversa, dettaglio)`.

    Esiste per non scrivere due volte la stessa regola. La card deve dire «cosa
    attraversa e chi decide», e la via comoda sarebbe ricalcolarlo nel frontend
    a partire dalla classe: due copie della stessa regola divergono, e quella
    che diverge è sempre la copia che spiega — cioè si finisce a mostrare
    «decide un admin» a un gate che solo l'owner può sbloccare, e a mandare la
    persona sbagliata a cercare un permesso che non ha.

    `chi` è un identificatore stabile (`owner:<tier>/<name>` oppure `admin`),
    non una frase: chi lo legge deve poterlo confrontare, e una frase italiana
    si riformula il giorno dopo.
    """
    klass = (req.get("class") or "").strip().lower()
    scope = _scope_of(req.get("chat"))
    if klass in ("walls", "outward") and scope:
        dove = f"{scope[0]}/{scope[1]}"
        cosa = ("il confine di questa stanza" if klass == "walls"
                else "l'uscita dei dati da questa stanza")
        return f"owner:{dove}", cosa, dove
    if klass == "system":
        return "admin", "le regole della macchina", ""
    # Senza classe o fuori da una stanza: la regola di prima, l'admin. Non è un
    # ripiego silenzioso — la card lo dice, ed è l'unica risposta che non
    # inventa uno scope.
    return "admin", ("le regole della macchina" if klass else
                     "un confine che il gateway non ha classificato"), ""


def _may_decide(principal: str, req: dict) -> tuple[bool, str]:
    """Chi ha titolo a sbloccare QUESTO gate. Ritorna (ok, motivo del rifiuto).

    La regola segue le classi (voce 23, emendata dalla 26): un gate non è una
    proprietà del verbo, è ciò che accade quando un'azione ATTRAVERSA un
    confine. Chi decide è chi ha titolo su QUEL confine.

      system            → un admin. Sono le regole della macchina, non di una
                          stanza: nessuno scope le possiede.
      walls / outward   → l'OWNER dello scope attraversato (voce 24: «è l'owner
                          del gate a sbloccare o negare»).

    Un admin **non sostituisce** l'owner sui gate della sua stanza. Se lo
    facesse, l'autorità dell'owner sarebbe decorativa — e «dichiarato ma nessuno
    lo porta» è il difetto ricorrente di questa settimana, trovato sette volte.
    Un admin resta ovviamente in grado di cambiare il topic dalla porta
    principale: la differenza è che lì la cosa ha un suo nome e un suo log,
    invece di passare per un consenso dato a nome di qualcun altro.

    Fuori da una stanza (job, turno non presidiato) non c'è owner da chiamare in
    causa: decide un admin, come prima.

    Resta il vincolo di sempre — non puoi delegare ciò che non hai. Per i gate
    di sistema è la RBAC; per walls/outward è la proprietà dello scope, che per
    il terzo termine dell'intersezione (voce 29) porta con sé quei verbi nella
    propria stanza.
    """
    verb = (req.get("verb") or "").strip()
    chi, _cosa, dove = _standing(req)

    if chi.startswith("owner:"):
        if _is_scope_owner(principal, tuple(dove.split("/", 1))):
            return True, ""
        return False, (
            f"'{verb}' attraversa il confine di {dove}: "
            f"lo sblocca l'owner di quel topic, non un admin della piattaforma")

    if admin.is_admin(principal):
        return True, ""
    return False, (f"'{principal}' non è autorizzato al verbo '{verb}' "
                   f"(non puoi delegare ciò che non hai)")


class _Unavailable(Exception):
    """Il gateway non risponde. NON è un rifiuto: un guasto travestito da
    decisione manda a chiedere alla persona sbagliata, ed è esattamente il modo
    in cui il 403 su `packs.import_url` è costato tre diagnosi il 6 agosto."""


def _pending_requests(principal: str, agent: str, instance: str,
                      verb: str) -> list[dict]:
    """**Tutte** le richieste pendenti con quella tripla, come le conosce il GATEWAY.

    `chat` e `class` vengono da lì: prenderle dal body sarebbe chiedere a chi
    approva in quale stanza si trovava l'azione da approvare — la parola di chi
    chiede su dove si trova.

    Sono più di una perché la tripla `agent|instance|verb` **non identifica una
    richiesta**: l'argomento non ne fa parte. Sette tentativi di
    `egress.allow` su destinazioni diverse sono sette richieste e una sola
    tripla (clodia-platform#232). Restituirne solo la prima significa decidere
    su una e crederne un'altra — e la prima non è nemmeno la più vecchia per
    contratto, è solo quella che il gateway ha elencato per prima.
    """
    try:
        r = _gw("GET", "/pending", principal)
    except Exception as e:  # noqa: BLE001
        raise _Unavailable(str(e)) from e
    if r.status_code >= 500:
        raise _Unavailable(f"HTTP {r.status_code}")
    if r.status_code >= 400:
        return []
    return [it for it in (r.json() or {}).get("requests", [])
            if (it.get("agent") == agent and it.get("verb") == verb
                and (it.get("instance") or "-") == instance)]


def _pending_request(principal: str, agent: str, instance: str, verb: str) -> dict | None:
    """La prima richiesta con quella tripla, o `None`.

    Resta per i pochi usi che vogliono un solo campione; chi decide qualcosa
    guarda invece `_pending_requests`, perché la tripla può coprirne più di una.
    """
    trovate = _pending_requests(principal, agent, instance, verb)
    return trovate[0] if trovate else None


def _standing_error(principal: str, agent: str, instance: str,
                    verb: str) -> JSONResponse | None:
    """`None` = ha titolo a decidere. Altrimenti la risposta da restituire.

    Distingue tre esiti, non due: autorizzato, rifiutato, e **non sappiamo**
    (503). Il terzo esiste perché un guasto che si presenta come rifiuto manda
    a chiedere alla persona sbagliata.

    Il titolo si verifica su **ogni** richiesta pendente con quella tripla, non
    sulla prima. Approvare concede il VERBO a `(agent, instance)`: la
    capability sblocca insieme tutte le chiamate in attesa con quella tripla,
    comprese quelle sollevate in una stanza diversa da quella che si sta
    guardando. Controllare solo la prima farebbe decidere l'owner della stanza A
    per una richiesta nata nella stanza B — l'autorità dell'owner di B
    diventerebbe decorativa, che è precisamente ciò che la voce 24 impedisce.
    Con una sola pendente il comportamento è identico a prima.
    """
    try:
        richieste = _pending_requests(principal, agent, instance, verb)
    except _Unavailable as e:
        LOG.warning("titolo a decidere non verificabile (%s@%s:%s): %s",
                    agent, instance, verb, e)
        return JSONResponse(
            {"error": "unavailable",
             "detail": "gateway dei gate non raggiungibile: titolo a decidere "
                       "non verificabile, riprova"}, status_code=503)
    if not richieste:
        # Richiesta scaduta o mai esistita: senza `chat` autorevole non sappiamo
        # quale confine si attraversa → resta la regola di prima, l'admin.
        richieste = [{"verb": verb, "class": None, "chat": None}]
    for req in richieste:
        ok, motivo = _may_decide(principal, req)
        if not ok:
            if len(richieste) > 1:
                motivo += (f" — in coda ci sono {len(richieste)} richieste per "
                           f"'{verb}' e approvarlo le sblocca tutte, quindi "
                           f"serve titolo su ognuna")
            return JSONResponse({"error": "forbidden", "detail": motivo},
                                status_code=403)
    return None


def _owner_of(scope_key: str, cache: dict) -> str:
    """Nome dell'owner di `tier/name`, letto una volta per stanza.

    La cache è per-richiesta e non globale: con dieci gate nella stessa stanza
    si leggerebbe dieci volte lo stesso topic, ma tenerla fra una richiesta e
    l'altra mostrerebbe come owner chi non lo è più — e la card serve proprio a
    dire a chi rivolgersi.
    """
    if scope_key in cache:
        return cache[scope_key]
    tier, _, name = scope_key.partition("/")
    try:
        meta = (topics_client.open_topic(tier, name) or {}).get("meta") or {}
        chi = str(meta.get("owner") or "")
    except Exception as e:  # noqa: BLE001 — illeggibile → nessun nome, non un nome finto
        LOG.warning("owner di %s illeggibile: %s", scope_key, str(e)[:120])
        chi = ""
    cache[scope_key] = chi
    return chi


def _is_watcher(agent: str) -> bool:
    """Vero se chi chiede è il guardiano della modalità debug.

    Serve a dirlo sulla card. Il 10 ago 2026 Davide ha visto `sysadmin` — che
    non è partecipante di quel canale — chiedere un gate in una sua stanza, e la
    lettura naturale è che qualcosa fosse scappato dal recinto. Era invece il
    watcher, svegliato da un turno fallito: comportamento voluto, e illeggibile.

    Una presenza legittima che sembra un'intrusione costa esattamente quanto
    un'intrusione, finché qualcuno non la spiega.
    """
    try:
        from .. import debug_watch
        return bool(agent) and agent == debug_watch.WATCHER and debug_watch.enabled()
    except Exception:  # noqa: BLE001 — senza il modulo non si etichetta nulla
        return False


def _decorate(req: dict, cache: dict) -> dict:
    """Aggiunge alla richiesta COSA attraversa, CHI decide, e chi sta chiedendo.

    Calcolato qui e non nel frontend: la regola del titolo vive in `_standing`,
    e una seconda copia che serve solo a spiegare diverge da quella che decide.
    """
    chi, cosa, dove = _standing(req)
    fuori = {**req, "crosses": cosa, "decided_by": chi}
    if _is_watcher(req.get("agent") or ""):
        fuori["asker_role"] = "debug-watcher"
        fuori["asker_note"] = (
            "guardiano della modalità debug: non è un partecipante del canale, "
            "è entrato perché un turno è fallito lì")
    if chi.startswith("owner:"):
        nome = _owner_of(dove, cache)
        fuori["decider_name"] = nome
        fuori["scope"] = dove
    return fuori


@router.get("/api/gate/pending")
async def pending(request: Request):
    principal = _principal_from_request(request)
    if not principal:
        return JSONResponse({"error": "unauthorized"}, status_code=401)
    r = _gw("GET", "/pending", principal)
    if r.status_code >= 400:
        return JSONResponse({"requests": []})
    corpo = r.json() or {}
    cache: dict = {}
    corpo["requests"] = [await asyncio.to_thread(_decorate, q, cache)
                         for q in (corpo.get("requests") or [])]
    return JSONResponse(corpo, status_code=r.status_code)


def _correction_unsupported(pending: list[dict]) -> str | None:
    """Why the gateway cannot take corrections for these requests, or None.

    A gateway with gate-modify (clodia-tools #339) lists `editable` on every
    pending request (None when the call has no editable field); one without
    it does not have the key at all."""
    if not pending:
        return "no pending request for this call: nothing to correct"
    if not all("editable" in p for p in pending):
        return ("the gateway does not support corrections (clodia-tools gate-modify "
                "#339 not deployed): approving would run the ORIGINAL arguments")
    if not any(p.get("editable") for p in pending):
        return "this call has no editable field"
    return None


def _correction_confirmed(r, modified: dict) -> bool:
    """The grant response says the correction was applied: it echoes the
    validated `modified` (or at least `modified_fields`)."""
    try:
        corpo = r.json() or {}
    except Exception:  # noqa: BLE001
        return False
    echoed = corpo.get("modified")
    if isinstance(echoed, dict):
        return echoed == modified
    fields = corpo.get("modified_fields")
    return isinstance(fields, list) and sorted(fields) == sorted(modified)


#: The gate key of a courier send (#736): the egress PDP's own for mail.
_COURIER_KEY = "egress:email:mailto:"


async def _courier_decided(instance: str, verb: str, approved: bool) -> None:
    """The room decided on a recipient of the courier's queue (#736): its
    waiting mail is `queued` or `denied`. The instance of a courier request
    is the room (`tier/name`). Never raises: the gate decision stands."""
    if not verb.startswith(_COURIER_KEY) or "/" not in instance:
        return
    tier, _, name = instance.partition("/")
    try:
        from ..courier import outbox
        moved = await asyncio.to_thread(outbox.decided, tier, name, verb, approved)
    except Exception as e:  # noqa: BLE001
        LOG.warning("courier: decision on %s not applied (%s)", verb, type(e).__name__)
        return
    if moved and not approved:
        from ..courier import core
        for item in moved:
            await core._post(tier, name, f"⛔ Non spedita: {core._what(item)} — "
                                         "destinatario negato.")


@router.post("/api/gate/approve")
async def approve(request: Request):
    """Approva un gate: consente a (agent, instance) l'uso di `verb`."""
    principal = _principal_from_request(request)
    if not principal:
        return JSONResponse({"error": "unauthorized"}, status_code=401)
    try:
        body = await request.json()
    except Exception:  # noqa: BLE001
        body = {}
    agent = (body.get("agent") or "").strip()
    instance = (body.get("instance") or "-").strip() or "-"
    verb = (body.get("verb") or "").strip()
    minutes = body.get("minutes", 10)
    # Approve WITH CORRECTIONS (clodia-platform#448): the fields the approver
    # changed. The gateway validates them against the verb's editable fields
    # and re-judges the corrected call; here we only refuse what cannot be a
    # correction at all.
    modified = body.get("arguments")
    if modified is not None and not isinstance(modified, dict):
        return JSONResponse({"error": "arguments deve essere un oggetto"}, status_code=400)
    # Fin dove vale questo sì (clodia-platform#693): una matrice CHI × DOVE.
    # CHI: solo questo spawn (il consenso di oggi), questo seed, tutti gli
    # agenti; DOVE: questa stanza o tutta l'istanza. `remember` è la forma di
    # prima (webui più vecchie): once = solo lo spawn, topic/global = tutti gli
    # agenti in stanza / ovunque — ciò che quei bottoni hanno sempre fatto.
    if not (agent and verb):
        return JSONResponse({"error": "agent/verb richiesti"}, status_code=400)
    chi = str(body.get("who") or "").strip().lower()
    dove_w = str(body.get("where") or "").strip().lower()
    if not chi:
        legacy = (body.get("remember") or "once").strip().lower()
        if legacy not in ("once", "topic", "global"):
            return JSONResponse({"error": f"remember sconosciuto: {legacy}"},
                                status_code=400)
        chi, dove_w = {"once": ("spawn", ""), "topic": ("all", "chat"),
                       "global": ("all", "global")}[legacy]
    if chi not in ("spawn", "seed", "all"):
        return JSONResponse({"error": f"who sconosciuto: {chi}"}, status_code=400)
    if chi != "spawn" and dove_w not in ("chat", "global"):
        return JSONResponse({"error": "where: chat o global"}, status_code=400)
    ricorda = "once" if chi == "spawn" else ("topic" if dove_w == "chat" else "global")
    if modified and ricorda != "once":
        # A correction answers THIS call (#448). Remembering it would turn one
        # corrected message into a standing rule. Refused before anything is minted.
        return JSONResponse({"error": "una correzione vale solo per stavolta"},
                            status_code=400)
    if verb.startswith(COPYBRAIN_PREFIX):
        # `copybrain` (clodia-platform#393): il consenso vale per QUESTO spawn
        # fino alla sua fine. «Ricorda» lo estenderebbe agli spawn futuri — cioè
        # al seed — e non si offre; la durata è quella dello spawn, chiusa dalla
        # revoca di `release_spawn_loans`, con il tetto della capability come rete.
        if ricorda != "once":
            return JSONResponse(
                {"error": "forbidden",
                 "detail": "copybrain vale solo per lo spawn che lo chiede: non si "
                           "ricorda per la stanza né per l'istanza"}, status_code=400)
        if instance in ("", "-"):
            return JSONResponse(
                {"error": "bad_request",
                 "detail": "copybrain senza spawn: il consenso non è scopabile"},
                status_code=400)
        # Lo decide un ADMIN (correzione di Davide, 26 set 2026). Il gateway lo
        # classifica già `system`, ma qui non ci si affida alla sola classe che
        # viaggia con la richiesta: una richiesta scaduta o una classe sbagliata
        # non devono riaprire il prestito di un mestiere a chi possiede una stanza.
        if not admin.is_admin(principal):
            return JSONResponse(
                {"error": "forbidden",
                 "detail": "copybrain presta a uno spawn i verbi di un altro seed: "
                           "lo approva un admin della piattaforma, non l'owner "
                           "della stanza"}, status_code=403)
        minutes = COPYBRAIN_MINUTES
    rifiuto = await asyncio.to_thread(_standing_error, principal, agent, instance, verb)
    if rifiuto is not None:
        return rifiuto
    if modified:
        # A gateway without clodia-tools gate-modify (#339) would ignore
        # `modified` and grant the ORIGINAL call: the approver's correction
        # would vanish and the uncorrected message would go out. Such a gateway
        # does not list `editable` on its pending requests, so this is checked
        # BEFORE anything is minted, and refused loudly.
        try:
            _pend = await asyncio.to_thread(_pending_requests, principal, agent,
                                            instance, verb)
        except _Unavailable as e:
            return JSONResponse({"error": "gateway_unavailable", "detail": str(e)[:200]},
                                status_code=503)
        unsupported = _correction_unsupported(_pend)
        if unsupported:
            LOG.error("gate approve %s@%s:%s with corrections refused: %s",
                      agent, instance, verb, unsupported)
            return JSONResponse({"error": "correction_unsupported", "detail": unsupported},
                                status_code=409)
    # SECONDO titolo, e più stretto del primo: chi possiede la stanza decide per
    # la stanza; per l'istanza intera decide chi possiede l'istanza.
    #
    # Non è pignoleria. «Approva ovunque» scritto nella lista globale vale per
    # OGNI stanza, comprese quelle di cui chi approva non sa nulla — e un owner
    # che aprisse una destinazione per tutti starebbe decidendo al posto di
    # altri owner. Chiedere qui l'admin è ciò che tiene separato «la mia stanza»
    # da «la macchina», la stessa separazione che regge le classi dei gate.
    if ricorda == "global" and not admin.is_admin(principal):
        return JSONResponse(
            {"error": "forbidden",
             "detail": "«approva ovunque» scrive nella lista dell'ISTANZA: vale "
                       "anche nelle stanze che non sono tue, quindi lo decide un "
                       "admin della piattaforma. Puoi approvare per questa stanza "
                       "o solo per stavolta."}, status_code=403)
    try:
        cap = pki.mint_capability(agent, instance, minutes, by=principal,
                                  cap=f"gate:{verb}")
    except Exception as e:  # noqa: BLE001
        LOG.error("mint_capability(gate) fallito per %s@%s:%s: %s", agent, instance, verb, e)
        return JSONResponse({"error": "mint_failed", "detail": str(e)}, status_code=500)
    # The row of the matrix (#693): the gateway must not turn «solo questo
    # spawn» / «questo seed» into a list entry for every agent afterwards.
    grant_body = {"agent": agent, "instance": instance, "verb": verb, "token": cap["token"],
                  "who": chi}
    if modified:
        grant_body["modified"] = modified
    # The room to remember in is read BEFORE the grant: granting resolves the
    # request on the gateway, and a lookup afterwards finds nothing. A sync
    # gate hid it — its waiting call remembers on its own — but nobody waits
    # on an async one (a courier send, #736): on terra, 29 Nov 2026, «Autorizza
    # nel canale» granted and remembered nothing.
    _pendenti_prima: list[dict] | None = None
    if ricorda != "once":
        try:
            _pendenti_prima = _pending_requests(principal, agent, instance, verb)
        except _Unavailable:
            _pendenti_prima = None
    r = _gw("POST", "/grant", principal, grant_body)
    LOG.info("gate approve %s@%s:%s da %s (jti=%s, remember=%s) → %s", agent,
             instance, verb, principal, cap.get("jti"), ricorda, r.status_code)
    if modified and r.status_code == 200 and not _correction_confirmed(r, modified):
        # Second line of defence: the gateway accepted the grant but does not
        # say it applied the correction. Never report this as an approval —
        # the call may run on the original arguments — and say so where the
        # approver is looking.
        LOG.error("gate approve %s@%s:%s: the gateway did NOT confirm the correction "
                  "(fields %s) — the call may run on its original arguments",
                  agent, instance, verb, sorted(modified))
        await asyncio.to_thread(
            _post_outcome, body.get("chat"), principal,
            f"⚠️ @{agent}: {verb} approvato ma il gateway NON ha confermato la "
            f"correzione ({', '.join(sorted(modified))}): la chiamata potrebbe "
            f"partire con gli argomenti originali.")
        return JSONResponse({"error": "correction_not_confirmed",
                             "detail": "the gateway granted the call without confirming "
                                       "the corrected arguments (clodia-tools #339)",
                             "fields": sorted(modified)}, status_code=502)
    memoria = None
    if r.status_code == 200 and ricorda != "once":
        # La capability è già stata concessa: la chiamata in attesa procede
        # comunque, e questo passo riguarda solo le VOLTE SUCCESSIVE. In
        # quest'ordine perché se scrivere la lista fallisce, l'agente non resta
        # bloccato per un difetto della memoria — l'approvazione era valida.
        # La stanza la dice il GATEWAY, non il corpo della richiesta: chiederla a
        # chi approva significherebbe fidarsi della sua parola su dove si trovava
        # l'azione da approvare — e qui quella parola diventa una voce in una
        # whitelist permanente.
        #
        # E la stanza deve essere UNA. Con più pendenti sulla stessa tripla
        # (l'argomento non fa parte dell'identità, clodia-platform#232) la prima
        # della lista può venire da un'altra stanza: ricordarci la destinazione
        # lì scriverebbe una voce permanente in una whitelist che quella stanza
        # non ha mai chiesto. Nel dubbio non si ricorda e si dice perché —
        # l'approvazione di stavolta resta valida.
        if _pendenti_prima is not None:
            _pendenti = _pendenti_prima
        else:
            try:
                _pendenti = _pending_requests(principal, agent, instance, verb)
            except _Unavailable:
                _pendenti = []
        _stanze = {f"{s[0]}/{s[1]}" for s in
                   (_scope_of(p.get("chat")) for p in _pendenti) if s}
        dove = _stanze.pop() if (ricorda == "topic" and len(_stanze) == 1) else ""
        if ricorda == "topic" and not dove:
            memoria = {"remembered": False,
                       "error": ("non so in quale stanza ricordarlo: in coda ci "
                                 f"sono {len(_pendenti)} richieste per '{verb}' "
                                 "da stanze diverse"
                                 if len(_stanze) > 1 else
                                 "non so in quale stanza ricordarlo: la richiesta "
                                 "non dichiara un canale")}
        else:
            if chi == "all" and verb.startswith(("egress:", "ingress:")):
                # The direction is the gate's own (`egress:…` / `ingress:…`): a
                # source approved «always» goes into the INGRESS list, not the
                # egress one (clodia-platform#569).
                _dir = verb.split(":", 1)[0]
                rr = _gw("POST", "/allow", principal,
                         {"verb": verb, "direction": _dir, "scope": dove})
            else:
                # A rule (#693): the gateway decides which cells the gate has
                # and writes the A·V·R·Q tuple — the seed or `*`, the verb,
                # the exact targets of the gate, at the level that asked.
                rr = _gw("POST", "/remember", principal,
                         {"verb": verb, "agent": agent if chi == "seed" else "*",
                          "scope": dove, "by": principal})
            # `remembered` si scrive SEMPRE, anche in caso di errore. Lasciarlo
            # assente farebbe funzionare i controlli — una chiave mancante è
            # falsa — al prezzo di un corpo in cui «non ricordato» è
            # un'informazione implicita: chi legge la risposta non trova la
            # differenza fra «non è riuscito» e «non è stato chiesto».
            try:
                memoria = rr.json()
            except Exception:  # noqa: BLE001
                memoria = {"error": rr.text[:200]}
            if rr.status_code != 200 or "remembered" not in memoria:
                memoria = {"remembered": False,
                           "error": str(memoria.get("error") or f"HTTP {rr.status_code}")[:200]}
    if r.status_code == 200:
        per_chi = {"spawn": "", "seed": f" per {agent}",
                   "all": " per tutti gli agenti"}[chi]
        quanto = {"once": f"per stavolta (solo {instance})" if instance not in ("", "-")
                  else "per stavolta",
                  "topic": f"e ricordato{per_chi} in questa stanza",
                  "global": f"e ricordato{per_chi} in tutta l'istanza"}[ricorda]
        if memoria and not memoria.get("remembered"):
            # Dirlo: un'approvazione che si crede permanente e non lo è
            # ricompare domani, e chi la rivede pensa che il gate sia rotto.
            quanto = f"per stavolta (non ricordato: {memoria.get('error', '?')})"
        await asyncio.to_thread(_post_outcome, body.get("chat"), principal,
                      f"🔓 @{agent}: approvato l'uso di {verb} — {quanto}")
        # A courier send waiting on this recipient (#736) leaves the gate only
        # when the recipient was really added to a list: an approval that was
        # not remembered would be refused again at sending time.
        if not memoria or memoria.get("remembered"):
            await _courier_decided(instance, verb, True)
    corpo = r.json() if r.status_code == 200 else {"error": r.text[:200]}
    if memoria is not None:
        corpo["memory"] = memoria
    return JSONResponse(corpo, status_code=r.status_code)


@router.post("/api/gate/deny")
async def deny(request: Request):
    principal = _principal_from_request(request)
    if not principal:
        return JSONResponse({"error": "unauthorized"}, status_code=401)
    try:
        body = await request.json()
    except Exception:  # noqa: BLE001
        body = {}
    agent = (body.get("agent") or "").strip()
    verb = (body.get("verb") or "").strip()
    instance = (body.get("instance") or "-").strip() or "-"
    # Anche negare è una decisione sulla richiesta di qualcun altro. Finora non
    # aveva alcun controllo: chiunque autenticato poteva negare il gate di
    # chiunque — non una fuga di dati, ma il modo più economico per fermare il
    # lavoro altrui. Stesso titolo dell'approvazione.
    rifiuto = await asyncio.to_thread(_standing_error, principal, agent, instance, verb)
    if rifiuto is not None:
        return rifiuto
    r = _gw("POST", "/deny", principal,
            {"agent": agent, "instance": instance, "verb": verb})
    if r.status_code == 200:
        await asyncio.to_thread(_post_outcome, body.get("chat"), principal,
                                f"⛔ @{agent}: negato l'uso di {verb}")
        await _courier_decided(instance, verb, False)
    return JSONResponse(r.json(), status_code=r.status_code)
