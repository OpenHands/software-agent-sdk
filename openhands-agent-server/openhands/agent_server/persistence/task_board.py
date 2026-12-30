"""A board lives and dies with its root's conversation directory."""

from pathlib import Path
from uuid import UUID

from openhands.agent_server.persistence.store import _atomic_write_json, _file_lock
from openhands.sdk.conversation.task_board import (
    BlockTask,
    BoardChange,
    BoardChangeResult,
    BoardTask,
    ClaimTask,
    CompleteTask,
    CreateTask,
    ReleaseTask,
    ResumeTask,
    TaskBoard,
)
from openhands.sdk.errors import Invalid, NotFound


def _change(board: TaskBoard, member: UUID, change: BoardChange) -> BoardChangeResult:
    tasks = {task.id: task for task in board.tasks}
    current = tasks.get(change.id)

    if isinstance(change, CreateTask):
        if current is not None:
            return BoardChangeResult(
                applied=False, task=current, conflict="already_exists"
            )
        # Edges can only point at earlier tasks. IDs and edges are immutable.
        dependencies = set(change.depends_on)
        if len(dependencies) != len(change.depends_on) or dependencies - tasks.keys():
            raise Invalid("Dependencies must be distinct existing task IDs")
        updated = BoardTask(
            id=change.id,
            title=change.title,
            depends_on=change.depends_on,
            parallel_group=change.parallel_group,
            version=1,
            status="todo",
            owner=None,
            role=None,
            blocked=None,
            commit=None,
        )
    else:
        if current is None:
            raise NotFound("Task not found")
        if change.version != current.version:
            return BoardChangeResult(applied=False, task=current, conflict="stale")
        if isinstance(change, ClaimTask):
            if current.status != "todo":
                return BoardChangeResult(
                    applied=False, task=current, conflict="not_claimable"
                )
            if any(tasks[dep].status != "done" for dep in current.depends_on):
                return BoardChangeResult(
                    applied=False, task=current, conflict="dependencies"
                )
            updated = current.model_copy(
                update={"owner": member, "role": change.role, "status": "in_progress"}
            )
        elif current.owner != member and not (
            isinstance(change, ReleaseTask) and member == board.root_id
        ):
            return BoardChangeResult(applied=False, task=current, conflict="not_owner")
        elif isinstance(change, ReleaseTask) and current.status in (
            "blocked",
            "in_progress",
        ):
            # The lead can recover work left by a deleted team member.
            updated = current.model_copy(
                update={"owner": None, "role": None, "blocked": None, "status": "todo"}
            )
        elif isinstance(change, BlockTask) and current.status == "in_progress":
            updated = current.model_copy(
                update={"status": "blocked", "blocked": change.blocked}
            )
        elif isinstance(change, ResumeTask) and current.status == "blocked":
            updated = current.model_copy(
                update={"status": "in_progress", "blocked": None}
            )
        elif isinstance(change, CompleteTask) and current.status == "in_progress":
            updated = current.model_copy(
                update={"status": "done", "commit": change.commit}
            )
        else:
            return BoardChangeResult(
                applied=False, task=current, conflict="invalid_status"
            )
        updated.version += 1

    tasks[updated.id] = updated
    board.tasks = list(tasks.values())
    return BoardChangeResult(applied=True, task=updated, conflict=None)


class TaskBoardStore:
    """Synchronous file transactions, called off the server's event loop."""

    def __init__(self, conversations_dir: Path, root_id: UUID):
        self.root_id = root_id
        self.directory = conversations_dir / root_id.hex
        self.path = self.directory / "task_board.json"

    def _read(self) -> TaskBoard:
        try:
            data = self.path.read_bytes()
        except FileNotFoundError:
            return TaskBoard(root_id=self.root_id, tasks=[])
        board = TaskBoard.model_validate_json(data)
        if board.root_id != self.root_id:
            raise ValueError("Task board belongs to a different conversation")
        return board

    def _check_root(self) -> None:
        if self.directory.is_symlink() or not (self.directory / "meta.json").is_file():
            raise NotFound("Task board root not found")

    def read(self) -> TaskBoard:
        self._check_root()
        with _file_lock(self.directory / "task_board.lock"):
            self._check_root()
            return self._read()

    def apply(self, member: UUID, change: BoardChange) -> BoardChangeResult:
        self._check_root()
        # Serialize the whole read / compare / persist cycle, including across
        # workers. Never publish a winning claim before its atomic replacement.
        with _file_lock(self.directory / "task_board.lock"):
            self._check_root()
            board = self._read()
            result = _change(board, member, change)
            if result.applied:
                _atomic_write_json(self.path, board.model_dump(mode="json"))
            return result
