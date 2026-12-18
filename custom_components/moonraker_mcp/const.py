"""Constants for Moonraker MCP."""

DOMAIN = "moonraker_mcp"
VERSION = "0.3.0-beta.2"

CONF_MOONRAKER_URL = "moonraker_url"
CONF_MOONRAKER_API_KEY = "moonraker_api_key"
CONF_MCP_TOKEN = "mcp_token"
CONF_PROFILES = "profiles"
CONF_SAFE_PRINT_PERMISSIONS = "safe_print_permissions"
CONF_PERMISSIONS = "permissions"

# Safe Print write permissions (phase B). Every switch defaults to
# False; the individual permissions only take effect together with the
# master switch. Existing entries without these keys stay read-only.
CONF_ENABLE_WRITE_ACTIONS = "enable_write_actions"
CONF_ALLOW_PRINT_START = "allow_print_start"
CONF_ALLOW_PRINT_PAUSE = "allow_print_pause"
CONF_ALLOW_PRINT_RESUME = "allow_print_resume"
CONF_ALLOW_PRINT_CANCEL = "allow_print_cancel"
CONF_ALLOW_GCODE_UPLOAD = "allow_gcode_upload"

WRITE_PERMISSION_KEYS = (
    CONF_ENABLE_WRITE_ACTIONS,
    CONF_ALLOW_PRINT_START,
    CONF_ALLOW_PRINT_PAUSE,
    CONF_ALLOW_PRINT_RESUME,
    CONF_ALLOW_PRINT_CANCEL,
    CONF_ALLOW_GCODE_UPLOAD,
)

DEFAULT_MOONRAKER_URL = "http://printer.local:7125"

# Optional OpenAI Secure MCP Tunnel (ChatGPT). Off by default; the
# runtime key is stored in a private file, never in entry data.
CONF_ENABLE_TUNNEL = "enable_tunnel"
CONF_TUNNEL_ID = "tunnel_id"
CONF_TUNNEL_API_KEY = "tunnel_api_key"
