"""Send calculator requests to an explicitly configured local MCP server."""
import asyncio
import json
import os
import sys

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client


async def request(name, arguments):
    command = json.loads(os.environ.get("CRM_CALCULATOR_COMMAND", "[]"))
    if not isinstance(command, list) or not command or not all(isinstance(part, str) and part for part in command):
        raise ValueError("CRM_CALCULATOR_COMMAND должен содержать JSON-массив строк с командой и аргументами.")
    server = StdioServerParameters(command=command[0], args=command[1:])
    async with stdio_client(server) as pipes, ClientSession(*pipes) as client:
        await client.initialize()
        if name == "catalog":
            return [tool.name for tool in (await client.list_tools()).tools]
        result = await client.call_tool(name, arguments)
    if result.isError:
        payload = result.structuredContent or {}
        raise ValueError(payload.get("message") or "Расчётный сервер отклонил запрос.")
    return result.structuredContent


if __name__ == "__main__":
    try:
        tool, arguments = json.load(sys.stdin)
        response = {"result": asyncio.run(request(tool, arguments))}
    except ValueError as error:
        response = {"error": str(error)}
    print(json.dumps(response, ensure_ascii=False))
