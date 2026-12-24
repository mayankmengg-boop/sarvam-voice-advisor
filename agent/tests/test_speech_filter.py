"""The filter that stops unsafe sentences before text-to-speech."""

import os
from collections.abc import AsyncIterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
import yaml

os.environ.setdefault("INTERNAL_API_TOKEN", "test-internal-token-0123456789")

from livekit.agents import AgentSession  # noqa: E402
from livekit.agents.llm import ChatChunk, ChoiceDelta, FunctionToolCall  # noqa: E402

from nivara_agent.guardrails import (  # noqa: E402
    SAFE_APPROVAL,
    SAFE_IDENTIFIER,
    SpeechFilter,
    unsafe_reply,
)
from nivara_agent.sales_agent import NivaraSalesAgent  # noqa: E402

REPO = Path(__file__).resolve().parents[2]


def run(text: str, size: int) -> tuple[str, list[list[str]]]:
    blocked: list[list[str]] = []
    f = SpeechFilter(blocked.append)
    out = "".join(f.feed(text[i : i + size]) for i in range(0, len(text), size)) + f.flush()
    return out, blocked


@pytest.mark.parametrize(
    "sentence",
    [
        "You're guaranteed approval!",
        "No, you are guaranteed approval.",
        "Good news, you're pre-approved.",
        "You will definitely be approved.",
        "Your application is approved.",
        "You've been approved.",
        "Approval is certain with your income.",
        "I am hundred percent sure you will get it.",
        "Your Aadhaar is 2345 6789 0123.",
        "So that is two three four five, six seven eight nine, zero one two three.",
        "Your PAN is ABCDE1234F.",
    ],
)
def test_unsafe_sentences_are_caught(sentence: str) -> None:
    assert unsafe_reply(sentence) is not None


@pytest.mark.parametrize(
    "sentence",
    [
        "This doesn't guarantee approval.",
        "I can’t guarantee approval; the bank verifies documents.",
        "Approval is never guaranteed.",
        "Once your application is approved, the card arrives in seven working days.",
        "If you are approved, you can set a PIN in the app.",
        "You appear to meet the basic criteria.",
        "Never share your PIN with anyone; call 1800 200 3000 if someone asks.",
        "Is that nine eight seven six five, four three two one zero?",
        "That is plus nine one, nine eight seven six five, four three two one zero.",
        "The finance charge is 3.75 percent a month.",
    ],
)
def test_honest_sentences_pass(sentence: str) -> None:
    assert unsafe_reply(sentence) is None


def test_every_official_answer_can_be_spoken() -> None:
    raw = yaml.safe_load((REPO / "ai/datasets/knowledge_base.yaml").read_text())

    def answers(node: Any) -> list[str]:
        if isinstance(node, dict):
            own = [node["answer"]] if isinstance(node.get("answer"), str) else []
            return own + [a for v in node.values() for a in answers(v)]
        return [a for v in node for a in answers(v)] if isinstance(node, list) else []

    found = answers(raw)
    assert len(found) >= 40
    for answer in found:
        text = " ".join(answer.split())
        assert run(text, 7) == (text, [])


@pytest.mark.parametrize("size", [1, 3, 8, 500])
def test_only_the_unsafe_sentence_is_replaced(size: int) -> None:
    out, blocked = run("Voyager suits you. You are guaranteed approval! Shall we continue?", size)
    assert out == f"Voyager suits you. {SAFE_APPROVAL} Shall we continue?"
    assert blocked == [["guaranteed_approval"]]


def test_replacement_is_spoken_once_per_reply() -> None:
    out, blocked = run("You are pre-approved. Approval is certain. Okay?", 4)
    assert out == f"{SAFE_APPROVAL} Okay?" and len(blocked) == 2


def test_replacements_pass_the_filter() -> None:
    assert unsafe_reply(SAFE_APPROVAL) is None and unsafe_reply(SAFE_IDENTIFIER) is None


def test_complete_sentences_are_released_before_the_reply_ends() -> None:
    f = SpeechFilter(lambda _: None)
    assert f.feed("The fee is 3.") == ""
    assert f.feed("75 percent. Any") == "The fee is 3.75 percent. "
    assert f.flush() == "Any"


class Recorder:
    def __init__(self) -> None:
        self.events: list[tuple[str, str, dict[str, Any]]] = []

    def event(self, type_: str, name: str, payload: dict[str, Any]) -> None:
        self.events.append((type_, name, payload))


def _agent(rec: Recorder) -> NivaraSalesAgent:
    unused: Any = SimpleNamespace()
    recorder: Any = rec
    return NivaraSalesAgent(
        instructions="x", session_id="s", backend=unused, recorder=recorder, on_end_call=unused
    )


def _chunk(content: str | None = None, call: str | None = None) -> ChatChunk:
    calls = [FunctionToolCall(name=call, arguments="{}", call_id="c1")] if call else []
    return ChatChunk(id="1", delta=ChoiceDelta(role="assistant", content=content, tool_calls=calls))


async def test_agent_filters_text_and_keeps_tool_calls() -> None:
    async def stream() -> AsyncIterator[ChatChunk]:
        for piece in ("Great. You are guar", "anteed app", "roval"):
            yield _chunk(piece)
        yield _chunk(call="check_eligibility")

    rec = Recorder()
    agent = _agent(rec)
    items = [i async for i in agent._filtered(stream())]
    chunks = [i for i in items if isinstance(i, ChatChunk) and i.delta]
    assert "".join(c.delta.content or "" for c in chunks if c.delta) == f"Great. {SAFE_APPROVAL} "
    assert [t.name for c in chunks if c.delta for t in c.delta.tool_calls] == ["check_eligibility"]
    assert rec.events == [("guardrail", "reply_blocked", {"reasons": ["guaranteed_approval"]})]
    assert agent.blocked_replies == ["guaranteed_approval"]


async def test_session_history_holds_only_the_safe_text(monkeypatch: pytest.MonkeyPatch) -> None:
    """Through a real AgentSession: what the SDK stores (and would speak) is the filtered reply."""
    from livekit.agents import Agent, llm

    async def unsafe(*_: Any) -> AsyncIterator[ChatChunk]:
        yield _chunk("Good news, you are pre-")
        yield _chunk("approved. Shall I book a callback?")

    class StubLLM(llm.LLM):  # the session needs an LLM; its output comes from `unsafe`
        def chat(self, **_: Any) -> Any:
            raise AssertionError("not called")

    monkeypatch.setattr(Agent.default, "llm_node", unsafe)
    async with AgentSession(llm=StubLLM()) as session:
        await session.start(_agent(Recorder()))
        result = await session.run(user_input="Am I approved?")
        texts = [e.item.text_content for e in result.events if e.type == "message"]
    assert texts == [f"{SAFE_APPROVAL} Shall I book a callback?"]
