from datetime import UTC, datetime

import pytest
from mkbot_channel_tencent import TencentAdapter

from mkbot.runtime.clock import ManualClock
from mkbot.runtime.kernel import Kernel


@pytest.fixture
def clock():
    return ManualClock(datetime(2026, 11, 6, 8, 0, tzinfo=UTC))


@pytest.fixture
def kernel(tmp_path, clock):
    instance = Kernel(tmp_path / "instance", clock, channel_adapters=(TencentAdapter,))
    yield instance
    instance.close()
