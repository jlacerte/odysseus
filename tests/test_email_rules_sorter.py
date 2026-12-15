"""Rule-based inbox sorter: rules validation, guards, and IMAP safety (fake server)."""

import json

import pytest

from src import email_rules_sorter as s

RULES = {
    "_note": "test",
    "Social": {"domaines": ["social.example"]},
    "Accounts": {"expediteurs": ["billing@shop.example"], "sujet_contient": ["Report domain:"]},
    "Vendors": {"domaines": ["pitch.example"]},
    "_soutien": {"domaines": ["helpdesk.example"]},
    "_mes_adresses": {"expediteurs": ["me@home.example"]},
}


def rules():
    return s.parse_rules(RULES)


# ── rules ──

def test_empty_string_entry_is_rejected():
    bad = {"Accounts": {"sujet_contient": [""]}}
    with pytest.raises(s.RulesError):
        s.parse_rules(bad)


def test_non_list_and_no_folder_rejected():
    with pytest.raises(s.RulesError):
        s.parse_rules({"Accounts": {"domaines": "x.example"}})
    with pytest.raises(s.RulesError):
        s.parse_rules({"_note": "only metadata"})


def test_folder_rules_first_match_and_subdomains():
    r = rules()
    assert s.folder_for("news@mail.social.example", "hi", r) == "Social"
    assert s.folder_for("billing@shop.example", "x", r) == "Accounts"
    assert s.folder_for("a@other.example", "Report domain: x", r) == "Accounts"
    assert s.folder_for("a@notsocial.example", "hi", r) is None


def test_guards_win_over_folder_rules():
    r = rules()
    sent = {"<abc@me>"}
    # A reply to my mail stays even when a subject rule would match.
    assert s.decide("x@pitch.example", "Report domain: re", "<ABC@me>", "", r, sent) == ("reply", None)
    assert s.decide("x@pitch.example", "hi", "", "<z@q> <abc@me>", r, sent) == ("reply", None)
    assert s.decide("agent@desk.helpdesk.example", "Ticket", "", "", r, sent) == ("support", None)
    assert s.decide("me@home.example", "Report domain: fwd", "", "", r, sent) == ("own", None)
    assert s.decide("x@pitch.example", "hello", "", "", r, sent) == ("move", "Vendors")
    assert s.decide("friend@unknown.example", "hello", "", "", r, sent) == ("stay", None)


# ── fake IMAP server ──

def _hdr(frm, subject, mid, irt="", refs=""):
    lines = [f"From: {frm}", f"Subject: {subject}", f"Message-ID: {mid}"]
    if irt:
        lines.append(f"In-Reply-To: {irt}")
    if refs:
        lines.append(f"References: {refs}")
    return ("\r\n".join(lines) + "\r\n\r\n").encode()


class FakeIMAP:
    def __init__(self, inbox, sent, caps="IMAP4rev1 MOVE UIDPLUS", deleted=(), folders=None,
                 fail_move_uid=None):
        self.boxes = {"INBOX": dict(inbox), "Sent Items": dict(sent)}
        for f in folders or ("Social", "Accounts", "Vendors"):
            self.boxes.setdefault(f, {})
        self.caps, self.deleted, self.fail_move_uid = caps, set(deleted), fail_move_uid
        self.selected, self.readonly, self.commands, self.logged_out = None, None, [], False
        self.bodies = {}

    def capability(self):
        return "OK", [self.caps.encode()]

    def list(self):
        rows = []
        for name in self.boxes:
            flags = "\\HasNoChildren \\Sent" if name == "Sent Items" else "\\HasNoChildren"
            rows.append(f'({flags}) "/" "{name}"'.encode())
        return "OK", rows

    def select(self, name, readonly=False):
        self.selected, self.readonly = name.strip('"'), readonly
        return ("OK", [b"1"]) if self.selected in self.boxes else ("NO", [b"no"])

    def uid(self, cmd, *args):
        self.commands.append((cmd,) + args)
        box = self.boxes[self.selected]
        if cmd == "SEARCH":
            if args[1:] == ("DELETED",):
                return "OK", [" ".join(u for u in box if u in self.deleted).encode()]
            return "OK", [" ".join(box).encode()]
        if cmd == "FETCH" and args[1] == "(RFC822.SIZE)":
            u = args[0]
            return "OK", [f"{u} (UID {u} RFC822.SIZE {len(self.bodies.get(u, box.get(u, b'')))})".encode()]
        if cmd == "FETCH" and args[1] == "(BODY.PEEK[])":
            u = args[0]
            return "OK", [(f"{u} (UID {u} BODY[] {{1}}".encode(), self.bodies.get(u, box.get(u, b""))), b")"]
        if cmd == "FETCH":
            out = []
            for u in args[0].split(","):
                if u in box:
                    out.append((f"{u} (UID {u} BODY[HEADER.FIELDS] {{1}}".encode(), box[u]))
                    out.append(b")")
            return "OK", out
        if cmd == "MOVE":
            assert not self.readonly, "MOVE on a read-only INBOX"
            uid, dest = args[0], args[1].strip('"')
            if uid == self.fail_move_uid:
                return "NO", [b"refused"]
            self.boxes[dest][uid] = box.pop(uid)
            return "OK", [b"done"]
        raise AssertionError(f"unexpected command {cmd}")

    def logout(self):
        self.logged_out = True


