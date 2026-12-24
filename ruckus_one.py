import asyncio
import ipaddress
import json
import logging
import os
import re
import time
from datetime import datetime, timedelta, timezone
from typing import Any, Literal
from zoneinfo import ZoneInfo

import httpx2
from mcp.server import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import ToolAnnotations

# Initialize MCPServer
mcp = MCPServer(
    "ruckus-one",
    instructions=(
        "Reads and changes a live RUCKUS One tenant. Call a write tool without confirm first: "
        "it changes nothing and returns a preview. Show the user that preview, and pass "
        "confirm=true only after they approve that exact change."
    ),
)

logging.getLogger("httpx2").setLevel(logging.WARNING)
logging.getLogger("httpcore2").setLevel(logging.WARNING)

# Constants
REGIONS = {"na": "ruckus.cloud", "eu": "eu.ruckus.cloud", "asia": "asia.ruckus.cloud"}
V1 = "application/vnd.ruckus.v1+json"  # v1 is the version Ruckus promises to keep
V1_1 = "application/vnd.ruckus.v1.1+json"  # firmware by switch model needs this one
PAGE_SIZE = 500
MAX_PAGES = 20
ACTIVITY_WAIT = 60  # seconds to wait for RUCKUS One to finish a change
ACTIVITY_APPEARS = 15  # seconds until a change that can be followed should be listed
READ_ONLY = ToolAnnotations(read_only_hint=True)
WRITES = ToolAnnotations(read_only_hint=False, destructive_hint=True, idempotent_hint=False)

# The only requests this server may send besides signing in.
ID = r"[0-9A-Za-z:_-]+"
# Reads (the POSTs are searches):
READS = [
    ("POST", re.compile(r"/venues/query")),
    ("POST", re.compile(r"/venues/aps/query")),
    ("POST", re.compile(r"/venues/aps/clients/query")),
    ("POST", re.compile(r"/venues/switches/query")),
    ("POST", re.compile(r"/venues/switches/clients/query")),
    ("POST", re.compile(r"/venues/switches/switchPorts/query")),
    ("POST", re.compile(r"/wifiNetworks/query")),
    ("GET", re.compile(rf"/wifiNetworks/{ID}")),
    ("GET", re.compile(rf"/venues/{ID}/switches/{ID}/portSettings")),
    ("GET", re.compile(rf"/activities/{ID}")),
    ("POST", re.compile(r"/(events|alarms)(/metas)?/query")),
    ("GET", re.compile(r"/switchFirmwares/versions/(default|release)")),
    ("POST", re.compile(r"/switchFirmwares/schedules(/switches)?/query")),
    ("GET", re.compile(rf"/venues/{ID}/switches/{ID}/configBackups")),
]
# Changes. The only things these can create are switch backups and firmware upgrades, and the
# DELETE only cancels a planned upgrade:
WRITABLE = [
    ("PATCH", re.compile(rf"/venues/{ID}/aps/{ID}/systemCommands")),
    ("PUT", re.compile(rf"/wifiNetworks/{ID}")),
    ("PUT", re.compile(rf"/venues/{ID}/switches/{ID}/portSettings")),
    ("POST", re.compile(rf"/venues/{ID}/switches/{ID}/configBackups")),
    ("POST", re.compile(rf"/venues/{ID}/switchFirmwares/schedules")),  # upgrade now
    ("PUT", re.compile(rf"/venues/{ID}/switchFirmwares/schedules")),  # upgrade later
    ("DELETE", re.compile(rf"/venues/{ID}/switchFirmwares/schedules")),
]
# Tests that an AP runs. They send a little traffic but change nothing:
TESTS = [("PATCH", re.compile(rf"/venues/{ID}/aps/{ID}/diagnosisCommands"))]
REBOOT = {"type": "REBOOT"}  # the same request can also factory reset an AP; never send that

VENUE_FIELDS = [
    "name", "id", "description", "addressLine", "city", "country", "timeZone",
    "wifiFirmwareVersion", "isApFirmwareUpToDate", "switchProfileName", "isEnforced",
]
AP_FIELDS = [
    "name", "serialNumber", "macAddress", "model", "status", "statusSeverity",
    "healthStatus", "venueId", "apGroupId", "networkStatus", "firmwareVersion",
    "clientCount", "tags", "uptime", "lastSeenTime",
]
AP_DETAIL_FIELDS = AP_FIELDS + [
    "radioStatuses", "lanPortStatuses", "poePort", "poePortStatus", "meshEnabled", "meshRole",
    "switchSerialNumber", "afcStatus", "supportSecureBoot", "lastUpdatedTime",
]
SWITCH_FIELDS = [
    "name", "id", "serialNumber", "switchMac", "model", "ipAddress", "deviceStatus",
    "venueName", "venueId", "firmwareVersion", "uptime", "clientCount", "alerts",
    "numOfPorts", "numOfUnits", "isStack", "syncedSwitchConfig", "operationalWarning",
]
SWITCH_DETAIL_FIELDS = SWITCH_FIELDS + [
    "switchName", "provisionName", "configReady", "configConflict", "cliApplied", "cloudPort",
    "cpu", "memory", "extIp", "subnetMask", "defaultGateway", "dns", "staticOrDynamic",
    "poeTotal", "poeFree", "poeUtilization", "stackMembers", "unitSerialNumbers", "tags",
    "switchGroupLevelOneName", "powerSupplyGroups", "fanGroups", "lastUpdTime",
]
PORT_FIELDS = [
    "switchName", "portIdentifier", "name", "status", "adminStatus", "portSpeed",
    "portSpeedConfig", "unTaggedVlan", "vlanIds", "poeEnabled", "poeUsed", "neighborName",
    "neighborMacAddress", "cloudPort", "lagName", "switchPortProfileName", "opticsType",
    "tags", "switchMac", "switchSerial", "venueId",
]
NETWORK_FIELDS = [
    "name", "id", "ssid", "description", "nwType", "nwSubType", "securityProtocol", "vlan",
    "clientCount", "apCount", "isEnforced", "venueApGroups",
]
CLIENT_SOURCES = {
    "wireless": ("/venues/aps/clients/query", [
        "hostname", "alias", "macAddress", "ipAddress", "ipv6Address", "username", "osType",
        "deviceType", "modelName", "band", "networkInformation", "apInformation",
        "venueInformation", "radioStatus", "signalStatus", "trafficStatus", "connectedTime",
    ]),
    "switch": ("/venues/switches/clients/query", [
        "clientName", "dhcpClientHostName", "clientDesc", "clientMac", "clientIpv4Addr",
        "clientIpv6Addr", "clientType", "dhcpClientOsVendorName", "clientVlan", "vlanName",
        "switchName", "switchPort", "switchId", "clientAuthType", "isRuckusAP", "venueName",
    ]),
}
EVENT_FIELDS = [
    "id", "eventId", "name", "message", "event_datetime", "entity_type", "severity",
    "reason", "detailedDescription", "clientMac", "hostname", "userName", "clientIP",
    "ipAddress", "ssid", "radio", "receivedSignalStrength", "sessionDuration", "apMac",
    "macAddress", "serialNumber", "venueId", "portList", "authenticationType",
]
ALARM_FIELDS = [
    "id", "name", "message", "startTime", "clearTime", "entityType", "severity", "reason",
    "clientMac", "hostname", "ssid", "apMac", "switchMacAddress", "serialNumber", "ipAddress",
    "venueId",
]
# Names that events and alarms refer to only by ID, looked up separately
RELATED_NAMES = ["venueName", "apName", "networkName", "switchName"]
Source = Literal["all", "client", "ap", "switch", "network"]
# What a port update accepts. It takes the whole set, so set_switch_port sends the current
# values back along with the changed ones.
PORT_SETTINGS = [
    "id", "ports", "name", "portSpeed", "poeClass", "poeBudget", "poePriority", "poeEnable",
    "poeCapability", "portEnable", "portProtected", "dhcpSnoopingTrust", "arpInspectionTrust",
    "ipv6NdInspectionTrust", "rstpAdminEdgePort", "adminPtToPt", "stpBpduGuard",
    "stpRootGuard", "ipsg", "lldpEnable", "lldpQos", "taggedVlans", "untaggedVlan",
    "voiceVlan", "ingressAcl", "egressAcl", "tags", "flexibleAuthenticationEnabled",
    "authenticationType", "authenticationCustomize", "authenticationProfileId",
    "changeAuthOrder", "dot1xPortControl", "authDefaultVlan", "restrictedVlan",
    "criticalVlan", "guestVlan", "authFailAction", "authTimeoutAction",
    "switchPortProfileId", "portSecurity", "portSecurityMaxEntries", "switchMacAcl",
    "poeScheduler",
]
# A backup's "config" holds password hashes and keys, so it is never returned
BACKUP_FIELDS = ["id", "name", "createdDate", "backupType", "status", "firmwareVersionAtBackup"]
TimeSlot = Literal[
    "00:00-02:00", "02:00-04:00", "04:00-06:00", "06:00-08:00", "08:00-10:00", "10:00-12:00",
    "12:00-14:00", "14:00-16:00", "16:00-18:00", "18:00-20:00", "20:00-22:00", "22:00-00:00",
]
PortSpeed = Literal[
    "AUTO", "TEN_M_FULL", "TEN_M_HALF", "ONE_HUNDRED_M_FULL", "ONE_HUNDRED_M_HALF",
    "ONE_G_FULL", "ONE_G_FULL_MASTER", "ONE_G_FULL_SLAVE", "TWO_POINT_FIVE_G_FULL",
    "TWO_POINT_FIVE_G_FULL_MASTER", "TWO_POINT_FIVE_G_FULL_SLAVE", "FIVE_G_FULL",
    "FIVE_G_FULL_MASTER", "FIVE_G_FULL_SLAVE", "TEN_G_FULL", "TEN_G_FULL_MASTER",
    "TEN_G_FULL_SLAVE", "TWENTY_FIVE_G_FULL", "FORTY_G_FULL", "ONE_HUNDRED_G_FULL", "OPTIC",
]
# Read-only fields of a Wi-Fi network, which an update must leave out
NETWORK_READ_ONLY = {"isEnforced", "isOweMaster", "owePairNetworkId"}
SECRET = re.compile(r"pass(word|phrase)|secret|wepHexKey|portalKey|sharedKey|privateKey", re.I)
UNORDERED = {"taggedVlans", "ports"}


