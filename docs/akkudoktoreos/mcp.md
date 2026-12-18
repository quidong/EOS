% SPDX-License-Identifier: Apache-2.0
(mcp-page)=

# MCP access

A separate process offers EOS as an MCP server (streamable HTTP at `/mcp`) for AI assistants. It
talks only to the EOS REST API. Build the image with the `mcp` extra
(`docker build --build-arg EOS_EXTRAS=mcp .`) or install it with `uv sync --extra mcp`, and run
it as an extra service with the same image:

<!-- pyml disable line-length -->
```yaml
  eos-mcp:
    image: <eos image built with EOS_EXTRAS=mcp>
    restart: unless-stopped
    command: ["python", "-m", "akkudoktoreos.mcp.main"]
    environment:
      EOS_MCP_TOKEN: ${EOS_MCP_TOKEN}            # openssl rand -hex 32
      EOS_MCP_EOS_URL: http://eos:8503
      EOS_MCP_PORT: "8505"
      EOS_MCP_ALLOWED_HOSTS: <host>:8505
      EOS_MCP_ALLOW_WRITE: "false"
    ports: ["8505:8505"]
    healthcheck:                                 # the image's own check is for the EOS server
      test: ["CMD", "python", "-c", "import urllib.request as u; u.urlopen('http://127.0.0.1:8505/health', timeout=5)"]
      interval: 60s
```

<!-- pyml disable line-length -->
| Tool | Kind | Content |
| --- | --- | --- |
| `eos_status` | read | health and the latest plan (costs, revenues, warnings) |
| `eos_plan` | read | plan per slot for the next hours, columns selectable |
| `eos_thermal_plan` | read | thermal plan per heat source: room target and limits per slot |
| `eos_forecast` | read | prediction series of a key (price, PV, load, weather) |
| `eos_config_get` | read | configuration (whole or a subtree), secrets masked |
| `eos_logs` | read | latest EOS log entries, secrets masked (needs `logging/file_level`) |
| `eos_config_set` | write | change one value (allow-listed sections only, reason required) |
| `eos_config_undo`, `eos_config_save` | write | undo the last change, persist the configuration |
<!-- pyml enable line-length -->

Guards:

- **Token**: every request needs `Authorization: Bearer <EOS_MCP_TOKEN>` (at least 32 characters,
  constant-time comparison); without a valid token the server does not start. Only `GET /health` is
  open (no content).
- **Host header check** (`EOS_MCP_ALLOWED_HOSTS`) against DNS rebinding from browsers.
- **Read-only by default**; writing needs `EOS_MCP_ALLOW_WRITE=true`.
- **Allow-list** `EOS_MCP_WRITE_PATHS` (comma separated, `*` = one path segment). The default
  covers `ems`, `optimization`, the PV calibration and snow model leaves of
  `pvforecast/akkudoktor`, the comfort, price and calibration settings of heat sources and thermal
  zones, battery state of charge limits, reserve and periodic full charge, the load profile learning
  of appliances and `logging/file_level`. Never writable: `adapter`, `server`, `general`, `logging`
  (except `logging/file_level`), `cache`, `measurement` and every secret.
- **Limits**: `EOS_MCP_MAX_WRITES_PER_MINUTE` (10), values up to 64 KB, paths `a/b/c` only.
- **Audit**: every change is logged with old and new value and the reason (`MCP audit: …`); changes
  are effective at once and persistent only after `eos_config_save`.
