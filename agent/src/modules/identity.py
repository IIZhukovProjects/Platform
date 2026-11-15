import hashlib
import hmac
import json
import os
import sqlite3
import time
from contextlib import closing, contextmanager
from pathlib import Path
from uuid import uuid4

from ..infrastructure.errors import AgentError

VERSION = "0.2.2"


def digest(token):
    return hashlib.sha256(token.encode()).hexdigest()


class TokenState:
    def __init__(self, root, bootstrap_token):
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.path = self.root / "lifecycle.sqlite3"
        self.boot_id = uuid4().hex
        with self.connect() as db:
            db.execute(
                "CREATE TABLE IF NOT EXISTS identity (id INTEGER PRIMARY KEY CHECK(id=1), data TEXT NOT NULL)"
            )
            if not db.execute("SELECT 1 FROM identity").fetchone():
                db.execute(
                    "INSERT INTO identity VALUES(1,?)",
                    (
                        json.dumps(
                            {
                                "identity": "agent_" + uuid4().hex,
                                "activeHash": digest(bootstrap_token),
                                "generation": 1,
                                "revoked": False,
                                "pending": None,
                                "lastRotationId": None,
                                "configGeneration": 0,
                                "restarts": {},
                            }
                        ),
                    ),
                )
        os.chmod(self.path, 384)

    @contextmanager
    def connect(self):
        with closing(sqlite3.connect(self.path, timeout=15)) as db, db:
            db.execute("PRAGMA journal_mode=WAL")
            yield db

    def read(self):
        with self.connect() as db:
            return json.loads(
                db.execute("SELECT data FROM identity WHERE id=1").fetchone()[0]
            )

    def change(self, mutate):
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            value = json.loads(
                db.execute("SELECT data FROM identity WHERE id=1").fetchone()[0]
            )
            result = mutate(value)
            db.execute("UPDATE identity SET data=? WHERE id=1", (json.dumps(value),))
            return result

    @property
    def identity(self):
        return self.read()["identity"]

    @property
    def generation(self):
        return self.read()["generation"]

    @property
    def config_generation(self):
        return self.read()["configGeneration"]

    def set_config_generation(self, generation):

        def apply(value):
            if generation < value["configGeneration"]:
                raise ValueError("Configuration generation cannot move backwards")
            value["configGeneration"] = generation

        self.change(apply)

    def verify(self, token):
        value = self.read()
        return not value["revoked"] and hmac.compare_digest(
            value["activeHash"], digest(token)
        )

    def public(self):
        value = self.read()
        return {
            "identity": value["identity"],
            "version": VERSION,
            "bootId": self.boot_id,
            "credentialGeneration": value["generation"],
            "configGeneration": value["configGeneration"],
            "status": "revoked" if value["revoked"] else "ready",
        }

    def prepare(self, rotation_id, new_token):
        hashed = digest(new_token)

        def apply(value):
            if value["revoked"]:
                raise AgentError(403, "Agent credential is revoked")
            if value["lastRotationId"] == rotation_id:
                if not hmac.compare_digest(value["activeHash"], hashed):
                    raise AgentError(409, "Rotation ID payload mismatch")
                return {
                    "rotationId": rotation_id,
                    "phase": "committed",
                    "generation": value["generation"],
                }
            old = value["pending"]
            if (
                old
                and old["expiresAt"] > time.time()
                and (old["rotationId"] != rotation_id or old["tokenHash"] != hashed)
            ):
                raise AgentError(409, "Another credential rotation is pending")
            value["pending"] = {
                "rotationId": rotation_id,
                "tokenHash": hashed,
                "expiresAt": time.time() + 600,
                "generation": value["generation"] + 1,
            }
            return {
                "rotationId": rotation_id,
                "phase": "prepared",
                "generation": value["generation"] + 1,
            }

        return self.change(apply)

    def commit(self, rotation_id, presented):
        hashed = digest(presented)

        def apply(value):
            if value["revoked"]:
                raise AgentError(403, "Agent credential is revoked")
            if value["lastRotationId"] == rotation_id and hmac.compare_digest(
                value["activeHash"], hashed
            ):
                return {
                    "rotationId": rotation_id,
                    "phase": "committed",
                    "generation": value["generation"],
                }
            pending = value["pending"]
            if (
                not pending
                or pending["rotationId"] != rotation_id
                or pending["expiresAt"] < time.time()
            ):
                raise AgentError(409, "Pending rotation expired or does not exist")
            if not hmac.compare_digest(pending["tokenHash"], hashed):
                raise AgentError(401, "New credential required to commit rotation")
            value.update(
                activeHash=pending["tokenHash"],
                generation=pending["generation"],
                lastRotationId=rotation_id,
                pending=None,
            )
            return {
                "rotationId": rotation_id,
                "phase": "committed",
                "generation": value["generation"],
            }

        return self.change(apply)

    def revoke(self):

        def apply(value):
            value.update(revoked=True, pending=None)

        self.change(apply)
        return {"revoked": True, "recovery": "ssh-re-enrollment"}


def reset_token_state(state_dir, new_token):
    if len(new_token) < 24:
        raise ValueError("Agent token must contain at least 24 characters")
    state = TokenState(state_dir, new_token)

    def apply(value):
        value.update(
            activeHash=digest(new_token),
            generation=value["generation"] + 1,
            revoked=False,
            pending=None,
            lastRotationId=None,
        )

    state.change(apply)
    return state.public()