class RuckusOne:
    """Minimal RUCKUS One client limited to the READS and WRITABLE requests."""

    def __init__(self) -> None:
        self.http: httpx2.AsyncClient | None = None
        self.domain = ""
        self.token: str | None = None
        self.expires = 0.0
        self.login_rejected = False
        self.lock = asyncio.Lock()

    async def send(self, method: str, url: str, **kwargs: Any) -> httpx2.Response:
        if self.http is None:
            region = os.environ.get("R1_REGION", "na").strip().lower() or "na"
            if region not in REGIONS:
                raise ToolError("R1_REGION must be na, eu or asia.")
            self.domain = REGIONS[region]
            self.http = httpx2.AsyncClient(timeout=30.0, trust_env=False, follow_redirects=False)
        host = f"https://{self.domain}" if url.startswith("/oauth2/") else f"https://api.{self.domain}"
        if url.endswith("/diagnosisCommands"):
            kwargs["timeout"] = 90.0  # the answer comes only when the test is done
        try:
            return await self.http.request(method, host + url, **kwargs)
        except httpx2.HTTPError as e:
            unsure = ""
            changing = method in ("PUT", "PATCH", "DELETE") or (
                method == "POST" and url.endswith(("/configBackups", "/switchFirmwares/schedules"))
            )
            if changing and not url.endswith("/diagnosisCommands"):
                unsure = " The change may or may not have been made; check before trying again."
            raise ToolError(f"No answer from RUCKUS One ({type(e).__name__}).{unsure}") from None

    async def sign_in(self, stale: str | None) -> str:
        async with self.lock:
            if self.token and self.token != stale and time.monotonic() < self.expires:
                return self.token
            if self.login_rejected:
                raise ToolError(
                    "RUCKUS One rejected the sign-in earlier. Correct the settings in .env, "
                    "then restart this server."
                )
            tenant, client, secret = (
                os.environ.get(k, "").strip()
                for k in ("R1_TENANT_ID", "R1_CLIENT_ID", "R1_CLIENT_SECRET")
            )
            if not (tenant and client and secret):
                raise ToolError(
                    "R1_TENANT_ID, R1_CLIENT_ID and R1_CLIENT_SECRET must all be set in .env."
                )
            if not re.fullmatch(r"[0-9A-Za-z-]+", tenant):
                raise ToolError("R1_TENANT_ID must be only the ID from the dashboard address.")
            response = await self.send(
                "POST", f"/oauth2/token/{tenant}",
                data={
                    "grant_type": "client_credentials",
                    "client_id": client,
                    "client_secret": secret,
                },
            )
            status = response.status_code
            if status == 429 or status >= 500:
                raise ToolError(f"RUCKUS One could not sign in just now (HTTP {status}).")
            try:
                data = response.json()
            except ValueError:
                data = None
            token = data.get("access_token") if isinstance(data, dict) else None
            if not response.is_success or not token:
                self.login_rejected = True
                raise ToolError(
                    f"RUCKUS One rejected the sign-in (HTTP {status}). Check the client ID, "
                    "client secret, tenant ID and region in .env, then restart this server."
                )
            self.token = token
            self.expires = time.monotonic() + max(60, int(data.get("expires_in") or 3600) - 60)
            return token

    async def request(
        self, allowed: list, method: str, path: str, body: Any = None
    ) -> httpx2.Response:
        if not any(method == m and p.fullmatch(path) for m, p in allowed):
            raise ToolError(f"{method} {path} is not on this server's list of allowed requests.")
        if path.endswith("/systemCommands") and body != REBOOT:
            raise ToolError("Reboot is the only AP command this server may send.")
        if path.endswith("/diagnosisCommands") and body.get("type") not in ("PING", "TRACE_ROUTE"):
            raise ToolError("Ping and traceroute are the only AP tests this server may run.")
        if path.endswith("/switchFirmwares/schedules") and len(body.get("switchIds") or []) != 1:
            # Without switchIds, RUCKUS One would upgrade every switch in the venue
            raise ToolError("A firmware request must name exactly one switch.")
        firmware = "/switchFirmwares/" in path and method != "DELETE"
        media = V1_1 if firmware else V1
        token = await self.sign_in(None)
        response = await self.send(method, path, **self.options(token, body, media))
        if response.status_code == 401:
            token = await self.sign_in(token)
            response = await self.send(method, path, **self.options(token, body, media))
        return response

    @staticmethod
    def options(token: str, body: Any, media: str = V1) -> dict[str, Any]:
        headers = {"Authorization": f"Bearer {token}", "Accept": media}
        if body is None:
            return {"headers": headers}
        return {"headers": headers | {"Content-Type": media}, "json": body}

    async def read(self, method: str, path: str, body: Any = None) -> Any:
        # The events service answers 500 now and then when it is busy
        retry = {429, 500} if path.startswith(("/events/", "/alarms/")) else {429}
        for wait in (1, 2, 4, None):
            response = await self.request(READS, method, path, body)
            if response.status_code not in retry or wait is None:
                break
            await asyncio.sleep(wait)
        return check(response)

    async def write(self, method: str, path: str, body: Any) -> str | None:
        """Send one change, once, and return its request ID if there is one."""
        data = check(await self.request(WRITABLE, method, path, body))
        return data.get("requestId") if isinstance(data, dict) else None

    async def query(
        self, path: str, fields: list[str], filters: dict[str, Any] | None = None
    ) -> tuple[list[dict[str, Any]], bool]:
        """Read every page of a search. The flag is False if the page cap cut it short."""
        rows: list[dict[str, Any]] = []
        for page in range(1, MAX_PAGES + 1):
            body: dict[str, Any] = {"fields": fields, "page": page, "pageSize": PAGE_SIZE}
            if filters:
                body["filters"] = filters
            data = await self.read("POST", path, body)
            if not isinstance(data, dict):
                raise ToolError("RUCKUS One's answer was not in the expected format.")
            batch = data.get("data") or []
            for row in batch:
                if "timezone" in row:  # asked for as timeZone, but answered as timezone
                    row["timeZone"] = row.pop("timezone")
            rows += batch
            total = data.get("totalCount")
            if total is None and path.startswith(("/events/", "/alarms/")):
                # These searches can fail with an empty page instead of an error
                raise ToolError(
                    "RUCKUS One did not run this search. Try again, or use a shorter period."
                )
            if not batch or (len(rows) >= total if total is not None else len(batch) < PAGE_SIZE):
                return rows, True
        return rows, False

    async def wait_for(self, request_id: str) -> tuple[str, str | None]:
        """Follow a change until RUCKUS One finishes it. Returns its status and any error."""
        started = time.monotonic()
        deadline = started + ACTIVITY_WAIT
        status, error = "UNKNOWN", None
        while time.monotonic() < deadline:
            await asyncio.sleep(2)
            try:
                data = await self.read("GET", f"/activities/{request_id}")
            except ToolError as e:  # the activity can take a moment to appear
                error = str(e)
                if "HTTP 404" in error and time.monotonic() - started > ACTIVITY_APPEARS:
                    return "UNKNOWN", None  # switch backups and upgrades never get one
                continue
            status, error = str(data.get("status") or "UNKNOWN"), None
            if status not in ("PENDING", "INPROGRESS", "UNKNOWN"):
                if status != "SUCCESS":
                    steps = [s.get("error") for s in data.get("steps") or [] if s.get("error")]
                    error = str(data.get("error") or "; ".join(map(str, steps)) or "no details")
                break
        return status, error


