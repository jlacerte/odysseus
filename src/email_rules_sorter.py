"""Rule-based inbox sorter: move INBOX mail into folders by sender/subject rules.

No model is involved. The rules live in a JSON file under DATA_DIR (outside
Git) so personal addresses never enter the repository.

Rules file format (first matching folder rule wins, in file order):

    {
      "Newsletters": {"expediteurs": ["news@example.com"],
                      "domaines": ["example.org"],
                      "sujet_contient": ["weekly digest"]},
      "_soutien":      {"expediteurs": [], "domaines": ["support.example.net"]},
      "_mes_adresses": {"expediteurs": ["me@example.com"]}
    }

Keys starting with "_" are not folders. Guards, checked before any folder rule,
keep a message in the INBOX:
  1. it replies to one of the user's own sent messages (In-Reply-To or
     References matches a Message-ID found in the Sent folder);
  2. its sender is listed in "_soutien" (technical support follow-ups);
  3. its sender is one of the user's own addresses ("_mes_adresses").

Safety (no deletion is ever possible):
  - moves use UID MOVE only; when the server does not advertise MOVE the run
    stops (no COPY + \\Deleted + EXPUNGE fallback, which would purge every
    message already flagged \\Deleted in the INBOX);
  - an invalid rules file, a missing destination folder or an INBOX that holds
    \\Deleted messages stops the run before anything moves;
  - at most MAX_MOVES_PER_RUN moves per run, and the run stops at the first
    failed move;
  - a lock file prevents concurrent runs; after CIRCUIT_THRESHOLD consecutive
    failed runs the sorter waits with a growing delay before connecting again;
  - every decision is appended to a JSONL journal with a timestamp;
  - dry_run=True reads only (INBOX selected read-only) and moves nothing.
"""

from __future__ import annotations

import fcntl
import json
import logging
import re
import time
from datetime import datetime, timedelta, timezone
from email import message_from_bytes
from email.header import decode_header, make_header
from email.utils import parseaddr
from pathlib import Path
from typing import Callable, Iterable, Optional

logger = logging.getLogger(__name__)

DEFAULT_RULES_FILE = "regles-courriel-tacit.json"
STATE_DIRNAME = "rapports-tri"
INBOX = "INBOX"
LOOKBACK_DAYS = 30
SENT_LOOKBACK_DAYS = 180
MAX_MOVES_PER_RUN = 60
CIRCUIT_THRESHOLD = 3
BASE_BACKOFF_SECONDS = 15 * 60
MAX_BACKOFF_SECONDS = 6 * 60 * 60
RULE_LIST_KEYS = ("expediteurs", "domaines", "sujet_contient", "mes_sujets_contient")
# Rules for mail the user sent to themself (own addresses), checked instead of
# the "own" guard: forwards (TR:/Fwd:), notes that are just a link, or a
# subject phrase. Without one of these, own mail stays in place.
OWN_FLAG_KEYS = ("mes_transferts", "mes_liens")
FORWARD_PREFIXES = ("tr :", "tr:", "fwd:", "fwd :", "fw:", "fw :", "tr\u00a0:")
MAX_LINK_CHECK_BYTES = 2 * 1024 * 1024
HEADER_FIELDS = "FROM SUBJECT MESSAGE-ID IN-REPLY-TO REFERENCES DATE"

_MSGID_RE = re.compile(r"<[^<>\s]+>")
_UID_RE = re.compile(rb"UID (\d+)")
_LIST_RE = re.compile(r'^\((?P<flags>[^)]*)\)\s+(?:"[^"]*"|NIL)\s+(?P<name>.+)$')


class RulesError(ValueError):
    """The rules file is unreadable or invalid: nothing may move."""


class SortStop(RuntimeError):
    """A safety guard stopped the run before (or during) moving."""


# ── Rules ──────────────────────────────────────────────────────────────────


def _clean_list(value, where: str) -> list[str]:
    if value is None:
        return []
    if not isinstance(value, list):
        raise RulesError(f"{where} must be a list")
    out = []
    for item in value:
        if not isinstance(item, str) or not item.strip():
            raise RulesError(f"{where} contains an empty or non-text entry")
        out.append(item.strip().lower())
    return out


