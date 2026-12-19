import json
from collections import deque
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Thread

import pytest
from pydantic import SecretStr

from openhands.sdk.llm import LLM


@pytest.fixture
def responses_provider():
    """Serve scripted terminal responses, repeating the last one on retries."""
    replies = deque()
    requests = []
    response = {
        "id": "resp-test",
        "object": "response",
        "created_at": 1,
        "model": "gpt-5",
        "output": [],
    }

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            request = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            requests.append((self.path, request))
            reply = replies.popleft() if len(replies) > 1 else replies[0]
            if request.get("stream"):
                events = [
                    {
                        "type": "response.created",
                        "sequence_number": 0,
                        "response": {**response, "status": "in_progress"},
                    },
                    {
                        "type": f"response.{reply['status']}",
                        "sequence_number": 1,
                        "response": {**response, **reply},
                    },
                ]
                payload = "".join(f"data: {json.dumps(event)}\n\n" for event in events)
                status, content_type = 200, "text/event-stream"
            else:
                payload = json.dumps({"error": reply["error"]})
                status, content_type = 400, "application/json"
            encoded = payload.encode()
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(encoded)))
            self.end_headers()
            self.wfile.write(encoded)

        def log_message(self, format, *args):
            pass

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        thread = Thread(target=server.serve_forever, args=(0.01,), daemon=True)
        thread.start()
        try:
            yield (
                LLM(
                    model="openai/gpt-5",
                    base_url=f"http://127.0.0.1:{server.server_port}/v1",
                    api_key=SecretStr("test-key"),
                    api_mode="responses",
                    num_retries=3,
                    retry_min_wait=0,
                    retry_max_wait=0,
                ),
                replies,
                requests,
            )
        finally:
            server.shutdown()
            thread.join()
