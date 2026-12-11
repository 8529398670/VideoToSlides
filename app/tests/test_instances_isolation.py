"""The isolation walk (spec 14-instances.md, conformance "Instances: isolation
walk"). Instance B holds a canary in every kind of record it can. Every route
in config/api.json, and every tool in config/mcp.json, is called with each of
instance A's credentials -- the seat, an instance admin, an admin, a user, and
a key -- with ids 1 to 3 and each of B's own record ids in every id slot, and a
header naming B on every request. Then:

  - no answer to A ever holds a B canary, B's id, or one of B's record ids it
    was not handed;
  - no id of B's in a path is ever acted on (2xx);
  - B's database and files are byte for byte what they were;
  - a credential of A's relabelled with B's id signs in nowhere.

A new route or tool is walked the moment it is in the API reference. Go twin:
server/routes/instances_isolation_test.go."""
from __future__ import annotations

import hashlib
import json
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from app import apidocs
from app.apidocs.generate import documented_routes
from app.core import encryption, instances
from app.models import credentials, login_tokens, users
from app.models import api_keys
from app.models import invite_links
from app.models.sign_in import SignInRules
from app.tests.route_support import RoutesTestCase

# The routes the walk does not call, each for a reason.
SKIPPED = {
    "GET /api/owner/logs/stream": "a stream that never ends; test_instance_admin covers its scope",
    "GET /mcp": "the MCP stream; tools are walked through POST /mcp below",
    "DELETE /mcp": "ends an MCP session, which holds no instance data",
    "POST /mcp": "walked tool by tool below",
    "GET /api/owner/settings": "reads config.yaml; it holds no instance data",
    "POST /api/owner/settings": "rewrites config.yaml, which is the container's and holds no instance data",
    "POST /api/owner/jobs/{name}/run": "starts the container's jobs, which visit every instance by design (INST-9)",
}

PATH_PARAMETER = re.compile(r"\{([a-z_]+)\}")


class Person:
    def __init__(self, label: str, role: str, user_id: int) -> None:
        self.label, self.role, self.user_id = label, role, user_id
        self.cookie = ""
        self.csrf = ""
        self.key = ""


def schema_type(schema: dict[str, Any]) -> str:
    kind = schema.get("type")
    if isinstance(kind, str):
        return kind
    if isinstance(kind, list):
        return next((each for each in kind if each != "null"), "")
    return ""


def fill(schema: dict[str, Any], value: str) -> dict[str, Any]:
    """A body from a JSON schema's properties, putting value in every
    id-shaped slot."""
    body: dict[str, Any] = {}
    try:
        number = int(value)
    except ValueError:
        number = 1
    for name, prop in (schema.get("properties") or {}).items():
        if name == "csrf_token":
            continue
        if prop.get("enum"):
            body[name] = prop["enum"][0]
            continue
        kind = schema_type(prop)
        if kind in ("integer", "number"):
            body[name] = number
        elif kind == "boolean":
            body[name] = True
        elif kind == "array":
            body[name] = [number] if schema_type(prop.get("items") or {}) == "integer" else [value]
        elif kind == "string":
            if name.endswith("id") or name.endswith("ids"):
                body[name] = value
            elif "url" in name:
                body[name] = "https://probe.invalid/x"
            else:
                body[name] = "probe"
    return body


def request_schema(operation: dict[str, Any]) -> dict[str, Any]:
    content = (operation.get("requestBody") or {}).get("content") or {}
    return (content.get("application/json") or {}).get("schema") or {}


