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

    host = _norm_host(cible or "")
    if not host or not _HOST_RE.match(host):
        _journal({"event": "refuse", "outil": outil, "raison": "cible invalide"})
        return {"statut": "refuse", "raison": f"cible invalide: {cible!r}"}

    try:
        permis, _max, _delai = load_targets(CIBLES)
    except ReconError as exc:
        _journal({"event": "refuse", "outil": outil, "raison": "liste blanche absente/illisible"})
        return {"statut": "refuse", "raison": str(exc)}
    if host not in permis:
        _journal({"event": "refuse", "outil": outil, "cible": host, "raison": "hors liste blanche"})
        return {"statut": "refuse",
                "raison": f"REFUSÉ : {host} n'est pas dans la liste blanche.",
                "cibles_permises": permis}

    script = OUTILS_DIR / OUTILS[outil][0]
    argv = [PYTHON, "-I", str(script), "--json", host]

    if dry_run:
        _journal({"event": "dry_run", "outil": outil, "cible": host})
        return {"statut": "a_blanc", "outil": outil, "cible": host,
                "lancerait": " ".join(argv), "note": "Rien n'a été lancé."}

    t = now()
    if t < ETAT.ouvert_jusqua:
        reste = int(ETAT.ouvert_jusqua - t)
        _journal({"event": "coupe_circuit", "outil": outil, "cible": host})
        return {"statut": "refuse",
                "raison": f"Coupe-circuit ouvert ({BREAKER_FAILS} échecs de suite). "
                          f"Réessaie dans {reste} s, après avoir vérifié le réseau."}

    if not script.is_file():
        _journal({"event": "erreur", "outil": outil, "raison": f"script absent: {script}"})
        return {"statut": "erreur", "raison": f"Outil Tacit introuvable : {script}"}

    attente = MIN_INTERVAL_S - (t - ETAT.dernier_lancement)
    if attente > 0:
        sleep(attente)

    ETAT.dernier_lancement = now()
    debut = ETAT.dernier_lancement
    try:
        proc = run(argv, capture_output=True, text=True, timeout=TIMEOUT_S,
                   cwd=str(OUTILS_DIR), stdin=subprocess.DEVNULL)
        code: Optional[int] = proc.returncode
        sortie, trous = proc.stdout or "", proc.stderr or ""
    except subprocess.TimeoutExpired:
        code, sortie, trous = None, "", f"délai dépassé ({TIMEOUT_S} s)"
    except OSError as exc:
        code, sortie, trous = None, "", f"lancement impossible: {exc}"
    duree = round(now() - debut, 2)

    echec = code is None or code in _ECHEC_CODES
    if echec:
        ETAT.echecs_de_suite += 1
        if ETAT.echecs_de_suite >= BREAKER_FAILS:
            ETAT.ouvert_jusqua = now() + BREAKER_COOLDOWN_S
    else:
        ETAT.echecs_de_suite = 0

    try:
        resultat: Any = json.loads(sortie) if sortie.strip() else None
    except ValueError:
        resultat = None

    _journal({"event": "lance", "outil": outil, "cible": host, "code": code,
              "duree_s": duree, "echec": echec, "trous": trous.strip()[:500]})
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


def cibles_permises() -> Dict[str, Any]:
    try:
        permis, _max, _delai = load_targets(CIBLES)
    except ReconError as exc:
        return {"statut": "refuse", "raison": str(exc)}
    return {"statut": "ok", "cibles_permises": permis}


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
    return tools


@server.call_tool()
async def call_tool(name: str, arguments: Dict[str, Any]) -> List[TextContent]:
    arguments = arguments or {}
    if name == "tacit_cibles_permises":
        out = cibles_permises()
    else:
        out = await asyncio.to_thread(
            lancer_outil, name, str(arguments.get("cible", "")), bool(arguments.get("dry_run", False)))
    return [TextContent(type="text", text=json.dumps(out, ensure_ascii=False, indent=2))]


async def main() -> None:
    async with stdio_server() as (read_stream, write_stream):
        await server.run(read_stream, write_stream, server.create_initialization_options())


if __name__ == "__main__":
    asyncio.run(main())