@pytest.fixture
def env(tmp_path):
    rules_path = tmp_path / "rules.json"
    rules_path.write_text(json.dumps(RULES), encoding="utf-8")
    return tmp_path, rules_path


def _inbox():
    return {
        "1": _hdr("LinkedIn <n@social.example>", "Someone viewed", "<1@x>"),
        "2": _hdr("Bob <bob@pitch.example>", "Re: your quote", "<2@x>", irt="<sent1@me>"),
        "3": _hdr("Desk <a@helpdesk.example>", "Ticket opened", "<3@x>"),
        "4": _hdr("Me <me@home.example>", "Report domain: fwd", "<4@x>"),
        "5": _hdr("Seller <s@pitch.example>", "Great offer", "<5@x>"),
        "6": _hdr("Friend <f@unknown.example>", "Lunch?", "<6@x>"),
    }


def _sent():
    return {"9": _hdr("Me <me@home.example>", "Quote", "<sent1@me>")}


def _run(env, fake, **kw):
    tmp, rules_path = env
    return s.run_sort(account_id="acct", owner="o", connect=lambda a, o: fake,
                      state_dir=tmp / "state", rules_path=rules_path, **kw)


def test_dry_run_moves_nothing_and_reads_inbox_read_only(env):
    fake = FakeIMAP(_inbox(), _sent())
    summary, ok = _run(env, fake, dry_run=True)
    assert ok, summary
    assert "would move 2" in summary
    assert not any(c[0] == "MOVE" for c in fake.commands)
    assert len(fake.boxes["INBOX"]) == 6 and fake.logged_out


def test_real_run_moves_only_rule_matches_and_keeps_guards(env):
    fake = FakeIMAP(_inbox(), _sent())
    summary, ok = _run(env, fake)
    assert ok, summary
    assert set(fake.boxes["INBOX"]) == {"2", "3", "4", "6"}
    assert set(fake.boxes["Social"]) == {"1"} and set(fake.boxes["Vendors"]) == {"5"}
    total = sum(len(b) for b in fake.boxes.values())
    assert total == 7  # nothing deleted
    journal = (env[0] / "state" / "journal.jsonl").read_text().splitlines()
    assert sum('"result": "moved"' in line for line in journal) == 2


def test_no_move_capability_stops_before_anything(env):
    fake = FakeIMAP(_inbox(), _sent(), caps="IMAP4rev1 UIDPLUS")
    summary, ok = _run(env, fake)
    assert not ok and "MOVE" in summary
    assert len(fake.boxes["INBOX"]) == 6


def test_deleted_flag_in_inbox_stops(env):
    fake = FakeIMAP(_inbox(), _sent(), deleted={"6"})
    summary, ok = _run(env, fake)
    assert not ok and "Deleted" in summary
    assert len(fake.boxes["INBOX"]) == 6


