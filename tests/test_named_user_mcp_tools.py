"""Explicitly named user-added MCP tools must be offered; built-ins never."""
from src.agent_loop import _explicitly_named_user_mcp_tools as named


def _t(server_id, server_name, name, disabled=False):
    return {"server_id": server_id, "server_name": server_name, "name": name,
            "qualified_name": f"mcp__{server_id}__{name}", "is_disabled": disabled}


TOOLS = [
    _t("8e4fe3d8", "tacit", "tacit_entetes"),
    _t("8e4fe3d8", "tacit", "tacit_dns"),
    _t("email", "email", "send_email"),
    _t("builtin_browser", "browser", "navigate"),
]


def test_nom_exact_d_un_outil():
    assert named("Appelle l'outil tacit_dns.", TOOLS) == {"mcp__8e4fe3d8__tacit_dns"}


def test_nom_du_serveur_offre_tous_ses_outils():
    assert named("Fais une enquête avec les outils Tacit.", TOOLS) == {
        "mcp__8e4fe3d8__tacit_entetes", "mcp__8e4fe3d8__tacit_dns"}


def test_un_domaine_qui_contient_le_nom_ne_compte_pas():
    assert named("Regarde tacit-ai.com et www.tacit.ca", TOOLS) == set()


def test_les_serveurs_integres_ne_sont_jamais_ajoutes():
    assert named("send_email puis navigate avec email", TOOLS) == set()


def test_outil_desactive_reste_dehors():
    tools = [_t("8e4fe3d8", "tacit", "tacit_dns", disabled=True)]
    assert named("tacit_dns", tools) == set()
    assert named("tacit_dns", TOOLS, {"mcp__8e4fe3d8__tacit_dns"}) == set()


def test_texte_vide():
    assert named("", TOOLS) == set()
