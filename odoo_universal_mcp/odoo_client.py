"""
Odoo XML-RPC client — works with every Odoo version from 8 through 19+.

The Odoo XML-RPC external API has been stable since Odoo 8 and requires no
add-on to be installed on the server side.

Endpoints used:
  /xmlrpc/2/common  → version info, authentication
  /xmlrpc/2/object  → model method calls (execute_kw)
"""
import logging
import xmlrpc.client
from functools import cached_property

_log = logging.getLogger(__name__)


class OdooClient:
    def __init__(self, url: str, db: str, username: str, password: str):
        self.url      = url.rstrip("/")
        self.db       = db
        self.username = username
        self.password = password
        self._uid: int | None = None

    # ── lazy proxies ─────────────────────────────────────────────────────────

    @cached_property
    def _common(self):
        return xmlrpc.client.ServerProxy(f"{self.url}/xmlrpc/2/common",
                                         allow_none=True)

    @cached_property
    def _models(self):
        return xmlrpc.client.ServerProxy(f"{self.url}/xmlrpc/2/object",
                                         allow_none=True)

    # ── authentication ────────────────────────────────────────────────────────

    def authenticate(self) -> int:
        if self._uid is None:
            uid = self._common.authenticate(self.db, self.username,
                                             self.password, {})
            if not uid:
                raise ConnectionError(
                    f"Odoo authentication failed for user '{self.username}' "
                    f"on database '{self.db}'. Check credentials."
                )
            self._uid = uid
            _log.info("Authenticated as uid=%s on %s/%s", uid, self.url, self.db)
        return self._uid

    def server_version(self) -> dict:
        return self._common.version()

    # ── core execute_kw wrapper ───────────────────────────────────────────────

    def execute(self, model: str, method: str,
                args: list = None, kwargs: dict = None) -> object:
        uid = self.authenticate()
        return self._models.execute_kw(
            self.db, uid, self.password,
            model, method,
            args or [],
            kwargs or {},
        )

    # ── convenience methods (mirrors the Odoo ORM API surface) ───────────────

    def search_read(self, model: str, domain: list = None,
                    fields: list = None, limit: int = 20,
                    offset: int = 0, order: str = "") -> list:
        import pdb;
        pdb.set_trace()
        kw = {"limit": limit, "offset": offset}
        if fields:
            kw["fields"] = fields
        if order:
            kw["order"] = order
        return self.execute(model, "search_read", [domain or []], kw)

    def search_count(self, model: str, domain: list = None) -> int:
        return self.execute(model, "search_count", [domain or []])

    def read(self, model: str, ids: list, fields: list = None) -> list:
        kw = {}
        if fields:
            kw["fields"] = fields
        return self.execute(model, "read", [ids], kw)

    def create(self, model: str, values: dict) -> int:
        return self.execute(model, "create", [values])

    def write(self, model: str, ids: list, values: dict) -> bool:
        return self.execute(model, "write", [ids, values])

    def unlink(self, model: str, ids: list) -> bool:
        return self.execute(model, "unlink", [ids])

    def fields_get(self, model: str, attributes: list = None) -> dict:
        kw = {}
        if attributes:
            kw["attributes"] = attributes
        return self.execute(model, "fields_get", [], kw)

    def call_method(self, model: str, method: str,
                    ids: list = None, kwargs: dict = None) -> object:
        if ids:
            return self.execute(model, method, [ids], kwargs or {})
        return self.execute(model, method, [], kwargs or {})

    # ── model existence check ─────────────────────────────────────────────────

    def model_exists(self, model: str) -> bool:
        try:
            count = self.search_count("ir.model",
                                       [["model", "=", model]])
            return count > 0
        except Exception:
            return False

    # ── current user info ─────────────────────────────────────────────────────

    def get_current_user(self) -> dict:
        uid = self.authenticate()
        rows = self.read("res.users", [uid],
                         ["name", "login", "email", "lang", "tz",
                          "company_id", "company_ids"])
        if not rows:
            return {"id": uid}
        u = rows[0]
        if isinstance(u.get("company_id"), (list, tuple)):
            u["company_id"] = {"id": u["company_id"][0], "name": u["company_id"][1]}
        return u
