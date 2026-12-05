"""The transport-free UI service: snapshots, runs, compaction, and branching."""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import pytest

from app.agent.catalog import AgentCatalog, UnknownAgent
from app.agent.registry import SessionRegistry
from app.agent.skills import UnknownSkill
from app.bootstrap import Runtime
from app.core.clock import Clock
from app.core.llm import ModelInfo, ModelOption, StreamFn
from app.core.messages import TextContent, Usage, UserMessage
from app.core.tools.read import read_tool
from app.ui.service import UiService
from tests.fakes import (
    FakeLLM,
    FixedClock,
    GatedLLM,
    SequenceIds,
    assistant,
    entries,
    file_store,
    make_config,
    make_registry,
)


def _catalog() -> Any:
    from app.llm.config import LLMConfig

    return LLMConfig(
        model="fake/model",
        models={"fake/model": ModelInfo()},
    )


async def _service(
    tmp_path: Path,
    replies: list[Any],
    *,
    llm: StreamFn | None = None,
    skills_root: Path | None = None,
    models: Any = None,
    context_window: int | None = 100_000,
    keep_recent_tokens: int = 20_000,
    skills: list[str] | None = None,
) -> tuple[UiService, Any, Runtime]:
    clock: Clock = FixedClock()
    ids = SequenceIds()
    store = file_store(tmp_path / "sessions", clock=clock, ids=ids)
    config = make_config(
        agent_id="test",
        name="Test Agent",
        context_window=context_window,
        keep_recent_tokens=keep_recent_tokens,
        skills=skills or [],
    )
    catalog = AgentCatalog([config])
    stream = llm or FakeLLM(replies)
    tools = make_registry([])
    if skills_root is not None:
        tools.register(read_tool)
    registry = SessionRegistry(
        store=store,
        agents=catalog,
        stream_fn=stream,
        tools=tools,
        models=models,
        skills_root=skills_root,
        clock=clock,
        ids=ids,
    )
    runtime = Runtime(
        store=store,
        registry=registry,
        agents=catalog,
        model_options=(
            ModelOption("fake/model", ModelInfo(input=("text", "image"))),
            ModelOption("other/model", ModelInfo()),
        ),
    )
    service = UiService(runtime)
    return service, stream, runtime


def _answer(text: str, *, tokens: int = 8) -> Any:
    return assistant(
        TextContent(text=text),
        usage=Usage(input_tokens=5, output_tokens=3, total_tokens=tokens),
    )


def test_bootstrap_lists_agents_models_and_every_thinking_level(tmp_path: Path) -> None:
    async def scenario() -> None:
        service, _, runtime = await _service(tmp_path, [])
        try:
            data = await service.bootstrap()

            assert data["agents"] == [
                {"id": "test", "name": "Test Agent", "description": ""}
            ]
            assert [model["model"] for model in data["models"]] == [
                "fake/model",
                "other/model",
            ]
            assert data["models"][0]["provider"] == "fake"
            assert data["models"][0]["model_id"] == "model"
            assert data["models"][0]["accepts_images"] is True
            assert data["models"][1]["accepts_images"] is False
            assert data["thinking_levels"][0] == "off"
            assert data["thinking_levels"][-1] == "max"
        finally:
            await service.close()

    asyncio.run(scenario())


def test_creating_a_session_starts_with_an_empty_transcript(tmp_path: Path) -> None:
    async def scenario() -> None:
        service, _, _ = await _service(tmp_path, [])
        try:
            snapshot = await service.create_session("test", str(tmp_path))

            assert snapshot["session"]["agent"] == "test"
            assert snapshot["session"]["cwd"] == str(tmp_path.resolve())
            assert snapshot["session"]["title"] == "新对话"
            assert snapshot["messages"] == []
            assert snapshot["entries"] == []
            assert snapshot["running"] is False
            assert snapshot["leaf_id"] is None
            assert snapshot["compaction"] is None
        finally:
            await service.close()

    asyncio.run(scenario())


