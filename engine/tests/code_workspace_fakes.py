"""A workspace scope for code-tool tests that counts how often a call asked for the agent's files."""

from pathlib import Path

from app.services.agent_tool_exec.workspace import TempWorkspaceRunner


class CountingWorkspace:
    """A ``WorkspaceScope`` over one directory that already exists; ``opened`` counts the copies a real one makes."""

    def __init__(self, root: Path) -> None:
        self.root: Path = root
        self.opened: int = 0

    async def __call__(self, run: TempWorkspaceRunner) -> str:
        self.opened += 1
        return await run(self.root)