def parse_rules(data) -> dict:
    """Validate and normalise a rules document. Raises RulesError."""
    if not isinstance(data, dict):
        raise RulesError("rules file must hold a JSON object")
    folders = []
    for name, rule in data.items():
        if name.startswith("_"):
            continue
        if not isinstance(rule, dict):
            raise RulesError(f"rule '{name}' must be an object")
        if not name.strip():
            raise RulesError("empty folder name")
        normalised = {k: _clean_list(rule.get(k), f"{name}.{k}") for k in RULE_LIST_KEYS}
        for flag in OWN_FLAG_KEYS:
            value = rule.get(flag, False)
            if not isinstance(value, bool):
                raise RulesError(f"{name}.{flag} must be true or false")
            normalised[flag] = value
        folders.append((name, normalised))
    if not folders:
        raise RulesError("no folder rule found")
    support = data.get("_soutien") or {}
    own = data.get("_mes_adresses") or {}
    if not isinstance(support, dict) or not isinstance(own, dict):
        raise RulesError("_soutien and _mes_adresses must be objects")
    return {
        "folders": folders,
        "support_senders": set(_clean_list(support.get("expediteurs"), "_soutien.expediteurs")),
        "support_domains": _clean_list(support.get("domaines"), "_soutien.domaines"),
        "own_addresses": set(_clean_list(own.get("expediteurs"), "_mes_adresses.expediteurs")),
    }


def load_rules(path: Path) -> dict:
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except FileNotFoundError as exc:
        raise RulesError(f"rules file not found: {path}") from exc
    except (OSError, ValueError) as exc:
        raise RulesError(f"rules file unreadable: {exc}") from exc
    return parse_rules(data)


def _domain_in(domain: str, domains: Iterable[str]) -> bool:
    return any(domain == d or domain.endswith("." + d) for d in domains)


def folder_for(sender: str, subject: str, rules: dict) -> Optional[str]:
    """First folder rule matching the sender address or the subject."""
    sender = (sender or "").lower()
    domain = sender.rsplit("@", 1)[-1] if "@" in sender else ""
    subject_l = (subject or "").lower()
    for name, rule in rules["folders"]:
        if sender and sender in rule["expediteurs"]:
            return name
        if domain and _domain_in(domain, rule["domaines"]):
            return name
        if any(s in subject_l for s in rule["sujet_contient"]):
            return name
    return None


def message_ids(value: str) -> set[str]:
    return {m.lower() for m in _MSGID_RE.findall(value or "")}


def is_forward(subject: str) -> bool:
    s = (subject or "").strip().lower().replace("\u00a0", " ")
    return any(s.startswith(p.replace("\u00a0", " ")) for p in FORWARD_PREFIXES)


def own_folder_for(subject: str, rules: dict, starts_with_link: bool = False) -> Optional[str]:
    """First rule for mail the user sent to themself."""
    subject_l = (subject or "").lower()
    forward = is_forward(subject)
    for name, rule in rules["folders"]:
        if rule.get("mes_transferts") and forward:
            return name
        if any(s in subject_l for s in rule["mes_sujets_contient"]):
            return name
        if rule.get("mes_liens") and starts_with_link and not forward:
            return name
    return None


def needs_link_check(sender: str, subject: str, rules: dict) -> bool:
    """True when the body decides: own, non-forward mail and a mes_liens rule."""
    return ((sender or "").lower() in rules["own_addresses"] and not is_forward(subject)
            and any(r.get("mes_liens") for _, r in rules["folders"]))


def body_starts_with_link(raw: bytes) -> bool:
    """True when the first words of the message text are a web link."""
    from email import policy as _policy
    try:
        msg = message_from_bytes(raw or b"", policy=_policy.default)
        part = msg.get_body(preferencelist=("plain", "html"))
        text = part.get_content() if part else ""
    except Exception:
        return False
    text = re.sub(r"<[^>]+>", " ", text or "")
    text = text.replace("\u200b", " ").replace("\ufeff", " ").strip()
    first = text.split(None, 1)[0] if text else ""
    return first.lower().startswith(("http://", "https://"))


def decide(sender: str, subject: str, in_reply_to: str, references: str,
           rules: dict, sent_ids: set[str], starts_with_link: bool = False) -> tuple[str, Optional[str]]:
    """Return (decision, destination). Decisions: reply, support, own, move, stay."""
    if (message_ids(in_reply_to) | message_ids(references)) & sent_ids:
        return "reply", None
    sender = (sender or "").lower()
    domain = sender.rsplit("@", 1)[-1] if "@" in sender else ""
    if sender in rules["support_senders"] or (domain and _domain_in(domain, rules["support_domains"])):
        return "support", None
    if sender in rules["own_addresses"]:
        dest = own_folder_for(subject, rules, starts_with_link)
        return ("move", dest) if dest else ("own", None)
    dest = folder_for(sender, subject, rules)
    return ("move", dest) if dest else ("stay", None)


