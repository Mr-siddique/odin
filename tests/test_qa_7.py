"""QA-7: defects found by the QA engineer in chunk 7 (the developer <-> QA loop, ADR-0018).

Each test failed against the code as first built (strict xfail) and passes since the chunk-7 fix
round. F2 (fuzzy matching of a dispute across ids) is not fixed by decision: accepted residual in
ADR-0018.
Fakes only (the chunk-7 test rig of ``tests/test_qa_loop.py``).
"""

import json
from collections.abc import AsyncIterator
from pathlib import Path

import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

import tests.test_developer as dev
from odin.agents.claude_code import PROMPT_FILE
from odin.config import Settings
from odin.domain.qa import (
    DISPUTED_WITHOUT_NEW_EVIDENCE,
    CheckRun,
    InvalidAgentFile,
    QAReport,
    judge,
    parse_report,
    parse_responses,
)
from odin.domain.states import TaskState
from tests.test_qa_loop import (
    HEAD,
    LoopScript,
    _qa,
    _rig,
    _seed_open_finding,
    _seed_qa,
    finding,
    raw,
    report,
)


@pytest.fixture
async def sm(tmp_path: Path) -> AsyncIterator[async_sessionmaker[AsyncSession]]:
    async for maker in dev.sm.__wrapped__(tmp_path):  # type: ignore[attr-defined]
        yield maker


async def _back_to_qa(sm: async_sessionmaker[AsyncSession], task_id: int) -> None:
    """What the fix round does to the task between two QA rounds (only the state matters here)."""
    async with sm() as s:
        task = await dev._load(s, task_id)
        task.state = TaskState.QA_IN_PROGRESS
        await s.commit()


# --- F1: the dispute rule is bypassed by one round of reporting the finding as non-blocking ---------


async def test_qa7_f1_dispute_survives_a_non_blocking_round(
    sm: async_sessionmaker[AsyncSession], settings: Settings
) -> None:
    task_id = await _seed_qa(sm)
    await _seed_open_finding(sm, task_id, disputed=True)  # round 1: f1 blocking, developer disputed it
    # Round 2: QA mentions f1 only as a suggestion (non-blocking) and blocks on something else.
    round2 = report(decision="changes_requested", findings=[finding("f1", "non_blocking"), finding("f2")])
    await _qa(sm, task_id, _rig(LoopScript(report=raw(round2))), settings)
    assert (await dev._state(sm, task_id)).state is TaskState.FIXING
    await _back_to_qa(sm, task_id)
    # Round 3: f1 is re-raised as blocking with the very evidence the developer disputed, no new evidence.
    round3 = report(decision="changes_requested", findings=[finding("f1")])
    await _qa(sm, task_id, _rig(LoopScript(report=raw(round3))), settings)
    # Decision 24: a disputed finding may be re-raised only with new evidence -> dropped, dispute stands.
    (event,) = await dev._events(sm, task_id, "qa.approved")
    assert event.payload["rejected"] == [{"id": "f1", "reason": DISPUTED_WITHOUT_NEW_EVIDENCE}]


# --- F3: QA never sees disputes that stood --------------------------------------------------------


async def test_qa7_f3_later_qa_rounds_see_disputes_that_stood(
    sm: async_sessionmaker[AsyncSession], settings: Settings
) -> None:
    task_id = await _seed_qa(sm)
    await _seed_open_finding(sm, task_id, disputed=True)
    # Round 2: QA re-raises f1 without new evidence (dropped, the dispute stands) and blocks on f2.
    round2 = report(decision="changes_requested", findings=[finding("f1"), finding("f2", summary="f2 other")])
    await _qa(sm, task_id, _rig(LoopScript(report=raw(round2))), settings)
    assert (await dev._state(sm, task_id)).state is TaskState.FIXING
    await _back_to_qa(sm, task_id)
    rig = _rig(LoopScript(report=raw(report())))
    await _qa(sm, task_id, rig, settings)
    prompt = rig.ws.files[PROMPT_FILE].decode()
    assert '"f2"' in prompt  # the open finding is there
    assert "Empty carts are rejected earlier" in prompt  # the developer's standing dispute of f1


# --- F4: "safe" validation reasons echo agent-controlled text --------------------------------------


@pytest.mark.parametrize("which", ["report", "responses"])
def test_qa7_f4_invalid_file_reason_carries_no_agent_text(which: str) -> None:
    key = "\x1b[2J‮ghp_" + "A" * 36
    try:
        if which == "report":
            parse_report(json.dumps(report() | {key: 1}).encode(), max_bytes=100_000, tested_sha=HEAD)
        else:
            parse_responses(json.dumps({"responses": [], key: 1}).encode(), max_bytes=100_000, open_ids=[])
    except InvalidAgentFile as exc:
        reason = exc.reason
    else:  # pragma: no cover
        pytest.fail("not refused")
    assert "\x1b" not in reason and "‮" not in reason and "ghp_" not in reason
    assert "<other>" in reason  # the agent-chosen key, in Odin's words


# --- F5: two configured checks can get the same finding id ------------------------------------------


def test_qa7_f5_failing_checks_get_distinct_finding_ids() -> None:
    names = [
        "integration-tests-for-the-payment-service-and-cart-x",
        "integration-tests-for-the-payment-service-and-cart-y",
    ]
    runs = [CheckRun(n, f"make {n}", 1, False, "FAILED") for n in names]
    verdict = judge(QAReport.model_validate(report()), runs, {})
    ids = [f.id for f in verdict.blocking]
    assert len(ids) == 2 and len(set(ids)) == 2