def check(response: httpx2.Response) -> Any:
    """Return the JSON body, or None if there is none. Raise a readable error on failure."""
    try:
        data = response.json()
    except ValueError:
        data = None
    if response.is_success:
        return data
    details = []
    if isinstance(data, dict):
        errors = data.get("errors") or data.get("error")
        for e in errors if isinstance(errors, list) else [errors]:
            if isinstance(e, dict):
                details += [str(e[k]) for k in ("code", "message", "reason") if e.get(k)]
            elif e:
                details.append(str(e))
        if data.get("message"):
            details.append(str(data["message"]))
    hint = ""
    if response.status_code == 403:
        hint = " The application token's scope may not allow this."
    raise ToolError(
        f"RUCKUS One answered HTTP {response.status_code}: "
        f"{': '.join(details) or 'no details'}.{hint}"
    )


def hide_secrets(value: Any) -> Any:
    if isinstance(value, dict):
        return {
            k: "(hidden)" if SECRET.search(k) and isinstance(v, str) and v else hide_secrets(v)
            for k, v in value.items()
        }
    if isinstance(value, list):
        return [hide_secrets(v) for v in value]
    return value


def without_nulls(value: Any) -> Any:
    if isinstance(value, dict):
        return {k: without_nulls(v) for k, v in value.items() if v is not None}
    if isinstance(value, list):
        return [without_nulls(v) for v in value]
    return value


def tidy(row: dict[str, Any], fields: list[str] | None = None) -> dict[str, Any]:
    """Keep the useful fields, drop empty ones, and make millisecond timestamps readable."""
    out = {}
    for key in fields or row:
        value = without_nulls(row.get(key))
        if value is None or value in ("", [], {}):
            continue
        if key.lower().endswith("time") and re.fullmatch(r"\d{13}", str(value)):
            when = datetime.fromtimestamp(int(value) / 1000).astimezone()
            value = when.isoformat(timespec="seconds")
        out[key] = value
    return hide_secrets(out)


def text_of(value: Any) -> str:
    if isinstance(value, dict):
        return " ".join(text_of(v) for v in value.values())
    if isinstance(value, list):
        return " ".join(text_of(v) for v in value)
    return "" if value is None else str(value)


def matches(row: dict[str, Any], search: str | None) -> bool:
    return not search or any(search.lower() in text_of(v).lower() for v in row.values())


def result(
    rows: list[dict], complete: bool, matched: list[dict], fields: list[str], limit: int
) -> dict[str, Any]:
    shown = [tidy(r, fields) for r in matched[: max(1, limit)]]
    out: dict[str, Any] = {"total": len(rows), "matched": len(matched), "returned": len(shown)}
    if not complete:
        out["warning"] = f"Only the first {len(rows)} records were read; counts are partial."
    out["items"] = shown
    return out


def count_by(rows: list[dict[str, Any]], key: str) -> dict[str, int]:
    counts: dict[str, int] = {}
    for row in rows:
        value = str(row.get(key) or "Unknown")
        counts[value] = counts.get(value, 0) + 1
    return counts


def ap_online(ap: dict[str, Any]) -> bool:
    # Statuses look like 2_00_Operational; the first digit is the severity group
    return str(ap.get("status") or "").startswith("2_")


def switch_online(switch: dict[str, Any]) -> bool:
    return str(switch.get("deviceStatus") or "").upper() == "ONLINE"


def flatten(value: Any, prefix: str = "") -> dict[str, Any]:
    if isinstance(value, dict):
        out = {}
        for key, item in value.items():
            out |= flatten(item, f"{prefix}{key}.")
        return out
    return {prefix[:-1]: value}


def changes(before: dict[str, Any], after: dict[str, Any]) -> dict[str, dict[str, Any]]:
    """Name every setting that differs, without showing passphrases."""
    old, new = flatten(before), flatten(after)
    out = {}
    for key in sorted(old.keys() | new.keys()):
        last = key.rsplit(".", 1)[-1]
        a, b = old.get(key), new.get(key)
        if last in UNORDERED:
            a, b = (sorted(map(str, v)) if isinstance(v, list) else v for v in (a, b))
        # Treat missing, null and empty as the same
        a, b = (None if v in ("", [], {}, "__NULL") else v for v in (a, b))
        if a == b:
            continue
        out[key] = {"to": "(new passphrase)"} if SECRET.search(last) else {"from": a, "to": b}
    return out


def overlay(base: dict[str, Any], change: dict[str, Any]) -> dict[str, Any]:
    out = dict(base)
    for key, value in change.items():
        old = out.get(key)
        both = isinstance(value, dict) and isinstance(old, dict)
        out[key] = overlay(old, value) if both else value
    return out


r1 = RuckusOne()


async def venue_names() -> dict[str, str]:
    rows, _ = await r1.query("/venues/query", ["id", "name"])
    return {str(r.get("id")): str(r.get("name")) for r in rows}


async def apply_change(
    target: dict[str, Any], path: str, body: dict[str, Any], before: dict[str, Any],
    expected: dict[str, Any], read_back: Any, confirm: bool, warnings: list[str],
) -> dict[str, Any]:
    """Preview a settings change, or make it, wait for it and read the settings back."""
    planned = changes(before, expected)
    out: dict[str, Any] = {"target": target, "changes": planned}
    if warnings:
        out["warnings"] = warnings
    if not planned:
        return {"result": "Nothing to change: these settings are already in place.", **out}
    if not confirm:
        return {"result": "PREVIEW ONLY. Nothing was changed.", **out}
    request_id = await r1.write("PUT", path, body)
    if request_id:
        status, error = await r1.wait_for(request_id)
        out["request_status"] = status
        if status in ("FAIL", "CANCELLED", "PARTIAL_SUCCESS"):
            out["error"] = error
    try:
        after = await read_back()
    except ToolError as e:
        return {"result": f"RUCKUS One accepted the change, but reading it back failed: {e}",
                **out}
    wrong = sorted(k for k in changes(after, expected) if k in planned)
    other = {k: v for k, v in changes(expected, after).items() if k not in planned}
    if out.get("error"):
        out["result"] = "RUCKUS One reported a problem with the change."
    elif wrong:
        out["result"] = "RUCKUS One accepted the change but does not show all of it yet."
    else:
        out["result"] = "Changed, and RUCKUS One now shows the new settings."
    if wrong:
        out["not_applied"] = wrong
    if other:
        out["other_settings_that_changed"] = other
    return hide_secrets(out)


@mcp.tool(annotations=READ_ONLY)
async def list_venues(search: str | None = None, limit: int = 100) -> dict[str, Any]:
    """List venues, the sites that hold APs and switches.

    Args:
        search: Text to find in any returned field, such as a name or city
        limit: Most venues to return; "matched" always gives the full number
    """
    rows, complete = await r1.query("/venues/query", VENUE_FIELDS)
    return result(rows, complete, [r for r in rows if matches(r, search)], VENUE_FIELDS, limit)


