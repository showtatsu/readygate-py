"""Configuration file parser.

The format is one "key = value" per line. Blank lines and lines starting
with '#' are ignored. Unknown keys are errors.
"""

import ipaddress
import re
from dataclasses import dataclass, field
from typing import List, Tuple

DEFAULT_PATH = "/etc/readygate/readygate.conf"


class ConfigError(Exception):
    pass


@dataclass
class Config:
    # Monitor listen address (IP literal, port). No host names, so the
    # daemon never needs name resolution.
    listen: Tuple[str, int] = ("0.0.0.0", 10080)
    state_file: str = "/var/lib/readygate/state"
    control_socket: str = "/run/readygate/readygate.sock"
    # A source is reported lost after this many seconds without a connection.
    monitor_timeout: float = 16.0
    monitor_sources: List[str] = field(default_factory=list)
    # Memory limits.
    max_sources: int = 256
    event_history: int = 1000
    record_queue: int = 4096
    log_queue: int = 1024
    # Seconds between retries to open the listener when ONLINE is saved
    # but the port could not be bound.
    rebind_interval: float = 5.0
    # Give up reading the state file at startup after this many seconds.
    startup_state_timeout: float = 5.0


def parse_duration(text: str) -> float:
    """Parse "16s", "500ms", "2m" or "1h" into seconds."""
    m = re.fullmatch(r"(\d+(?:\.\d+)?)(ms|s|m|h)", text)
    if not m:
        raise ValueError("expected a duration such as 500ms, 16s, 2m or 1h")
    scale = {"ms": 0.001, "s": 1, "m": 60, "h": 3600}[m.group(2)]
    return float(m.group(1)) * scale


def format_duration(seconds: float) -> str:
    if seconds < 1:
        return "%dms" % round(seconds * 1000)
    if seconds == int(seconds):
        return "%ds" % seconds
    return "%gs" % seconds


def parse_ip(text: str) -> str:
    """Return the normalized IP address, or raise ValueError."""
    addr = ipaddress.ip_address(text)
    if addr.version == 6 and addr.ipv4_mapped:
        addr = addr.ipv4_mapped
    return str(addr)


def parse_listen(text: str) -> Tuple[str, int]:
    m = re.fullmatch(r"\[([0-9A-Fa-f:.]+)\]:(\d+)|([0-9.]+):(\d+)", text)
    try:
        if not m:
            raise ValueError
        host = m.group(1) or m.group(3)
        port = int(m.group(2) or m.group(4))
        ipaddress.ip_address(host)
        if not 0 < port < 65536:
            raise ValueError
    except ValueError:
        raise ValueError("must be an IP address and port such as 0.0.0.0:10080 "
                         "or [::]:10080 (host names are not allowed)") from None
    return host, port


def _set(cfg: Config, key: str, val: str) -> None:
    if key == "listen":
        cfg.listen = parse_listen(val)
    elif key in ("state_file", "control_socket"):
        setattr(cfg, key, val)
    elif key in ("monitor_timeout", "rebind_interval", "startup_state_timeout"):
        setattr(cfg, key, parse_duration(val))
    elif key in ("max_sources", "event_history", "record_queue", "log_queue"):
        setattr(cfg, key, int(val))
    elif key == "monitor_sources":
        sources = []
        for item in re.split(r"[\s,]+", val):
            if item:
                try:
                    sources.append(parse_ip(item))
                except ValueError:
                    raise ValueError("%r is not an IP address" % item) from None
        cfg.monitor_sources = sources
    else:
        raise ValueError("unknown setting")


def _validate(cfg: Config) -> None:
    checks = [
        (cfg.state_file != "", "state_file: must not be empty"),
        (cfg.control_socket != "", "control_socket: must not be empty"),
        (cfg.monitor_timeout >= 1, "monitor_timeout: must be at least 1s"),
        (1 <= cfg.max_sources <= 65536, "max_sources: must be between 1 and 65536"),
        (len(cfg.monitor_sources) <= cfg.max_sources,
         "monitor_sources: more entries than max_sources"),
        (10 <= cfg.event_history <= 100000, "event_history: must be between 10 and 100000"),
        (16 <= cfg.record_queue <= 1 << 20, "record_queue: must be between 16 and 1048576"),
        (16 <= cfg.log_queue <= 1 << 20, "log_queue: must be between 16 and 1048576"),
        (cfg.rebind_interval >= 0.1, "rebind_interval: must be at least 100ms"),
        (cfg.startup_state_timeout >= 0.1, "startup_state_timeout: must be at least 100ms"),
    ]
    for ok, message in checks:
        if not ok:
            raise ConfigError(message)


def load(path: str) -> Config:
    """Read a configuration file on top of the defaults."""
    cfg = Config()
    try:
        with open(path, encoding="utf-8") as f:
            lines = f.read().splitlines()
    except OSError as e:
        raise ConfigError("%s: %s" % (path, e.strerror or e)) from None
    for n, line in enumerate(lines, 1):
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        key, sep, val = line.partition("=")
        if not sep:
            raise ConfigError('%s:%d: expected "key = value"' % (path, n))
        key, val = key.strip(), val.strip()
        try:
            _set(cfg, key, val)
        except ValueError as e:
            raise ConfigError("%s:%d: %s: %s" % (path, n, key, e)) from None
    _validate(cfg)
    return cfg
