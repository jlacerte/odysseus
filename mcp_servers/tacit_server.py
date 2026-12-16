"""
tacit_server.py
MCP server exposing a FEW of Tacit's passive security tools to Odysseus.

The tools themselves live outside this repo (Tacit's own repo,
``securite-web-outils/outils``). This server only launches them, one site at a
time, and only for a site on the allow-list. It adds no capability of its own:
each tool reads what a site already shows every visitor (headers, certificate,
DNS NS records). No port scan, no path probing, no form, no injection.

Guards (they hold whatever the model asks):
  - allow-list: ``data/pentest-cibles-tacit.json`` (same file as pentest_recon,
    outside Git). A site not on it is REFUSED, nothing is launched;
  - one site per call, fixed tool table, no free arguments; the site is
    validated (no leading "-", no spaces, no scheme tricks) before use;
  - no shell: argv list, hard timeout, stdout and stderr captured apart;
  - at least MIN_INTERVAL_S seconds between two launches;
  - circuit breaker: 3 failures in a row -> every launch refused for
    BREAKER_COOLDOWN_S;
  - JSONL journal with timestamps (data/tacit-mcp/journal.jsonl);
  - ``dry_run=true`` says what would be launched, launches nothing.

Settings (environment, all optional):
  TACIT_OUTILS_DIR   folder of the Tacit tools (default ~/dev/securite-web-outils/outils)
  TACIT_PYTHON       python that runs them; needs TLS 1.3, so NOT Apple's 3.9
                     (default /opt/homebrew/bin/python3)
  TACIT_CIBLES       allow-list file (default <odysseus>/data/pentest-cibles-tacit.json)
  TACIT_ETAT_DIR     journal/state folder (default <odysseus>/data/tacit-mcp)
"""
from __future__ import annotations

import asyncio
import json
import os
import re
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

from mcp.server import Server
from mcp.server.stdio import stdio_server
from mcp.types import TextContent, Tool, ToolAnnotations

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from src.pentest_recon import ReconError, _norm_host, load_targets  # noqa: E402

# --------------------------------------------------------------------------- #
# Settings                                                                     #
# --------------------------------------------------------------------------- #
OUTILS_DIR = Path(os.environ.get(
    "TACIT_OUTILS_DIR", str(Path.home() / "dev" / "securite-web-outils" / "outils")))
PYTHON = os.environ.get("TACIT_PYTHON", "/opt/homebrew/bin/python3")
CIBLES = Path(os.environ.get("TACIT_CIBLES", str(ROOT / "data" / "pentest-cibles-tacit.json")))
ETAT_DIR = Path(os.environ.get("TACIT_ETAT_DIR", str(ROOT / "data" / "tacit-mcp")))

TIMEOUT_S = 90            # dns_sante may wait ~10 s per resolver; headers do 2 requests
MIN_INTERVAL_S = 2.0      # politeness between two launches
BREAKER_FAILS = 3         # failures in a row before the breaker opens
BREAKER_COOLDOWN_S = 300  # how long it stays open
MAX_TEXT = 20000          # cap on what is returned to the model
COLLECTE_TIMEOUT_S = 900  # analyste.py collecter runs 9 passive tools, one after the other
FAITS_TIMEOUT_S = 60      # faits / relecture only read local files
MAX_TEXT_ANALYSTE = 8000  # the local model has a 16k context: keep each answer small
ANALYSTE = "analyste.py"

# Tool name -> (script, what it does, in plain French for the model)
OUTILS: Dict[str, tuple] = {
    "tacit_entetes": (
        "verif_entetes.py",
        "Lit les en-têtes de sécurité de la page d'accueil (HSTS, CSP, cadres, nosniff, "
        "cookies, fuites de version) et vérifie que http redirige vers https. Deux requêtes "
        "au plus. Verdict VERT / ORANGE / ROUGE, GRIS = non vérifié.",
    ),
    "tacit_certificat": (
        "verif_ssl.py",
        "Lit le certificat TLS présenté par le site : accepté ou non par un navigateur, "
        "émetteur, dates de validité. Une seule connexion TLS normale.",
    ),
    "tacit_dns": (
        "dns_sante.py",
        "Vérifie que le DNS du domaine répond (une requête NS). États : repond, inexistant, "
        "panne, non_verifie (jamais lu comme une panne).",
    ),
}

# A plain host name or IPv4 address: letters, digits, dots, hyphens; never
# starting with "-" (it would be read as an option by the tool).
_HOST_RE = re.compile(r"^[a-z0-9](?:[a-z0-9.-]{0,251}[a-z0-9])?$")

