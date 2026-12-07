from __future__ import annotations

from pathlib import Path

import pytest

from nakama_kun.tools.core.run_command import RunCommandTool
from nakama_kun.tools.interfaces import BaseTool, ToolResult
from nakama_kun.tools.registry import ToolRegistry
from nakama_kun.tools.router import ToolRouter, is_mutating_command


class _MockTool(BaseTool):
    def __init__(self, name: str, parameters: dict | None = None) -> None:
        self.name = name
        self.description = f"Mock tool {name}"
        self.parameters = parameters or {"type": "object", "properties": {}, "required": []}

    async def execute(self, **kwargs: object) -> ToolResult:
        return ToolResult(success=True, output="success")


@pytest.mark.parametrize(
    "cmd,expected_violation",
    [
        # Package installation
        ("pip install pytest", "installing packages"),
        ("pip3 install -r requirements.txt", "installing packages"),
        ("pipenv install black", "installing packages"),
        ("poetry add fastapi", "installing packages"),
        ("npm install --save lodash", "installing packages"),
        ("yarn add react", "installing packages"),
        ("pnpm install", "installing packages"),
        ("apt install curl", "installing packages"),
        ("apt-get install -y git", "installing packages"),
        # Git operations (mutating)
        ("git add src/main.py", "git operations"),
        ("git commit -m 'feat: auth'", "git operations"),
        ("git push origin main", "git operations"),
        ("git pull origin dev", "git operations"),
        ("git clone https://github.com/user/repo", "git operations"),
        ("git checkout -b feature", "git operations"),
        ("git reset --hard HEAD", "git operations"),
        ("git revert HEAD", "git operations"),
        ("git merge master", "git operations"),
        ("git rebase master", "git operations"),
        ("git init", "git operations"),
        ("git rm file.py", "git operations"),
        ("git mv file.py src/", "git operations"),
        # mkdir
        ("mkdir -p src/utils", "mkdir"),
        # Source modifications
        ("touch test.txt", "source modifications (touch)"),
        ("rm -rf node_modules", "source modifications (rm)"),
        ("mv old.py new.py", "source modifications (mv)"),
        ("cp a.py b.py", "source modifications (cp)"),
        ("ln -s a b", "source modifications (ln)"),
        ("chmod +x run.sh", "source modifications (chmod)"),
        ("chown root:root file", "source modifications (chown)"),
        ("echo 'text' | tee file.txt", "source modifications (tee)"),
        ("sed -i 's/foo/bar/g' file.py", "source modifications (sed)"),
        # Redirections
        ("echo 'hello' > test.py", "source modifications (redirection)"),
        ("cat info.json >> database.json", "source modifications (redirection)"),
        ("node build.js &> /dev/null", "source modifications (redirection)"),
    ],
)
def test_is_mutating_command_blocked(cmd: str, expected_violation: str) -> None:
    assert is_mutating_command(cmd) == expected_violation


@pytest.mark.parametrize(
    "cmd",
    [
        "echo hello",
        "cat src/main.py",
        "ls -la",
        "git status",
        "git diff",
        "git log -n 5",
        "git show HEAD",
        "git config --get user.name",
        "pytest tests/",
        "python -c 'import sys; print(sys.version)'",
        "command 2> /dev/null",
        "command 2>&1",
        "command >&2",
    ],
)
def test_is_mutating_command_allowed(cmd: str) -> None:
    assert is_mutating_command(cmd) is None


@pytest.mark.anyio
async def test_retrieval_safety_blocks_mutating_tool_names() -> None:
    registry = ToolRegistry()
    write_tool = _MockTool("write_file")
    create_tool = _MockTool("create_file")
    delete_tool = _MockTool("delete_file")
    mkdir_tool = _MockTool("mkdir")
    replace_tool = _MockTool("replace_file_content")
    multi_replace_tool = _MockTool("multi_replace_file_content")
    read_tool = _MockTool("read_file")

    registry.register(write_tool)
    registry.register(create_tool)
    registry.register(delete_tool)
    registry.register(mkdir_tool)
    registry.register(replace_tool)
    registry.register(multi_replace_tool)
    registry.register(read_tool)

    router = ToolRouter(registry)

    # Under "RETRIEVAL", mutating tools are blocked
    for name in ["write_file", "create_file", "delete_file", "mkdir", "replace_file_content", "multi_replace_file_content"]:
        res = await router.dispatch(name, {}, task_type="RETRIEVAL")
        assert not res.success
        assert "prohibited" in res.error

    # Under "RETRIEVAL", non-mutating tool like read_file is allowed
    res_read = await router.dispatch("read_file", {}, task_type="RETRIEVAL")
    assert res_read.success
    assert res_read.output == "success"

    # Under "MODIFICATION", mutating tools are allowed
    res_write_mod = await router.dispatch("write_file", {}, task_type="MODIFICATION")
    assert res_write_mod.success

    # Violations should be recorded for the 6 blocked attempts
    assert len(router.violations) == 6
    assert router.violations[0]["tool"] == "write_file"
    assert "prohibited" in router.violations[0]["reason"]


