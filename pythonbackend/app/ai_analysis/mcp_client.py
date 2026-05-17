import logging
from typing import Optional, Dict, Any

logger = logging.getLogger(__name__)

try:
    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client
    MCP_AVAILABLE = True
except Exception:
    MCP_AVAILABLE = False
    logger.warning("MCP_UNAVAILABLE: mcp package not installed; AI analysis disabled")

_DISABLED: Dict[str, Any] = {"status": "disabled", "reason": "MCP unavailable"}


class TradingViewMCPClient:
    def __init__(self):
        if MCP_AVAILABLE:
            self.server_params = StdioServerParameters(
                command="/Library/Frameworks/Python.framework/Versions/3.12/bin/tradingview-mcp",
                args=[],
                env=None
            )
        else:
            self.server_params = None
        self.session: Optional[ClientSession] = None
        self.client_context = None
        self._connected = False

    async def connect(self):
        if not MCP_AVAILABLE:
            return
        if self._connected:
            return

        try:
            self.client_context = stdio_client(self.server_params)
            self.read, self.write = await self.client_context.__aenter__()
            self.session = ClientSession(self.read, self.write)
            await self.session.__aenter__()
            await self.session.initialize()
            self._connected = True
            logger.info("Successfully connected to TradingView MCP Server")
        except Exception as e:
            logger.error(f"Failed to connect to TradingView MCP Server: {e}")
            self._connected = False
            self.client_context = None
            self.session = None

    async def disconnect(self):
        if not MCP_AVAILABLE or not self._connected:
            return

        try:
            if self.session:
                await self.session.__aexit__(None, None, None)
            if self.client_context:
                await self.client_context.__aexit__(None, None, None)
        except Exception as e:
            logger.error(f"Error disconnecting MCP client: {e}")
        finally:
            self._connected = False
            self.session = None
            self.client_context = None

    async def get_market_status(self) -> Dict[str, Any]:
        if not MCP_AVAILABLE:
            return _DISABLED
        if not self._connected:
            await self.connect()

        if not self._connected or not self.session:
            return {"status": "error", "message": "Failed to connect to MCP server"}

        try:
            tools_response = await self.session.list_tools()
            tools = [tool.name for tool in tools_response.tools]
            return {"status": "connected", "available_tools": tools}
        except Exception as e:
            logger.error(f"Error fetching market status: {e}")
            return {"status": "error", "message": str(e)}

    async def get_technical_analysis(self, symbol: str, interval: str = "1d") -> Dict[str, Any]:
        if not MCP_AVAILABLE:
            return _DISABLED
        if not self._connected:
            await self.connect()

        if not self._connected or not self.session:
            return {"status": "error", "message": "Failed to connect to MCP server"}

        try:
            exchange = "NSE"
            if ":" in symbol:
                parts = symbol.split(":", 1)
                exchange = parts[0]
                symbol = parts[1]

            response = await self.session.call_tool(
                "combined_analysis",
                arguments={"symbol": symbol, "exchange": exchange, "timeframe": interval.upper()}
            )
            content = response.content[0].text if response.content else "{}"
            return {"status": "success", "data": content}
        except Exception as e:
            logger.error(f"Error executing combined_analysis tool: {e}")
            return {"status": "error", "message": str(e)}


# Singleton instance
mcp_client = TradingViewMCPClient()