# Exit codes the tools use for "nothing could be verified" (see their docstrings).
_ECHEC_CODES = {1, 2, 4}


class _Etat:
    """In-process breaker and pacing. One server process = one state."""

    def __init__(self) -> None:
        self.echecs_de_suite = 0
        self.ouvert_jusqua = 0.0
        self.dernier_lancement = 0.0


ETAT = _Etat()


def _now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _journal(entry: Dict[str, Any]) -> None:
    """Append one line to the journal. A journal failure is reported on stderr,
    never swallowed, and never blocks the answer."""
    try:
        ETAT_DIR.mkdir(parents=True, exist_ok=True)
        with (ETAT_DIR / "journal.jsonl").open("a", encoding="utf-8") as fh:
            fh.write(json.dumps({"ts": _now_iso(), **entry}, ensure_ascii=False) + "\n")
    except OSError as exc:
        print(f"[tacit_server] journal illisible: {exc}", file=sys.stderr)


def _cut(text: str) -> str:
    return text if len(text) <= MAX_TEXT else text[:MAX_TEXT] + "\n[… coupé]"


def lancer_outil(
    outil: str,
    cible: str,
    dry_run: bool = False,
    *,
    run: Callable[..., subprocess.CompletedProcess] = subprocess.run,
    now: Callable[[], float] = time.time,
    sleep: Callable[[float], None] = time.sleep,
) -> Dict[str, Any]:
    """Launch one Tacit tool on one allow-listed site. Returns a dict for the model.

    run/now/sleep are injectable for tests.
    """
    if outil not in OUTILS:
        return {"statut": "refuse", "raison": f"outil inconnu: {outil}"}

    host, refus = _controle_cible(outil, cible)
    if refus:
        return refus

    script = OUTILS_DIR / OUTILS[outil][0]
    argv = [PYTHON, "-I", str(script), "--json", host]

    if dry_run:
        _journal({"event": "dry_run", "outil": outil, "cible": host})
        return {"statut": "a_blanc", "outil": outil, "cible": host,
                "lancerait": " ".join(argv), "note": "Rien n'a été lancé."}

    if not script.is_file():
        _journal({"event": "erreur", "outil": outil, "raison": f"script absent: {script}"})
        return {"statut": "erreur", "raison": f"Outil Tacit introuvable : {script}"}

    lance = _executer(outil, host, argv, TIMEOUT_S, run=run, now=now, sleep=sleep)
    if "refus" in lance:
        return lance["refus"]
    code, sortie, trous, echec, duree = (lance[k] for k in ("code", "sortie", "trous", "echec", "duree"))

    try:
        resultat: Any = json.loads(sortie) if sortie.strip() else None
    except ValueError:
        resultat = None

    return {
        "statut": "echec" if echec else "ok",
        "outil": outil,
        "cible": host,
        "code_sortie": code,
        "duree_s": duree,
        "resultat": resultat if resultat is not None else _cut(sortie),
        "trous": _cut(trous.strip()),
        "rappel": "Une requête qui n'a pas abouti veut dire NON VÉRIFIÉ, jamais « absent ».",
    }


def _controle_cible(outil: str, cible: str):
    """-> (host, None) when the site may be read, or (None, refusal dict)."""
    host = _norm_host(cible or "")
    if not host or not _HOST_RE.match(host):
        _journal({"event": "refuse", "outil": outil, "raison": "cible invalide"})
        return None, {"statut": "refuse", "raison": f"cible invalide: {cible!r}"}

    try:
        permis, _max, _delai = load_targets(CIBLES)
    except ReconError as exc:
        _journal({"event": "refuse", "outil": outil, "raison": "liste blanche absente/illisible"})
        return None, {"statut": "refuse", "raison": str(exc)}
    if host not in permis:
        _journal({"event": "refuse", "outil": outil, "cible": host, "raison": "hors liste blanche"})
        return None, {"statut": "refuse",
                      "raison": f"REFUSÉ : {host} n'est pas dans la liste blanche.",
                      "cibles_permises": permis}
    return host, None


