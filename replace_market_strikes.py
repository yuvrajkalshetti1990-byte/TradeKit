import re
with open("pythonbackend/app/routes/api_routes.py", "r") as f:
    text = f.read()

pattern = r'@router\.get\("/market/strikes"\)\nasync def nifty_strikes.*?^@'
replacement = """@router.get("/market/strikes")
async def get_strikes_deprecated():
    raise HTTPException(
        status_code=410,
        detail="REMOVED: Use /v1/strategy/table-snapshot"
    )

@"""

new_text = re.sub(pattern, replacement, text, flags=re.MULTILINE | re.DOTALL)
with open("pythonbackend/app/routes/api_routes.py", "w") as f:
    f.write(new_text)
