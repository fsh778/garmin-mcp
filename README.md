# garmin-mcp

A small, **read-only**, **local** MCP server that lets Claude read your own Garmin
Connect data through Garmin's official
[Personal API](https://developer.garmin.com/gc-developer-program/personal/personal-api).

- **Isolated install.** Python 3.10+, with the dependencies in `requirements.txt`
  installed in a project-local virtual environment (`.venv`), never system-wide.
- **Runs only on your laptop**, started by the Claude desktop app over stdio. No
  network port, no cloud, no data stored on disk.
- **About 1,000 lines** you can read in one sitting.

## Tools

| Tool | What it returns |
|---|---|
| `list_activities` | Recent activities as short summaries (type, duration, distance, HR, training effect/load) |
| `get_activity` | Full details of one activity |
| `get_activity_timeseries` | HR, power, pace, speed, cadence, elevation, distance over time for one activity (resampled to ≤ `max_points` rows, zoomable with `start_s`/`end_s`), plus peak power / best pace, normalized power, aerobic decoupling and HR drift computed from the full-resolution data |
| `get_hrv` | Nightly HRV summaries and status |
| `get_sleep` | Sleep duration, stages, score |
| `get_body_battery` | Daily Body Battery |
| `get_daily_summaries` | Resting HR, stress, steps, intensity minutes |
| `get_heart_rate_zones` | Your HR zones |
| `get_vo2max` | VO2 max estimates |

Date ranges default to the last 7 days and are capped at 31 days per call.

## Setup

1. **Create the virtual environment and install the requirements** (from this folder):
   ```sh
   python3 -m venv .venv
   source .venv/bin/activate
   pip install --upgrade pip
   pip install -r requirements.txt
   ```
   `.venv/` is git-ignored. Run `deactivate` to leave the environment; Claude Desktop
   uses the venv's Python directly, so it doesn't need to be activated for that.
2. **Create a key.** In Garmin Connect on the web: Account Settings → Personal API Key →
   Create Key. Pick an expiry (max 1 year). Garmin shows it once.
3. **Save it privately** (the server refuses a key file other users can read):
   ```sh
   mkdir -p ~/.config/garmin
   pbpaste > ~/.config/garmin/connect-personal-api-key   # after copying the key
   chmod 600 ~/.config/garmin/connect-personal-api-key
   ```
4. **Add it to Claude Desktop:** Settings → Developer → Edit Config, and add (use the real
   path to this folder, and the venv's Python):
   ```json
   {
     "mcpServers": {
       "garmin": {
         "command": "/Users/YOU/path/to/garmin-mcp/.venv/bin/python",
         "args": ["-I", "/Users/YOU/path/to/garmin-mcp/run_server.py"]
       }
     }
   }
   ```
5. Quit Claude Desktop fully and reopen it. Ask: *"Show my last 5 Garmin activities."*

Check it works without Claude:
```sh
echo '{"jsonrpc":"2.0","id":1,"method":"tools/call","params":{"name":"list_activities","arguments":{"limit":3}}}' \
  | .venv/bin/python -I run_server.py
```

## Security

| Risk | How it's handled |
|---|---|
| Supply-chain attacks | Dependencies are listed in `requirements.txt` with minimum versions and installed only into `.venv`; review them before upgrading. `-I` stops Python loading anything from `PYTHONPATH` or user site-packages. |
| Key leaking | Read from a `chmod 600` file only when a token is needed; never stored, logged or returned. Keep it out of the Claude config file. |
| Token leaking | 24 h access token kept in memory only; never logged, never in error messages. |
| Data sent elsewhere | One hard-coded host (`personal.connectapi.garmin.com`), HTTPS with certificate checks, redirects refused. No setting can point it at another host. |
| Changing your Garmin data | The Personal API is read-only, and this server only makes GET requests. |
| Bad input from the model | Every argument is validated (dates, number ranges, id/type patterns); unknown arguments are rejected; URL paths are checked before sending. |
| Huge responses | Capped at 5 MB from Garmin and 200k characters to Claude. |

What it can't protect against: anyone who can already run code as your user on your laptop
can read the key file. To revoke access at any time, delete the key in Garmin Connect.

## Adding a tool

Every Personal API endpoint is listed in Garmin's official client
([client.py](https://github.com/garmin/connect-personal-api-python/blob/main/src/garmin_personal_api/client.py)).
Add a function to `src/garmin_mcp/tools.py`; the decorator builds the schema and validation:

```python
@tool("Daily stress statistics for a date range.", params=DATE_RANGE, validate=_check_range)
def get_stress(garmin, start_date, end_date):
    return compact(garmin.get(f"/usersummary-service/stats/stress/daily/{start_date}/{end_date}"))
```

Parameters are declared with `Param("date" | "integer" | "string", description, ...)`;
strings that go into a URL should always have a `pattern`. Restart Claude Desktop to pick
up the change.

## Development

```sh
source .venv/bin/activate
python -m unittest discover -s tests   # no network needed
```

To add or change a dependency, edit `requirements.txt` and re-run
`pip install -r requirements.txt` inside the venv.

Layout: `garmin.py` (auth + HTTP), `registry.py` (tool decorator, validation),
`tools.py` (the tools), `series.py` (time-series resampling and analysis),
`server.py` (MCP JSON-RPC over stdio).

Not affiliated with Garmin. Use under Garmin's Personal API terms.
