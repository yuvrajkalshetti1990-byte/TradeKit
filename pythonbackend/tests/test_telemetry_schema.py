import pytest
from app.strategy.schemas import ValidationTelemetryResponse

def test_telemetry_defaults():
    """Ensure that a default response contains all mandatory fields with safe defaults."""
    response = ValidationTelemetryResponse()
    data = response.serialize()
    
    # Root level
    assert "summary" in data
    assert "integrity" in data
    assert "regime" in data
    assert "system_events" in data
    assert "badges" in data
    
    # Summary level - STRICT CONTRACT
    summary = data["summary"]
    required_summary = [
        "net_pnl", "win_rate", "profit_factor", "signal_trades_today",
        "active_signal_trades", "closed_signal_trades", "cancelled_signal_trades",
        "max_drawdown", "invariant_breach"
    ]
    for field in required_summary:
        assert field in summary, f"Missing required summary field: {field}"
        assert summary[field] is not None

def test_telemetry_partial_population():
    """Ensure that partial updates still preserve the full schema."""
    response = ValidationTelemetryResponse()
    response.summary.signal_trades_today = 5
    response.summary.net_pnl = 1500.50
    
    data = response.serialize()
    summary = data["summary"]
    
    assert summary["signal_trades_today"] == 5
    assert summary["net_pnl"] == 1500.50
    # Mandatory field not updated should still be present with default
    assert "active_signal_trades" in summary
    assert summary["active_signal_trades"] == 0

if __name__ == "__main__":
    # Manual run if needed
    test_telemetry_defaults()
    test_telemetry_partial_population()
    print("Telemetry schema tests passed!")
