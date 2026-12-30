"""Check organizational facts across independent MCP processes using fictional data."""
import asyncio
import json
from pathlib import Path
import shutil
import sys
import tempfile
import unittest

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

SOURCE = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(SOURCE))
import install

PROJECT = "proba-kuhinje"
SITES = ["Jantar", "Koralj", "Lipa", "Bor", "Val", "Izvor"]


async def call(client, tool, **params):
    result = await client.call_tool(tool, params)
    if result.isError:
        raise AssertionError((tool, result.content[0].text))
    data = json.loads(result.content[0].text)
    if "error" in data:
        raise AssertionError((tool, data["error"]))
    return data


class OrganizationTests(unittest.IsolatedAsyncioTestCase):
    async def test_six_sites_after_restart(self):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            root = Path(tmp)
            for name in install.FILES:
                (root / name).parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(SOURCE / name, root / name)
            shutil.copytree(SOURCE / install.SKILL, root / install.SKILL)
            server = StdioServerParameters(command=sys.executable, args=[str(root / "server_codex.py")])
            async with stdio_client(server) as streams, ClientSession(*streams) as client:
                await client.initialize()
                sid = (await call(client, "get_briefing", topic="Kuhinje", project=PROJECT))["session_id"]

                async def fact(content, **fields):
                    fields.setdefault("evidence", [dict(source_type="user", source_ref="probni scenarij")])
                    result = await call(client, "remember", kind="fact", content="Proba. " + content,
                                        session_id=sid, project=PROJECT, **fields)
                    return result["stored"]["id"]

                sites = [await fact(f"Voditelj kuhinje hotela {site} odgovara voditelju regije.")
                         for site in SITES]
                lea = await fact("Lea Primjer vodi kuhinju Jantar. Interni broj 201.")
                other = await fact("Lea Primjer vodi kuhinju Koralj. Interni broj 302.")
                supplier = await fact("Svježi Vrt opskrbljuje Jantar povrćem. Kontakt je Niko Primjer, broj 415.")
                await fact("Svježi Vrt opskrbljuje Koralj povrćem.")
                prepare = await fact("Jantar. Voditelj kuhinje priprema zahtjev za povrće.")
                approval = await fact("Jantar. Voditelj nabave odobrava zahtjev za povrće.",
                                      related_memory_id=prepare,
                                      case_info=dict(source="probni scenarij", owner="Voditelj nabave",
                                                     action="Odobriti zahtjev", responsibility="other", phase="2"))
                old = await fact("Toni Primjer šalje odobrenu narudžbu povrća za Jantar.",
                                 related_memory_id=prepare, valid_to="2025-05-31")
                new = await fact("Iva Primjer šalje odobrenu narudžbu povrća za Jantar.",
                                 related_memory_id=old, valid_from="2025-06-01",
                                 evidence=[dict(source_type="mail", mail_entry_id="TEST01", mail_store_id="TEST02")])
                await call(client, "reconcile", action="supersede", old_id=old, new_id=new,
                           note="Promjena koordinatora od 1. lipnja 2025.")
                document = root / "knowledge/corpus/odluka.txt"
                quote = "Ljetni jelovnik. Odlukom O-12 odobren je dobavljač Svježi Vrt za Jantar."
                document.write_text(quote, encoding="utf8")
                doc = (await call(client, "ingest_document", path=str(document), project=PROJECT))["stored"]["id"]
                chunk = (await call(client, "search_docs", query="jelovnik", project=PROJECT))["results"][0]["chunk_id"]
                decision = await fact(quote, discussion_status="Formalna odluka", origin="document",
                                      context=f"dobavljač #{supplier}, kontakt kuhinje #{lea}",
                                      evidence=[dict(source_type="document",document_id=doc,chunk_id=chunk,quote=quote)])
                proposal = await fact("Svježi Vrt predložen za Bor.", discussion_status="Prijedlog")
                await call(client, "log_session", session_id=sid, summary="Probni unos")

            async with stdio_client(server) as streams, ClientSession(*streams) as client:
                await client.initialize()
                sid = (await call(client, "get_briefing", topic="Pregled kuhinja",project=PROJECT))["session_id"]

                async def lookup(query):
                    rows = (await call(client, "recall", query=query, project=PROJECT,
                                       limit=25, session_id=sid))["results"]
                    return {row["id"]: row for row in rows}

                units = await lookup("regije")
                for site, mid in zip(SITES, sites):
                    self.assertIn(site, units[mid]["content"])
                people = await lookup("Lea Primjer")
                self.assertIn("201", people[lea]["content"])
                self.assertIn("302", people[other]["content"])
                vendors = await lookup("Svježi Vrt")
                self.assertIn("415", vendors[supplier]["content"])
                self.assertEqual(vendors[proposal]["discussion_status"], "Prijedlog")
                self.assertEqual(vendors[decision]["discussion_status"], "Formalna odluka")
                details = await call(client, "memory_details",memory_id=decision)
                self.assertEqual(details["evidence"][0]["document_id"],doc)
                self.assertEqual(details["evidence"][0]["chunk_state"],"present")
                self.assertIn(f"#{supplier}", details["memory"]["context"])
                assignments = await lookup("Jantar")
                self.assertEqual(assignments[approval]["case_info"]["owner"], "Voditelj nabave")
                self.assertIn(new, assignments)
                self.assertNotIn(old, assignments)
                changes = (await call(client,"topic_history",memory_id=new))["entries"]
                history = {row["id"]:row for row in changes}
                self.assertTrue({prepare, approval, old, new} <= set(history))
                self.assertIn(old,history[new]["supersedes"])
                self.assertTrue(history[old]["valid_to"].startswith("2025-05-31"))
                self.assertTrue(history[new]["valid_from"].startswith("2025-06-01"))
                refs = (await call(client,"memory_details",memory_id=new))["evidence"]
                self.assertEqual(refs[0]["mail_entry_id"],"TEST01")
                await call(client, "log_session",session_id=sid,summary="Probna provjera")