def _executer(outil: str, host: str, argv: List[str], timeout: float, *,
              run: Callable[..., subprocess.CompletedProcess] = subprocess.run,
              now: Callable[[], float] = time.time,
              sleep: Callable[[float], None] = time.sleep,
              echec_codes=_ECHEC_CODES) -> Dict[str, Any]:
    """Breaker, pacing, run (no shell), journal. -> {"refus": ...} or the run's outcome."""
    t = now()
    if t < ETAT.ouvert_jusqua:
        reste = int(ETAT.ouvert_jusqua - t)
        _journal({"event": "coupe_circuit", "outil": outil, "cible": host})
        return {"refus": {"statut": "refuse",
                          "raison": f"Coupe-circuit ouvert ({BREAKER_FAILS} échecs de suite). "
                                    f"Réessaie dans {reste} s, après avoir vérifié le réseau."}}

    attente = MIN_INTERVAL_S - (t - ETAT.dernier_lancement)
    if attente > 0:
        sleep(attente)

    ETAT.dernier_lancement = now()
    debut = ETAT.dernier_lancement
    try:
        proc = run(argv, capture_output=True, text=True, timeout=timeout,
                   cwd=str(OUTILS_DIR), stdin=subprocess.DEVNULL)
        code: Optional[int] = proc.returncode
        sortie, trous = proc.stdout or "", proc.stderr or ""
    except subprocess.TimeoutExpired:
        code, sortie, trous = None, "", f"délai dépassé ({timeout:g} s)"
    except OSError as exc:
        code, sortie, trous = None, "", f"lancement impossible: {exc}"
    duree = round(now() - debut, 2)

    echec = code is None or code in echec_codes
    if echec:
        ETAT.echecs_de_suite += 1
        if ETAT.echecs_de_suite >= BREAKER_FAILS:
            ETAT.ouvert_jusqua = now() + BREAKER_COOLDOWN_S
    else:
        ETAT.echecs_de_suite = 0

    _journal({"event": "lance", "outil": outil, "cible": host, "code": code,
              "duree_s": duree, "echec": echec, "trous": trous.strip()[:500]})
    return {"code": code, "sortie": sortie, "trous": trous, "echec": echec, "duree": duree}


def cibles_permises() -> Dict[str, Any]:
    try:
        permis, _max, _delai = load_targets(CIBLES)
    except ReconError as exc:
        return {"statut": "refuse", "raison": str(exc)}
    return {"statut": "ok", "cibles_permises": permis}


# --------------------------------------------------------------------------- #
# Analyst (securite-web-outils/outils/analyste.py)                             #
# The code collects, numbers the facts and checks the model's priorities: a    #
# priority that does not cite a real fact with its exact value is rejected.   #
# --------------------------------------------------------------------------- #
_DOSSIER_RE = re.compile(r"^[a-z0-9](?:[a-z0-9.-]{0,251}[a-z0-9])?-[0-9]{8}-[0-9]{6}$")
_OUTIL_RE = re.compile(r"^[a-z_]{1,40}$")


def _dossiers_dir() -> Path:
    return ETAT_DIR / "dossiers"


def _ouvrir_dossier(nom: str):
    """-> (Path, None) for an existing collection folder, or (None, refusal)."""
    nom = str(nom or "").strip()
    if not _DOSSIER_RE.match(nom):
        return None, {"statut": "refuse", "raison": f"dossier invalide : {nom!r} (nom rendu par tacit_collecter)"}
    chemin = (_dossiers_dir() / nom).resolve()
    if chemin.parent != _dossiers_dir().resolve() or not (chemin / "faits.json").is_file():
        return None, {"statut": "refuse", "raison": f"dossier inconnu : {nom} (lancer tacit_collecter d'abord)"}
    return chemin, None


def _lire_faits(chemin: Path) -> Dict[str, Any]:
    with (chemin / "faits.json").open(encoding="utf-8") as fh:
        return json.load(fh)


def _nom_stable(fait: str, noms: Dict[str, Dict[str, str]]) -> str:
    """verif_entetes:0.constats.1.etat -> verif_entetes:0.constats[CSP].etat when faits.json names it."""
    for liste, par_indice in noms.items():
        prefixe = liste + "."
        if fait.startswith(prefixe):
            indice, _, reste = fait[len(prefixe):].partition(".")
            if indice in par_indice:
                return f"{liste}[{par_indice[indice]}]" + (f".{reste}" if reste else "")
    return fait


def _cut_court(text: str) -> str:
    return text if len(text) <= MAX_TEXT_ANALYSTE else text[:MAX_TEXT_ANALYSTE] + "\n[… coupé : demander un outil à la fois]"


