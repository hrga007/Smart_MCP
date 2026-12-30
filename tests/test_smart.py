"""End-to-end tests with a temporary installation and no live mailbox."""
import asyncio
from datetime import datetime
import json
from pathlib import Path
import re
import shutil
import sys
import tempfile
import tomllib
import unittest
from unittest.mock import Mock, patch

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

SOURCE = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(SOURCE))
import install
import smart_guidance as guidance

EXPECTED = set("""add_draft_attachments
apply_proposal
contact_profile
create_draft
create_draft_reply
diff_doc_versions
document_feedback
dodaj_pojam
draft_outcomes
export_evidence_view
export_project_knowledge
forget
get_briefing
get_doc_section
get_store_stats
ingest_document
ingestion_queue
knowledge_feedback
learning_evaluations
list_documents
list_folders
list_lessons
list_memory_topics
log_session
loop_stats
maintain_memory_topics
memory_details
open_evidence
organize_memory_topics
povezi_dokumente
predlozi_pojmove
propose_skill_change
read_attachment
read_mail
read_thread
recall
reconcile
record_learning_evaluation
reject_proposal
remember
resolve_lesson
resolve_lessons_bulk
resolve_skill_recovery
review_draft_outcome
review_ingestion
review_memory_evidence
review_memory_topics
review_open_questions
review_queue
rollback_skill
rules_for
save_attachments
scan_documents
search_docs
search_mail
search_mail_folders
search_sessions
set_memory_topic
skill_history
skill_write_status
suggest_memory_topics
topic_history
undo_topic_change
update_memory_review
veze_dokumenta""".split())


