"""Single-owner, process-isolated Vault storage. Never import into the model process."""

import hashlib
import hmac
import os
import re
import secrets
import sqlite3
import stat
import time
from contextlib import contextmanager
from pathlib import Path

from cryptography.hazmat.primitives.ciphers.aead import AESGCM


class VaultError(Exception):
    """Only deliberately non-sensitive, fixed messages may be returned to a caller."""


def fail():
    raise VaultError("Request unavailable.")


NAME = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9_.-]{0,47}\Z")
KINDS = {"token", "login"}
WEEK = 7 * 24 * 3600
APPROVAL_TTL = 15 * 60
SESSION_TTL = APPROVAL_TTL
SCHEMA = """
CREATE TABLE IF NOT EXISTS items(
 name TEXT PRIMARY KEY, kind TEXT NOT NULL, rev INTEGER NOT NULL, boxed BLOB NOT NULL,
 created INTEGER NOT NULL, last_used INTEGER, uses INTEGER NOT NULL DEFAULT 0);
CREATE TABLE IF NOT EXISTS requests(
 id TEXT PRIMARY KEY, digest BLOB NOT NULL, op TEXT NOT NULL, name TEXT NOT NULL,
 kind TEXT NOT NULL, rev INTEGER NOT NULL, route TEXT NOT NULL, origin TEXT NOT NULL,
 purpose TEXT NOT NULL, expires INTEGER NOT NULL, done INTEGER, receipt TEXT, tries INTEGER NOT NULL DEFAULT 0);
CREATE TABLE IF NOT EXISTS mini_sessions(
 sid BLOB PRIMARY KEY, replay BLOB UNIQUE NOT NULL, initial TEXT UNIQUE NOT NULL,
 current TEXT NOT NULL, csrf TEXT NOT NULL, expires INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS grants(
 name TEXT, rev INTEGER, route TEXT, origin TEXT, purpose TEXT,
 PRIMARY KEY(name,rev,route,origin,purpose));
CREATE TABLE IF NOT EXISTS audit(id INTEGER PRIMARY KEY, at INTEGER NOT NULL, name TEXT,
 route TEXT, origin TEXT, purpose TEXT, outcome TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS pending(key TEXT PRIMARY KEY, payload TEXT NOT NULL,
 expires INTEGER NOT NULL);
"""


def valid_name(value):
    if not isinstance(value, str) or not NAME.fullmatch(value):
        fail()
    return value


def secure_dir(path):
    s = path.lstat()
    if (
        not stat.S_ISDIR(s.st_mode)
        or s.st_uid != os.geteuid()
        or stat.S_IMODE(s.st_mode) != 0o700
    ):
        raise VaultError("Vault directory must be owned by the service and mode 0700.")


def key_bytes(path):
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    with os.fdopen(fd, "rb") as f:
        s = os.fstat(f.fileno())
        if (
            not stat.S_ISREG(s.st_mode)
            or s.st_nlink != 1
            or s.st_uid != os.geteuid()
            or stat.S_IMODE(s.st_mode) != 0o400
        ):
            raise VaultError("Unsafe Vault key permissions.")
        key = f.read(33)
    if len(key) != 32:
        raise VaultError("Invalid Vault key.")
    return key


def initialize(directory):
    directory = Path(directory)
    directory.mkdir(mode=0o700, exist_ok=True)
    secure_dir(directory)
    if (directory / "vault.db").exists():
        raise VaultError("Existing store: refusing key initialization.")
    fd = os.open(
        directory / "master.key",
        os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
        0o400,
    )
    with os.fdopen(fd, "wb") as f:
        f.write(AESGCM.generate_key(bit_length=256))
        f.flush()
        os.fsync(f.fileno())


def _digest(token):
    return hashlib.sha256(token.encode("utf-8")).digest()