def collecter(cible: str, dry_run: bool = False, *,
              run: Callable[..., subprocess.CompletedProcess] = subprocess.run,
              now: Callable[[], float] = time.time,
              sleep: Callable[[float], None] = time.sleep) -> Dict[str, Any]:
    """Run analyste.py collecter + faits on one allow-listed site, in a new folder."""
    host, refus = _controle_cible("tacit_collecter", cible)
    if refus:
        return refus
    script = OUTILS_DIR / ANALYSTE
    nom = f"{host}-{datetime.now().strftime('%Y%m%d-%H%M%S')}"
    dossier = _dossiers_dir() / nom
    argv = [PYTHON, "-I", str(script), "collecter", host, str(dossier)]
    if dry_run:
        _journal({"event": "dry_run", "outil": "tacit_collecter", "cible": host})
        return {"statut": "a_blanc", "cible": host, "lancerait": " ".join(argv),
                "note": "Rien n'a été lancé."}
    if not script.is_file():
        _journal({"event": "erreur", "outil": "tacit_collecter", "raison": f"script absent: {script}"})
        return {"statut": "erreur", "raison": f"Outil Tacit introuvable : {script}"}
    if dossier.exists():
        return {"statut": "refuse", "raison": f"dossier déjà présent : {nom} ; réessayer dans une seconde"}
    dossier.parent.mkdir(parents=True, exist_ok=True)

    # Code 3 = collected in part: not a failure (the gaps are reported, never hidden).
    lance = _executer("tacit_collecter", host, argv, COLLECTE_TIMEOUT_S,
                      run=run, now=now, sleep=sleep, echec_codes={1, 2})
    if "refus" in lance:
        return lance["refus"]
    if lance["echec"] or lance["code"] not in (0, 3):
        return {"statut": "echec", "cible": host, "code_sortie": lance["code"],
                "trous": _cut_court(lance["trous"].strip())}

    try:
        proc = run([PYTHON, "-I", str(script), "faits", str(dossier)], capture_output=True,
                   text=True, timeout=FAITS_TIMEOUT_S, cwd=str(OUTILS_DIR), stdin=subprocess.DEVNULL)
        faits_ok = proc.returncode == 0
        faits_err = (proc.stderr or "").strip()
    except (subprocess.TimeoutExpired, OSError) as exc:
        faits_ok, faits_err = False, str(exc)
    if not faits_ok or not (dossier / "faits.json").is_file():
        _journal({"event": "erreur", "outil": "tacit_collecter", "cible": host, "raison": faits_err[:500]})
        return {"statut": "erreur", "cible": host, "dossier": nom,
                "raison": f"faits impossibles à extraire : {faits_err[:500]}"}

    d = _lire_faits(dossier)
    faits, noms = d.get("faits") or {}, d.get("noms_stables") or {}
    par_outil: Dict[str, int] = {}
    for fait in faits:
        par_outil[fait.split(":", 1)[0]] = par_outil.get(fait.split(":", 1)[0], 0) + 1
    signaux = [{"fait": _nom_stable(s["fait"], noms), "niveau": s.get("niveau"),
                "valeur": faits.get(s["fait"])} for s in d.get("signaux") or []]
    limites = [f"{l.get('outil')} : {l.get('texte')}" for l in d.get("limites") or []]
    out = {
        "statut": "ok" if lance["code"] == 0 else "partiel",
        "cible": host,
        "dossier": nom,
        "faits_par_outil": par_outil,
        "signaux_rouge_orange": signaux,
        "vu_en_partie": limites,
        "trous": d.get("trous") or [],
        "suite": ("Lire les faits d'un outil avec tacit_faits, puis écrire au plus 3 priorités et "
                  "les faire juger par tacit_verifier. Chaque SIGNAL doit finir dans une priorité "
                  "ou dans « ecartes » avec une raison. Un trou = NON VÉRIFIÉ, jamais « absent »."),
    }
    if len(json.dumps(out, ensure_ascii=False)) > MAX_TEXT_ANALYSTE:
        out["signaux_rouge_orange"] = signaux[:30]
        out["vu_en_partie"] = limites[:15]
        out["note"] = "listes coupées (30 signaux, 15 limites) : le reste est dans faits.json du dossier"
    return out