@mcp.tool(annotations=READ_ONLY)
async def list_aps(
    status: Literal["online", "offline", "all"] = "all",
    search: str | None = None,
    limit: int = 100,
) -> dict[str, Any]:
    """List access points and their status, with counts by status for all APs.

    Args:
        status: Which APs to list. "offline" is every AP that is not operational, including
            ones that were never set up.
        search: Text to find in any returned field, such as a name, serial, MAC, IP or venue
        limit: Most APs to return; "matched" always gives the full number
    """
    rows, complete = await r1.query("/venues/aps/query", AP_FIELDS)
    venues = await venue_names() if rows else {}
    for row in rows:
        row["venueName"] = venues.get(str(row.get("venueId")))
    matched = [
        r for r in rows
        if (status == "all" or ap_online(r) == (status == "online")) and matches(r, search)
    ]
    fields = ["name", "venueName", *AP_FIELDS[1:]]
    return {"status_counts": count_by(rows, "status"),
            **result(rows, complete, matched, fields, limit)}


async def find_ap(serial_number: str) -> dict[str, Any]:
    serial = serial_number.strip()
    rows, _ = await r1.query("/venues/aps/query", AP_DETAIL_FIELDS, {"serialNumber": [serial]})
    found = [r for r in rows if str(r.get("serialNumber") or "").upper() == serial.upper()]
    if len(found) != 1:
        raise ToolError(f"No AP has serial number {serial}. Use serialNumber from list_aps.")
    found[0]["venueName"] = (await venue_names()).get(str(found[0].get("venueId")))
    return found[0]


@mcp.tool(annotations=READ_ONLY)
async def get_ap(serial_number: str) -> dict[str, Any]:
    """Get the detailed status of one access point, including its radios and LAN ports.

    Args:
        serial_number: serialNumber in list_aps
    """
    return tidy(await find_ap(serial_number), ["name", "venueName", *AP_DETAIL_FIELDS[1:]])


@mcp.tool(annotations=READ_ONLY)
async def list_switches(
    status: Literal["online", "offline", "all"] = "all",
    search: str | None = None,
    limit: int = 100,
) -> dict[str, Any]:
    """List ICX switches and their status, with counts by status for all switches.

    Args:
        status: Which switches to list. "offline" is every switch that is not online.
        search: Text to find in any returned field, such as a name, serial, IP or venue
        limit: Most switches to return; "matched" always gives the full number
    """
    rows, complete = await r1.query("/venues/switches/query", SWITCH_FIELDS)
    matched = [
        r for r in rows
        if (status == "all" or switch_online(r) == (status == "online")) and matches(r, search)
    ]
    return {"status_counts": count_by(rows, "deviceStatus"),
            **result(rows, complete, matched, SWITCH_FIELDS, limit)}


async def find_switch(switch_id: str) -> dict[str, Any]:
    wanted = switch_id.strip().upper()
    rows, _ = await r1.query("/venues/switches/query", SWITCH_DETAIL_FIELDS)
    found = [r for r in rows if str(r.get("id") or "").upper() == wanted]
    if len(found) != 1:
        raise ToolError(f"No switch has id {switch_id}. Use id from list_switches.")
    return found[0]


@mcp.tool(annotations=READ_ONLY)
async def get_switch(switch_id: str) -> dict[str, Any]:
    """Get the detailed status of one ICX switch.

    Args:
        switch_id: The switch's id (id in list_switches)
    """
    return tidy(await find_switch(switch_id), SWITCH_DETAIL_FIELDS)


def model_group(model: str) -> str:
    """The group RUCKUS One releases firmware for, such as ICX71 for an ICX7150-C10ZP."""
    group = model.upper()[:5]
    return group if group in ("ICX71", "ICX81", "ICX82") else "ICX7X"


def version_key(version: Any) -> tuple[int, str, int] | None:
    """Make versions such as 10010g_cd11_rc214 or 10010h05_rc202 comparable."""
    found = re.fullmatch(
        r"(?:[A-Z]{3,})?(\d{4,})([a-z]*)(\d{2})?(?:_cd(\d+))?(?:_(?:rc|b)\d+)?(?:\.bin)?",
        str(version or ""),
    )
    return (int(found[1]), found[2], int(found[3] or found[4] or 0)) if found else None


def newer(version: Any, than: Any) -> bool | None:
    a, b = version_key(version), version_key(than)
    return a > b if a and b else None


async def firmware_offers() -> dict[str, dict[str, Any]]:
    """By model group: the recommended version, special cases and every version on offer."""
    offers: dict[str, dict[str, Any]] = {}
    for kind in ("default", "release"):
        for row in await r1.read("GET", f"/switchFirmwares/versions/{kind}") or []:
            offer = offers.setdefault(str(row.get("modelGroup")), {"available": []})
            ids = [v["id"] for v in row.get("versions") or [] if v.get("id")]
            if kind == "default":
                offer["recommended"] = ids[0] if ids else None
                offer["special"] = row.get("specialModel") or {}
            offer["available"] += [i for i in ids if i not in offer["available"]]
    return offers


def recommended_for(switch: dict[str, Any], offers: dict[str, dict[str, Any]]) -> str | None:
    offer = offers.get(model_group(str(switch.get("model") or "")), {})
    special = offer.get("special") or {}
    wanted = str(special.get("model") or "").replace("_", "-").upper()
    models = [switch.get("model"), *(switch.get("stackMemberModels") or [])]
    if wanted and any(str(m or "").upper().startswith(wanted) for m in models):
        return special.get("version")
    return offer.get("recommended")


async def firmware_rows() -> list[dict[str, Any]]:
    rows = await r1.read("POST", "/switchFirmwares/schedules/switches/query", {})
    if not isinstance(rows, list):
        raise ToolError("RUCKUS One's answer was not in the expected format.")
    return rows


async def find_firmware(switch_id: str) -> dict[str, Any]:
    wanted = switch_id.strip().upper()
    found = [r for r in await firmware_rows() if str(r.get("switchId") or "").upper() == wanted]
    if len(found) != 1:
        raise ToolError(f"No switch has id {switch_id}. Use id from list_switches.")
    return found[0]


def planned_upgrade(row: dict[str, Any]) -> dict[str, Any] | None:
    plan = row.get("switchNextSchedule") or row.get("venueNextSchedule")
    if not plan:
        return None
    group = model_group(str(row.get("model") or ""))
    versions = [
        v.get("version") for v in plan.get("supportModelGroupVersions") or []
        if v.get("modelGroup") == group
    ]
    slot = plan.get("timeSlot") or {}
    return {
        "start": slot.get("startDateTime"), "end": slot.get("endDateTime"),
        "version": plan.get("version") or (versions[0] if versions else None),
        "set_for": "this switch" if row.get("switchNextSchedule") else "the whole venue",
    }


@mcp.tool(annotations=READ_ONLY)
async def list_switch_firmware(search: str | None = None, limit: int = 100) -> dict[str, Any]:
    """List each switch's firmware, the version RUCKUS recommends for it, and planned upgrades.

    Use it to see what needs an upgrade, and to follow one that is running.

    Args:
        search: Text to find in any returned field, such as a switch name, model or venue
        limit: Most switches to return; "matched" always gives the full number
    """
    rows = await firmware_rows()
    offers = await firmware_offers()
    for row in rows:
        row["recommendedFirmware"] = recommended_for(row, offers)
        row["updateAvailable"] = newer(row["recommendedFirmware"], row.get("currentFirmware"))
        row["plannedUpgrade"] = planned_upgrade(row)
        row["otherVersions"] = [
            v for v in offers.get(model_group(str(row.get("model") or "")), {}).get("available", [])
            if v != row["recommendedFirmware"]
        ]
    fields = ["switchName", "switchId", "model", "venueName", "switchStatus", "currentFirmware",
              "recommendedFirmware", "updateAvailable", "otherVersions", "fwStatus",
              "plannedUpgrade"]
    return result(rows, True, [r for r in rows if matches(r, search)], fields, limit)


async def backups_of(switch: dict[str, Any]) -> list[dict[str, Any]]:
    path = f"/venues/{switch['venueId']}/switches/{switch['id']}/configBackups"
    rows = await r1.read("GET", path) or []
    rows.sort(key=lambda r: str(r.get("createdDate") or ""), reverse=True)
    return [tidy(r, BACKUP_FIELDS) for r in rows]