def test_saying_a_message_returns_a_snapshot_titled_by_the_question(
    tmp_path: Path,
) -> None:
    async def scenario() -> None:
        service, _, _ = await _service(tmp_path, [_answer("the answer")])
        try:
            await service.create_session("test", str(tmp_path))
            result = await service.say("what is this?")

            assert result["run"]["output"] == "the answer"
            assert result["run"]["stop_reason"] == "completed"
            state = result["state"]
            assert state["session"]["title"] == "what is this?"
            assert [message["kind"] for message in state["messages"]] == [
                "user",
                "assistant",
            ]
            assert state["messages"][0]["text"] == "what is this?"
            assert state["messages"][1]["text"] == "the answer"
            assert state["messages"][1]["html"] == "<p>the answer</p>\n"
            assert state["context"]["tokens"] > 0
            assert state["context"]["window"] == 100_000
            assert state["context"]["reserve_tokens"] == 16384
            assert state["entries"][0]["title"] == "你"
            assert state["entries"][1]["can_branch"] is True
        finally:
            await service.close()

    asyncio.run(scenario())


def test_the_snapshot_reports_the_cache_hit_rate(tmp_path: Path) -> None:
    async def scenario() -> None:
        reply = assistant(
            TextContent(text="answer"),
            usage=Usage(
                input_tokens=86,
                output_tokens=300,
                cache_read_tokens=1920,
                total_tokens=2306,
            ),
        )
        service, _, _ = await _service(tmp_path, [reply])
        try:
            empty = await service.create_session("test", str(tmp_path))
            assert empty["context"]["cache_hit_rate"] is None
            state = (await service.say("hi"))["state"]

            assert state["context"]["cache_hit_rate"] == 1920 / 2006
            assert state["messages"][-1]["cache_hit_rate"] == 1920 / 2006
        finally:
            await service.close()

    asyncio.run(scenario())


def test_session_listing_and_opening_stay_in_the_session_workspace(
    tmp_path: Path,
) -> None:
    async def scenario() -> None:
        service, _, _ = await _service(tmp_path, [_answer("answer")])
        try:
            await service.create_session("test", str(tmp_path))
            await service.say("hello")
            state = await service.state()
            cwd = state["session"]["cwd"]

            listed = await service.list_sessions(cwd, "test")
            assert [record["id"] for record in listed] == [state["session"]["id"]]
            assert listed[0]["title"] == "hello"

            opened = await service.open_session(cwd, state["session"]["id"])
            assert opened["session"]["id"] == state["session"]["id"]
            assert [message["kind"] for message in opened["messages"]] == [
                "user",
                "assistant",
            ]
        finally:
            await service.close()

    asyncio.run(scenario())


def test_projects_group_sessions_under_their_workspace_for_one_agent(
    tmp_path: Path,
) -> None:
    async def scenario() -> None:
        service, _, runtime = await _service(tmp_path, [_answer("one"), _answer("two")])
        alpha = tmp_path / "alpha"
        beta = tmp_path / "beta"
        alpha.mkdir()
        beta.mkdir()
        try:
            first = await service.create_session("test", str(alpha))
            await service.say("first question")
            second = await service.create_session("test", str(beta))
            await service.say("second question")

            other = await runtime.store.create(agent="other", cwd=str(beta))
            await runtime.store.append(
                other.id,
                entries(
                    UserMessage(content=[TextContent(text="elsewhere")]), ids=["o1"]
                ),
            )

            projects = {
                project["path"]: project
                for project in await service.list_projects("test")
            }

            assert set(projects) == {str(alpha.resolve()), str(beta.resolve())}
            assert [
                session["title"]
                for session in projects[str(alpha.resolve())]["sessions"]
            ] == ["first question"]
            assert [
                session["title"]
                for session in projects[str(beta.resolve())]["sessions"]
            ] == ["second question"]
            assert projects[str(alpha.resolve())]["name"] == "alpha"
            assert (
                projects[str(alpha.resolve())]["sessions"][0]["id"]
                == first["session"]["id"]
            )
            assert (
                projects[str(beta.resolve())]["sessions"][0]["id"]
                == second["session"]["id"]
            )
            assert await service.list_projects("retired") == []
        finally:
            await service.close()

    asyncio.run(scenario())


