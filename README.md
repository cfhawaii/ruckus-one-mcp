# RUCKUS One MCP server

An [MCP](https://modelcontextprotocol.io) server for RUCKUS One, Ruckus's cloud network
management. It lets Claude and other MCP clients look up venues, APs, switches, clients and
Wi-Fi networks, reboot APs, upgrade switch firmware, and change Wi-Fi network and switch port
settings.

This is an unofficial project. It is not affiliated with or supported by Ruckus Networks.

## Tools

| Tool | What it does |
| --- | --- |
| `list_venues` | Venues |
| `list_aps`, `get_ap` | APs with status, venue, address and client count; radios and LAN ports |
| `list_switches`, `get_switch` | ICX switches with status, venue and details |
| `list_switch_ports`, `get_switch_port` | Ports with link, VLANs, PoE and neighbor; port settings |
| `list_switch_firmware` | Each switch's firmware, the version RUCKUS recommends and planned upgrades |
| `list_switch_backups` | The configuration backups RUCKUS One holds for a switch |
| `list_clients` | Clients: `wireless` or `switch` |
| `list_wifi_networks`, `get_wifi_network` | Wi-Fi networks and their settings |
| `list_events` | What happened to clients, APs, switches and Wi-Fi networks, up to 90 days back |
| `list_alarms` | Active or cleared alarms |
| `ping_from_ap`, `traceroute_from_ap` | Tests run by an AP toward an address you give |
| `reboot_ap` | **Change:** reboots one AP |
| `update_wifi_network` | **Change:** name, SSID, description, on/off, VLAN, password, hidden SSID, client isolation, client limit |
| `set_switch_port` | **Change:** name, on/off, PoE, untagged and tagged VLANs, speed |
| `back_up_switch` | **Change:** saves a backup of one switch's configuration |
| `upgrade_switch_firmware` | **Change:** upgrades one switch, now or in a later time slot |
| `cancel_switch_upgrade` | **Change:** cancels a planned upgrade of one switch |

Apart from backups and upgrades, it can't create anything, and it can't delete anything.

## Requirements

- [uv](https://docs.astral.sh/uv/) (it installs Python 3.11 or later if needed)
- A RUCKUS One tenant where you can create an application token

## Setup

1. In RUCKUS One, go to Administration > Account Management > Settings and click **Add
   Application Token**. The scope decides what the server may do: choose Administrator to make
   changes, or Read-Only for lookups. Copy the client ID and client secret.

2. Clone this repository, then create your credentials file in its folder:

   ```bash
   cp .env.example .env
   chmod 600 .env
   ```

3. Edit `.env`:

   | Variable | Value |
   | --- | --- |
   | `R1_CLIENT_ID` | Client ID of the application token |
   | `R1_CLIENT_SECRET` | Client secret, in single quotes |
   | `R1_TENANT_ID` | The long ID in your dashboard's address, just before `/t/` |
   | `R1_REGION` | `na`, `eu` or `asia` |

4. Add the server to your client, replacing `/path/to/ruckus-one-mcp` with the full path of the
   folder.

   **Claude Code**

   ```bash
   claude mcp add --scope user ruckus-one -- uv --directory /path/to/ruckus-one-mcp run --env-file .env ruckus_one.py
   ```

   **Claude Desktop**, in `claude_desktop_config.json`. If Claude can't find `uv`, use the
   full path that `which uv` prints.

   ```json
   {
     "mcpServers": {
       "ruckus-one": {
         "command": "uv",
         "args": ["--directory", "/path/to/ruckus-one-mcp", "run", "--env-file", ".env", "ruckus_one.py"]
       }
     }
   }
   ```

5. Restart the client. After changing `.env`, restart it again.

## How changes work

- Without `confirm=true`, a change tool changes nothing and returns a preview.
- With it, the tool sends the change. For Wi-Fi networks and ports, it then waits up to a minute
  for RUCKUS One to finish, reads the settings back and reports anything that differs.
- **`confirm` is not a lock:** the AI model sets it. Keep your client's approval prompt on for
  every tool marked **Change** above.
- A Wi-Fi network edit applies in every venue that uses the network. It is refused if RUCKUS One
  doesn't return the current password, because sending the settings back could erase it.
- After a reboot, RUCKUS One can take several minutes to show the AP's new state.

## Upgrading a switch

- The preview shows the current and new versions and which ports are in use. The switch
  restarts, so everything connected through it goes offline, and devices it powers restart too.
- After the restart, the switch may update its PoE firmware too. Until that is done, about 10
  minutes in our test, it powers no devices. Leave the switch powered on.
- Each request is for one switch, never a whole venue. Downgrades are refused.
- RUCKUS One backs up the configuration before it upgrades, and stops if that fails.
- To upgrade later, give a date and a two-hour slot in the venue's time zone. A planned upgrade
  can be cancelled, but not one that has begun.
- Restoring a backup is left to the dashboard.

## Troubleshooting a client

Ask something like "why did my laptop drop off Wi-Fi this morning?" The model can check the
client's connects, disconnects and failed sign-ins with `list_events`, then the AP's events and
alarms for the same time. `ping_from_ap` and `traceroute_from_ap` show what the AP itself can
reach, such as its gateway or DNS server.

RUCKUS One's public API has no lookup for **AI incidents**, so this server can't list them. See
them in the dashboard under AI Assurance, or have RUCKUS One send them to a
[webhook](https://docs.ruckus.cloud/webhooks/incidents).

## Security

- **Limited requests:** apart from signing in, the server can only send the requests listed in
  `READS`, `WRITABLE` and `TESTS` in `ruckus_one.py`. The only AP commands it sends are reboot,
  ping and traceroute. Firmware requests must name exactly one switch.
- **Switch backups:** the server lists them but leaves out their contents, which include password
  hashes and keys.
- **Data goes to your MCP client:** results include device names, MAC and IP addresses, serial
  numbers, usernames and venue addresses, and the client passes them to its AI model.
  Passwords and passphrases in results are hidden, but a new Wi-Fi password that you ask it to
  set does pass through the model.
- **Sign-in failures:** the server stops after one rejected sign-in. Correct `.env` and restart
  it.

## What has been tested

- **On a live tenant (North America):** sign-in; lookups of venues, APs, wireless clients, Wi-Fi
  networks, switches and their ports, firmware and backups, events and alarms; ping and
  traceroute from an AP; changing a Wi-Fi network's description; rebooting an AP; backing up
  a switch and upgrading its firmware (an ICX 7150-C10ZP); and previews of switch port changes.
- **Only against a simulated RUCKUS One:** making switch port changes, scheduling or cancelling an
  upgrade, failed client connections, and the other Wi-Fi network settings.
- **Not tested:** the Europe and Asia regions.

## License

[MIT](LICENSE)
