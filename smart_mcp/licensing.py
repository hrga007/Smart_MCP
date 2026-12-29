"""Windows license prototype. Only Polar's sandbox can be contacted."""
import argparse
import getpass
import json
import os
import tempfile
import time
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.request import build_opener, HTTPRedirectHandler, Request
from uuid import uuid4

ENDPOINT = "https://sandbox-api.polar.sh/v1/customer-portal/license-keys/"
DAY = 86400
GRACE = 3 * DAY


class Denied(Exception):
    """The provider rejected the request or the entitlement is wrong."""


class Unavailable(Exception):
    """Transient failure, eligible for a limited offline interval."""


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def post(action, payload):
    if action not in {"activate", "validate", "deactivate"}:
        raise ValueError("Invalid license operation")
    req = Request(ENDPOINT + action, data=json.dumps(payload).encode(),
                  headers={"Content-Type": "application/json", "Polar-Version": "2026-10"})
    try:
        with build_opener(NoRedirect()).open(req, timeout=6) as response:
            data = response.read(65537)
            if len(data) > 65536:
                raise Denied()
            result = json.loads(data) if data else {}
            if not isinstance(result, dict):
                raise Denied()
            return result
    except HTTPError as exc:
        exc.close()
        if exc.code in (408, 429) or 500 <= exc.code < 600:
            raise Unavailable() from None
        raise Denied() from None
    except (URLError, OSError):
        raise Unavailable() from None
    except ValueError:
        raise Denied() from None


def data_dir():
    return Path(os.environ["LOCALAPPDATA"]) / "SmartMCP" / "Sandbox"


class WindowsVault:
    """User-scoped Windows DPAPI. Files never contain a plaintext license."""
    def __init__(self, path):
        self.path = path

    def load(self):
        import win32crypt
        if not self.path.exists():
            return {}
        _, clear = win32crypt.CryptUnprotectData(self.path.read_bytes(), None, None, None, 1)
        return json.loads(clear)

    def save(self, data):
        import win32crypt
        buf = win32crypt.CryptProtectData(json.dumps(data).encode(), "Smart MCP", None, None, None, 1)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(dir=self.path.parent, delete=False) as tmp:
            tmp.write(buf)
        try:
            os.replace(tmp.name, self.path)
        finally:
            Path(tmp.name).unlink(missing_ok=True)


class License:
    """Store no billing profile, provider response, email or machine name."""
    def __init__(self, vault, organization, benefit, send=post, clock=time.time):
        self.vault, self.org, self.benefit = vault, organization, benefit
        self.send, self.clock = send, clock

    def activate(self, key):
        if not key.strip() or not self.org or not self.benefit or self.vault.load():
            raise Denied()
        registration = {"organization_id": self.org, "key": key.strip()}
        result = self.send("activate", {**registration, "label": "Smart MCP " + uuid4().hex[:8]})
        activation = result.get("id")
        if not isinstance(activation, str) or not activation:
            raise Denied()
        # Persist an unverified activation before validation so retries reuse the slot.
        self.vault.save({**registration, "activation_id": activation, "benefit_id": self.benefit})
        return self.status(force=True)

    def status(self, force=False):
        if not self.org or not self.benefit:
            return "unconfigured"
        state = self.vault.load()
        if not state:
            return "unlicensed"
        if state.get("organization_id") != self.org or state.get("benefit_id") != self.benefit:
            return "mismatch"
        now = self.clock()
        age = now - state["verified"] if "verified" in state else float("inf")
        if not force and 0 <= age < DAY:
            return "active"
        try:
            request = {k: state[k] for k in ("organization_id", "benefit_id", "activation_id", "key")}
            result = self.send("validate", request)
            activation = result.get("activation")
            if (result.get("status") != "granted" or result.get("benefit_id") != self.benefit
                    or not isinstance(activation, dict) or activation.get("id") != state["activation_id"]):
                raise Denied()
        except Unavailable:
            return "grace" if 0 <= age < GRACE else "offline"
        except Denied:
            state.pop("verified", None)
            self.vault.save(state)
            return "denied"
        self.vault.save(dict(state, verified=now))
        return "active"

    def deactivate(self):
        state = self.vault.load()
        if state:
            self.send("deactivate", {k: state[k] for k in ("organization_id", "activation_id", "key")})
            self.vault.save({})


def configured():
    return License(WindowsVault(data_dir() / "license.dpapi"),
                   os.getenv("SMART_POLAR_SANDBOX_ORG"), os.getenv("SMART_POLAR_SANDBOX_BENEFIT"))


def main():
    parser = argparse.ArgumentParser(description="Smart MCP development licensing (sandbox only)")
    parser.add_argument("command", choices=["activate", "check", "deactivate"])
    args = parser.parse_args()
    client = configured()
    if not client.org or not client.benefit:
        raise SystemExit("Set the two Polar sandbox identifiers first.")
    try:
        if args.command == "activate":
            print(client.activate(getpass.getpass("Sandbox license key: ")))
        elif args.command == "deactivate":
            client.deactivate()
            print("Device released")
        else:
            print(client.status(force=True))
    except (Denied, Unavailable) as exc:
        raise SystemExit(type(exc).__name__) from None


if __name__ == "__main__":
    main()
