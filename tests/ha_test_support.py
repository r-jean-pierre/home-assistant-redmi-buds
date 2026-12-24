"""Use the helpers from the Home Assistant test harness installed in this job."""

from importlib.util import find_spec

USING_OFFICIAL_HARNESS = find_spec("pytest_homeassistant") is not None

if USING_OFFICIAL_HARNESS:
    from pytest_homeassistant.common import (
        MockConfigEntry,
        MockModule,
        async_fire_time_changed,
        mock_integration,
    )
else:
    from pytest_homeassistant_custom_component.common import (
        MockConfigEntry,
        MockModule,
        async_fire_time_changed,
        mock_integration,
    )

__all__ = [
    "USING_OFFICIAL_HARNESS",
    "MockConfigEntry",
    "MockModule",
    "async_fire_time_changed",
    "mock_integration",
]
