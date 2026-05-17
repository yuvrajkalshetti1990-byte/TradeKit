from fastapi import APIRouter, HTTPException, BackgroundTasks
from typing import Dict, Any

from app.ai_analysis.mcp_client import mcp_client, MCP_AVAILABLE

router = APIRouter()

_DISABLED: Dict[str, Any] = {"status": "disabled", "reason": "MCP unavailable"}


@router.get("/status")
async def get_mcp_status() -> Dict[str, Any]:
    if not MCP_AVAILABLE:
        return _DISABLED
    return await mcp_client.get_market_status()


@router.get("/analysis")
async def get_analysis(symbol: str = "NSE:NIFTY", interval: str = "1d") -> Dict[str, Any]:
    if not MCP_AVAILABLE:
        return _DISABLED
    res = await mcp_client.get_technical_analysis(symbol, interval)
    if res.get("status") == "error":
        raise HTTPException(status_code=500, detail=res.get("message"))
    return res


@router.post("/connect")
async def connect_mcp(background_tasks: BackgroundTasks):
    if not MCP_AVAILABLE:
        return _DISABLED
    background_tasks.add_task(mcp_client.connect)
    return {"message": "Connection attempt started"}


@router.post("/disconnect")
async def disconnect_mcp(background_tasks: BackgroundTasks):
    if not MCP_AVAILABLE:
        return _DISABLED
    background_tasks.add_task(mcp_client.disconnect)
    return {"message": "Disconnection attempt started"}