def test_a_session_created_through_a_symlinked_workspace_can_be_reopened(
    tmp_path: Path,
) -> None:
    async def scenario() -> None:
        service, _, _ = await _service(tmp_path, [_answer("answer")])
        real = tmp_path / "real"
        real.mkdir()
        link = tmp_path / "link"
        link.symlink_to(real, target_is_directory=True)
        try:
            state = await service.create_session("test", str(link))
            await service.say("hello")

            projects = await service.list_projects("test")
            assert [project["path"] for project in projects] == [str(link)]

            opened = await service.open_session(str(link), state["session"]["id"])
            assert opened["session"]["id"] == state["session"]["id"]
            assert [message["kind"] for message in opened["messages"]] == [
                "user",
                "assistant",
            ]
        finally:
            await service.close()

    asyncio.run(scenario())


def test_workspace_must_be_an_absolute_existing_directory(tmp_path: Path) -> None:
    async def scenario() -> None:
        service, _, _ = await _service(tmp_path, [])
        try:
            with pytest.raises(ValueError, match="绝对路径"):
                await service.workspace("relative/path")
            with pytest.raises(ValueError, match="不是目录"):
                await service.workspace(str(tmp_path / "missing"))
            with pytest.raises(ValueError, match="绝对路径"):
                await service.list_sessions("relative/path")
        finally:
            await service.close()

    asyncio.run(scenario())


def test_creating_a_session_for_an_unknown_agent_is_an_error(tmp_path: Path) -> None:
    async def scenario() -> None:
        service, _, _ = await _service(tmp_path, [])
        try:
            with pytest.raises(UnknownAgent, match="unknown agent"):
                await service.create_session("missing", str(tmp_path))
        finally:
            await service.close()

    asyncio.run(scenario())


def test_state_without_a_session_is_an_error(tmp_path: Path) -> None:
    async def scenario() -> None:
        service, _, _ = await _service(tmp_path, [])
        try:
            with pytest.raises(ValueError, match="还没有打开会话"):
                await service.state()
        finally:
            await service.close()

    asyncio.run(scenario())


def test_events_are_drained_once_and_carry_the_session_id(tmp_path: Path) -> None:
    async def scenario() -> None:
        service, _, _ = await _service(tmp_path, [_answer("answer")])
        try:
            state = await service.create_session("test", str(tmp_path))
            await service.say("hello")
            session_id = state["session"]["id"]

            events = service.drain_events()
            assert [event["type"] for event in events] == [
                "agent_start",
                "message_start",
                "message_end",
                "turn_start",
                "message_start",
                "message_end",
                "turn_end",
                "agent_end",
            ]
            assert all(event["session_id"] == session_id for event in events)
            assert service.drain_events() == []
        finally:
            await service.close()

    asyncio.run(scenario())


def test_setting_the_model_and_thinking_level_updates_the_next_snapshot(
    tmp_path: Path,
) -> None:
    async def scenario() -> None:
        service, _, _ = await _service(tmp_path, [])
        try:
            await service.create_session("test", str(tmp_path))
            after_model = await service.set_model("other/model")
            assert after_model["model"] == "other/model"
            assert after_model["messages"][-1]["kind"] == "notice"
            assert "other/model" in after_model["messages"][-1]["text"]

            after_level = await service.set_thinking_level("high")
            assert after_level["thinking_level"] == "high"
            assert after_level["messages"][-1]["kind"] == "notice"
            assert "high" in after_level["messages"][-1]["text"]

            with pytest.raises(ValueError, match="unknown thinking level"):
                await service.set_thinking_level("impossible")
        finally:
            await service.close()

    asyncio.run(scenario())


