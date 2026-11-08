"""按配置解析本地作息；绝对唤醒时间仍由 Lifecycle 保存。"""

from datetime import UTC, date, datetime, time, timedelta
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import Field, field_validator, model_validator

from mkbot.domain.models import StrictModel


class BodySettings(StrictModel):
    enabled: bool = True
    timezone: str = Field(default="Asia/Shanghai", min_length=1, max_length=100)
    circadian_enabled: bool = False
    sleep_time: str = "23:00"
    wake_time: str = "08:00"
    wake_window_minutes: int = Field(default=30, ge=0, le=120)
    chat_quiet_seconds: int = Field(default=120, ge=0, le=3600)
    maximum_delay_minutes: int = Field(default=30, ge=0, le=240)
    minimum_sleep_minutes: int = Field(default=30, ge=1, le=180)
    minimum_awake_minutes: int = Field(default=60, ge=1, le=720)
    fatigue_sleep_enabled: bool = False
    fatigue_threshold: float = Field(default=20, ge=0, le=80)
    nap_minutes: int = Field(default=45, ge=5, le=180)
    nap_daily_limit: int = Field(default=2, ge=0, le=6)
    nap_cooldown_minutes: int = Field(default=180, ge=15, le=1440)
    awake_energy_per_hour: float = Field(default=3, ge=0, le=30)
    sleep_recovery_per_hour: float = Field(default=12, ge=0, le=100)
    model_energy_per_minute: float = Field(default=0.3, ge=0, le=10)
    tool_energy_cost: float = Field(default=0.1, ge=0, le=10)
    input_social_cost: float = Field(default=0.75, ge=0, le=20)
    social_recovery_per_hour: float = Field(default=12, ge=0, le=100)
    idle_energy_threshold: float = Field(default=25, ge=0, le=100)
    idle_social_threshold: float = Field(default=80, ge=0, le=100)
    idle_slowdown_factor: float = Field(default=2, ge=1, le=10)

    @field_validator("timezone")
    @classmethod
    def known_zone(cls, value):
        try:
            ZoneInfo(value)
        except (ZoneInfoNotFoundError, ValueError):
            raise ValueError("请选择有效的 IANA 时区，例如 Asia/Shanghai") from None
        return value

    @field_validator("sleep_time", "wake_time")
    @classmethod
    def clock_time(cls, value):
        try:
            parsed = time.fromisoformat(value)
        except ValueError:
            raise ValueError("作息时刻使用 HH:MM 格式") from None
        if parsed.tzinfo or parsed.second or parsed.microsecond or len(value) != 5:
            raise ValueError("作息时刻使用 HH:MM 格式")
        return parsed.strftime("%H:%M")

    @model_validator(mode="after")
    def daily_window(self):
        start, end = time.fromisoformat(self.sleep_time), time.fromisoformat(self.wake_time)
        minutes = ((end.hour - start.hour) * 60 + end.minute - start.minute) % 1440
        if not minutes or minutes + self.wake_window_minutes >= 1440:
            raise ValueError("作息需要保留清醒时间，入睡与起床不能是同一时刻")
        if self.fatigue_sleep_enabled and self.nap_minutes < self.minimum_sleep_minutes:
            raise ValueError("疲劳小睡时长不能短于最短自动睡眠时长")
        return self


def local_instant(day: date, value: str, zone: ZoneInfo, *, later: bool) -> datetime:
    naive = datetime.combine(day, time.fromisoformat(value))
    # 跳过的本地时刻顺延到下一有效分钟；重复时刻按明确策略选择一轮。
    for minute in range(1441):
        wall = naive + timedelta(minutes=minute)
        candidates = set()
        for fold in (0, 1):
            candidate = wall.replace(tzinfo=zone, fold=fold).astimezone(UTC)
            if candidate.astimezone(zone).replace(tzinfo=None) == wall:
                candidates.add(candidate)
        if candidates:
            return max(candidates) if later else min(candidates)
    raise ValueError("无法解析当前时区的作息时刻")


def windows(now: datetime, settings: BodySettings) -> list[dict]:
    zone = ZoneInfo(settings.timezone)
    today = now.astimezone(zone).date()
    result = []
    for offset in (-1, 0, 1, 2):
        day = today + timedelta(days=offset)
        wake_day = day + timedelta(days=int(settings.wake_time <= settings.sleep_time))
        start = local_instant(day, settings.sleep_time, zone, later=False)
        earliest = local_instant(wake_day, settings.wake_time, zone, later=True)
        if earliest <= start:
            continue
        result.append(
            {
                "key": settings.timezone + ":" + day.isoformat(),
                "start": start,
                "earliest": earliest,
                "latest": earliest + timedelta(minutes=settings.wake_window_minutes),
            }
        )
    return sorted(result, key=lambda item: item["start"])
