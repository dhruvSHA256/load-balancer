"""Explicit configuration loading; importing this module performs no file I/O."""
import json
import math
from pathlib import Path

CONFIG_FILE = Path(__file__).resolve().parents[1] / "config.json"
DEFAULTS = {"host": "127.0.0.1", "port": 5432, "algo": "RoundRobin",
            "health_check_delay": 2, "health_check_timeout": 1,
            "health_endpoint": "health", "health_check_type": "http",
            "connect_timeout": 2, "idle_timeout": 60, "shutdown_timeout": 5,
            "max_connections": 64, "backlog": 1024}


def validate_config(value):
    if not isinstance(value, dict):
        raise ValueError("configuration must be an object")
    result = {**DEFAULTS, **value}

    def port(value, name, minimum=1):
        if isinstance(value, bool) or not isinstance(value, (int, str)):
            raise ValueError(f"{name} must be an integer port")
        try:
            parsed = int(value)
        except ValueError:
            raise ValueError(f"{name} must be an integer port") from None
        if not minimum <= parsed <= 65535:
            raise ValueError(f"{name} must be between {minimum} and 65535")
        return parsed

    def host(value, name):
        if not isinstance(value, str) or not value or any(c.isspace() for c in value):
            raise ValueError(f"{name} must be a nonempty hostname or IP address")
        return value

    result["host"] = host(result["host"], "host")
    result["port"] = port(result["port"], "port", 0)
    if result["algo"] not in ("RoundRobin", "LeastConnection"):
        raise ValueError("algo must be RoundRobin or LeastConnection")
    if result["health_check_type"] not in ("http", "https", "tcp"):
        raise ValueError("health_check_type must be http, https or tcp")
    endpoint = result["health_endpoint"]
    if not isinstance(endpoint, str) or any(c.isspace() for c in endpoint):
        raise ValueError("health_endpoint must be an HTTP path without whitespace")
    for key in ("health_check_delay", "health_check_timeout", "connect_timeout", "idle_timeout", "shutdown_timeout"):
        number = result[key]
        if isinstance(number, bool) or not isinstance(number, (int, float)) or not math.isfinite(number) or number < 0 or (not number and key != "idle_timeout"):
            raise ValueError(f"{key} must be positive (idle_timeout also permits 0 to disable)")
    for key in ("max_connections", "backlog"):
        if type(result[key]) is not int or result[key] <= 0:
            raise ValueError(f"{key} must be a positive integer")
    if not isinstance(result.get("server"), list) or not result["server"]:
        raise ValueError("server must be a nonempty list")
    servers = []
    seen = set()
    for item in result["server"]:
        if not isinstance(item, dict) or not {"id", "host", "port"} <= item.keys():
            raise ValueError("each server needs id, host and port")
        if type(item["id"]) is not int or item["id"] in seen:
            raise ValueError("server ids must be unique integers")
        seen.add(item["id"])
        servers.append({"id": item["id"], "host": host(item["host"], "server host"),
                        "port": port(item["port"], "server port")})
    result["server"] = servers
    return result


def load_config(config_file=CONFIG_FILE):
    with open(config_file, encoding="utf-8") as stream:
        return validate_config(json.load(stream))