@mcp.tool(annotations=READ_ONLY)
async def list_switch_backups(switch_id: str) -> dict[str, Any]:
    """List the configuration backups RUCKUS One holds for one switch, newest first.

    The configurations themselves are not returned, because they contain password hashes.

    Args:
        switch_id: The switch's id (id in list_switches)
    """
    switch = await find_switch(switch_id)
    return {"switch": switch.get("name"), "backups": await backups_of(switch)}


def on_switch(port: dict[str, Any], switch: dict[str, Any]) -> bool:
    serials = [switch.get("serialNumber"), *str(switch.get("unitSerialNumbers") or "").split(",")]
    macs = {str(v).upper() for v in (switch.get("switchMac"), switch.get("id")) if v}
    return (
        str(port.get("switchMac") or "").upper() in macs
        or str(port.get("switchSerial") or "").strip() in {str(s).strip() for s in serials if s}
    )


@mcp.tool(annotations=READ_ONLY)
async def list_switch_ports(
    switch_id: str | None = None, search: str | None = None, limit: int = 100
) -> dict[str, Any]:
    """List ICX switch ports with link status, VLANs, PoE and neighbor.

    Args:
        switch_id: Only ports of this switch (id in list_switches)
        search: Text to find in any returned field, such as a port, VLAN or neighbor
        limit: Most ports to return; "matched" always gives the full number
    """
    switch = await find_switch(switch_id) if switch_id else None
    rows, complete = await r1.query("/venues/switches/switchPorts/query", PORT_FIELDS)
    if switch:
        rows = [r for r in rows if on_switch(r, switch)]
    return result(rows, complete, [r for r in rows if matches(r, search)], PORT_FIELDS, limit)


async def find_port(switch: dict[str, Any], port: str) -> dict[str, Any]:
    """Return the current settings of one port."""
    path = f"/venues/{switch['venueId']}/switches/{switch['id']}/portSettings"
    rows = await r1.read("GET", path)
    found = [
        r for r in rows or [] if port in (r.get("ports") or []) or port == r.get("port")
    ]
    if len(found) != 1:
        raise ToolError(
            f"Found {len(found)} ports {port} on this switch. Use portIdentifier from "
            "list_switch_ports, such as 1/1/8."
        )
    return found[0]


@mcp.tool(annotations=READ_ONLY)
async def get_switch_port(switch_id: str, port: str) -> dict[str, Any]:
    """Get the configured settings of one switch port.

    Args:
        switch_id: The switch's id (id in list_switches)
        port: Port in unit/slot/port form, such as 1/1/8
    """
    return tidy(await find_port(await find_switch(switch_id), port.strip()))


@mcp.tool(annotations=READ_ONLY)
async def list_clients(
    connection: Literal["wireless", "switch"] = "wireless",
    search: str | None = None,
    limit: int = 100,
) -> dict[str, Any]:
    """List client devices.

    Args:
        connection: "wireless" for Wi-Fi clients, "switch" for devices on ICX switch ports
        search: Text to find in any returned field, such as a hostname, MAC, IP, SSID, AP
            name or switch name
        limit: Most clients to return; "matched" always gives the full number
    """
    path, fields = CLIENT_SOURCES[connection]
    rows, complete = await r1.query(path, fields)
    return result(rows, complete, [r for r in rows if matches(r, search)], fields, limit)


@mcp.tool(annotations=READ_ONLY)
async def list_wifi_networks(search: str | None = None, limit: int = 100) -> dict[str, Any]:
    """List Wi-Fi networks and the venues they are active in.

    Args:
        search: Text to find in any returned field, such as a name, SSID or venue
        limit: Most networks to return; "matched" always gives the full number
    """
    rows, complete = await r1.query("/wifiNetworks/query", NETWORK_FIELDS)
    venues = await venue_names() if rows else {}
    for row in rows:
        ids = [str(g.get("venueId")) for g in row.pop("venueApGroups", None) or []]
        row["venues"] = sorted({venues.get(i, i) for i in ids})
    fields = [*NETWORK_FIELDS[:-1], "venues"]
    return result(rows, complete, [r for r in rows if matches(r, search)], fields, limit)


def render(row: dict[str, Any]) -> str | None:
    """Fill in the placeholders of an event or alarm message, such as @@apName."""
    raw = row.get("message")
    try:
        parsed = json.loads(raw)
        template = parsed["message_template"]
    except (TypeError, ValueError, KeyError):
        return raw
    data = parsed.get("data") if isinstance(parsed.get("data"), dict) else {}
    client = row.get("hostname") or row.get("userName") or row.get("clientMac")

    def value(match: re.Match) -> str:
        key = match[1]
        known = row.get(key) or data.get(key) or (client if key == "clientName" else None)
        return str(known) if isinstance(known, (str, int, float)) else f"({key} not given)"

    return re.sub(r"(?:@@|%%)(\w+)", value, str(template))


def same_text(search: str | None) -> str | None:
    """Write a full MAC address the way RUCKUS One does, whatever its separators."""
    digits = re.sub(r"[:.\-]", "", (search or "").strip())
    if re.fullmatch(r"[0-9A-Fa-f]{12}", digits):
        return ":".join(digits[i : i + 2] for i in range(0, 12, 2))
    return search


async def with_names(
    path: str, rows: list[dict[str, Any]], filters: dict[str, Any]
) -> list[dict[str, Any]]:
    """Add the related names and a readable message to events or alarms."""
    names: dict[str, dict[str, Any]] = {}
    for start in range(0, len(rows), 200):
        ids = [r["id"] for r in rows[start : start + 200]]
        data = await r1.read(
            "POST", path, {"fields": RELATED_NAMES, "filters": {"id": ids, **filters}}
        )
        names |= {n["id"]: n for n in (data or {}).get("data") or [] if n.get("id")}
    for row in rows:
        found = names.get(row["id"], {})
        # For an AP's events, RUCKUS One gives the AP's serial number as the switch name
        row |= {
            k: found[k] for k in RELATED_NAMES
            if found.get(k) and found[k] != row.get("serialNumber")
        }
        row["message"] = render(row)
    return rows


@mcp.tool(annotations=READ_ONLY)
async def list_events(
    source: Source = "all",
    hours: float = 24,
    search: str | None = None,
    severity: list[Literal["Critical", "Major", "Minor", "Warning", "Info"]] | None = None,
    limit: int = 50,
) -> dict[str, Any]:
    """List what happened to clients, APs, switches and Wi-Fi networks, newest first.

    Use it to find out why a client could not connect or dropped: look at the client's events,
    then at its AP's events for the same time.

    Args:
        source: "client" for connects, disconnects, roaming and failed sign-ins or addresses,
            "ap" for reboots, disconnects and channel changes, "switch" for ports and status,
            "network" for changes to Wi-Fi networks. "all" is these four.
        hours: How far back to look, up to 2160 (90 days)
        search: Text to find in any returned field, such as a client MAC, hostname, AP name,
            SSID or venue
        severity: Only these severities. Many client failures are only Info.
        limit: Most events to return; "matched" always gives the full number
    """
    if not 0 < hours <= 2160:
        raise ToolError("hours must be more than 0 and at most 2160 (90 days).")
    now = datetime.now(timezone.utc)
    period = {
        "fromTime": (now - timedelta(hours=hours)).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "toTime": now.strftime("%Y-%m-%dT%H:%M:%SZ"),
    }
    sources = ["CLIENT", "AP", "SWITCH", "NETWORK"] if source == "all" else [source.upper()]
    filters: dict[str, Any] = {"entity_type": sources, **period}
    if severity:
        filters["severity"] = severity
    rows, complete = await r1.query("/events/query", EVENT_FIELDS, filters)
    shown = max(1, limit)
    named = await with_names("/events/metas/query", rows if search else rows[:shown], period)
    matched = [r for r in named if matches(r, same_text(search))] if search else rows
    for row in matched[:shown]:
        try:
            when = datetime.fromisoformat(str(row["event_datetime"])).astimezone()
            row["time"] = when.isoformat(timespec="seconds")
        except (KeyError, ValueError):
            row["time"] = row.get("event_datetime")
    fields = ["time", "message", "name", "severity", "entity_type", *EVENT_FIELDS[7:],
              *RELATED_NAMES]
    fields.remove("venueId")
    return {"since": period["fromTime"], "event_counts": count_by(matched, "name"),
            **result(rows, complete, matched, fields, shown)}