def test_steering_and_follow_up_return_ids_the_page_can_poll(
    tmp_path: Path,
) -> None:
    async def scenario() -> None:
        started = asyncio.Event()
        release = asyncio.Event()
        llm = GatedLLM(
            [_answer("done"), _answer("after steering"), _answer("after follow-up")],
            started,
            release,
        )
        service, _, _ = await _service(tmp_path, [], llm=llm)
        try:
            await service.create_session("test", str(tmp_path))
            task = asyncio.create_task(service.say("hello"))
            await started.wait()

            steering = await service.steer("look at the side")
            follow = await service.follow_up("and then this")
            assert steering["id"] != follow["id"]

            state = await service.input_state(steering["id"])
            assert state["kind"] == "steering"
            assert state["status"] in {"queued", "placed"}

            release.set()
            await task
        finally:
            await service.close()

    asyncio.run(scenario())


def test_branch_preview_at_the_head_has_nothing_to_summarize(tmp_path: Path) -> None:
    async def scenario() -> None:
        service, _, _ = await _service(tmp_path, [_answer("first")])
        try:
            state = await service.create_session("test", str(tmp_path))
            await service.say("hello")
            state = await service.state()
            assistant_id = state["entries"][-1]["id"]

            preview = await service.branch_preview(assistant_id)
            assert preview["branchable"] is True
            assert preview["at_head"] is True
            assert preview["can_summarize"] is False
            assert preview["entries"] == []
        finally:
            await service.close()

    asyncio.run(scenario())


def test_switching_a_branch_does_not_ask_the_model(tmp_path: Path) -> None:
    async def scenario() -> None:
        service, llm, _ = await _service(tmp_path, [_answer("first answer")])
        try:
            await service.create_session("test", str(tmp_path))
            await service.say("first question")
            state = await service.state()
            assistant_id = state["entries"][-1]["id"]

            result = await service.switch_branch(assistant_id)
            assert result["summary_entry_id"] is None
            assert len(llm.requests) == 1

            switched = await service.state()
            assert switched["leaf_id"] == assistant_id
            assert [message["kind"] for message in switched["messages"]] == [
                "user",
                "assistant",
            ]
        finally:
            await service.close()

    asyncio.run(scenario())


def test_switching_from_an_older_answer_can_include_a_summary(
    tmp_path: Path,
) -> None:
    async def scenario() -> None:
        service, _, _ = await _service(
            tmp_path,
            [
                _answer("first answer"),
                _answer("second answer"),
                _answer("the old branch, summarized"),
            ],
        )
        try:
            await service.create_session("test", str(tmp_path))
            await service.say("first question")
            state = await service.state()
            first_assistant = state["entries"][-1]["id"]
            await service.say("second question")

            preview = await service.branch_preview(first_assistant)
            assert preview["at_head"] is False
            assert preview["can_summarize"] is True
            assert preview["count"] > 0

            result = await service.switch_branch(first_assistant, summarize=True)
            assert result["summary_entry_id"] is not None

            switched = await service.state()
            kinds = [message["kind"] for message in switched["messages"]]
            assert kinds == ["user", "assistant", "branch_summary"]
            assert "the old branch, summarized" in switched["messages"][2]["summary"]
        finally:
            await service.close()

    asyncio.run(scenario())


def test_compaction_preview_and_manual_compaction_are_exposed_to_the_window(
    tmp_path: Path,
) -> None:
    async def scenario() -> None:
        service, _, _ = await _service(
            tmp_path,
            [
                _answer("one"),
                _answer("two"),
                _answer("three", tokens=40),
                _answer("the summary", tokens=12),
            ],
            keep_recent_tokens=1,
            context_window=1_000_000,
        )
        try:
            await service.create_session("test", str(tmp_path))
            await service.say("first")
            await service.say("second")
            await service.say("third")

            preview = await service.compaction_preview()
            assert preview is not None
            assert preview["messages"] > 0
            assert preview["keep_recent_tokens"] == 1

            result = await service.compact("keep the names")
            assert result["result"]["tokens_before"] > 0
            assert result["result"]["tokens_after"] < result["result"]["tokens_before"]
            assert any(
                message["kind"] == "compaction"
                for message in result["state"]["messages"]
            )
            kinds = [event["type"] for event in service.drain_events()]
            assert "compaction_start" in kinds
            assert "compaction_end" in kinds
        finally:
            await service.close()

    asyncio.run(scenario())


