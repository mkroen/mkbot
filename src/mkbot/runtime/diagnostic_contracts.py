from pydantic import Field

from mkbot.domain.models import StrictModel


class DiagnosticSettings(StrictModel):
    enabled: bool = True
    retention_hours: int = Field(default=168, ge=1, le=720)
    max_snapshots: int = Field(default=200, ge=1, le=2000)
    max_snapshot_bytes: int = Field(default=300_000, ge=1024, le=2_000_000)
    max_total_bytes: int = Field(default=20_000_000, ge=1024, le=200_000_000)
