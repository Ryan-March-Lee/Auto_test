"""Apply the welcome mode to the working configuration document."""


def apply_test_mode(config: dict, driver_enabled: bool) -> dict:
    mode = config.get("driver_mode")
    mode = dict(mode) if isinstance(mode, dict) else {}
    mode["enabled"] = bool(driver_enabled)
    config["driver_mode"] = mode
    return config
