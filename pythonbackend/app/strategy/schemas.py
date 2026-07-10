from pydantic import BaseModel, Field
from typing import Dict, Any, List, Optional

class TelemetrySummary(BaseModel):
    """
    STRICT TELEMETRY CONTRACT: Summary Section.
    Enforces presence of all signal-driven metrics.
    """
    net_pnl: float = 0.0
    win_rate: float = 0.0
    profit_factor: float = 0.0
    signal_trades_today: int = 0
    active_signal_trades: int = 0
    closed_signal_trades: int = 0
    cancelled_signal_trades: int = 0
    max_drawdown: float = 0.0
    invariant_breach: bool = False

class TelemetryIntegrity(BaseModel):
    """Integrity checks and system health metrics."""
    duplicates: int = 0
    restarts: int = 0
    drift_alerts: int = 0
    stale_data: int = 0
    # LIVE-26 — reused from Market Data Health tick_feed_status (worst tick age);
    # not recomputed here. UNKNOWN when the engine is not running / no ticks yet.
    stale_data_age_sec: Optional[float] = None
    stale_data_status: str = "UNKNOWN"  # HEALTHY | WARNING | CRITICAL | UNKNOWN

class TelemetryRegime(BaseModel):
    """Performance breakdown by regime and session."""
    by_type: Dict[str, Any] = Field(default_factory=dict)
    by_session: Dict[str, Any] = Field(default_factory=dict)

class TelemetryBadges(BaseModel):
    """High-level boolean health indicators."""
    pine_match: bool = True
    restart_safe: bool = True
    duplicate_free: bool = True
    data_healthy: bool = False

class ValidationTelemetryResponse(BaseModel):
    """
    ROOT TELEMETRY CONTRACT.
    This model defines the strict schema returned by the validation-summary API.
    """
    summary: TelemetrySummary = Field(default_factory=TelemetrySummary)
    integrity: TelemetryIntegrity = Field(default_factory=TelemetryIntegrity)
    regime: TelemetryRegime = Field(default_factory=TelemetryRegime)
    system_events: Dict[str, int] = Field(default_factory=dict)
    badges: TelemetryBadges = Field(default_factory=TelemetryBadges)
    status: str = "Active"

    def serialize(self) -> Dict[str, Any]:
        """Convert to JSON-serializable dict using Pydantic."""
        return self.model_dump()
