import asyncio
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock

from smart_mcp.licensing import License, Denied, Unavailable, WindowsVault, DAY
from smart_mcp.server import Memory, build


class PrototypeTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        base = Path(temp.name)
        self.vault = WindowsVault(base / "fixture.dpapi")
        self.request = Mock()
        self.now = 10 * DAY
        self.client = License(self.vault, "org", "pro", self.request, lambda: self.now)
        self.memory = Memory(base / "fixture.sqlite", self.client)
        self.valid = dict(status="granted", benefit_id="pro", activation={"id": "device"})

    def activate(self):
        self.request.side_effect = [{"id": "device"}, self.valid]
        self.assertEqual(self.client.activate("synthetic-test-license"), "active")
        self.request.side_effect = None
        self.request.return_value = self.valid

    def test_device_limit(self):
        self.request.side_effect = Denied()
        with self.assertRaises(Denied):
            self.client.activate("fixture")
        self.assertEqual(self.client.status(), "unlicensed")

    def test_wrong_benefit_or_activation(self):
        self.activate()
        for change in ({"benefit_id": "other"}, {"activation": None},
                       {"activation": {"id": "foreign"}}, {"status": "revoked"}):
            self.request.return_value = self.valid | change
            self.assertEqual(self.client.status(force=True), "denied")

    def test_unavailable_then_recover(self):
        self.activate()
        self.request.side_effect = Unavailable()
        self.now += DAY
        self.assertEqual(self.client.status(), "grace")
        self.now += 2 * DAY
        self.assertEqual(self.client.status(), "offline")
        self.request.side_effect = None
        self.assertEqual(self.client.status(), "active")

    def test_offline_never_grants_new_access(self):
        self.request.side_effect = [{"id": "device"}, Unavailable()]
        self.assertEqual(self.client.activate("fixture"), "offline")

    def test_denial_clears_grace(self):
        self.activate()
        self.request.side_effect = [Denied(), Unavailable()]
        self.assertEqual(self.client.status(force=True), "denied")
        self.assertEqual(self.client.status(), "offline")

    def test_transfer(self):
        self.activate()
        self.client.deactivate()
        self.assertEqual(self.client.status(), "unlicensed")
        self.assertEqual(self.request.call_args.args[0], "deactivate")

    def test_privacy_and_credentials(self):
        self.activate()
        self.assertNotIn(b"synthetic-test-license", self.vault.path.read_bytes())
        self.now += DAY
        self.memory.save("Private project", "Private content", "Private source")
        self.assertNotIn("Private", str(self.request.call_args_list))
        self.assertEqual(set(self.request.call_args.args[1]),
                         {"key", "activation_id", "organization_id", "benefit_id"})

    def test_correction_and_post_subscription_export(self):
        self.activate()
        first = self.memory.save("A", "Draft", "Meeting")["id"]
        with self.assertRaises(ValueError):
            self.memory.save("B", "Confirmed", "User", first)
        second = self.memory.save("A", "Confirmed", "User", first)["id"]
        self.assertEqual(self.memory.save("A", "Confirmed", "User", first)["existing_id"], second)
        self.now += DAY
        self.request.side_effect = Denied()
        self.assertFalse(self.memory.save("A", "New", "Memo")["saved"])
        self.assertEqual([x["id"] for x in self.memory.read("A")["entries"]], [second])
        self.assertEqual(len(self.memory.read("A", history=True)["entries"]), 2)

    def test_mcp_boundary(self):
        async def check():
            service = build(self.memory)
            tools = await service.list_tools()
            self.assertEqual({t.name for t in tools}, {"remember","recall","list_projects","export_project"})
            self.assertNotIn("license_key", json.dumps([t.inputSchema for t in tools]))
            async def invoke():
                response = await service.call_tool("remember", {"project":"A","content":"x","source":"y"})
                return response[1] if isinstance(response, tuple) else json.loads(response[0].text)
            self.assertFalse((await invoke())["saved"])
            self.activate()
            self.assertTrue((await invoke())["saved"])
        asyncio.run(check())