@pytest.mark.anyio
async def test_retrieval_safety_blocks_mutating_commands() -> None:
    registry = ToolRegistry()
    cmd_tool = _MockTool("run_command", parameters={
        "type": "object",
        "properties": {
            "cmd": {"type": "string"}
        },
        "required": ["cmd"]
    })
    registry.register(cmd_tool)

    router = ToolRouter(registry)

    # Mutating command blocked
    res_blocked = await router.dispatch("run_command", {"cmd": "pip install requests"}, task_type="RETRIEVAL")
    assert not res_blocked.success
    assert "Blocked: installing packages" in res_blocked.error
    assert len(router.violations) == 1
    assert router.violations[0]["arguments"]["cmd"] == "pip install requests"

    # Non-mutating command allowed
    res_allowed = await router.dispatch("run_command", {"cmd": "echo 'ok'"}, task_type="RETRIEVAL")
    assert res_allowed.success
    assert res_allowed.output == "success"
    # Violations count remains 1
    assert len(router.violations) == 1


@pytest.mark.anyio
async def test_retrieval_with_real_command_tool_keeps_both_policies(tmp_path: Path) -> None:
    registry = ToolRegistry()
    registry.register(RunCommandTool(cwd=str(tmp_path)))
    router = ToolRouter(registry)
    (tmp_path / "a.txt").write_text("hello\n")

    # Read-only command is allowed by both the retrieval guard and the policy.
    ok = await router.dispatch("run_command", {"cmd": "cat a.txt"}, task_type="RETRIEVAL")
    assert ok.success and "hello" in (ok.output or "")

    # Not a "mutation" to the retrieval guard, but the command policy refuses it.
    piped = await router.dispatch("run_command", {"cmd": "cat a.txt | sh"}, task_type="RETRIEVAL")
    assert not piped.success and "POLICY_DENIED" in (piped.error or "")

    # Retrieval violations do not echo credentials back.
    leaked = await router.dispatch(
        "run_command",
        {"cmd": "pip install --index-url https://u:s3cr3t-value@host/simple x"},
        task_type="RETRIEVAL",
    )
    assert not leaked.success and "s3cr3t-value" not in (leaked.error or "")


@pytest.mark.anyio
async def test_retrieval_safety_accepts_classifier_task_type() -> None:
    """The classifier emits lowercase ``retrieval``; the write guard must still apply."""
    from nakama_kun.orchestration.task_classifier import TASK_TYPE_RETRIEVAL

    registry = ToolRegistry()
    registry.register(_MockTool("write_file"))
    router = ToolRouter(registry)
    for task_type in (TASK_TYPE_RETRIEVAL, "retrieval"):
        res = await router.dispatch("write_file", {}, task_type=task_type)
        assert not res.success
        assert "prohibited" in (res.error or "")


def _reviewer_state(**overrides: object) -> dict[str, object]:
    state: dict[str, object] = {
        "goal": "What request timeout does settings_prod.py configure?",
        "task_type": "RETRIEVAL",
        "tool_results": [],
        "agent_history": [],
        "required_artifacts": [],
        "created_artifacts": [],
        "goal_satisfied": True,
    }
    state.update(overrides)
    return state


@pytest.mark.anyio
@pytest.mark.parametrize(
    "package_kwargs",
    [{}, {"retrieved_files": ["settings_prod.py"], "summaries": {"settings_prod.py": "Sets TIMEOUT = 90"}}],
)
async def test_retrieval_package_does_not_auto_approve(package_kwargs: dict[str, object]) -> None:
    """An empty (or model-written) retrieval package plus a stale flag is not proof."""
    from unittest.mock import AsyncMock, MagicMock, patch

    from nakama_kun.agents.models import RetrievalPackage
    from nakama_kun.orchestration.nodes import make_reviewer_agent_node

    rejection = {
        "reviewer_feedback": "No evidence for settings_prod.py",
        "reviewer_route": "planner",
        "status": "planning",
        "agent_history": [{"agent": "ReviewerAgent", "handoff": {"approved": False}}],
        "messages": [],
    }
    node = make_reviewer_agent_node(MagicMock())
    state = _reviewer_state(retrieval_package=RetrievalPackage(**package_kwargs))  # type: ignore[arg-type]
    with patch("nakama_kun.agents.reviewer.ReviewerAgent.run", new=AsyncMock(return_value=rejection)) as run:
        res = await node(state)  # type: ignore[arg-type]
    run.assert_awaited_once()
    assert res["status"] != "done"
    assert res["reviewer_feedback"]


@pytest.mark.anyio
async def test_proven_targets_auto_approve() -> None:
    from unittest.mock import MagicMock

    from nakama_kun.orchestration.nodes import make_reviewer_agent_node

    node = make_reviewer_agent_node(MagicMock())
    state = _reviewer_state(
        tool_results=[
            {"tool": "read_file", "arguments": {"path": "settings_prod.py"}, "success": True, "content": "TIMEOUT = 90"}
        ]
    )
    res = await node(state)  # type: ignore[arg-type]
    assert res["status"] == "done"
    assert res["reviewer_feedback"] is None