class InstallTests(unittest.TestCase):
    def test_isolated_repeat_install(self):
        with tempfile.TemporaryDirectory() as temp:
            profile = Path(temp)
            codex, home = profile / ".codex", profile / "Smart MCP"
            codex.mkdir()
            config = codex / "config.toml"
            config.write_text('# local\n[mcp_servers.extra]\ncommand="keep"\n', encoding="utf-8")
            prepare = Mock()
            install.install(home, profile, codex, prepare)
            first = config.read_bytes()
            guide = profile / ".agents/skills/smart/SKILL.md"
            self.assertTrue(EXPECTED <= set(re.findall(r"`([a-z_]+)`", guide.read_text("utf8"))))
            guide.write_text("customized", encoding="utf8")
            install.install(home, profile, codex, prepare)
            self.assertEqual(config.read_bytes(), first)
            self.assertEqual(guide.read_text("utf8"), "customized")
            settings = tomllib.loads(first.decode())["mcp_servers"]
            self.assertEqual(settings["extra"]["command"], "keep")
            self.assertEqual(settings["smart_mcp"]["args"], [str(home / "server_codex.py")])
            self.assertFalse((codex / "automations").exists())
            self.assertTrue((home / "ui/evidence.html").exists())
            with self.assertRaises(ValueError):
                install.config_text(first.decode(), profile / "different")

    def test_user_guidance_and_override(self):
        with tempfile.TemporaryDirectory() as temp:
            profile = Path(temp)
            codex, home = profile / "custom codex home", profile / "app"
            codex.mkdir()
            original = b"\xef\xbb\xbf# Existing rules\r\n- Retain me.\r\n"
            files = [codex / "AGENTS.md", codex / "AGENTS.override.md"]
            for f in files:
                f.write_bytes(original)
            for _ in range(2):
                install.install(home, profile, codex, Mock())
                guidance.check_guidance(codex)
            for f in files:
                data = f.read_bytes()
                self.assertTrue(data.startswith(original))
                self.assertEqual(data.count(guidance.BEGIN.encode()), 1)
                self.assertIn(b"$smart", data)
                self.assertIn(b"hrvatski", data)
                backups = list(codex.glob(f"before-smart-mcp-{f.name}-*.bak"))
                self.assertEqual([x.read_bytes() for x in backups], [original])
            self.assertFalse((profile / ".codex").exists())
            with self.assertRaises(ValueError):
                guidance.with_guidance(guidance.BEGIN.encode())
            with self.assertRaises(ValueError):
                guidance.with_guidance(guidance.BLOCK.replace("hrvatski", "custom").encode())

    def test_default_guidance_and_identity(self):
        with tempfile.TemporaryDirectory() as temp:
            profile = Path(temp)
            codex = profile / ".codex"
            codex.mkdir()
            override = codex / "AGENTS.override.md"
            override.write_bytes(b"  \r\n")
            install.install(profile / "app", profile, codex, Mock())
            guidance.check_guidance(codex)
            self.assertEqual(override.read_bytes(), b"  \r\n")
            folder = profile / ".agents/skills/smart"
            self.assertIn("name: smart\n", (folder / "SKILL.md").read_text("utf8"))
            meta = (folder / "agents/openai.yaml").read_text("utf8")
            self.assertIn('display_name: "SMaRT"', meta)
            self.assertIn("allow_implicit_invocation: true", meta)
            self.assertIn("hrvatski", (folder / "SKILL.md").read_text("utf8"))
            self.assertEqual((codex / "AGENTS.md").read_text("utf8").strip(), guidance.BLOCK)

    def test_upgrade_custom_skill(self):
        with tempfile.TemporaryDirectory() as temp:
            profile = Path(temp)
            old = profile / ".agents/skills/smart-memory"
            old.mkdir(parents=True)
            (old / ".smart-mcp").write_bytes(b"1")
            original = b"---\nname: smart-memory\n---\n# Smart memory\nCustom note\n"
            (old / "SKILL.md").write_bytes(original)
            install.install(profile / "app", profile, profile / ".codex", Mock())
            self.assertFalse(old.exists())
            new = old.with_name("smart")
            self.assertIn("Custom note", (new / "SKILL.md").read_text("utf8"))
            self.assertIn("name: smart\n", (new / "SKILL.md").read_text("utf8"))
            self.assertEqual(next(new.glob("before-smart-mcp-SKILL.md-*.bak")).read_bytes(), original)

    def test_unrelated_skill_is_safe(self):
        with tempfile.TemporaryDirectory() as temp:
            profile = Path(temp)
            other = profile / ".agents/skills/smart"
            other.mkdir(parents=True)
            (other / "SKILL.md").write_bytes(b"other")
            with self.assertRaises(ValueError):
                install.install(profile / "app", profile, profile / ".codex", Mock())
            self.assertEqual((other / "SKILL.md").read_bytes(), b"other")
            self.assertFalse((profile / ".codex/AGENTS.md").exists())

    def test_codex_schedules(self):
        guide = (SOURCE / install.SKILL / "references/scheduling.md").read_text("utf8")
        self.assertEqual(guide.count("RRULE:FREQ=DAILY"), 2)
        self.assertIn("BYHOUR=7;BYMINUTE=30", guide)
        self.assertIn("BYHOUR=16;BYMINUTE=0", guide)
        for name in ("Morning Presweep", "Evening Presweep"):
            self.assertIn(f'get_briefing(topic="{name}")', guide)
        self.assertEqual(guide.count("> $smart"), 2)


class RuntimeTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.temp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        cls.root = Path(cls.temp.name)
        for file in install.FILES:
            target = cls.root / file
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(SOURCE / file, target)
        shutil.copytree(SOURCE / install.SKILL, cls.root / install.SKILL)
        sys.path.insert(0, str(cls.root))
        import server_codex, casework, mail_tools, learning_loop_server, docs, outlook_client
        cls.core = learning_loop_server
        cls.docs = docs
        cls.cases = casework
        cls.mail = mail_tools
        cls.outlook = outlook_client
        assert cls.core.DB_PATH.parent.parent == cls.root

    @classmethod
    def tearDownClass(cls):
        cls.temp.cleanup()

    def test_protocol(self):
        async def run():
            params = StdioServerParameters(command=sys.executable, args=[str(self.root / "server_codex.py")])
            async with stdio_client(params) as streams, ClientSession(*streams) as session:
                await session.initialize()
                tools = (await session.list_tools()).tools
                self.assertEqual(len(tools), 65)
                self.assertEqual({t.name for t in tools}, EXPECTED)
                for tool in tools:
                    self.assertEqual(tool.inputSchema["type"], "object")
                result = await session.call_tool("get_briefing", {"topic": "demo", "task_id": "test"})
                self.assertFalse(result.isError, result)
                session_id = json.loads(result.content[0].text)["session_id"]
                result = await session.call_tool("log_session", {"summary":"test", "session_id":session_id})
                self.assertFalse(result.isError, result)
        asyncio.run(run())

    def test_correction(self):
        def remember(value, **extra):
            return json.loads(self.core.remember("fact", value, project="studio", **extra))
        old = remember("Workshop starts at noon.")["stored"]["id"]
        self.assertIn("error", remember("Workshop starts at ten.", corrects_id=old))
        args = dict(origin="user_correction", corrects_id=old,
                    evidence=[{"source_type":"user","source_ref":"user revises meeting time"}])
        new = remember("Workshop starts at ten.", **args)["stored"]["id"]
        self.assertEqual(remember("Workshop starts at ten.", **args)["existing_id"], new)
        conn = self.core.db()
        try:
            self.assertEqual(conn.execute("SELECT superseded_by FROM memories WHERE id=?", (old,)).fetchone()[0], new)
        finally:
            conn.close()

    def test_search_and_isolation(self):
        f = self.root / "knowledge/corpus/budget.txt"
        f.write_text("Equipment budget approval for the spring workshop.", encoding="utf8")
        result = json.loads(self.docs.ingest_document(str(f), project="studio"))
        self.assertIn("stored", result)
        self.assertIn("skipped", json.loads(self.docs.ingest_document(str(f))))
        self.assertTrue(json.loads(self.docs.search_docs("equipment budget", project="studio"))["results"])
        self.assertIn("error", json.loads(self.docs.ingest_document(str(self.root / "server_codex.py"))))
        with self.assertRaises(ValueError):
            self.core.skill_path("other")
        with self.assertRaises(ValueError):
            self.core.skill_path("smart/../other.md")

    def test_outlook_defaults(self):
        ns = Mock()
        for path, number in [("inbox", 6), ("sent", 5)]:
            self.outlook._resolve_folder(ns, path, "default")
            ns.GetDefaultFolder.assert_called_with(number)
        lower, upper = self.outlook._date_bounds("2026-03-29","2026-03-29","local")
        self.assertEqual(lower.astimezone().hour, 0)
        self.assertEqual(upper.astimezone().day, 30)
        targets = [dict(store_name=s,folder_path=f) for s,f in self.cases.TARGETS.values()]
        with patch.object(self.mail, "search_mail", side_effect=[{"complete":True},RuntimeError("busy")]):
            first = self.mail.search_mail_folders(targets,"2026-03-29","2026-03-29")
            last = self.mail.search_mail_folders(targets,"2026-03-29","2026-03-29",checkpoint=first["next_checkpoint"])
            self.assertFalse(last["complete"])
            self.assertEqual(last["partial_folders"], [1])

    def test_shared_checkpoint(self):
        import sqlite3
        conn = sqlite3.connect(":memory:")
        self.addCleanup(conn.close)
        conn.row_factory = sqlite3.Row
        conn.executescript("""
            CREATE TABLE sessions(id INTEGER PRIMARY KEY,started_at TEXT,ended_at TEXT,summary TEXT);
            CREATE TABLE topic_sweeps(session_id INTEGER);
        """)
        self.cases.ensure(conn)

        def start(sid, name, instant):
            conn.execute("INSERT INTO sessions(id,started_at) VALUES (?,?)", (sid,instant))
            return self.cases.schedule_context(conn, sid, name + " Presweep", instant)

        def close(sid, w, partial=False):
            report = {key:w[key] for key in ("token","start","end")}
            report.update(folders=dict(inbox="complete",sent="complete"),
                          threads="complete", attachments="complete", index="complete")
            if partial:
                report.update(index="partial",resume="retry")
            return self.cases.save_sweep(conn, sid, w["token"], report)

        morning = start(1, "Morning", "2026-03-27T07:30:25+01:00")
        self.assertEqual(morning["date_to"], "2026-03-27T06:30:00+00:00")
        self.assertTrue(close(1, morning)["complete"])
        evening = start(2, "Evening", "2026-03-27T16:00:29+01:00")
        self.assertNotEqual(morning["token"], evening["token"])
        self.assertEqual(evening["date_from"], morning["date_to"])
        with self.assertRaises(ValueError):
            close(2, dict(evening, start=morning["start"]))
        self.assertFalse(close(2, evening, True)["complete"])
        resumed = start(3, "Morning", "2026-03-30T07:30:00+02:00")
        self.assertEqual(resumed["date_from"], morning["date_to"])
        self.assertEqual(resumed["date_to"], "2026-03-30T05:30:00+00:00")
        self.assertTrue(close(3, resumed)["complete"])
        same = start(4, "Evening", "2026-03-30T07:30:44+02:00")
        self.assertTrue(same["up_to_date"])
        later = start(5, "Evening", "2026-03-30T16:00:10+02:00")
        self.assertEqual(later["date_from"], resumed["date_to"])
        self.assertTrue(close(5, later)["complete"])
        following = start(6, "Morning", "2026-03-31T07:30:00+02:00")
        self.assertEqual(following["date_from"], later["date_to"])

    def test_precise_mail_intervals(self):
        lower, upper = "2026-03-30T07:30:00+02:00", "2026-03-30T16:00:00+02:00"
        for sent in (False, True):
            dasl = self.outlook._build_dasl(None, None, None, lower, upper, "interval", sent)
            self.assertIn(">= '2026-03-30 05:30'", dasl)
            self.assertIn("< '2026-03-30 14:00'", dasl)
            self.assertIn(self.outlook.PR_CLIENT_SUBMIT_TIME if sent else self.outlook.DASL_DATERECEIVED, dasl)
        with self.assertRaises(ValueError):
            self.outlook._date_bounds(upper, lower, "interval")
        with self.assertRaises(ValueError):
            self.outlook._date_bounds("2026-03-30T07:30", upper, "interval")
        with patch.object(self.outlook, "search_mail", return_value=dict(results=[], folders=[], complete=True, partial_reasons=[])) as query:
            page = self.mail.search_mail_folders([dict(store_name="default",folder_path="sent")],
                                                 lower, upper, date_timezone="interval")
            self.assertTrue(page["complete"],page)
            self.assertEqual(query.call_args.kwargs["date_from"], lower)
            self.assertEqual(query.call_args.kwargs["date_to"], upper)

    def test_scheduled_briefing_and_close(self):
        briefing = json.loads(self.core.get_briefing("Morning Presweep", task_id="morning-demo"))
        w = briefing["sweep"]["default_window"]
        self.assertEqual(w["mode"],"morning")
        self.assertEqual(w["date_timezone"],"interval")
        report = {key:w[key] for key in ("token","start","end")}
        report.update(folders=dict(inbox="complete",sent="complete"),
                      threads="complete", attachments="complete", index="complete")
        result = json.loads(self.core.log_session(w["token"],session_id=briefing["session_id"],sweep_report=report))
        self.assertTrue(result["sweep_report"]["complete"])
        history = json.loads(self.core.search_sessions(w["token"]))
        self.assertEqual(history["results"][0]["id"],briefing["session_id"])

    def test_sweep(self):
        instant = datetime(2026, 3, 30, 8).astimezone().isoformat()
        conn = self.core.db()
        try:
            for topic, start in [("dnevni presweep","2026-03-29"),("tjedni backfill","2026-03-23")]:
                w = self.cases.schedule_context(conn, 0, topic, instant)
                self.assertEqual((w["date_from"],w["date_to"]), (start,"2026-03-29"))
        finally:
            conn.close()
        briefing = json.loads(self.core.get_briefing("dnevni presweep", task_id="test-daily"))
        sweep = briefing["sweep"]
        w = sweep["default_window"]
        report = {"token":w["token"],"folders":{"inbox":"complete","sent":"partial"},
                  "threads":"partial","attachments":"unknown","index":"partial","resume":"retry sent",
                  "start":datetime.fromisoformat(w["date_from"]).astimezone().isoformat(),
                  "end":datetime.fromisoformat(w["date_to"]+"T23:59:59").astimezone().isoformat()}
        result = json.loads(self.core.log_session(w["token"],session_id=briefing["session_id"],sweep_report=report))
        self.assertFalse(result["sweep_report"]["complete"])


if __name__ == "__main__":
    unittest.main()
