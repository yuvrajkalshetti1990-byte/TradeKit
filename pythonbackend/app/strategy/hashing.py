import hashlib
import json
from typing import Any
from datetime import datetime

def datetime_serializer(obj: Any) -> str:
    if isinstance(obj, datetime):
        return obj.isoformat()
    raise TypeError(f"Type {type(obj)} not serializable")

def compute_execution_hash(state_data: dict[str, Any]) -> str:
    """
    Computes a deterministic hash of the execution state.
    Used for verifying replay parity and regression testing.
    """
    # Canonicalize the dictionary for stable hashing
    serialized = json.dumps(
        state_data,
        sort_keys=True,
        default=datetime_serializer,
        separators=(',', ':')
    )
    return hashlib.sha256(serialized.encode('utf-8')).hexdigest()

def get_strike_state_snapshot(strike_state: Any) -> dict[str, Any]:
    """Extracts the critical parity fields from a StrikeState."""
    return {
        "lSig": strike_state.lSig,
        "lSigLong": strike_state.lSigLong,
        "ep": strike_state.ep,
        "epLong": strike_state.epLong,
        "banked": round(strike_state.banked, 6),
        "indicators": strike_state.indicators.to_dict(),
        "close": round(strike_state.close, 6)
    }

def get_strategy_state_snapshot(strategy_state: Any, strikes: dict) -> dict[str, Any]:
    """Extracts the critical parity fields from a StrategyState."""
    return {
        "bar_index": strategy_state.bar_index,
        "current_time": strategy_state.current_time,
        "regime": strategy_state.regime,
        "directional_state": strategy_state.directional_state,
        "strikes": {
            label.value: get_strike_state_snapshot(strike)
            for label, strike in strikes.items()
        }
    }
