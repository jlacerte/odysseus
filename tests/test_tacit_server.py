"""Tests for mcp_servers/tacit_server.py: the guards must hold whatever is asked.

No test launches a real Tacit tool or touches the network: ``run`` is replaced.
"""
import asyncio
import json
import subprocess
from pathlib import Path

import pytest

import mcp_servers.tacit_server as ts


@pytest.fixture
def env(tmp_path, monkeypatch):
    cibles = tmp_path / "cibles.json"
    cibles.write_text(json.dumps({"cibles": ["site-a.test", "10.0.0.9"]}), encoding="utf-8")
    outils = tmp_path / "outils"
    outils.mkdir()
    for script, _d in ts.OUTILS.values():
        (outils / script).write_text("# faux outil\n", encoding="utf-8")
    monkeypatch.setattr(ts, "CIBLES", cibles)
    monkeypatch.setattr(ts, "OUTILS_DIR", outils)
    monkeypatch.setattr(ts, "ETAT_DIR", tmp_path / "etat")
    monkeypatch.setattr(ts, "ETAT", ts._Etat())
    return tmp_path


class FakeRun:
    def __init__(self, code=0, out='{"verdict": "VERT"}', err=""):
        self.calls = []
        self.code, self.out, self.err = code, out, err

    def __call__(self, argv, **kw):
        self.calls.append((argv, kw))
        return subprocess.CompletedProcess(argv, self.code, self.out, self.err)


class Clock:
    def __init__(self):
        self.t = 1000.0
        self.slept = []

    def now(self):
        return self.t

    def sleep(self, s):
        self.slept.append(s)
        self.t += s


def journal(env):
    p = env / "etat" / "journal.jsonl"
    return [json.loads(l) for l in p.read_text(encoding="utf-8").splitlines()] if p.exists() else []


def test_refuse_hors_liste_sans_rien_lancer(env):
    run = FakeRun()
    out = ts.lancer_outil("tacit_entetes", "autre-site.test", run=run)
    assert out["statut"] == "refuse"
    assert "liste blanche" in out["raison"]
    assert run.calls == []
    assert journal(env)[-1]["event"] == "refuse"


@pytest.mark.parametrize("cible", ["-oProxyCommand=x", "site-a.test --x", "", "a b", "site_a.test;ls"])
def test_cible_invalide_refusee(env, cible):
    run = FakeRun()
    out = ts.lancer_outil("tacit_dns", cible, run=run)
    assert out["statut"] == "refuse"
    assert run.calls == []


def test_outil_inconnu_refuse(env):
    run = FakeRun()
    assert ts.lancer_outil("tacit_nmap", "site-a.test", run=run)["statut"] == "refuse"
    assert run.calls == []


def test_liste_blanche_absente_refuse_tout(env, monkeypatch):
    monkeypatch.setattr(ts, "CIBLES", env / "absente.json")
    run = FakeRun()
    out = ts.lancer_outil("tacit_entetes", "site-a.test", run=run)
    assert out["statut"] == "refuse"
    assert run.calls == []


def test_dry_run_ne_lance_rien(env):
    run = FakeRun()
    out = ts.lancer_outil("tacit_certificat", "https://SITE-A.test/page", dry_run=True, run=run)
    assert out["statut"] == "a_blanc"
    assert out["cible"] == "site-a.test"
    assert run.calls == []


def test_lancement_argv_fixe_sans_shell(env):
    run, clock = FakeRun(), Clock()
    out = ts.lancer_outil("tacit_entetes", "site-a.test", run=run, now=clock.now, sleep=clock.sleep)
    assert out["statut"] == "ok"
    assert out["resultat"] == {"verdict": "VERT"}
    argv, kw = run.calls[0]
    assert argv[1:] == ["-I", str(env / "outils" / "verif_entetes.py"), "--json", "site-a.test"]
    assert kw.get("shell") in (None, False)
    assert kw["timeout"] == ts.TIMEOUT_S
    assert journal(env)[-1]["event"] == "lance"


def test_adresse_ip_de_la_liste_acceptee(env):
    run, clock = FakeRun(), Clock()
    out = ts.lancer_outil("tacit_certificat", "10.0.0.9", run=run, now=clock.now, sleep=clock.sleep)
    assert out["statut"] == "ok"
    assert run.calls[0][0][-1] == "10.0.0.9"


def test_delai_entre_deux_lancements(env):
    run, clock = FakeRun(), Clock()
    ts.lancer_outil("tacit_dns", "site-a.test", run=run, now=clock.now, sleep=clock.sleep)
    ts.lancer_outil("tacit_dns", "site-a.test", run=run, now=clock.now, sleep=clock.sleep)
    assert clock.slept and clock.slept[-1] == pytest.approx(ts.MIN_INTERVAL_S)


