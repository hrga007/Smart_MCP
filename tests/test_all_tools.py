"""Exercise every MCP dispatcher in a disposable, offline process."""
import asyncio
import json
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch


class ToolDispatchTests(unittest.TestCase):
    def test_isolated_tools(self):
        src = Path(__file__).resolve().parents[1]
        sys.path.insert(0, str(src))
        import install
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            root = Path(tmp)
            for name in install.FILES:
                (root / name).parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(src / name, root / name)
            shutil.copytree(src / install.SKILL, root / install.SKILL)
            shutil.copyfile(__file__, root / "probe.py")
            subprocess.run([sys.executable, "-X", "utf8", "probe.py", "--isolated"], cwd=root,
                           check=True, timeout=120)


async def probe():
    import server_codex, outlook_client
    base = server_codex.combined
    root = Path(__file__).resolve().parent
    if root.name == "tests" or (root / ".installed").exists() or base.core.DB_PATH.parent.parent != root:
        raise RuntimeError("The test requires its own temporary copy")
    names = {t.name for t in await base.mcp.list_tools()}
    seen = set()

    async def call(tool, *, reject=False, **params):
        seen.add(tool)
        try:
            result = await base.mcp.call_tool(tool, params)
        except Exception as exc:
            if reject and "Invalid request" not in str(exc) and isinstance(exc.__cause__, (ValueError, RuntimeError)):
                return {}
            raise
        if hasattr(result, "isError"):
            assert not result.isError, tool
            return result.structuredContent
        content = result[0] if isinstance(result, tuple) else result
        if not content:
            return {}
        try:
            data = json.loads(content[0].text)
        except json.JSONDecodeError:
            return {}
        error = isinstance(data, dict) and ("error" in data or data.get("ok") is False)
        assert bool(error) == reject, (tool, str(data)[:260])
        return data

    with (patch.object(base.RATE, "check"), patch.object(outlook_client, "_get_worker",
            side_effect=AssertionError("No COM in offline tests"))):
        sid = (await call("get_briefing", topic="studio"))["session_id"]
        await call("rules_for", activity="mail_search")
        await call("loop_stats")
        for text in ["Budget approved.", "Delivery on Monday.", "Meeting at noon."]:
            await call("remember", kind="fact", content=text, project="studio", session_id=sid)
        recall = await call("recall", query="budget", session_id=sid)
        await call("memory_details", memory_id=1)
        await call("knowledge_feedback", memory_ids=[1], event="used", session_id=sid,
                   retrieval_id=recall["retrieval_id"], response_ref="probe")
        await call("reconcile", new_id=2, old_id=1, action="coexist")
        await call("update_memory_review", memory_id=1, reason="source checked",
                   evidence=[dict(source_type="user", source_ref="test")])
        await call("review_memory_evidence")
        await call("review_open_questions")
        await call("suggest_memory_topics", query="budget")
        await call("list_memory_topics")
        await call("topic_history", memory_id=1)
        assigned = await call("set_memory_topic", memory_ids=[1], new_title="Project budget", reason="fixture")
        review = await call("review_memory_topics")
        change = await call("organize_memory_topics", changes=[dict(topic_id=assigned["topic_id"],
                            title="Project funds")], expected_hash=review["state_hash"], reason="rename")
        await call("undo_topic_change", operation_id=change["operation_id"], reason="restore")
        await call("maintain_memory_topics")
        await call("export_project_knowledge", project="studio")
        await call("forget", memory_id=3, reason="test cleanup")
        corpus = root / "knowledge/corpus"
        for i, body in enumerate(["Equipment budget approved for studio.", "Budget review by Friday.", "New delivery window."], 1):
            doc = corpus / f"demo{i}.txt"
            doc.write_text(body, encoding="utf8")
            await call("ingest_document", path=str(doc), family="demo", version=str(i))
        await call("scan_documents")
        await call("list_documents")
        docs = await call("search_docs", query="equipment budget")
        await call("get_doc_section", chunk_id=1)
        await call("document_feedback", document_id=1, search_id=docs["search_id"], response_ref="probe")
        await call("ingestion_queue")
        await call("review_ingestion", attempt_id=2, action="review", reason="version uncertain")
        await call("povezi_dokumente", src="2", dst="1", tip="comments_on")
        await call("veze_dokumenta", oznaka="1")
        await call("diff_doc_versions", family="demo", old_version="1", new_version="2")
        await call("predlozi_pojmove")
        await call("dodaj_pojam", hr="oprema", en="equipment")
        await call("open_evidence", chunk_id=1)
        await call("export_evidence_view", chunk_id=1)
        await call("log_session", session_id=sid, summary="Studio workflow",
                   lessons=["Review all sources first.", "Check for missing dates.", "Inspect amounts."])
        await call("search_sessions", query="Studio")
        await call("list_lessons")
        await call("record_learning_evaluation", lesson_ids=[1], observation="Checks improved",
                   change_ref="test", test_case="fixture", metric="accuracy", before_score=0.4,
                   after_score=0.7, artifact_ref="probe", sample_size=10)
        await call("learning_evaluations")
        await call("resolve_lesson", lesson_id=1, resolution="dismissed", detail="fixture")
        await call("resolve_lessons_bulk", lesson_ids=[2,3], resolution="dismissed", detail="fixture")
        skill = "smart-memory"
        for tool in ["reject_proposal","apply_proposal"]:
            proposal = await call("propose_skill_change", skill_name=skill, changelog="Fixture",
                                  old_str="# Smart memory", new_str="# Test skill")
            await call("review_queue")
            await call(tool, proposal_id=proposal["proposal_id"])
        await call("skill_history", skill_name=skill)
        await call("rollback_skill", skill_name=skill, version=1)
        await call("skill_write_status")
        await call("resolve_skill_recovery", operation_id="absent", expected_hash="none",
                   action="accept_current", reason="fixture", reject=True)

        # Real handlers, synthetic mailbox and rejection paths for external writes.
        page = dict(results=[], folders=[], result_count=0, complete=True, partial_reasons=[], truncated=False)
        with (patch.object(outlook_client, "search_mail", return_value=page),
              patch.object(outlook_client, "list_folders", return_value=[]),
              patch.object(outlook_client, "get_store_stats", return_value=[]),
              patch.object(outlook_client, "read_mail", return_value={"subject":"studio"}),
              patch.object(base.base.threads_mod, "get_thread", return_value={"messages":[]}),
              patch.object(base.base.threads_mod, "get_contact_stats", return_value={})):
            await call("list_folders")
            await call("get_store_stats")
            await call("search_mail", query="studio")
            await call("search_mail_folders", targets=[dict(store_name="default",folder_path="inbox")],
                       date_from="2026-01-01",date_to="2026-01-01")
            await call("read_mail",entry_id="A"*64)
            await call("read_thread",entry_id="A"*64)
            await call("contact_profile",email="sample")
        for name in ["read_attachment","save_attachments"]:
            await call(name,entry_id="",reject=True)
        await call("create_draft",to="invalid",subject="test",body="",reject=True)
        await call("create_draft_reply",entry_id="",body="",reject=True)
        await call("add_draft_attachments",draft_db_id=-1,attachments=[],reject=True)
        await call("draft_outcomes")
        await call("review_draft_outcome",draft_id=-1,change_kind="other",note="fixture",reject=True)
    assert seen == names and len(seen) == 65, names ^ seen
    print("65/65 MCP handlers exercised (offline, including negative tests).")


if __name__ == "__main__":
    if "--isolated" in sys.argv and Path(__file__).name == "probe.py":
        asyncio.run(probe())
    else:
        unittest.main()