# ── IMAP helpers ───────────────────────────────────────────────────────────


def _quote(name: str) -> str:
    return '"' + (name or "").replace("\\", "\\\\").replace('"', '\\"') + '"'


def _decode(value: str) -> str:
    try:
        return str(make_header(decode_header(value or ""))).replace("\r", " ").replace("\n", " ").strip()
    except Exception:
        return (value or "").strip()


def _ok(status) -> bool:
    return status == "OK"


def _capabilities(conn) -> set[str]:
    status, data = conn.capability()
    if not _ok(status):
        raise SortStop("CAPABILITY failed")
    words = set()
    for chunk in data or []:
        text = chunk.decode() if isinstance(chunk, bytes) else str(chunk)
        words.update(w.upper() for w in text.split())
    return words


def _folders(conn) -> list[tuple[str, str]]:
    status, data = conn.list()
    if not _ok(status):
        raise SortStop("LIST failed")
    out = []
    for raw in data or []:
        text = raw.decode() if isinstance(raw, bytes) else str(raw)
        m = _LIST_RE.match(text.strip())
        if not m:
            continue
        name = m.group("name").strip()
        if name.startswith('"') and name.endswith('"'):
            name = name[1:-1].replace('\\"', '"').replace("\\\\", "\\")
        out.append((m.group("flags"), name))
    return out


def _sent_folder(folders: list[tuple[str, str]]) -> Optional[str]:
    for flags, name in folders:
        if "\\sent" in flags.lower():
            return name
    names = {n for _, n in folders}
    for candidate in ("Sent Items", "Sent", "Sent Mail", "INBOX.Sent", "[Gmail]/Sent Mail"):
        if candidate in names:
            return candidate
    return None


def _since(days: int) -> str:
    return (datetime.now(timezone.utc) - timedelta(days=days)).strftime("%d-%b-%Y")


def _search(conn, *criteria) -> list[bytes]:
    status, data = conn.uid("SEARCH", None, *criteria)
    if not _ok(status):
        raise SortStop(f"SEARCH {' '.join(criteria)} failed")
    return (data[0] or b"").split() if data else []


def _fetch_headers(conn, uids: list[bytes], fields: str) -> dict[str, object]:
    """UID -> email.message.Message of the requested header fields (BODY.PEEK)."""
    out: dict[str, object] = {}
    for start in range(0, len(uids), 100):
        batch = b",".join(uids[start:start + 100]).decode()
        status, data = conn.uid("FETCH", batch, f"(UID BODY.PEEK[HEADER.FIELDS ({fields})])")
        if not _ok(status):
            raise SortStop("FETCH headers failed")
        for item in data or []:
            if not isinstance(item, tuple) or len(item) < 2:
                continue
            m = _UID_RE.search(item[0] or b"")
            if m:
                out[m.group(1).decode()] = message_from_bytes(item[1] or b"")
    return out


def _sender(msg) -> str:
    return parseaddr(msg.get("From", ""))[1].strip().lower()


def _starts_with_link(conn, uid: str) -> bool:
    """Read one small message (BODY.PEEK, stays unread) to see if it is a link."""
    status, data = conn.uid("FETCH", uid, "(RFC822.SIZE)")
    if not _ok(status):
        raise SortStop(f"FETCH size of UID {uid} failed")
    m = re.search(rb"RFC822\.SIZE (\d+)", b" ".join(x if isinstance(x, bytes) else x[0] for x in data or [] if x))
    if not m or int(m.group(1)) > MAX_LINK_CHECK_BYTES:
        return False
    status, data = conn.uid("FETCH", uid, "(BODY.PEEK[])")
    if not _ok(status):
        raise SortStop(f"FETCH body of UID {uid} failed")
    raw = next((x[1] for x in data or [] if isinstance(x, tuple) and len(x) > 1), b"")
    return body_starts_with_link(raw)