def test_coupe_circuit_apres_trois_echecs(env):
    run, clock = FakeRun(code=2, out="", err="injoignable"), Clock()
    for _ in range(ts.BREAKER_FAILS):
        assert ts.lancer_outil("tacit_entetes", "site-a.test", run=run,
                               now=clock.now, sleep=clock.sleep)["statut"] == "echec"
    out = ts.lancer_outil("tacit_entetes", "site-a.test", run=run, now=clock.now, sleep=clock.sleep)
    assert out["statut"] == "refuse"
    assert "Coupe-circuit" in out["raison"]
    assert len(run.calls) == ts.BREAKER_FAILS
    clock.t += ts.BREAKER_COOLDOWN_S + 1
    ok = FakeRun()
    assert ts.lancer_outil("tacit_entetes", "site-a.test", run=ok,
                           now=clock.now, sleep=clock.sleep)["statut"] == "ok"


def test_delai_depasse_compte_comme_echec(env):
    def boom(argv, **kw):
        raise subprocess.TimeoutExpired(argv, kw["timeout"])
    clock = Clock()
    out = ts.lancer_outil("tacit_dns", "site-a.test", run=boom, now=clock.now, sleep=clock.sleep)
    assert out["statut"] == "echec"
    assert "délai" in out["trous"]
    assert ts.ETAT.echecs_de_suite == 1


def test_mcp_liste_les_outils(env):
    tools = asyncio.run(ts.list_tools())
    assert [t.name for t in tools] == [
        "tacit_cibles_permises", "tacit_entetes", "tacit_certificat", "tacit_dns",
        "tacit_collecter", "tacit_faits", "tacit_verifier"]


def test_mcp_outils_annonces_lecture_seule(env):
    """Odysseus n'offre un outil MCP déclaré que s'il est annoncé non mutant."""
    from src.mcp_manager import mcp_tool_is_readonly
    for t in asyncio.run(ts.list_tools()):
        if t.name == "tacit_verifier":      # écrit priorites.json dans son dossier local
            continue
        assert t.annotations.readOnlyHint is True
        assert t.annotations.destructiveHint is False
        assert mcp_tool_is_readonly({"name": t.name, "annotations": t.annotations})


def test_mcp_cibles_permises(env):
    res = asyncio.run(ts.call_tool("tacit_cibles_permises", {}))
    assert json.loads(res[0].text)["cibles_permises"] == ["site-a.test", "10.0.0.9"]


# --------------------------------------------------------------------------- #
# Analyst tools                                                                #
# --------------------------------------------------------------------------- #
class FakeAnalyste:
    """Stands for analyste.py: collecter / faits / relecture, without any network."""

    def __init__(self, code_collecte=0, code_relecture=0, rejets=()):
        self.calls = []
        self.code_collecte, self.code_relecture, self.rejets = code_collecte, code_relecture, rejets

    def __call__(self, argv, **kw):
        self.calls.append((argv, kw))
        cmd = argv[3]
        if cmd == "collecter":
            Path(argv[5]).mkdir(parents=True, exist_ok=True)
            return subprocess.CompletedProcess(argv, self.code_collecte, "", "TROU verif_js: code 2")
        if cmd == "faits":
            (Path(argv[4]) / "faits.json").write_text(json.dumps({
                "faits": {"verif_entetes:0.constats.1.etat": "a_ameliorer",
                          "verif_entetes:0.constats.1.nom": "CSP",
                          "verif_ssl:0.jours": 67},
                "trous": ["verif_js: code 2"],
                "limites": [{"outil": "verif_courriel", "texte": "DKIM : sélecteurs courants seulement"}],
                "signaux": [{"fait": "verif_entetes:0.constats.1.etat", "niveau": "ORANGE", "groupe": "g"}],
                "noms_stables": {"verif_entetes:0.constats": {"1": "CSP"}}}), encoding="utf-8")
            return subprocess.CompletedProcess(argv, 0, "3 faits", "")
        if cmd == "relecture":
            err = "\n".join("REJET " + r for r in self.rejets)
            return subprocess.CompletedProcess(argv, self.code_relecture, "fiche de relecture -> x", err)
        raise AssertionError(argv)


@pytest.fixture
def env_analyste(env):
    (env / "outils" / "analyste.py").write_text("# faux analyste\n", encoding="utf-8")
    return env


def test_collecter_refuse_hors_liste(env_analyste):
    run = FakeAnalyste()
    out = ts.collecter("autre-site.test", run=run)
    assert out["statut"] == "refuse" and run.calls == []


