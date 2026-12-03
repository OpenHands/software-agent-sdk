# Preview services

Long-running servers a conversation declares for Agent Canvas Apps to preview
(an HTML5 game, a web app, a dev server). The agent writes
`<working_dir>/.openhands/services.json`, for example
`{"services": [{"name": "game", "command": "python3 -m http.server $PORT"}]}`
(at most 4 services, names are unique lowercase slugs). The server runs each
command with a shell in the working directory, in its own process group, with
its port in `$PORT`: the `WORKER_1`, `WORKER_2`, ... ports in order when those
environment variables are set (every Cloud sandbox), otherwise a free port in
12000-12999 that no other conversation gets. Output goes to
`.openhands/services/<name>.log`, whose first line states the port, next to a
`.gitignore` of `*`. A service that exits is restarted with backoff (1 s
doubling to 30 s) and marked `failed` after five quick exits. Services are
reconciled with the file every 2 s while the conversation's agent runs, once
more when a run ends, and on `POST .../services/start`; nothing starts when
the server boots. Deleting the conversation stops its services, and so does
server shutdown. `GET .../services` reports them without side effects.

Source: `openhands-agent-server/openhands/agent_server/preview_services.py`, `openhands-agent-server/openhands/agent_server/preview_services_router.py`, `openhands-agent-server/openhands/agent_server/event_service.py`, `openhands-agent-server/openhands/agent_server/conversation_service.py`, `openhands-agent-server/openhands/agent_server/skills_service.py`

Routes: `GET /api/conversations/{conversation_id}/services`,
`POST /api/conversations/{conversation_id}/services/start`

## Sub-features

- `F41.declared-stopped`: before anything started them, `GET .../services` lists the declared services as `stopped` with `port: null`, and calling it starts nothing (no log directory appears).
- `F41.start-serves`: `POST .../services/start` starts each service; it reaches `running` once its port accepts connections, serves on that port, and its log's first line names the port; the log directory holds a `.gitignore` of `*`.
- `F41.invalid-file`: an invalid `services.json` (bad JSON, unknown field, bad name, duplicate names, more than 4 services) starts nothing and answers `services: []` with an `error` naming the problem.
- `F41.crash-gives-up`: a command that keeps exiting is restarted with backoff and ends `failed` with `last_exit_code` and an error, its log showing each restart.
- `F41.unknown-conversation`: both routes answer 404 for an unknown conversation.
- `F41.delete-stops`: deleting the conversation stops its services: the port no longer answers.

## How to get to it (agent POV)

- File: the agent writes `.openhands/services.json` in the conversation's
  working directory; the work hosts skill (`skills_service.py`) tells it to
  do this instead of `nohup ... &`.
- REST: `GET /api/conversations/{conversation_id}/services` answers
  `{"services": [{"name", "command", "port", "worker", "status", "restarts",
  "last_exit_code", "error"}], "error"}`; `status` is one of `starting`,
  `running`, `restarting`, `failed`, `stopped`, and `worker` names the
  `WORKER_<n>` variable the port came from (null for a local port).
- REST: `POST /api/conversations/{conversation_id}/services/start` reconciles
  now (starts new, changed and failed services, stops removed ones) and
  answers the same shape. Agent Canvas calls it when an App opens on a
  conversation, for example after a Cloud sandbox resumes.
- Configuration: the `WORKER_<n>` environment variables of the server process.

## Driving it with control-agent-server

Preconditions:

- A baseline run is live and exported, and `doctor` is ok; `python3` and
  `curl` are on `PATH`. The block below builds the run-owned workspace `$F/ws`
  with an `index.html` and a `services.json` declaring one web server, and
  `CID`, a conversation on it that never runs.
  ```sh
  F="$AGENT_SERVER_VERIFY_RUN/fixtures/qa-f41"
  mkdir -p "$F/ws/.openhands" "$F/bad/.openhands" "$F/crash/.openhands"
  printf 'qa-f41-preview\n' > "$F/ws/index.html"
  printf '{"services": [{"name": "web", "command": "python3 -m http.server $PORT --bind 127.0.0.1"}]}\n' \
    > "$F/ws/.openhands/services.json"
  CID=$(control-agent-server conversation start --no-run --tools none --no-autotitle --workspace "$F/ws" --print-id)
  ```