def lire_faits(dossier: str, outil: str) -> Dict[str, Any]:
    """Facts of ONE tool, as « numéro = valeur » lines the model can cite exactly."""
    chemin, refus = _ouvrir_dossier(dossier)
    if refus:
        return refus
    outil = str(outil or "").strip()
    if not _OUTIL_RE.match(outil):
        return {"statut": "refuse", "raison": f"outil invalide : {outil!r}"}
    d = _lire_faits(chemin)
    noms = d.get("noms_stables") or {}
    lignes = [f"{_nom_stable(f, noms)} = {json.dumps(v, ensure_ascii=False)}"
              for f, v in (d.get("faits") or {}).items() if f.split(":", 1)[0] == outil]
    if not lignes:
        connus = sorted({f.split(":", 1)[0] for f in (d.get("faits") or {})})
        return {"statut": "vide", "raison": f"aucun fait pour {outil}", "outils_avec_faits": connus}
    return {"statut": "ok", "dossier": dossier, "outil": outil, "nombre": len(lignes),
            "faits": _cut_court("\n".join(lignes)),
            "rappel": "Citer un fait par son numéro (à gauche du « = ») avec sa valeur EXACTE (à droite)."}


def verifier(dossier: str, priorites: Any, *,
             run: Callable[..., subprocess.CompletedProcess] = subprocess.run) -> Dict[str, Any]:
    """Write priorites.json and let analyste.py check it (« relecture » = valider + fiche).

    Writes only inside the collection folder. The final report needs a second, independent
    reader (CONSIGNES-analyste.md step 4): this tool never writes relecture.json.
    """
    chemin, refus = _ouvrir_dossier(dossier)
    if refus:
        return refus
    if isinstance(priorites, str):
        try:
            priorites = json.loads(priorites)
        except ValueError as exc:
            return {"statut": "rejete", "rejets": [f"priorités illisibles : {exc}"]}
    if not isinstance(priorites, dict):
        return {"statut": "rejete", "rejets": ["priorités : un objet {domaine, priorites, ecartes} attendu"]}
    fichier = chemin / "priorites.json"
    fichier.write_text(json.dumps(priorites, ensure_ascii=False, indent=1), encoding="utf-8")
    argv = [PYTHON, "-I", str(OUTILS_DIR / ANALYSTE), "relecture", str(chemin), str(fichier)]
    try:
        proc = run(argv, capture_output=True, text=True, timeout=FAITS_TIMEOUT_S,
                   cwd=str(OUTILS_DIR), stdin=subprocess.DEVNULL)
    except (subprocess.TimeoutExpired, OSError) as exc:
        return {"statut": "erreur", "raison": str(exc)}
    _journal({"event": "verifier", "dossier": dossier, "code": proc.returncode})
    if proc.returncode == 2:
        rejets = [l[len("REJET "):] if l.startswith("REJET ") else l
                  for l in (proc.stderr or "").strip().splitlines() if l.strip()]
        return {"statut": "rejete", "rejets": [_cut_court(r) for r in rejets][:30],
                "suite": "Corriger ou retirer chaque priorité rejetée, puis rappeler tacit_verifier. "
                         "Ne jamais contourner le code."}
    if proc.returncode != 0:
        return {"statut": "erreur", "code_sortie": proc.returncode,
                "raison": _cut_court((proc.stderr or proc.stdout or "").strip())}
    return {"statut": "accepte_par_le_code", "dossier": dossier,
            "sortie": _cut_court((proc.stdout or "").strip()),
            "suite": ("Le code accepte : chaque preuve existe et chaque signal est traité. Il ne lit pas "
                      "le sens. Le rapport final demande encore un second lecteur indépendant "
                      "(relecture-fiche.json, consignes CONSIGNES-relecteur.md) : à faire par Justin.")}


# --------------------------------------------------------------------------- #
# MCP plumbing                                                                 #
# --------------------------------------------------------------------------- #
server = Server("tacit")

_SCHEMA_CIBLE = {
    "type": "object",
    "properties": {
        "cible": {"type": "string",
                  "description": "Un seul site (nom de domaine ou adresse), pris dans la liste blanche."},
        "dry_run": {"type": "boolean", "default": False,
                    "description": "Vrai : dire ce qui serait lancé, sans rien lancer."},
    },
    "required": ["cible"],
}


_LECTURE_SEULE = ToolAnnotations(readOnlyHint=True, destructiveHint=False, openWorldHint=True)
# tacit_faits ne lit que le dossier local ; tacit_verifier écrit priorites.json et la fiche de
# relecture dans ce dossier seulement (écriture locale, jamais destructive, jamais le réseau).
_LECTURE_LOCALE = ToolAnnotations(readOnlyHint=True, destructiveHint=False, openWorldHint=False)
_ECRITURE_LOCALE = ToolAnnotations(readOnlyHint=False, destructiveHint=False, openWorldHint=False)
_SCHEMA_DOSSIER = {"type": "string", "description": "Nom du dossier rendu par tacit_collecter."}