class Store:
    def __init__(self, directory, now=time.time):
        directory = Path(directory)
        secure_dir(directory)
        self.master = AESGCM(key_bytes(directory / "master.key"))
        self.db = directory / "vault.db"
        fd = os.open(self.db, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
        try:
            s = os.fstat(fd)
            if not (
                stat.S_ISREG(s.st_mode)
                and s.st_nlink == 1
                and s.st_uid == os.geteuid()
                and stat.S_IMODE(s.st_mode) == 0o600
            ):
                raise VaultError("Unsafe database permissions.")
        finally:
            os.close(fd)
        self.now = lambda: int(now())
        with self.tx() as c:
            c.executescript(SCHEMA)

    @contextmanager
    def tx(self):
        c = sqlite3.connect(self.db, timeout=5, isolation_level=None)
        c.row_factory = sqlite3.Row
        try:
            c.execute("BEGIN IMMEDIATE")
            yield c
            c.commit()
        except BaseException:
            c.rollback()
            raise
        finally:
            c.close()

    def _box(self, name, kind, rev, value):
        if not isinstance(value, str) or not (1 <= len(value.encode()) <= 4096):
            fail()
        aad = f"hermes-vault-v1:{name}:{kind}:{rev}".encode()
        dek = AESGCM.generate_key(bit_length=256)
        wrap_nonce, data_nonce = os.urandom(12), os.urandom(12)
        return (
            wrap_nonce
            + self.master.encrypt(wrap_nonce, dek, aad)
            + data_nonce
            + AESGCM(dek).encrypt(data_nonce, value.encode(), aad)
        )

    def _open(self, item):
        raw = item["boxed"]
        aad = f"hermes-vault-v1:{item['name']}:{item['kind']}:{item['rev']}".encode()
        dek = self.master.decrypt(raw[:12], raw[12:60], aad)
        return AESGCM(dek).decrypt(raw[60:72], raw[72:], aad).decode()

    def log(self, c, name, route, origin, purpose, outcome):
        return c.execute(
            "INSERT INTO audit(at,name,route,origin,purpose,outcome) VALUES (?,?,?,?,?,?)",
            (self.now(), name, route, origin, purpose, outcome),
        ).lastrowid

    def issue(self, c, op, name, kind, rev, route="", origin="", purpose=""):
        ident, token = secrets.token_hex(16), secrets.token_urlsafe(32)
        c.execute("DELETE FROM requests WHERE expires<=?", (self.now(),))
        c.execute(
            """INSERT INTO requests(id,digest,op,name,kind,rev,route,origin,purpose,expires)
                     VALUES (?,?,?,?,?,?,?,?,?,?)""",
            (
                ident,
                hashlib.sha256(token.encode()).digest(),
                op,
                name,
                kind,
                rev,
                route,
                origin,
                purpose,
                self.now() + (APPROVAL_TTL if op == "approve" else WEEK),
            ),
        )
        return ident + "#" + token

    def new(self, name, kind="token"):
        valid_name(name)
        if kind not in KINDS:
            fail()
        with self.tx() as c:
            if c.execute("SELECT 1 FROM items WHERE name=?", (name,)).fetchone():
                fail()
            return self.issue(c, "fill", name, kind, 0)

    def rotate(self, name):
        valid_name(name)
        with self.tx() as c:
            row = c.execute(
                "SELECT * FROM items WHERE name=? AND kind IN ('login','token')",
                (name,),
            ).fetchone()
            if not row:
                fail()
            return self.issue(c, "rotate", name, row["kind"], row["rev"])

    def meta(self):
        with self.tx() as c:
            return [
                dict(r)
                | {
                    "allowed_sites": [
                        s[0]
                        for s in c.execute(
                            "SELECT DISTINCT origin FROM grants WHERE name=? AND rev=? ORDER BY origin",
                            (r["name"], r["rev"]),
                        )
                    ]
                }
                for r in c.execute(
                    "SELECT name,kind,rev,last_used,uses FROM items ORDER BY name"
                )
            ]

    def history(self):
        with self.tx() as c:
            return [
                dict(r)
                for r in c.execute(
                    "SELECT at,name,route,origin,purpose,outcome FROM audit ORDER BY id DESC LIMIT 30"
                )
            ]

    def _checked(self, c, ident, token):
        row = c.execute("SELECT * FROM requests WHERE id=?", (ident,)).fetchone()
        if (
            not row
            or row["done"] is not None
            or row["tries"] >= 5
            or row["expires"] <= self.now()
        ):
            return None
        digest = hashlib.sha256(token.encode()).digest()
        if not hmac.compare_digest(row["digest"], digest):
            c.execute("UPDATE requests SET tries=tries+1 WHERE id=?", (ident,))
            return None  # caller exits tx successfully, so the counter commits
        return row

    def receipt(self, ident):
        if not isinstance(ident, str) or not re.fullmatch(r"[0-9a-f]{32}", ident):
            fail()
        with self.tx() as c:
            r = c.execute(
                "SELECT op,receipt,done,expires,tries FROM requests WHERE id=?",
                (ident,),
            ).fetchone()
            if not r or r["tries"] >= 5 or r["expires"] <= self.now():
                return "unavailable"
            return r["receipt"] or (
                "unavailable" if r["done"] is not None else "pending"
            )

    def action(self, ident, token, choice, value=None):
        """action/info is called only behind owner mTLS+origin checks. GET never spends links."""
        if (
            not re.fullmatch(r"[0-9a-f]{32}", ident)
            or not isinstance(token, str)
            or len(token) > 100
        ):
            fail()
        with self.tx() as c:
            r = self._checked(c, ident, token)
            if r:
                if choice == "info":
                    return {
                        k: r[k]
                        for k in ("op", "name", "kind", "route", "origin", "purpose")
                    }
                result = self._apply(c, r, choice, value)
                receipt = (
                    "approved"
                    if "claim" in result
                    else "rotated locally"
                    if "copy" in result
                    else "owner copied"
                    if "owner_value" in result
                    else result["status"]
                )
                c.execute("UPDATE requests SET receipt=? WHERE id=?", (receipt, ident))
                return result
        fail()

    def open_app(self):
        with self.tx() as c:
            return self.issue(c, "open", "", "token", 0)

    def mini_login(self, ident, signed_digest):
        sid, csrf = secrets.token_urlsafe(32), secrets.token_urlsafe(24)
        with self.tx() as c:
            # Id uniqueness and replay insertion are one transaction durable across restarts.
            c.execute(
                "DELETE FROM mini_sessions WHERE expires <= ?", (self.now() - WEEK,)
            )
            row = c.execute(
                "SELECT expires,done FROM requests WHERE id=? AND expires>?",
                (ident, self.now()),
            ).fetchone()
            if not row or row["done"] is not None:
                fail()
            if not c.execute(
                "INSERT OR IGNORE INTO mini_sessions VALUES (?,?,?,?,?,?)",
                (
                    _digest(sid),
                    signed_digest,
                    ident,
                    ident,
                    csrf,
                    min(row["expires"], self.now() + SESSION_TTL),
                ),
            ).rowcount:
                fail()
        return sid

    def mini_request(self, sid, choice=None, csrf=None, value=None):
        if not isinstance(sid, str) or not re.fullmatch(r"[A-Za-z0-9_-]{43}", sid):
            fail()
        with self.tx() as c:
            session = c.execute(
                "SELECT * FROM mini_sessions WHERE sid=? AND expires>?",
                (_digest(sid), self.now()),
            ).fetchone()
            if not session:
                fail()
            row = c.execute(
                "SELECT * FROM requests WHERE id=? AND expires>? AND done IS NULL",
                (session["current"], self.now()),
            ).fetchone()
            if not row:
                fail()
            if choice is None:
                return {
                    k: row[k]
                    for k in ("op", "name", "kind", "route", "origin", "purpose")
                } | {"csrf": session["csrf"]}
            if (
                not isinstance(csrf, str)
                or not hmac.compare_digest(csrf, session["csrf"])
                or choice not in {"fill", "once", "repeat", "rotate", "copy", "deny"}
            ):
                fail()
            result = self._apply(c, row, choice, value)
            if "copy" in result:
                ident = result["copy"].split("#", 1)[0]
                c.execute(
                    "UPDATE mini_sessions SET current=?,csrf=? WHERE sid=?",
                    (ident, secrets.token_urlsafe(24), _digest(sid)),
                )
                result = {"copy_pending": True}
            receipt = (
                "approved"
                if "claim" in result
                else "rotated locally"
                if "copy_pending" in result
                else "owner copied"
                if "owner_value" in result
                else result["status"]
            )
            c.execute("UPDATE requests SET receipt=? WHERE id=?", (receipt, row["id"]))
            return result

    def _apply(self, c, r, choice, value):
        op, name, rev = r["op"], r["name"], r["rev"]
        c.execute("UPDATE requests SET done=? WHERE id=?", (self.now(), r["id"]))
        row = c.execute("SELECT * FROM items WHERE name=?", (name,)).fetchone()
        if (row and row["rev"] != rev) or (not row and op != "fill"):
            return {"status": "unavailable"}
        if choice == "deny":
            self.log(c, name, r["route"], r["origin"], r["purpose"], "denied")
            return {"status": "denied"}
        if op == "fill" and choice == "fill" and not row:
            boxed = self._box(name, r["kind"], 1, value)
            c.execute(
                "INSERT INTO items(name,kind,rev,boxed,created) VALUES (?,?,?,?,?)",
                (name, r["kind"], 1, boxed, self.now()),
            )
            self.log(c, name, "", "", "", "filled")
            return {"status": "filled"}
        if op == "rotate" and choice == "rotate":
            new = self._box(name, row["kind"], rev + 1, secrets.token_urlsafe(32))
            c.execute("UPDATE items SET boxed=?,rev=rev+1 WHERE name=?", (new, name))
            c.execute(
                "UPDATE requests SET done=? WHERE name=? AND done IS NULL",
                (self.now(), name),
            )
            c.execute("DELETE FROM grants WHERE name=?", (name,))
            self.log(c, name, "", "", "", "rotated-locally")
            return {"copy": self.issue(c, "copy", name, row["kind"], rev + 1)}
        if op == "copy" and choice == "copy":
            self.log(c, name, "", "", "", "copied-by-owner")
            return {"owner_value": self._open(row)}
        if op == "approve" and choice in ("once", "repeat"):
            binding = (name, rev, r["route"], r["origin"], r["purpose"])
            if choice == "repeat":
                c.execute("INSERT OR IGNORE INTO grants VALUES (?,?,?,?,?)", binding)
            return {"claim": self._claim(c, row, *binding[2:]) + (r["id"],)}
        fail()

    def _claim(self, c, row, route, origin, purpose):
        audit = self.log(c, row["name"], route, origin, purpose, "started-unknown")
        return (audit, row["name"], row["rev"], route, origin, purpose)

    def use(self, name, route, origin, purpose, allowed_kind, *, force_approval=False):
        valid_name(name)
        with self.tx() as c:
            row = c.execute("SELECT * FROM items WHERE name=?", (name,)).fetchone()
            if not row or row["kind"] != allowed_kind:
                self.log(c, name, route, origin, purpose, "rejected-kind-or-name")
                return {"status": "rejected"}
            key = (name, row["rev"], route, origin, purpose)
            if (
                force_approval
                or not c.execute(
                    "SELECT 1 FROM grants WHERE name=? AND rev=? AND route=? AND origin=? AND purpose=?",
                    key,
                ).fetchone()
            ):
                link = self.issue(
                    c, "approve", name, row["kind"], row["rev"], route, origin, purpose
                )
                self.log(c, name, route, origin, purpose, "approval-needed")
                return {"approval": link}
            return {"claim": self._claim(c, row, *key[2:])}

    def value_for_claim(self, claim):
        ident, name, rev, *_ = claim
        with self.tx() as c:
            row = c.execute(
                "SELECT * FROM items WHERE name=? AND rev=?", (name, rev)
            ).fetchone()
            if not row:
                fail()
            # Deliver exactly once even when a caller accidentally dispatches a claim twice.
            if (
                c.execute(
                    "UPDATE audit SET outcome='in-flight-unknown' WHERE id=? AND outcome='started-unknown'",
                    (ident,),
                ).rowcount
                != 1
            ):
                fail()
            return self._open(row)

    def finish(self, claim, outcome):
        ident, name, rev, *_ = claim
        with self.tx() as c:
            if (
                c.execute(
                    "UPDATE audit SET outcome=? WHERE id=? AND outcome='in-flight-unknown'",
                    (outcome, ident),
                ).rowcount
                and outcome == "accepted"
            ):
                c.execute(
                    "UPDATE items SET uses=uses+1,last_used=? WHERE name=? AND rev=?",
                    (self.now(), name, rev),
                )


    # -- A-Z mediated use -------------------------------------------------
    def request_use(self, name, route, origin, purpose, kinds=None):
        """Grant check for mediated use. Approved site/program repeats;
        anything new issues an owner approval request. Never returns value."""
        valid_name(name)
        with self.tx() as c:
            row = c.execute("SELECT * FROM items WHERE name=?", (name,)).fetchone()
            if not row or (kinds and row["kind"] not in kinds):
                self.log(c, name, route, origin, purpose, "rejected-name")
                return {"status": "rejected"}
            key = (name, row["rev"], route, origin, purpose)
            if c.execute(
                "SELECT 1 FROM grants WHERE name=? AND rev=? AND route=? AND origin=? AND purpose=?",
                key,
            ).fetchone():
                return {"claim": self._claim(c, row, route, origin, purpose)}
            link = self.issue(c, "approve", name, row["kind"], row["rev"],
                              route, origin, purpose)
            self.log(c, name, route, origin, purpose, "approval-needed")
            return {"approval": link}

    def put_pending(self, key, payload):
        import json as _json
        with self.tx() as c:
            c.execute("DELETE FROM pending WHERE expires<=?", (self.now(),))
            c.execute("INSERT OR REPLACE INTO pending VALUES (?,?,?)",
                      (str(key), _json.dumps(payload), self.now() + APPROVAL_TTL))

    def take_pending(self, key):
        import json as _json
        with self.tx() as c:
            row = c.execute("SELECT payload FROM pending WHERE key=? AND expires>?",
                            (str(key), self.now())).fetchone()
            if not row:
                return None
            c.execute("DELETE FROM pending WHERE key=?", (str(key),))
            return _json.loads(row[0])
