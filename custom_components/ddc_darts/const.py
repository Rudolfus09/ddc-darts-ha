DOMAIN = "ddc_darts"
VERSION = "2.2.0"
DEFAULT_API_URL = "https://darts-drinks.de/api.php"
# Push-Kanal (App-Server): neue Ereignisse sofort, Lichtbefehle fürs LED-Band.
STREAM_URL = "https://api.darts-drinks.de/v1/ha/stream"
STREAM_INFO_URL = "https://api.darts-drinks.de/v1/ha/stream/info"
DEFAULT_POLL_INTERVAL = 3
# Mit Push-Kanal nur noch zur Sicherheit abfragen.
PUSH_POLL_INTERVAL = 30
CONF_TOKEN = "token"
CONF_LIGHTS = "lights"
CONF_WLED_HOST = "wled_host"
CONF_IDLE_PRESET = "idle_preset"
CONF_ANGLE_OFFSET = "angle_offset"