@mcp.tool(annotations=READ_ONLY)
async def list_alarms(
    status: Literal["active", "cleared"] = "active",
    source: Source = "all",
    search: str | None = None,
    limit: int = 50,
) -> dict[str, Any]:
    """List alarms, the problems RUCKUS One flags for attention, newest first.

    Clients rarely raise alarms, so use list_events for client problems.

    Args:
        status: "active" for problems that are still open, "cleared" for past ones
        source: Only alarms about this kind of thing; "all" is every alarm
        search: Text to find in any returned field, such as an AP name, serial or venue
        limit: Most alarms to return; "matched" always gives the full number
    """
    kind = {"alarmType": ["new" if status == "active" else "clear"]}
    rows, complete = await r1.query("/alarms/query", ALARM_FIELDS, kind)
    if source != "all":
        rows = [r for r in rows if str(r.get("entityType") or "").upper() == source.upper()]
    shown = max(1, limit)
    named = await with_names("/alarms/metas/query", rows if search else rows[:shown], kind)
    matched = [r for r in named if matches(r, same_text(search))] if search else rows
    fields = ["startTime", "clearTime", "clearedBy", "message", "name", "severity",
              "entityType", *ALARM_FIELDS[7:-1], *RELATED_NAMES]
    return {"severity_counts": count_by(matched, "severity"),
            **result(rows, complete, matched, fields, shown)}


def test_target(target: str) -> str:
    """Accept only a plain IP address or host name."""
    target = target.strip()
    try:
        if "%" not in target:  # Python allows any text after an IPv6 address's %
            return str(ipaddress.ip_address(target))
    except ValueError:
        pass
    label = r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?"
    if len(target) <= 253 and re.fullmatch(rf"(?:{label}\.)+[A-Za-z]{{2,63}}", target):
        return target.lower()
    raise ToolError("target must be an IP address or a full host name, such as example.com.")


async def run_test(serial_number: str, kind: str, target: str) -> dict[str, Any]:
    host = test_target(target)
    ap = await find_ap(serial_number)
    name = ap.get("name") or serial_number
    if not ap_online(ap):
        raise ToolError(f"{name} has status {ap.get('status')}, so it can't run this test.")
    path = f"/venues/{ap['venueId']}/aps/{ap['serialNumber']}/diagnosisCommands"
    data = check(await r1.request(TESTS, "PATCH", path, {"type": kind, "targetHost": host}))
    out: dict[str, Any] = {"from_ap": name, "target": host}
    answer = data.get("response") if isinstance(data, dict) else None
    text = answer.get("response") if isinstance(answer, dict) else answer
    if text:
        return {**out, "output": text}
    request_id = data.get("requestId") if isinstance(data, dict) else None
    if request_id:
        out["request_status"], out["error"] = await r1.wait_for(request_id)
    return {**out, "result": "RUCKUS One accepted the test but returned no output."}


@mcp.tool(annotations=READ_ONLY)
async def ping_from_ap(serial_number: str, target: str) -> dict[str, Any]:
    """Ping an address from an access point, to check what the AP itself can reach.

    Useful targets are the AP's gateway, its DNS server, an internet address, or a connected
    client. Many phones and computers ignore pings, so no reply does not prove a fault.

    Args:
        serial_number: serialNumber in list_aps. The AP must be online.
        target: IP address or full host name
    """
    return await run_test(serial_number, "PING", target)


@mcp.tool(annotations=READ_ONLY)
async def traceroute_from_ap(serial_number: str, target: str) -> dict[str, Any]:
    """Trace the network path from an access point to an address. It can take a minute.

    Args:
        serial_number: serialNumber in list_aps. The AP must be online.
        target: IP address or full host name
    """
    return await run_test(serial_number, "TRACE_ROUTE", target)


def network_path(network_id: str) -> str:
    return f"/wifiNetworks/{network_id.strip()}"


@mcp.tool(annotations=READ_ONLY)
async def get_wifi_network(network_id: str) -> dict[str, Any]:
    """Get all settings of one Wi-Fi network. Passphrases are hidden.

    Args:
        network_id: id in list_wifi_networks
    """
    return hide_secrets(without_nulls(await r1.read("GET", network_path(network_id))))


@mcp.tool(annotations=WRITES)
async def reboot_ap(serial_number: str, confirm: bool = False) -> dict[str, Any]:
    """Reboot one access point. Its clients lose Wi-Fi until it is back, usually minutes.

    Args:
        serial_number: serialNumber in list_aps
        confirm: Leave false to see which AP this is and how many clients it has. Set true to
            reboot it, only after the user approved this AP.
    """
    ap = await find_ap(serial_number)
    keep = ["name", "serialNumber", "macAddress", "model", "venueName", "status", "clientCount"]
    out = {"target": tidy(ap, keep)}
    if not ap_online(ap):
        raise ToolError(
            f"{ap.get('name') or serial_number} has status {ap.get('status')}, so it can't be "
            "rebooted from RUCKUS One."
        )
    if not confirm:
        return {"result": "PREVIEW ONLY. The AP was not rebooted.", **out}
    path = f"/venues/{ap['venueId']}/aps/{ap['serialNumber']}/systemCommands"
    await r1.write("PATCH", path, REBOOT)
    return {"result": "RUCKUS One accepted the reboot. Check list_aps in a few minutes.", **out}


@mcp.tool(annotations=WRITES)
async def update_wifi_network(
    network_id: str,
    name: str | None = None,
    ssid: str | None = None,
    description: str | None = None,
    enabled: bool | None = None,
    vlan: int | None = None,
    passphrase: str | None = None,
    hide_ssid: bool | None = None,
    client_isolation: bool | None = None,
    max_clients_per_radio: int | None = None,
    confirm: bool = False,
) -> dict[str, Any]:
    """Change settings of one Wi-Fi network. Settings you leave out stay as they are.

    The change applies in every venue that uses the network, and can briefly disconnect its
    clients.

    Args:
        network_id: id in list_wifi_networks
        name: New name in RUCKUS One, 2 to 32 characters
        ssid: New network name that devices see, 2 to 32 characters
        description: New description, up to 256 characters; "" clears it
        enabled: Whether the network is on
        vlan: New VLAN, 1 to 4094
        passphrase: New Wi-Fi password, 8 to 63 characters. For a WPA2/WPA3 mixed network, it
            sets both passwords.
        hide_ssid: Whether to stop broadcasting the network name
        client_isolation: Whether to stop clients from reaching each other
        max_clients_per_radio: 1 to 512
        confirm: Leave false for a preview of the change. Set true to make it, only after the
            user approved that preview.
    """
    path = network_path(network_id)
    before = await r1.read("GET", path)
    if not isinstance(before, dict) or not isinstance(before.get("wlan"), dict):
        raise ToolError("RUCKUS One's answer did not include this network's settings.")
    if before.get("isEnforced"):
        raise ToolError("This network is enforced by a template, so it can't be changed here.")
    security = before["wlan"].get("wlanSecurity")
    top: dict[str, Any] = {}
    wlan: dict[str, Any] = {}
    advanced: dict[str, Any] = {}
    warnings = []
    for key, value, part in (("name", name, top), ("ssid", ssid, wlan)):
        if value is not None:
            if not 2 <= len(value.encode()) <= 32 or value != value.strip() or "`" in value:
                raise ToolError(f"{key} must be 2 to 32 characters, with no spaces at the ends.")
            part[key] = value
    if ssid is not None:
        warnings.append("Devices must join the network again under its new name.")
    if description is not None:
        if len(description) > 256:
            raise ToolError("description can have at most 256 characters.")
        top["description"] = description
    if enabled is not None:
        wlan["enabled"] = enabled
        if not enabled:
            warnings.append("Every client of this network will be disconnected.")
    if vlan is not None:
        if not 1 <= vlan <= 4094:
            raise ToolError("vlan must be 1 to 4094.")
        wlan["vlanId"] = vlan
        warnings.append("Clients lose access if the switches don't carry the new VLAN.")
    if passphrase is not None:
        keys = {
            "WPAPersonal": ["passphrase"], "WPA2Personal": ["passphrase"],
            "WPA23Mixed": ["passphrase", "saePassphrase"], "WPA3": ["saePassphrase"],
        }.get(str(security))
        if before.get("type") not in ("psk", "guest") or not keys:
            raise ToolError("This network does not use a shared Wi-Fi password.")
        if not re.fullmatch(r"[!-~][ -~]{6,61}[!-~]", passphrase) or re.search(r"`|\$\(", passphrase):
            raise ToolError("passphrase must be 8 to 63 plain characters, without ` or $(.")
        wlan |= {key: passphrase for key in keys}
        warnings.append("Every device must be given the new password to reconnect.")
    if hide_ssid is not None:
        advanced["hideSsid"] = hide_ssid
    if client_isolation is not None:
        advanced["clientIsolation"] = client_isolation
        if client_isolation:
            warnings.append("Clients will no longer reach local devices such as printers.")
    if max_clients_per_radio is not None:
        if not 1 <= max_clients_per_radio <= 512:
            raise ToolError("max_clients_per_radio must be 1 to 512.")
        advanced["maxClientsOnWlanPerRadio"] = max_clients_per_radio
    if advanced:
        wlan["advancedCustomization"] = advanced
    if wlan:
        top["wlan"] = wlan
    if not top:
        raise ToolError("Give at least one setting to change.")
    expected = overlay(before, top)
    # An update replaces every setting, so never send one that would drop the password
    needed = {
        "WPAPersonal": ["passphrase"], "WPA2Personal": ["passphrase"],
        "WPA23Mixed": ["passphrase", "saePassphrase"], "WPA3": ["saePassphrase"],
    }.get(str(security), []) if before.get("type") == "psk" else []
    for key in needed:
        value = expected["wlan"].get(key)
        if not value or set(str(value)) == {"*"}:
            raise ToolError(
                "RUCKUS One did not return this network's current password, so changing other "
                "settings could erase it. Include passphrase in the change, or edit the "
                "network in the dashboard."
            )
    rows, _ = await r1.query("/wifiNetworks/query", NETWORK_FIELDS)
    row = next((r for r in rows if r.get("id") == network_id.strip()), {})
    venues = await venue_names()
    used = {str(g.get("venueId")) for g in row.get("venueApGroups") or []}
    target = {
        "name": before.get("name"), "ssid": before["wlan"].get("ssid"), "id": network_id.strip(),
        "type": before.get("type"), "clientCount": row.get("clientCount"),
        "venues": sorted(venues.get(i, i) for i in used),
    }
    body = {k: v for k, v in without_nulls(expected).items() if k not in NETWORK_READ_ONLY}

    async def read_back() -> dict[str, Any]:
        return await r1.read("GET", path)

    return await apply_change(
        target, path, body, before, expected, read_back, confirm, warnings
    )


