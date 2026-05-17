import asyncio
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
import sys

async def main():
    params = StdioServerParameters(command="/Library/Frameworks/Python.framework/Versions/3.12/bin/tradingview-mcp", args=[])
    async with stdio_client(params) as (read, write):
        async with ClientSession(read, write) as session:
            await session.initialize()
            tools_res = await session.list_tools()
            for tool in tools_res.tools:
                if tool.name in ["combined_analysis", "market_snapshot", "multi_timeframe_analysis"]:
                    print(f"TOOL: {tool.name}")
                    print(tool.inputSchema)

asyncio.run(main())