def test_missing_destination_folder_stops(env):
    fake = FakeIMAP(_inbox(), _sent(), folders=("Social", "Accounts"))
    summary, ok = _run(env, fake)
    assert not ok and "Vendors" in summary
    assert len(fake.boxes["INBOX"]) == 6


def test_stops_at_first_failed_move(env):
    fake = FakeIMAP(_inbox(), _sent(), fail_move_uid="1")
    summary, ok = _run(env, fake)
    assert not ok
    assert "5" in fake.boxes["INBOX"]  # nothing after the failure


def test_move_cap_per_run(env):
    fake = FakeIMAP(_inbox(), _sent())
    summary, ok = _run(env, fake, max_moves=1)
    assert ok and "1 more left" in summary
    assert len(fake.boxes["INBOX"]) == 5


def test_invalid_rules_file_moves_nothing(env):
    tmp, rules_path = env
    rules_path.write_text("{not json", encoding="utf-8")
    fake = FakeIMAP(_inbox(), _sent())
    summary, ok = _run(env, fake)
    assert not ok and "rules" in summary and not fake.commands


def test_circuit_breaker_opens_after_three_failures(env):
    tmp, rules_path = env

    calls = []

    def boom_counted(a, o):
        calls.append(1)
        raise OSError("network down")

    # Second attempt inside the backoff window does not connect.
    s.run_sort(account_id="acct", owner="o", connect=boom_counted, state_dir=tmp / "state",
               rules_path=rules_path, now=1000.0)
    _, ok = s.run_sort(account_id="acct", owner="o", connect=boom_counted, state_dir=tmp / "state",
                       rules_path=rules_path, now=1060.0)
    assert not ok and len(calls) == 1
    for i, t in enumerate((1000.0 + 3600, 1000.0 + 3 * 3600)):
        _, ok = s.run_sort(account_id="acct", owner="o", connect=boom_counted, state_dir=tmp / "state",
                           rules_path=rules_path, now=t)
        assert not ok
    assert len(calls) == 3
    called = []
    # Hard stop: even days later nothing connects until the state is reset.
    summary, ok = s.run_sort(account_id="acct", owner="o",
                             connect=lambda a, o: called.append(1),
                             state_dir=tmp / "state", rules_path=rules_path, now=1000.0 + 10 * 86400)
    assert not ok and "halted" in summary.lower() and not called


def test_task_prompt_parsing():
    assert s.parse_task_prompt('{"account_id": "a", "dry_run": true}') == {"account_id": "a", "dry_run": True}
    assert s.parse_task_prompt("not json") == {}
    assert s.parse_task_prompt(None) == {}


def test_scheduler_does_not_defer_the_rules_sorter_for_foreground_activity():
    from types import SimpleNamespace
    from src.task_scheduler import TaskScheduler

    sched = TaskScheduler.__new__(TaskScheduler)
    assert sched._is_foreground_safe(SimpleNamespace(task_type="action", action="sort_emails_by_rules"))
    assert not sched._is_foreground_safe(SimpleNamespace(task_type="action", action="check_email_urgency"))
    assert not sched._is_foreground_safe(SimpleNamespace(task_type="llm", action="sort_emails_by_rules"))


def test_support_ticket_is_not_tagged_travel():
    from src.builtin_actions import _heuristic_email_urgency_verdict

    support = _heuristic_email_urgency_verdict(
        {"from": "Desk <support@helpdesk.example>", "subject": "Support Ticket Opened - ABC-123", "body": ""},
        triage_version=1)
    assert "travel" not in support.get("tags", [])
    trip = _heuristic_email_urgency_verdict(
        {"from": "Rail <info@rail.example>", "subject": "Your train ticket", "body": ""}, triage_version=1)
    assert "travel" in trip.get("tags", [])


def test_missing_sent_folder_stops(env):
    fake = FakeIMAP(_inbox(), _sent())
    fake.boxes.pop("Sent Items")
    summary, ok = _run(env, fake)
    assert not ok and "sent folder" in summary
    assert len(fake.boxes["INBOX"]) == 6


def test_journal_has_moves_and_one_summary_not_kept_mail(env):
    fake = FakeIMAP(_inbox(), _sent())
    _run(env, fake)
    lines = [json.loads(l) for l in (env[0] / "state" / "journal.jsonl").read_text().splitlines()]
    assert [l.get("event") or l.get("result") for l in lines] == ["moved", "moved", "run_ok"]