@server.list_tools()
async def list_tools() -> List[Tool]:
    # Lecture seule : Odysseus n'offre un outil MCP déclaré par l'opérateur
    # (ODYSSEUS_LOCAL_MCP_READ_TOOLS) que s'il est annoncé non mutant.
    # openWorldHint : les outils lisent un site (passif, liste blanche).
    tools = [Tool(name="tacit_cibles_permises",
                  description="Liste des sites que les outils Tacit ont le droit de lire "
                              "(liste blanche). À consulter avant tout autre outil.",
                  inputSchema={"type": "object", "properties": {}},
                  annotations=_LECTURE_SEULE)]
    for name, (_script, desc) in OUTILS.items():
        tools.append(Tool(name=name,
                          description=desc + " Lecture passive seulement ; refusé hors liste blanche.",
                          inputSchema=_SCHEMA_CIBLE,
                          annotations=_LECTURE_SEULE))
    tools.append(Tool(
        name="tacit_collecter",
        description=("Analyste, étape 1 : lance TOUS les outils passifs de Tacit sur un site de la liste "
                     "blanche (en-têtes, certificat, domaine, courriel, hébergement, pages publiques, JS), "
                     "garde les sorties brutes et numérote chaque fait. Rend le nom du dossier, les "
                     "signaux ROUGE/ORANGE, ce qui est vu en partie et les trous. Peut prendre quelques minutes."),
        inputSchema=_SCHEMA_CIBLE, annotations=_LECTURE_SEULE))
    tools.append(Tool(
        name="tacit_faits",
        description=("Analyste, étape 2 : les faits numérotés d'UN outil d'un dossier de collecte, "
                     "« numéro = valeur ». Une priorité doit citer ces numéros avec leur valeur exacte. "
                     "Ne lit que le dossier local, rien sur le réseau."),
        inputSchema={"type": "object", "properties": {
            "dossier": _SCHEMA_DOSSIER,
            "outil": {"type": "string", "description": "Ex. verif_entetes, verif_ssl, verif_courriel, verif_domaine."}},
            "required": ["dossier", "outil"]},
        annotations=_LECTURE_LOCALE))
    tools.append(Tool(
        name="tacit_verifier",
        description=("Analyste, étape 3 : le CODE juge tes priorités (au plus 3). Format : "
                     "{\"domaine\": \"…\", \"priorites\": [{\"titre\", \"pourquoi\", \"correction\", "
                     "\"preuves\": [{\"fait\": \"numéro\", \"valeur\": valeur exacte}], \"a_confirmer\": [\"…\"]}], "
                     "\"ecartes\": [{\"signal\": \"numéro\", \"raison\": \"…\"}]}. Rejette toute preuve "
                     "inexistante ou de valeur différente, tout signal oublié, toute phrase défendue "
                     "(« n'existe pas », usurpation affirmée). Écrit seulement dans le dossier local."),
        inputSchema={"type": "object", "properties": {
            "dossier": _SCHEMA_DOSSIER,
            "priorites": {"type": "object", "description": "L'objet {domaine, priorites, ecartes}."}},
            "required": ["dossier", "priorites"]},
        annotations=_ECRITURE_LOCALE))
    return tools


@server.call_tool()
async def call_tool(name: str, arguments: Dict[str, Any]) -> List[TextContent]:
    arguments = arguments or {}
    if name == "tacit_cibles_permises":
        out = cibles_permises()
    elif name == "tacit_collecter":
        out = await asyncio.to_thread(
            collecter, str(arguments.get("cible", "")), bool(arguments.get("dry_run", False)))
    elif name == "tacit_faits":
        out = lire_faits(str(arguments.get("dossier", "")), str(arguments.get("outil", "")))
    elif name == "tacit_verifier":
        out = await asyncio.to_thread(verifier, str(arguments.get("dossier", "")), arguments.get("priorites"))
    else:
        out = await asyncio.to_thread(
            lancer_outil, name, str(arguments.get("cible", "")), bool(arguments.get("dry_run", False)))
    return [TextContent(type="text", text=json.dumps(out, ensure_ascii=False, indent=2))]


async def main() -> None:
    async with stdio_server() as (read_stream, write_stream):
        await server.run(read_stream, write_stream, server.create_initialization_options())


if __name__ == "__main__":
    asyncio.run(main())