def test_collecter_rend_dossier_signaux_et_trous(env_analyste):
    run, clock = FakeAnalyste(code_collecte=3), Clock()
    out = ts.collecter("site-a.test", run=run, now=clock.now, sleep=clock.sleep)
    assert out["statut"] == "partiel"                     # code 3 = vu en partie, pas un échec
    assert out["dossier"].startswith("site-a.test-")
    assert out["signaux_rouge_orange"] == [
        {"fait": "verif_entetes:0.constats[CSP].etat", "niveau": "ORANGE", "valeur": "a_ameliorer"}]
    assert out["trous"] == ["verif_js: code 2"]
    argv, kw = run.calls[0]
    assert argv[2].endswith("analyste.py") and argv[3:5] == ["collecter", "site-a.test"]
    assert "shell" not in kw and kw["timeout"] == ts.COLLECTE_TIMEOUT_S
    assert ts.ETAT.echecs_de_suite == 0


def test_faits_d_un_outil_avec_noms_stables(env_analyste):
    out = ts.collecter("site-a.test", run=FakeAnalyste(), now=Clock().now, sleep=lambda s: None)
    f = ts.lire_faits(out["dossier"], "verif_entetes")
    assert f["statut"] == "ok" and f["nombre"] == 2
    assert 'verif_entetes:0.constats[CSP].etat = "a_ameliorer"' in f["faits"]
    assert ts.lire_faits(out["dossier"], "verif_inconnu")["statut"] == "vide"


@pytest.mark.parametrize("dossier", ["../../etc", "x", "site-a.test-20261216-120000/../..", ""])
def test_dossier_hors_du_repertoire_refuse(env_analyste, dossier):
    assert ts.lire_faits(dossier, "verif_ssl")["statut"] == "refuse"
    assert ts.verifier(dossier, {"priorites": []})["statut"] == "refuse"


def test_verifier_rend_les_rejets_du_code(env_analyste):
    out = ts.collecter("site-a.test", run=FakeAnalyste(), now=Clock().now, sleep=lambda s: None)
    run = FakeAnalyste(code_relecture=2, rejets=["priorité 1 : valeur différente"])
    v = ts.verifier(out["dossier"], {"domaine": "site-a.test", "priorites": [], "ecartes": []}, run=run)
    assert v["statut"] == "rejete" and v["rejets"] == ["priorité 1 : valeur différente"]
    dossier = env_analyste / "etat" / "dossiers" / out["dossier"]
    assert json.loads((dossier / "priorites.json").read_text(encoding="utf-8"))["domaine"] == "site-a.test"
    assert not (dossier / "relecture.json").exists()      # jamais écrit par ce serveur


def test_verifier_accepte_et_rappelle_le_second_lecteur(env_analyste):
    out = ts.collecter("site-a.test", run=FakeAnalyste(), now=Clock().now, sleep=lambda s: None)
    v = ts.verifier(out["dossier"], '{"domaine": "site-a.test", "priorites": []}', run=FakeAnalyste())
    assert v["statut"] == "accepte_par_le_code" and "second lecteur" in v["suite"]


def test_mcp_liste_les_outils_de_l_analyste(env):
    tools = {t.name: t for t in asyncio.run(ts.list_tools())}
    assert {"tacit_collecter", "tacit_faits", "tacit_verifier"} <= set(tools)
    assert tools["tacit_verifier"].annotations.readOnlyHint is False
    assert tools["tacit_verifier"].annotations.destructiveHint is False
    assert tools["tacit_faits"].annotations.openWorldHint is False


_EXEMPLE = Path.home() / "dev/securite-web-outils/consultant/2026-12-11/2-exemple-tacit-ai.com"


@pytest.mark.skipif(not (_EXEMPLE / "collecte.json").is_file() or not (ts.OUTILS_DIR / "analyste.py").is_file(),
                    reason="dépôt securite-web-outils absent")
def test_vrai_analyste_rejette_une_valeur_inventee(tmp_path, monkeypatch):
    """Le vrai analyste.py, sur les sorties brutes de l'exemple du consultant (aucun réseau)."""
    import shutil
    monkeypatch.setattr(ts, "ETAT_DIR", tmp_path)
    dossier = tmp_path / "dossiers" / "tacit-ai.com-20261211-000000"
    dossier.mkdir(parents=True)
    shutil.copy(_EXEMPLE / "collecte.json", dossier)
    for f in (_EXEMPLE / "sorties-brutes").glob("*.json"):
        shutil.copy(f, dossier)
    subprocess.run([ts.PYTHON, "-I", str(ts.OUTILS_DIR / "analyste.py"), "faits", str(dossier)],
                   check=True, capture_output=True, cwd=str(ts.OUTILS_DIR))
    fait, vraie = next(iter(ts._lire_faits(dossier)["faits"].items()))
    faux = {"domaine": "tacit-ai.com", "priorites": [{
        "titre": "Essai", "pourquoi": "p", "correction": "c",
        "preuves": [{"fait": fait, "valeur": "valeur-inventee"}], "a_confirmer": []}], "ecartes": []}
    v = ts.verifier(dossier.name, faux)
    assert v["statut"] == "rejete", v
    assert any(fait.split(":")[0] in r or "valeur" in r for r in v["rejets"]), v
