/** The generated transport contract stays pinned to the released server image. */
export interface TaskBlocker {
  reason: string;
  /** Roster role blocking progress. */
  by: string;
}

interface TaskSpec {
  id: string;
  title: string;
  depends_on?: string[];
  parallel_group?: string | null;
}

export interface BoardTask extends TaskSpec {
  version: number;
  status: 'todo' | 'in_progress' | 'blocked' | 'done';
  owner: string | null;
  role: string | null;
  blocked: TaskBlocker | null;
  commit: string | null;
}

export interface TaskBoard {
  root_id: string;
  tasks: BoardTask[];
}

type VersionedChange = Pick<BoardTask, 'id' | 'version'>;

export type BoardChange =
  | ({ op: 'create' } & TaskSpec)
  | (VersionedChange &
      (
        | { op: 'claim'; role: string }
        | { op: 'block'; blocked: TaskBlocker }
        | { op: 'resume' }
        | { op: 'release' }
        | { op: 'complete'; commit: string }
      ));

export interface BoardChangeResult {
  applied: boolean;
  /** On conflict this is the current task, including the winning owner. */
  task: BoardTask;
  conflict:
    | 'already_exists'
    | 'stale'
    | 'not_claimable'
    | 'dependencies'
    | 'not_owner'
    | 'invalid_status'
    | null;
}