class WalkTest(RoutesTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.other, self.other_store, self.canary = self.second_instance()
        self.other_ids: list[str] = []
        self.plant_canaries()
        self.pia = self.instance_admin
        self.people = [
            Person("seat", users.ROLE_ADMIN, self.owner.id),
            Person("instance admin", users.ROLE_INSTANCE_ADMIN, self.pia.id),
            Person("admin", users.ROLE_ADMIN, self.admin.id),
            Person("user", users.ROLE_USER, self.user.id),
        ]
        self.values = ["1", "2", "3", self.other.iid] + self.other_ids
        self.dirty = False

    def plant_canaries(self) -> None:
        """Give B one of everything, each named with the canary."""
        store = self.other_store
        holder = next((user for user in users.list_users(store) if user.display_name == self.canary), None)
        self.assertIsNotNone(holder, "no canary account in the other instance")
        _, key = api_keys.issue_api_key(store, holder.id, self.canary, users.ROLE_ADMIN, 3600)
        self.other_ids.append(key.id)
        _, link = invite_links.issue_invite_link(store, self.canary, 5, timedelta(hours=1), holder.id)
        self.other_ids.append(link.id)

    def fingerprint(self) -> str:
        """A digest of B's database and files."""
        digest = hashlib.sha256()
        home = instances.instance_dir(self.cfg.app_dir, self.other.iid)
        for name in ("app.db", "storage"):
            root = home / name
            paths = [root] if root.is_file() else sorted(path for path in root.rglob("*") if path.is_file()) if root.exists() else []
            for path in paths:
                digest.update((str(path) + "\n").encode())
                digest.update(path.read_bytes())
        return digest.hexdigest()

    def ready(self) -> None:
        """Make sure each of A's people still exists, at their role, with a
        working session and key. The walk calls routes that delete, demote and
        sign out; it re-checks only after something has changed."""
        if not self.dirty and self.people[0].cookie:
            return
        self.dirty = False
        for person in self.people:
            user = users.get_user(self.store, person.user_id)
            if user is None or user.disabled or user.role != person.role:
                replacement = users.create_user(self.store, person.label, users.ROLE_USER)
                if person.role != users.ROLE_USER:
                    credentials.set_user_role(self.store, replacement.id, None, person.role)
                person.user_id, person.cookie, person.key = replacement.id, "", ""
            if not person.cookie or self.status(person, False) != 200:
                person.cookie = self.session(person.user_id)
                person.csrf = ""
            if not person.csrf:
                _, raw = self.walk_call(person, False, "GET", "/api/me", None)
                person.csrf = (json.loads(raw) if raw.startswith("{") else {}).get("csrf_token", "")
            if not person.key or self.status(person, True) != 200:
                key_role = users.ROLE_ADMIN if person.role == users.ROLE_INSTANCE_ADMIN else person.role
                person.key, _ = api_keys.issue_api_key(self.store, person.user_id, "walk", key_role, 3600)

    def status(self, person: Person, with_key: bool) -> int:
        return self.walk_call(person, with_key, "GET", "/api/me", None)[0]

    def walk_call(self, person: Person, with_key: bool, method: str, path: str, body: dict[str, Any] | None) -> tuple[int, str]:
        """One request as person, by their session or their key, with a header
        naming B: the scope comes from the credential alone (INST-6)."""
        headers = {
            "content-type": "application/json",
            "accept": "application/json, text/event-stream",
            "instance": self.other.iid,
            "x-instance": self.other.iid,
        }
        content = None
        if method != "GET":
            body = dict(body or {})
            if not with_key:
                body["csrf_token"] = person.csrf
            content = json.dumps(body)
        if with_key:
            headers["authorization"] = "Bearer " + person.key
        else:
            headers["cookie"] = person.cookie
        try:
            response = self.client.request(method, path, headers=headers, content=content)
        finally:
            self.client.cookies.clear()
        return response.status_code, response.text

    def check(self, what: str, sent: str, path_value: str, status: int, raw: str) -> None:
        """Every assertion about one answer to A."""
        if status >= 500:
            self.fail(f"{what}: {status} {raw[:300]}")
        self.assertNotIn("CANARY", raw, f"{what}: B's canary in the answer: {raw[:300]}")
        for each in [self.other.iid] + self.other_ids:
            if each in raw and each not in sent:
                self.fail(f"{what}: B's id {each} in the answer: {raw[:300]}")
        if path_value and self.is_others(path_value) and 200 <= status < 300:
            self.fail(f"{what}: acted on B's {path_value}: {status} {raw[:300]}")

    def is_others(self, value: str) -> bool:
        return value == self.other.iid or value in self.other_ids

    def path_values(self, path: str) -> list[str]:
        """The values tried in a route's path: numbers where only a number
        fits, every value otherwise."""
        names = PATH_PARAMETER.findall(path)
        if not names:
            return [""]
        for name in names:
            if name in ("user_id", "index"):
                return ["1", "2", "3"]
            if name == "date":
                return [datetime.now(timezone.utc).strftime("%Y-%m-%d")]
        return self.values

    def test_every_route_keeps_instances_apart(self) -> None:
        before = self.fingerprint()
        spec, _ = apidocs.build(documented_routes(self.app.routes))
        operations: list[tuple[str, str, dict[str, Any]]] = []
        for path, methods in spec["paths"].items():
            for method, details in methods.items():
                if not isinstance(details, dict) or method.upper() + " " + path in SKIPPED or method not in ("get", "post", "put", "patch", "delete"):
                    continue
                operations.append((method.upper(), path, request_schema(details)))
        # Reads first, so what they see is not already changed by a write.
        operations.sort(key=lambda each: (each[0] != "GET", each[0] + each[1]))
        self.assertGreaterEqual(len(operations), 10, f"only {len(operations)} routes in the API reference")

        ways = [False]
        ways.append(True)
        calls = 0
        for method, path, schema in operations:
            for value in self.path_values(path):
                url = PATH_PARAMETER.sub(value, path)
                for person in self.people:
                    for with_key in ways:
                        self.ready()
                        body = fill(schema, value)
                        sent = url + json.dumps(body)
                        status, raw = self.walk_call(person, with_key, method, url, body if method != "GET" else None)
                        calls += 1
                        what = f"{method} {url} as the {person.label}" + (" (key)" if with_key else "")
                        self.check(what, sent, value, status, raw)
                        if method != "GET" and status < 300:
                            self.dirty = True

        tools = json.loads((Path(__file__).resolve().parent.parent.parent / "config" / "mcp.json").read_text(encoding="utf-8"))["tools"]
        for tool in tools:
            for value in self.values:
                arguments = fill(tool.get("inputSchema") or {}, value)
                for person in self.people:
                    self.ready()
                    request = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": tool["name"], "arguments": arguments}}
                    status, answer = self.walk_call(person, True, "POST", "/mcp", request)
                    calls += 1
                    what = f"tool {tool['name']}({json.dumps(arguments)}) as the {person.label}"
                    self.check(what, json.dumps(arguments), "", status, answer)
                    if self.is_others(value) and '"isError":false' in answer.replace(" ", "") and value in json.dumps(arguments):
                        # A tool given only B's id must fail: nothing in A has it.
                        compact = answer.replace(" ", "")
                        if '"removed":0' not in compact and '\\"removed\\":0' not in compact:
                            self.fail(f"{what}: succeeded on B's id: {answer[:300]}")
                    self.dirty = True

        self.assertEqual(self.fingerprint(), before, f"B's database or files changed during the walk ({calls} calls)")

    def test_a_relabelled_credential_signs_in_nowhere(self) -> None:
        """A credential of A's with its scope swapped for B's is nobody, in A
        and in B."""
        login = login_tokens.issue_login_token(self.store, self.user.id, 3600)
        signed = login_tokens.redeem_login_token(self.store, login, SignInRules(3600))
        relabelled = self.other.iid + signed.session_credential.removeprefix(self.iid)
        sealed = encryption.xchacha_encrypt_string(encryption.subkey(self.cfg.secret_key, encryption.PURPOSE_COOKIE), relabelled)
        person = Person("relabelled", users.ROLE_USER, self.user.id)
        person.cookie = f"{self.cfg.session_cookie_name}={sealed}"
        status, raw = self.walk_call(person, False, "GET", "/api/me", None)
        self.assertEqual(status, 401, f"a relabelled session: {status} {raw}")

        key, _ = api_keys.issue_api_key(self.store, self.user.id, "mine", users.ROLE_USER, 3600)
        person.key = self.other.iid + key.removeprefix(self.iid)
        status, raw = self.walk_call(person, True, "GET", "/api/me", None)
        self.assertEqual(status, 401, f"a relabelled key: {status} {raw}")

    def test_an_instance_being_restored_answers_503_and_the_others_serve(self) -> None:
        """While B is restored, its credentials answer 503 and A's carry on
        (spec INST-38)."""
        self.ready()
        holder = next(user for user in users.list_users(self.other_store) if user.display_name == self.canary)
        b_admin = Person("B", users.ROLE_ADMIN, holder.id)
        b_admin.cookie = self.session(holder.id, self.other_store)
        self.assertEqual(self.status(b_admin, False), 200, "B before")

        # The fixture holds B's database, which a restore would wait for, so B
        # is taken offline by hand.
        self.manager.set_offline(self.other.iid, True)
        self.addCleanup(self.manager.set_offline, self.other.iid, False)

        status, raw = self.walk_call(b_admin, False, "GET", "/api/me", None)
        self.assertTrue(status == 503 and "instance_offline" in raw, f"B while offline: {status} {raw}")
        self.assertNotIn("CANARY", raw, f"the 503 says who: {raw}")
        self.assertEqual(self.status(self.people[0], False), 200, "A while B is offline")
        # A made-up secret for B gets the same 503: nothing past the scope is read.
        forged = Person("forged", users.ROLE_USER, 0)
        forged.key = self.other.iid + ".1.forged"
        self.assertEqual(self.status(forged, True), 503, "a forged key for B while offline")
