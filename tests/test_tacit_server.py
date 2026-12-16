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


def test_mcp_liste_les_quatre_outils(env):
    tools = asyncio.run(ts.list_tools())
    assert [t.name for t in tools] == [
        "tacit_cibles_permises", "tacit_entetes", "tacit_certificat", "tacit_dns"]


def test_mcp_outils_annonces_lecture_seule(env):
    """Odysseus n'offre un outil MCP déclaré que s'il est annoncé non mutant."""
    from src.mcp_manager import mcp_tool_is_readonly
    for t in asyncio.run(ts.list_tools()):
        assert t.annotations.readOnlyHint is True
        assert t.annotations.destructiveHint is False
        assert mcp_tool_is_readonly({"name": t.name, "annotations": t.annotations})


def test_mcp_cibles_permises(env):
    res = asyncio.run(ts.call_tool("tacit_cibles_permises", {}))
    assert json.loads(res[0].text)["cibles_permises"] == ["site-a.test", "10.0.0.9"]