def collect_sent_ids(conn, sent_folder: Optional[str]) -> set[str]:
    if not sent_folder:
        # Without the sent folder, replies to the user's own mail cannot be
        # recognised: moving anyway could file a client's answer away.
        raise SortStop("sent folder not found; cannot recognise replies to your mail")
    status, _ = conn.select(_quote(sent_folder), readonly=True)
    if not _ok(status):
        raise SortStop(f"cannot open sent folder {sent_folder!r}")
    uids = _search(conn, "SINCE", _since(SENT_LOOKBACK_DAYS))
    ids: set[str] = set()
    for msg in _fetch_headers(conn, uids, "MESSAGE-ID").values():
        ids |= message_ids(msg.get("Message-ID", ""))
    return ids


# ── State, lock, journal ───────────────────────────────────────────────────


def _load_state(path: Path) -> dict:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def _save_state(path: Path, state: dict) -> None:
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(path)


def _journal(path: Path, entry: dict) -> None:
    entry = {"ts": datetime.now(timezone.utc).isoformat(timespec="seconds"), **entry}
    with path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(entry, ensure_ascii=False) + "\n")


# ── Run ────────────────────────────────────────────────────────────────────


def run_sort(*, account_id: str, owner: str, connect: Callable, state_dir: Path,
             rules_path: Path, dry_run: bool = False,
             max_moves: int = MAX_MOVES_PER_RUN, now: Optional[float] = None,
             sources: Iterable[str] = (INBOX,), lookback_days: int = LOOKBACK_DAYS) -> tuple[str, bool]:
    """One sorting pass over the source folders (INBOX by default).

    A message already in the folder its rule names stays put. Returns
    (summary, success)."""
    sources = [s for s in dict.fromkeys(sources or (INBOX,)) if str(s).strip()] or [INBOX]
    now = time.time() if now is None else now
    state_dir.mkdir(parents=True, exist_ok=True)
    journal = state_dir / "journal.jsonl"
    state_path = state_dir / f"etat-{account_id}.json"
    lock_fh = (state_dir / f"verrou-{account_id}.lock").open("w")
    try:
        try:
            fcntl.flock(lock_fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return "Another sorting pass is running; skipped.", True

        state = _load_state(state_path)
        failures = int(state.get("consecutive_failures", 0))
        not_before = float(state.get("not_before", 0))
        if state.get("halted"):
            # Hard stop: no automatic retry. A person must look first, then
            # delete the state file (or set "halted": false) to resume.
            msg = (f"Sorting halted after {failures} failed runs (last error: {state.get('last_error', '')}). "
                   f"Nothing will connect until {state_path} is reset.")
            logger.error("[rules-sorter] %s", msg)
            return msg, False
        if failures and now < not_before:
            msg = (f"Waiting after {failures} failed run(s); next attempt after "
                   f"{datetime.fromtimestamp(not_before, timezone.utc).isoformat(timespec='seconds')}.")
            logger.warning("[rules-sorter] %s", msg)
            return msg, False

        def fail(reason: str) -> tuple[str, bool]:
            count = failures + 1
            halted = count >= CIRCUIT_THRESHOLD
            delay = min(BASE_BACKOFF_SECONDS * (2 ** (count - 1)), MAX_BACKOFF_SECONDS)
            _save_state(state_path, {**state, "consecutive_failures": count, "halted": halted,
                                     "not_before": 0 if halted else now + delay,
                                     "last_error": reason, "last_run": now})
            _journal(journal, {"account": account_id, "dry_run": dry_run, "event": "run_failed",
                               "error": reason, "halted": halted})
            logger.error("[rules-sorter] run failed (%d in a row%s): %s", count,
                         ", HALTED" if halted else "", reason)
            if halted:
                return (f"Sorting HALTED after {count} failed runs: {reason}. "
                        f"No retry until {state_path} is reset."), False
            return f"Sorting stopped: {reason}", False

        try:
            rules = load_rules(rules_path)
        except RulesError as exc:
            return fail(f"rules: {exc}")

        try:
            conn = connect(account_id, owner)
        except Exception as exc:
            return fail(f"connection: {type(exc).__name__}: {exc}")

        moved, planned, kept = [], [], {"reply": 0, "support": 0, "own": 0, "stay": 0}
        try:
            caps = _capabilities(conn)
            if not dry_run and "MOVE" not in caps:
                raise SortStop("server does not advertise MOVE; refusing to copy and expunge")
            folders = _folders(conn)
            names = {n for _, n in folders}
            missing = [f for f, _ in rules["folders"] if f not in names]
            if missing:
                raise SortStop(f"destination folder(s) missing on server: {', '.join(missing)}")
            sent_ids = collect_sent_ids(conn, _sent_folder(folders))

            missing_sources = [s for s in sources if s not in names]
            if missing_sources:
                raise SortStop(f"source folder(s) missing on server: {', '.join(missing_sources)}")
            for source in sources:
                status, _ = conn.select(_quote(source), readonly=dry_run)
                if not _ok(status):
                    raise SortStop(f"cannot open {source}")
                if not dry_run and _search(conn, "DELETED"):
                    raise SortStop(f"{source} holds messages flagged \\Deleted; not moving anything")
                uids = _search(conn, "SINCE", _since(lookback_days))
                headers = _fetch_headers(conn, uids, HEADER_FIELDS)

                todo = []
                for uid in sorted(headers, key=int):
                    msg = headers[uid]
                    sender, subject = _sender(msg), _decode(msg.get("Subject", ""))
                    link = needs_link_check(sender, subject, rules) and _starts_with_link(conn, uid)
                    decision, dest = decide(sender, subject, msg.get("In-Reply-To", ""),
                                            msg.get("References", ""), rules, sent_ids, link)
                    if decision == "move" and dest == source:
                        decision = "stay"
                    if decision != "move":
                        kept[decision] += 1
                        if dry_run and decision != "stay":
                            _journal(journal, {"account": account_id, "dry_run": dry_run, "folder": source,
                                               "uid": uid, "from": sender, "subject": subject,
                                               "decision": decision})
                        continue
                    todo.append((uid, sender, subject, dest))
                planned.extend((source, *item) for item in todo)

                room = max(0, max_moves - len(moved))
                for uid, sender, subject, dest in todo[:room]:
                    entry = {"account": account_id, "dry_run": dry_run, "folder": source, "uid": uid,
                             "from": sender, "subject": subject, "decision": "move", "dest": dest}
                    if dry_run:
                        _journal(journal, {**entry, "result": "would_move"})
                        moved.append((source, uid, sender, subject, dest))
                        continue
                    status, data = conn.uid("MOVE", uid, _quote(dest))
                    if not _ok(status):
                        _journal(journal, {**entry, "result": "failed", "server": repr(data)[:200]})
                        raise SortStop(f"MOVE of {source} UID {uid} to {dest} failed: {data!r}")
                    _journal(journal, {**entry, "result": "moved"})
                    moved.append((source, uid, sender, subject, dest))
        except SortStop as exc:
            return fail(str(exc))
        except Exception as exc:  # network or protocol error
            return fail(f"{type(exc).__name__}: {exc}")
        finally:
            try:
                conn.logout()
            except Exception:
                pass

        _save_state(state_path, {"consecutive_failures": 0, "not_before": 0,
                                 "last_error": "", "last_run": now})
        _journal(journal, {"account": account_id, "dry_run": dry_run, "event": "run_ok",
                           "moved": len(moved), "kept": kept,
                           "left_for_next_run": max(0, len(planned) - max_moves)})
        verb = "would move" if dry_run else "moved"
        by_folder: dict[str, int] = {}
        for *_, dest in moved:
            by_folder[dest] = by_folder.get(dest, 0) + 1
        lines = [f"{'DRY RUN — ' if dry_run else ''}{verb} {len(moved)} email(s)"
                 + (f" {by_folder}" if by_folder else "")
                 + f" · kept in place ({', '.join(sources)}): {kept['reply']} replies to your mail, {kept['support']} support,"
                 f" {kept['own']} from your own addresses, {kept['stay']} without rule"]
        if len(planned) > max_moves:
            lines.append(f"{len(planned) - max_moves} more left for the next run (limit {max_moves}).")
        for source, uid, sender, subject, dest in moved[:40]:
            lines.append(f"- {dest} ← {subject[:70]} ({sender}) [{source} UID {uid}]")
        logger.info("[rules-sorter] %s", lines[0])
        return "\n".join(lines), True
    finally:
        try:
            fcntl.flock(lock_fh, fcntl.LOCK_UN)
        finally:
            lock_fh.close()


def parse_task_prompt(prompt: Optional[str]) -> dict:
    """Task prompt is JSON: {"account_id": "...", "dry_run": bool, "rules_file": "name.json"}."""
    if not (prompt or "").strip():
        return {}
    try:
        data = json.loads(prompt)
    except ValueError:
        return {}
    return data if isinstance(data, dict) else {}