@mcp.tool(annotations=WRITES)
async def set_switch_port(
    switch_id: str,
    port: str,
    name: str | None = None,
    enabled: bool | None = None,
    poe_enabled: bool | None = None,
    untagged_vlan: int | None = None,
    tagged_vlans: list[int] | None = None,
    speed: PortSpeed | None = None,
    confirm: bool = False,
) -> dict[str, Any]:
    """Change settings of one ICX switch port. Settings you leave out stay as they are.

    Args:
        switch_id: The switch's id (id in list_switches)
        port: Port in unit/slot/port form, such as 1/1/8
        name: New port name; "" clears it
        enabled: Whether the port is on
        poe_enabled: Whether the port supplies power. Turning it off and on again restarts a
            device it powers.
        untagged_vlan: The port's untagged VLAN, 1 to 4094. 0 removes it.
        tagged_vlans: The complete list of tagged VLANs. It replaces the current list, and []
            removes them all.
        speed: Port speed and duplex
        confirm: Leave false for a preview of the change, with what is connected to the port.
            Set true to make it, only after the user approved that preview.
    """
    port = port.strip()
    switch = await find_switch(switch_id)
    before = await find_port(switch, port)
    if len(before.get("ports") or [port]) != 1:
        raise ToolError("RUCKUS One returned these settings for several ports at once.")
    change: dict[str, Any] = {}
    if name is not None:
        change["name"] = name
    if enabled is not None:
        change["portEnable"] = enabled
    if poe_enabled is not None:
        if before.get("poeCapability") is False:
            raise ToolError(f"Port {port} does not support PoE.")
        change["poeEnable"] = poe_enabled
    if untagged_vlan is not None:
        if not 0 <= untagged_vlan <= 4094:
            raise ToolError("untagged_vlan must be 1 to 4094, or 0 to remove it.")
        change["untaggedVlan"] = str(untagged_vlan) if untagged_vlan else ""
    if tagged_vlans is not None:
        if any(not 1 <= v <= 4094 for v in tagged_vlans):
            raise ToolError("Every tagged VLAN must be 1 to 4094.")
        change["taggedVlans"] = [str(v) for v in sorted(set(tagged_vlans))]
    if speed is not None:
        change["portSpeed"] = speed
    if not change:
        raise ToolError("Give at least one setting to change.")
    expected = overlay(before, change)
    untagged = expected.get("untaggedVlan")
    if untagged and str(untagged) in map(str, expected.get("taggedVlans") or []):
        raise ToolError(f"VLAN {untagged} can't be both tagged and untagged on one port.")

    rows, _ = await r1.query("/venues/switches/switchPorts/query", PORT_FIELDS)
    live = next(
        (r for r in rows if r.get("portIdentifier") == port and on_switch(r, switch)), {}
    )
    target = {
        "switch": switch.get("name"), "venueName": switch.get("venueName"), "port": port,
        **tidy(live, ["name", "status", "poeUsed", "neighborName", "neighborMacAddress",
                      "cloudPort", "lagName"]),
    }
    warnings = []
    risky = set(change) - {"name"}
    if risky and (live.get("cloudPort") or switch.get("cloudPort") == port):
        warnings.append(
            "This port is the switch's link to RUCKUS One. A wrong change can cut the switch off."
        )
    if risky and live.get("lagName"):
        warnings.append(f"This port is part of LAG {live['lagName']}.")
    if risky and str(live.get("status") or "").lower() == "up":
        warnings.append("The port is in use; whatever is connected can lose its connection.")
    if not switch_online(switch):
        warnings.append(f"The switch is {switch.get('deviceStatus')}, so the change may fail or wait.")
    body = {k: v for k, v in without_nulls(expected).items() if k in PORT_SETTINGS}
    body.setdefault("ports", [port])

    async def read_back() -> dict[str, Any]:
        return await find_port(switch, port)

    path = f"/venues/{switch['venueId']}/switches/{switch['id']}/portSettings"
    return await apply_change(
        target, path, body, before, expected, read_back, confirm, warnings
    )


@mcp.tool(annotations=WRITES)
async def back_up_switch(
    switch_id: str, name: str | None = None, confirm: bool = False
) -> dict[str, Any]:
    """Save a backup of one switch's configuration in RUCKUS One. The switch keeps running.

    Args:
        switch_id: The switch's id (id in list_switches)
        name: Name for the backup; left out, it gets the current date and time
        confirm: Leave false for a preview. Set true to make the backup, only after the user
            approved it.
    """
    switch = await find_switch(switch_id)
    name = (name or f"Backup-{datetime.now():%Y%m%d-%H%M%S}").strip()
    if not re.fullmatch(r"[\w][\w .:-]{1,63}", name):
        raise ToolError("name must be 2 to 64 letters, digits, spaces or . : _ -")
    if not switch_online(switch):
        raise ToolError(f"The switch is {switch.get('deviceStatus')}, so it can't be backed up.")
    before = await backups_of(switch)
    if any(b.get("name") == name for b in before):
        raise ToolError(f"This switch already has a backup named {name}.")
    out: dict[str, Any] = {
        "target": tidy(switch, ["name", "id", "model", "venueName"]), "backup_name": name,
    }
    if not confirm:
        return {"result": "PREVIEW ONLY. No backup was made.", **out}
    path = f"/venues/{switch['venueId']}/switches/{switch['id']}/configBackups"
    request_id = await r1.write("POST", path, {"name": name})
    if request_id:
        out["request_status"], error = await r1.wait_for(request_id)
        if error:
            out["error"] = error
    known = {b.get("id") for b in before}
    made = next((b for b in await backups_of(switch) if b.get("id") not in known), None)
    if made:
        out["backup"] = made
    if made and str(made.get("status")).upper() == "SUCCESS":
        return {"result": "Backed up.", **out}
    return {"result": "The backup is not confirmed yet. Check list_switch_backups.", **out}