- **Declared but not started (`F41.declared-stopped`).**
  ```sh
  control-agent-server api GET "/api/conversations/$CID/services" --expect 200 \
    --check services.0.name eq web --check services.0.status eq stopped --check services.0.port eq null \
    --check error eq null --save F41.declared-stopped/get
  test ! -e "$F/ws/.openhands/services"
  ```
  The service is listed, nothing runs, and no log directory was created.
- **Start and serve (`F41.start-serves`).**
  ```sh
  control-agent-server api POST "/api/conversations/$CID/services/start" --expect 200 \
    --check services.0.name eq web --save F41.start-serves/start
  control-agent-server api GET "/api/conversations/$CID/services" --until-ok 30 \
    --check services.0.status eq running --save F41.start-serves/running
  PORT=$(control-agent-server api GET "/api/conversations/$CID/services" --field services.0.port)
  curl -fsS "http://127.0.0.1:$PORT/index.html" | grep -q qa-f41-preview
  head -n 1 "$F/ws/.openhands/services/web.log" | grep -q "on port $PORT"
  test "$(cat "$F/ws/.openhands/services/.gitignore")" = '*'
  ```
  The page is served on the reported port, and the log names it.
- **Invalid file (`F41.invalid-file`).**
  ```sh
  printf '{"services": [{"name": "Bad Name", "command": "true"}]}\n' > "$F/bad/.openhands/services.json"
  BAD=$(control-agent-server conversation start --no-run --tools none --no-autotitle --workspace "$F/bad" --print-id)
  control-agent-server api POST "/api/conversations/$BAD/services/start" --expect 200 \
    --check services len-eq 0 --check error contains 'services.0.name' --save F41.invalid-file/start
  ```
  Nothing starts, and the error points at the bad field.
- **A crashing service gives up (`F41.crash-gives-up`).**
  ```sh
  printf '{"services": [{"name": "crash", "command": "echo qa-f41-boom; exit 3"}]}\n' > "$F/crash/.openhands/services.json"
  CRASH=$(control-agent-server conversation start --no-run --tools none --no-autotitle --workspace "$F/crash" --print-id)
  control-agent-server api POST "/api/conversations/$CRASH/services/start" --expect 200
  control-agent-server api GET "/api/conversations/$CRASH/services" --until-ok 60 \
    --check services.0.status eq failed --check services.0.last_exit_code eq 3 --check services.0.restarts eq 4 \
    --save F41.crash-gives-up/failed
  test "$(grep -c '^qa-f41-boom$' "$F/crash/.openhands/services/crash.log")" = 5
  ```
  Five quick exits (1 + 2 + 4 + 8 s of backoff) and the service is `failed`.
- **Unknown conversation (`F41.unknown-conversation`).**
  ```sh
  control-agent-server api GET /api/conversations/00000000-0000-0000-0000-000000000041/services --expect 404 \
    --save F41.unknown-conversation/get
  control-agent-server api POST /api/conversations/00000000-0000-0000-0000-000000000041/services/start --expect 404
  ```
- **Delete stops the services (`F41.delete-stops`).**
  Requires: `F41.start-serves`
  ```sh
  control-agent-server api DELETE "/api/conversations/$CID" --expect 200 --save F41.delete-stops/delete
  if curl -fsS --max-time 5 "http://127.0.0.1:$PORT/index.html"; then false; fi
  ```
  The port no longer answers once the conversation is gone.

## Gotchas

- A service must stay in the foreground: a command that backgrounds its
  server and exits is treated as an exit, and its leftover processes are
  killed with the group before the restart.
- `running` means the port accepts connections on `localhost`; a service that
  never listens on `$PORT` stays `starting`.
- Ports are held per (conversation, service name) until the service is
  removed from the file or the conversation is deleted, so a changed command
  restarts on the same port.
- On Cloud, whether the processes and the workspace survive a sandbox pause
  is up to the runtime; after a resume Canvas calls `POST .../services/start`.