def test_compaction_preview_is_none_when_there_is_not_enough_history(
    tmp_path: Path,
) -> None:
    async def scenario() -> None:
        service, _, _ = await _service(tmp_path, [])
        try:
            await service.create_session("test", str(tmp_path))
            assert await service.compaction_preview() is None
        finally:
            await service.close()

    asyncio.run(scenario())


def test_skills_are_listed_and_a_selected_skill_is_stripped_from_the_bubble(
    tmp_path: Path,
) -> None:
    async def scenario() -> None:
        skills_root = tmp_path / "skills"
        skill_dir = skills_root / "explore"
        skill_dir.mkdir(parents=True)
        (skill_dir / "SKILL.md").write_text(
            "---\nname: explore-code\ndescription: Look around\n---\n"
            "Read before answering.\n",
            encoding="utf-8",
        )
        service, llm, _ = await _service(
            tmp_path,
            [_answer("done")],
            skills_root=skills_root,
            skills=["explore"],
        )
        try:
            await service.create_session("test", str(tmp_path))
            state = await service.state()
            assert state["skills"] == [
                {
                    "name": "explore-code",
                    "description": "Look around",
                    "model_invocable": True,
                    "path": str(skill_dir / "SKILL.md"),
                }
            ]

            await service.say("where is it?", skill="explore-code")
            state = await service.state()
            assert state["messages"][0]["skill"] == "explore-code"
            assert state["messages"][0]["text"] == "where is it?"
            assert "explore-code" in str(llm.requests[0]["messages"][-1].content)
        finally:
            await service.close()

    asyncio.run(scenario())


def test_unknown_skill_is_an_error_before_a_run_starts(tmp_path: Path) -> None:
    async def scenario() -> None:
        service, llm, _ = await _service(tmp_path, [])
        try:
            await service.create_session("test", str(tmp_path))
            with pytest.raises(UnknownSkill, match="unknown skill"):
                await service.say("hello", skill="missing")
            assert llm.requests == []
        finally:
            await service.close()

    asyncio.run(scenario())


def test_bootstrap_exposes_provider_status_and_key_store_errors(
    tmp_path: Path,
) -> None:
    async def scenario() -> None:
        service, _, runtime = await _service(tmp_path, [])
        runtime.key_store_error = "文件损坏"
        try:
            data = await service.bootstrap()

            assert data["providers"] == []
            assert data["key_store_error"] == "文件损坏"
            assert data["models"][0]["available"] is True
        finally:
            await service.close()

    asyncio.run(scenario())


def test_a_model_without_a_key_cannot_start_a_run(tmp_path: Path) -> None:
    async def scenario() -> None:
        service, stream, runtime = await _service(tmp_path, [_answer("should not run")])
        runtime.model_options = (
            ModelOption("fake-model", ModelInfo(), available=False),
        )
        try:
            await service.create_session("test", str(tmp_path))

            with pytest.raises(ValueError, match="API Key"):
                await service.say("hello")

            assert stream.requests == []
        finally:
            await service.close()

    asyncio.run(scenario())


def test_a_model_without_a_key_cannot_be_selected(tmp_path: Path) -> None:
    async def scenario() -> None:
        service, _, runtime = await _service(
            tmp_path,
            [],
            models=_catalog(),
        )
        runtime.model_options = (
            ModelOption("fake/model", ModelInfo(), available=False),
        )
        try:
            await service.create_session("test", str(tmp_path))

            with pytest.raises(ValueError, match="API Key"):
                await service.set_model("fake/model")
        finally:
            await service.close()

    asyncio.run(scenario())