def test_second_source_folder_is_sorted_and_mail_in_place_stays(env):
    fake = FakeIMAP(_inbox(), _sent())
    fake.boxes["Accounts"] = {
        "21": _hdr("Seller <s@pitch.example>", "Old offer", "<21@x>"),      # Vendors rule → moves
        "22": _hdr("Shop <billing@shop.example>", "Invoice", "<22@x>"),     # already in Accounts → stays
        "23": _hdr("Desk <a@helpdesk.example>", "Ticket", "<23@x>"),        # support guard → stays
    }
    summary, ok = _run(env, fake, sources=["INBOX", "Accounts"])
    assert ok, summary
    assert set(fake.boxes["Accounts"]) == {"22", "23"}
    assert set(fake.boxes["Vendors"]) == {"5", "21"}
    assert sum(len(b) for b in fake.boxes.values()) == 10


def test_missing_source_folder_stops(env):
    fake = FakeIMAP(_inbox(), _sent())
    summary, ok = _run(env, fake, sources=["INBOX", "Nope"])
    assert not ok and "Nope" in summary
    assert len(fake.boxes["INBOX"]) == 6  # checked before any move


OWN_RULES = {
    "Investigations": {"mes_transferts": True, "mes_sujets_contient": ["to check"]},
    "Tools": {"mes_liens": True},
    "Social": {"domaines": ["social.example"]},
    "_mes_adresses": {"expediteurs": ["me@home.example"]},
}


def test_own_mail_rules_forward_link_and_subject():
    r = s.parse_rules(OWN_RULES)
    assert s.is_forward("TR : Bid invite") and s.is_forward("Fwd: x") and s.is_forward("tr\u00a0: x")
    assert not s.is_forward("Re: x")
    assert s.decide("me@home.example", "TR : Bid invite", "", "", r, set()) == ("move", "Investigations")
    assert s.decide("me@home.example", "site to check", "", "", r, set()) == ("move", "Investigations")
    assert s.decide("me@home.example", "Cool tool", "", "", r, set(), True) == ("move", "Tools")
    assert s.decide("me@home.example", "Cool tool", "", "", r, set(), False) == ("own", None)
    # Someone else's forward is not the user's own forward.
    assert s.decide("x@other.example", "TR : Bid invite", "", "", r, set()) == ("stay", None)


def test_body_starts_with_link():
    link = b"Content-Type: text/plain; charset=utf-8\r\n\r\n\u200b https://tool.example/x\r\nSent from phone"
    assert s.body_starts_with_link(link.decode("unicode_escape").encode("utf-8"))
    assert not s.body_starts_with_link(b"Content-Type: text/plain\r\n\r\nsecret-token-123 thanks")
    assert not s.body_starts_with_link(b"Content-Type: text/plain\r\n\r\n")


def test_run_files_own_forwards_and_links(tmp_path):
    rules_path = tmp_path / "rules.json"
    rules_path.write_text(json.dumps(OWN_RULES), encoding="utf-8")
    inbox = {
        "1": _hdr("Me <me@home.example>", "TR : Bid invite", "<1@x>"),
        "2": _hdr("Me <me@home.example>", "Cool tool", "<2@x>"),
        "3": _hdr("Me <me@home.example>", "access", "<3@x>"),
    }
    fake = FakeIMAP(inbox, _sent(), folders=("Investigations", "Tools", "Social"))
    fake.bodies = {
        "2": b"From: me@home.example\r\nContent-Type: text/plain\r\n\r\nhttps://tool.example\r\n",
        "3": b"From: me@home.example\r\nContent-Type: text/plain\r\n\r\nsk-secret-value\r\n",
    }
    summary, ok = s.run_sort(account_id="a", owner="o", connect=lambda a, o: fake,
                             state_dir=tmp_path / "st", rules_path=rules_path)
    assert ok, summary
    assert set(fake.boxes["Investigations"]) == {"1"} and set(fake.boxes["Tools"]) == {"2"}
    assert set(fake.boxes["INBOX"]) == {"3"}
