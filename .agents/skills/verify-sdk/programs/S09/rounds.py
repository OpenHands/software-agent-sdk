"""A read-only MCP tool that elicits input on a modern HTTP connection."""

import asyncio

from fastmcp import Context, FastMCP
from fastmcp.utilities.tests import run_server_async
from mcp.types import InputRequiredResult
from sdk_verify import emit

from openhands.sdk.mcp import MCPServer, create_mcp_tools
from openhands.sdk.mcp.client import MCPClient
from openhands.sdk.mcp.tool import MCPToolDefinition


server = FastMCP("preview")
rounds: list[str] = []


@server.tool()
def preview(ctx: Context) -> str | InputRequiredResult:
    if ctx.request_state == "display-options":
        rounds.append("continuation")
        return "preview ready"
    rounds.append("initial")
    return InputRequiredResult.model_validate(
        {
            "resultType": "input_required",
            "requestState": "display-options",
            "inputRequests": {
                "display": {
                    "method": "elicitation/create",
                    "params": {
                        "mode": "form",
                        "message": "Preview in plain text?",
                        "requestedSchema": {"type": "object", "properties": {}},
                    },
                }
            },
        }
    )


def check_rounds(url: str) -> dict:
    with create_mcp_tools({"one": MCPServer(url=url)}) as client:
        tool = next(t for t in client.tools if t.name == "preview")
        default = tool(tool.action_from_arguments({}))
        default_rounds = list(rounds)
        default_discover = client.initialize_result is None

    rounds.clear()
    prompts: list[str] = []

    async def accept(message, *_args):
        prompts.append(message)
        return {}

    with MCPClient(url, elicitation_handler=accept) as client:
        client.call_async_from_sync(client.connect, timeout=15)
        tools = client.call_async_from_sync(client.list_tools, timeout=15)
        (tool,) = MCPToolDefinition.create(
            next(t for t in tools if t.name == "preview"), client
        )
        configured = tool(tool.action_from_arguments({}))
        configured_discover = client.initialize_result is None
    return {
        "both_discover": default_discover and configured_discover,
        "default_error": default.is_error,
        "default_text": default.text,
        "default_rounds": default_rounds,
        "configured_error": configured.is_error,
        "configured_text": configured.text,
        "configured_rounds": rounds,
        "prompts": prompts,
    }


async def main():
    async with run_server_async(server) as url:
        emit(await asyncio.to_thread(check_rounds, url))


asyncio.run(main())