def slot_start(date: str, time_slot: str, zone: str | None) -> datetime:
    try:
        start = datetime.strptime(f"{date} {time_slot[:5]}", "%Y-%m-%d %H:%M")
    except ValueError:
        raise ToolError("date must look like 2027-01-31.") from None
    try:
        start = start.replace(tzinfo=ZoneInfo(str(zone)))
    except (ValueError, OSError, LookupError):
        raise ToolError(
            "RUCKUS One did not give this venue's time zone, so the upgrade can't be scheduled "
            "here. Schedule it in the dashboard."
        ) from None
    if start <= datetime.now(timezone.utc):
        raise ToolError("That time slot has already started. Pick a later one.")
    return start


@mcp.tool(annotations=WRITES)
async def upgrade_switch_firmware(
    switch_id: str,
    version: str | None = None,
    date: str | None = None,
    time_slot: TimeSlot | None = None,
    confirm: bool = False,
) -> dict[str, Any]:
    """Upgrade the firmware of one switch, now or in a later time slot. The switch restarts.

    Everything connected through the switch loses its connection during the restart, and
    devices it powers, such as APs, restart too. They can stay off for about 10 minutes after the
    switch is back, while it updates its PoE firmware. For a few minutes after the restart,
    RUCKUS One can still show old port and PoE readings. An upgrade that has begun can't be
    cancelled.
    RUCKUS One backs up the switch first and stops if that fails. Downgrades are refused.

    Args:
        switch_id: The switch's id (id in list_switches)
        version: Version to install, from list_switch_firmware. Left out, it is the version
            RUCKUS recommends for this model.
        date: Day for a later upgrade, such as 2027-01-31. Leave out date and time_slot to
            upgrade now.
        time_slot: Two-hour slot on that day, in the venue's own time zone
        confirm: Leave false for a preview with the versions and what will lose its connection.
            Set true to start or schedule the upgrade, only after the user approved that preview.
    """
    if bool(date) != bool(time_slot):
        raise ToolError("Give both date and time_slot to schedule, or neither to upgrade now.")
    row = await find_firmware(switch_id)
    switch = await find_switch(switch_id)
    offers = await firmware_offers()
    group = model_group(str(row.get("model") or ""))
    recommended = recommended_for(row, offers)
    wanted = (version or recommended or "").strip()
    offered = offers.get(group, {}).get("available", [])
    if not wanted or wanted not in [*offered, recommended]:
        raise ToolError(
            f"RUCKUS One does not offer {wanted or 'any version'} for this model. It offers: "
            f"{', '.join(offered) or 'nothing'}."
        )
    current = row.get("currentFirmware") or switch.get("firmwareVersion")
    target = {
        "switch": row.get("switchName"), "id": row["switchId"], "model": row.get("model"),
        "venueName": row.get("venueName"), "status": row.get("switchStatus"),
    }
    out: dict[str, Any] = {
        "target": target, "from": current, "to": wanted, "recommended": wanted == recommended,
    }
    is_newer = newer(wanted, current)
    if is_newer is None:
        raise ToolError(f"Can't tell whether {wanted} is newer than {current}. Use the dashboard.")
    if version_key(wanted) == version_key(current):
        return {"result": "Nothing to upgrade: the switch already runs this version.", **out}
    if not is_newer:
        raise ToolError(f"{wanted} is older than {current}, and this server only upgrades.")
    if row.get("switchStatus") != "ONLINE":
        raise ToolError(f"The switch is {row.get('switchStatus')}; it must be ONLINE to upgrade.")
    if row.get("connectedViaIpv6") and version_key(wanted) < (10010, "h", 5):
        raise ToolError(
            f"The switch reaches RUCKUS One over IPv6, which {wanted} does not support. It "
            "would lose its connection."
        )
    venue_rows = await r1.read("POST", "/switchFirmwares/schedules/query", {})
    venue = next((v for v in venue_rows or [] if v.get("venueId") == row["venueId"]), {})
    if venue.get("manualOverride"):
        raise ToolError("Firmware management by RUCKUS One is turned off for this venue.")

    out["when"] = "now"
    if date and time_slot:
        sites, _ = await r1.query("/venues/query", ["id", "timeZone"])
        zone = next((s.get("timeZone") for s in sites if s.get("id") == row["venueId"]), None)
        slot_start(date, time_slot, zone)
        out["when"] = f"{date} {time_slot} ({zone})"
    warnings = [
        "The switch restarts, and everything connected through it loses its connection until "
        "it is back.",
    ]
    ports, _ = await r1.query("/venues/switches/switchPorts/query", PORT_FIELDS)
    up = [
        p for p in ports
        if on_switch(p, switch) and str(p.get("status") or "").lower() == "up"
    ]
    out["ports_in_use"] = [
        tidy(p, ["portIdentifier", "name", "neighborName", "poeUsed", "cloudPort"]) for p in up
    ]

    def watts(port: dict[str, Any]) -> float:
        try:
            return float(port.get("poeUsed") or 0)
        except (TypeError, ValueError):
            return 0

    powered = [
        f"{p.get('neighborName') or 'a device'} (port {p.get('portIdentifier')})"
        for p in up if watts(p) > 0
    ]
    if powered:
        warnings.append(
            f"These get their power from the switch and restart too: {', '.join(powered)}. The "
            "switch may also update its PoE firmware after it is back. They stay off until that "
            "is done, about 10 minutes more. Don't cut the switch's power meanwhile."
        )
    if version_key(wanted)[0] != version_key(current)[0]:
        warnings.append("This moves to another release line; read its release notes first.")
    if wanted != recommended:
        warnings.append(f"RUCKUS recommends {recommended} for this model. Check the release "
                        "notes for model limits.")
    plan = planned_upgrade(row)
    if plan:
        out["already_planned"] = plan
        warnings.append("An upgrade is already planned; see already_planned.")
    out["warnings"] = warnings
    if not confirm:
        return {"result": "PREVIEW ONLY. No upgrade was started or scheduled.", **out}

    path = f"/venues/{row['venueId']}/switchFirmwares/schedules"
    body: dict[str, Any] = {
        "switchIds": [row["switchId"]], "versions": [{"modelGroup": group, "version": wanted}],
    }
    if date:
        body |= {"date": date, "time": time_slot, "preDownload": False}
    request_id = await r1.write("PUT" if date else "POST", path, body)
    if request_id:
        out["request_status"], error = await r1.wait_for(request_id)
        if out["request_status"] in ("FAIL", "CANCELLED", "PARTIAL_SUCCESS"):
            return {"result": "RUCKUS One reported a problem with the upgrade.", "error": error,
                    **out}
    if not date:
        return {"result": "RUCKUS One accepted the upgrade. Follow it with list_switch_firmware; "
                          "it is done when currentFirmware shows the new version.", **out}
    out.pop("already_planned", None)
    plan = planned_upgrade(await find_firmware(switch_id))
    if plan:
        return {"result": "Scheduled.", "planned": plan, **out}
    return {"result": "RUCKUS One accepted the schedule but does not show it yet. Check "
                      "list_switch_firmware.", **out}


@mcp.tool(annotations=WRITES)
async def cancel_switch_upgrade(switch_id: str, confirm: bool = False) -> dict[str, Any]:
    """Cancel the planned firmware upgrade of one switch. It can't stop one that has begun.

    Args:
        switch_id: The switch's id (id in list_switches)
        confirm: Leave false to see the planned upgrade. Set true to cancel it, only after the
            user approved that.
    """
    row = await find_firmware(switch_id)
    plan = planned_upgrade(row)
    out: dict[str, Any] = {"target": tidy(row, ["switchName", "switchId", "model", "venueName"])}
    if not plan:
        return {"result": "Nothing to cancel: no upgrade is planned for this switch.", **out}
    out["planned"] = plan
    if not confirm:
        return {"result": "PREVIEW ONLY. Nothing was cancelled.", **out}
    path = f"/venues/{row['venueId']}/switchFirmwares/schedules"
    request_id = await r1.write("DELETE", path, {"switchIds": [row["switchId"]]})
    if request_id:
        out["request_status"], error = await r1.wait_for(request_id)
        if error:
            out["error"] = error
    if planned_upgrade(await find_firmware(switch_id)):
        return {"result": "RUCKUS One still shows a planned upgrade. Check "
                          "list_switch_firmware.", **out}
    return {"result": "Cancelled.", **out}


if __name__ == "__main__":
    mcp.run(transport="stdio")
