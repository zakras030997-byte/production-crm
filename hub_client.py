"""Run one request against Production CRM or a configured MCP calculator."""
import argparse
import asyncio
import json
import os
import sys
from pathlib import Path

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client


async def request(name, arguments, *, crm=False):
    if crm:
        adapter = Path(__file__).resolve().with_name("crm_mcp.py")
        settings = ("CRM_DATA_DIR", "CRM_DB", "CRM_CARDS", "CRM_PORT")
        server = StdioServerParameters(
            command=sys.executable,
            args=["-B", str(adapter)],
            env={key: os.environ[key] for key in settings if key in os.environ},
        )
    else:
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
        fallback = "CRM отклонила запрос." if crm else "Расчётный сервер отклонил запрос."
        raise ValueError(payload.get("message") or fallback)
    return result.structuredContent


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--crm", action="store_true", help="Запустить локальный MCP-адаптер CRM на один запрос")
    options = parser.parse_args()
    try:
        tool, arguments = json.load(sys.stdin)
        response = {"result": asyncio.run(request(tool, arguments, crm=options.crm))}
    except ValueError as error:
        response = {"error": str(error)}
    print(json.dumps(response, ensure_ascii=False))
