"""Boot the v2 integration in an unmodified Home Assistant Core container."""

from __future__ import annotations

import asyncio
import shutil
import tempfile
from pathlib import Path

from homeassistant import bootstrap, loader
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType

SOURCE = Path("/workspace/custom_components/auto_motion_lights")
assert SOURCE.is_dir(), SOURCE


async def main() -> None:
    with tempfile.TemporaryDirectory(prefix="auto-motion-lights-ha-") as temporary:
        config_dir = Path(temporary)
        target = config_dir / "custom_components" / "auto_motion_lights"
        shutil.copytree(
            SOURCE,
            target,
            ignore=shutil.ignore_patterns("__pycache__", "*.pyc"),
        )

        hass = HomeAssistant(str(config_dir))
        loader.async_setup(hass)
        hass.config.skip_pip = True
        configured = await bootstrap.async_from_config_dict(
            {
                "homeassistant": {
                    "name": "Auto Motion Lights v2 QA",
                    "latitude": 0,
                    "longitude": 0,
                    "elevation": 0,
                    "unit_system": "metric",
                    "time_zone": "UTC",
                }
            },
            hass,
        )
        assert configured is hass

        form = await hass.config_entries.flow.async_init(
            "auto_motion_lights", context={"source": "user"}
        )
        assert form["type"] is FlowResultType.FORM, form
        created = await hass.config_entries.flow.async_configure(
            form["flow_id"], {"create_workspace": True}
        )
        assert created["type"] is FlowResultType.CREATE_ENTRY, created
        entry = created["result"]
        await hass.async_block_till_done()

        assert entry.state is ConfigEntryState.LOADED, entry.state
        status = entry.runtime_data.control_status()
        assert status["commands_enabled"] is False
        assert status["enabled_rule_count"] == 0
        assert status["command_count"] == 0
        assert hass.data.get("custom_components.auto_motion_lights_http_registered")
        print(
            "HOME_ASSISTANT_V2_OK "
            "entry_loaded=true enabled_rules=0 http_views_registered=true"
        )
        await hass.async_stop(force=True)


asyncio.run(main())
