"""
Cisco ISE MCP Server

A Model Context Protocol (MCP) server that provides comprehensive access to Cisco Identity Services Engine (ISE) API functionality.
This server allows AI assistants and other MCP clients to interact with Cisco ISE for network access control,
policy management, and security operations.

Features:
- Dynamic tool generation from ISE REST API endpoints
- Identity and device management
- Policy enforcement and compliance monitoring
- Network access control operations
- Session management and monitoring
- Certificate and profiling services
- Read-only operations for security

API surfaces (see Cisco ISE API Framework — API Gateway):
https://developer.cisco.com/docs/identity-services-engine/latest/cisco-ise-api-framework/#cisco-ise-api-gateway

From Cisco ISE 3.1 onward, ERS, Open API, and Monitoring (MnT) APIs are all reached through the
**API Gateway**. This client talks to **one host** (ISE_HOST) on **standard HTTPS 443** — the same
entry you use for the admin GUI. You do **not** point this MCP at a separate “MnT node” or at ports
like 9443 / 9070; those are **between** the API Gateway node and other nodes inside the deployment.

**ISE GUI (3.x):** In **Administration > System > Settings > API Settings**, use **API Service Settings**
to enable the **ERS API** service (it is **off by default**; OpenAPI is on by default). Use **API Gateway
Settings** so **MnT**, **ERS**, and **OpenAPI** traffic is routed through the **API Gateway** on **HTTPS 443**.
Assign the API user to **ERS Admin** or **ERS Operator**. Prefer **port 443** for ERS; **9060** may be
removed in a future release.

- ERS (configuration): GET https://<ise>/ers/config/...
- Monitoring Session API (operational sessions, counters): GET https://<ise>/admin/API/mnt/Session/...
  OpenAPI: [Monitoring Open API](https://pubhub.devnetcloud.com/media/identity-services-engine-api-v1/docs/endpoints/Monitoring-Open-API/monitoring-open-api.yaml)
  (also indexed under [Cisco ISE API docs](https://developer.cisco.com/docs/identity-services-engine/latest/)). Base URL in the spec is `https://{server}/admin/API/mnt`.

Environment Variables:
- ISE_HOST: Required. Hostname or IP of the ISE node where the API Gateway is enabled (HTTPS 443).
  In the ISE GUI: enable **API Service Settings** (ERS API) and **API Gateway Settings** under
  **Administration > System > Settings > API Settings** (see README).
- ISE_USERNAME: Required. Your ISE username with API access
- ISE_PASSWORD: Required. Your ISE password
- ISE_VERSION: Optional. ISE API version. Defaults to 1.0
- ISE_VERIFY_SSL: Optional. SSL verification. Defaults to True
- ISE_REQUEST_TIMEOUT: Optional. HTTP timeout in seconds for ISE API requests. Defaults to 30
- MCP_PORT: Optional. Port for MCP server. Defaults to 8005
- MCP_HOST: Optional. Host for MCP server. Defaults to localhost

Author: Patrick Mosimann
Based on: https://github.com/automateyournetwork/ISE_MCP
"""

import os
import re
import sys
import requests
import urllib3
from pathlib import Path
from typing import Any, Dict, Optional
from urllib.parse import quote
from fastmcp import FastMCP
from mcp_http_security import apply_mcp_http_security


_SAFE_SEGMENT = re.compile(r"^[A-Za-z0-9_.:\-]+$")


def _safe_path_segment(value: str, field_name: str) -> str:
    """Return value if it is a single, plain URL path segment, else raise ValueError.

    Identifiers coming from MCP callers are placed into backend REST URLs. Only
    letters, digits and ``_ . : -`` are accepted, so callers cannot add path
    segments (``/``), query strings (``?``, ``#``), dot-segments (``..``) or
    encoded variants (``%``) to reach other endpoints with the server's credentials.
    """
    raw = str(value if value is not None else "")
    if not _SAFE_SEGMENT.match(raw) or ".." in raw or raw == ".":
        raise ValueError(f"Invalid {field_name}: must be a single identifier without path or query characters")
    return raw

# MnT Monitoring API paths — see monitoring-open-api.yaml (server: https://{server}/admin/API/mnt)
MNT_PATH_SESSION_ACTIVE_LIST = "Session/ActiveList"

# ---- Environment Variables ----
def load_dotenv_file(env_file: str = ".env") -> bool:
    """Load environment variables from a .env file"""
    env_path = Path(env_file)
    
    if not env_path.exists():
        print(f"⚠️  .env file not found at {env_path.absolute()}")
        print(f"📋 Using environment variables or defaults")
        return False
    
    try:
        with open(env_path, 'r') as f:
            for line in f:
                line = line.strip()
                if not line or line.startswith('#'):
                    continue
                if '=' in line:
                    key, value = line.split('=', 1)
                    # Remove quotes if present
                    value = value.strip().strip('\'"')
                    key = key.strip()
                    # Do not override existing process-level environment variables.
                    if key not in os.environ:
                        os.environ[key] = value
        print(f"✅ Loaded environment variables from {env_path}")
        return True
    except Exception as e:
        print(f"❌ Error loading .env file: {e}")
        return False

# Load environment variables
load_dotenv_file()

# Configuration
ISE_HOST = os.getenv("ISE_HOST")
ISE_USERNAME = os.getenv("ISE_USERNAME")
ISE_PASSWORD = os.getenv("ISE_PASSWORD")
ISE_VERSION = os.getenv("ISE_VERSION", "1.0")
ISE_VERIFY_SSL = os.getenv("ISE_VERIFY_SSL", "True").lower() == "true"
if not ISE_VERIFY_SSL:
    urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)
try:
    ISE_REQUEST_TIMEOUT = float(os.getenv("ISE_REQUEST_TIMEOUT", "30"))
except ValueError:
    print("⚠️  Invalid ISE_REQUEST_TIMEOUT value; defaulting to 30 seconds")
    ISE_REQUEST_TIMEOUT = 30.0
mcp_host = os.getenv("MCP_HOST", "localhost")
mcp_port = int(os.getenv("MCP_PORT", "8005"))

# Validate required environment variables
if not all([ISE_HOST, ISE_USERNAME, ISE_PASSWORD]):
    raise ValueError("ISE_HOST, ISE_USERNAME, and ISE_PASSWORD environment variables are required")

print(f"🌐 ISE API Gateway host: {ISE_HOST} (HTTPS 443 — ERS + /admin/API/mnt/...)")
print(f"👤 ISE User: {ISE_USERNAME}")
print(f"🔐 SSL Verification: {ISE_VERIFY_SSL}")
print(f"⏱️ ISE Request Timeout: {ISE_REQUEST_TIMEOUT}s")
print(f"📡 API Version: {ISE_VERSION}")
print(f"🚀 Starting MCP server on {mcp_host}:{mcp_port}")


def _normalize_mac_for_mnt(mac: str) -> str:
    """MnT Session API paths use colon-separated uppercase hex (see Session/MACAddress/...)."""
    mac = mac.strip().upper().replace("-", ":")
    if ":" not in mac and len(mac) == 12 and re.fullmatch(r"[0-9A-F]+", mac):
        mac = ":".join(mac[i : i + 2] for i in range(0, 12, 2))
    return mac


class CiscoISEAPI:
    """Cisco ISE REST API client: ERS and Monitoring Session API via the same API Gateway host."""

    def __init__(
        self,
        host: str,
        username: str,
        password: str,
        version: str = "1.0",
        verify_ssl: bool = False,
        request_timeout: float = 30.0,
    ):
        self.host = host.rstrip("/")
        self.username = username
        self.password = password
        self.version = version
        self.verify_ssl = verify_ssl
        self.request_timeout = request_timeout
        self.base_url = f"https://{self.host}/ers/config"
        self.mnt_base_url = f"https://{self.host}/admin/API/mnt"

        self.session = requests.Session()
        self.session.auth = (username, password)
        self.session.headers.update({
            "Content-Type": "application/json",
            "Accept": "application/json",
            "User-Agent": "Network-MCP-Server/1.0 pamosima",
        })
        self.session.verify = verify_ssl

    def get(self, endpoint: str, params: Optional[Dict] = None) -> Dict[str, Any]:
        """Make GET request to ISE ERS API"""
        url = f"{self.base_url}/{endpoint.lstrip('/')}"

        try:
            response = self.session.get(url, params=params, timeout=self.request_timeout)
            response.raise_for_status()
            return response.json()
        except Exception as e:
            print(f"❌ ISE API Error: {e}")
            raise

    def get_mnt(self, path: str) -> Dict[str, Any]:
        """
        GET https://<API Gateway host>/admin/API/mnt/<path> (Monitoring Session API family).

        Routed through the API Gateway on 443 like ERS; not a separate “MnT node” connection from
        this client. Session paths match Monitoring OpenAPI (e.g. ActiveList, MACAddress/{mac},
        UserName/{username}, ActiveCount). Successful responses are typically application/xml.
        """
        url = f"{self.mnt_base_url}/{path.lstrip('/')}"
        headers = {
            "Accept": "application/xml, application/json, text/xml, */*",
        }
        try:
            response = self.session.get(url, headers=headers, timeout=self.request_timeout)
            response.raise_for_status()
            ct = (response.headers.get("Content-Type") or "").lower()
            if "json" in ct:
                data = response.json()
                if isinstance(data, dict):
                    data["_mnt_path"] = path
                return data
            text = response.text
            return {
                "_mnt_path": path,
                "content_type": response.headers.get("Content-Type", ""),
                "body": text,
            }
        except Exception as e:
            print(f"❌ ISE MnT API Error: {e}")
            raise


# Initialize ISE API client
ise_api = CiscoISEAPI(
    ISE_HOST,
    ISE_USERNAME,
    ISE_PASSWORD,
    ISE_VERSION,
    ISE_VERIFY_SSL,
    ISE_REQUEST_TIMEOUT,
)

# Initialize FastMCP
mcp = FastMCP("Cisco ISE MCP Server")

# ISE API Endpoints Configuration
ISE_ENDPOINTS = {
    "network_devices": {
        "path": "networkdevice",
        "description": "Network devices registered in ISE",
        "filterable": ["name", "ipAddress", "description"]
    },
    "identity_groups": {
        "path": "identitygroup",
        "description": "Identity groups for user categorization",
        "filterable": ["name", "description"]
    },
    "endpoint_identity_groups": {
        "path": "endpointgroup",
        "description": "Endpoint identity groups for device categorization",
        "filterable": ["name", "description"]
    },
    "authorization_profiles": {
        "path": "authorizationprofile",
        "description": "Authorization profiles for policy enforcement",
        "filterable": ["name", "description"]
    },
    "network_access_policies": {
        "path": "networkaccess/policyset",
        "description": "Network access policy sets",
        "filterable": ["name", "description"]
    },
    "endpoints": {
        "path": "endpoint",
        "description": "Endpoints (devices) known to ISE",
        "filterable": ["name", "mac", "description"]
    },
    "internal_users": {
        "path": "internaluser",
        "description": "Internal users configured in ISE",
        "filterable": ["name", "email", "description"]
    },
    "guest_users": {
        "path": "guestuser",
        "description": "Guest users in ISE",
        "filterable": ["name", "guestType", "sponsorUserName"]
    },
    "active_sessions": {
        "path": f"MnT {MNT_PATH_SESSION_ACTIVE_LIST}",
        "description": "Active sessions via Monitoring OpenAPI Session/ActiveList (not ERS)",
        "filterable": ["mac.EQ", "userName.EQ"],
    },
    "profiler_profiles": {
        "path": "profilerprofile",
        "description": "Profiler profiles for device classification",
        "filterable": ["name", "description"]
    },
    "security_groups": {
        "path": "sgt",
        "description": "Security Group Tags (SGTs) for TrustSec",
        "filterable": ["name", "description"]
    },
    "sxp_connections": {
        "path": "sxpconnections",
        "description": "SXP connections for IP-SGT mapping distribution",
        "filterable": ["ipAddress", "sxpPeer"]
    },
    "tacacs_command_sets": {
        "path": "tacacscommandsets",
        "description": "TACACS+ command sets for device administration",
        "filterable": ["name", "description"]
    },
    "tacacs_profiles": {
        "path": "tacacsprofile",
        "description": "TACACS+ profiles for device administration",
        "filterable": ["name", "description"]
    },
    "admin_users": {
        "path": "adminuser",
        "description": "Administrative users in ISE",
        "filterable": ["name", "email", "firstName", "lastName"]
    }
}

@mcp.tool()
def ise_get_network_devices(
    filter_expression: Optional[str] = None,
    page: int = 1,
    size: int = 20
) -> Dict[str, Any]:
    """
    Get network devices registered in ISE
    
    Args:
        filter_expression: Filter in format 'field.OPERATION.value' (e.g., 'name.CONTAINS.switch')
        page: Page number for pagination (default: 1)
        size: Number of results per page (default: 20, max: 100)
    
    Returns:
        Dict containing network device information
    """
    params = {"page": page, "size": min(size, 100)}
    if filter_expression:
        params["filter"] = filter_expression
    
    return ise_api.get("networkdevice", params=params)

@mcp.tool()
def ise_get_identity_groups(
    filter_expression: Optional[str] = None,
    page: int = 1,
    size: int = 20
) -> Dict[str, Any]:
    """
    Get identity groups for user categorization
    
    Args:
        filter_expression: Filter in format 'field.OPERATION.value' (e.g., 'name.CONTAINS.employee')
        page: Page number for pagination (default: 1)
        size: Number of results per page (default: 20, max: 100)
    
    Returns:
        Dict containing identity group information
    """
    params = {"page": page, "size": min(size, 100)}
    if filter_expression:
        params["filter"] = filter_expression
    
    return ise_api.get("identitygroup", params=params)

@mcp.tool()
def ise_get_endpoint_groups(
    filter_expression: Optional[str] = None,
    page: int = 1,
    size: int = 20
) -> Dict[str, Any]:
    """
    Get endpoint identity groups for device categorization
    
    Args:
        filter_expression: Filter in format 'field.OPERATION.value' (e.g., 'name.CONTAINS.printer')
        page: Page number for pagination (default: 1)
        size: Number of results per page (default: 20, max: 100)
    
    Returns:
        Dict containing endpoint group information
    """
    params = {"page": page, "size": min(size, 100)}
    if filter_expression:
        params["filter"] = filter_expression
    
    return ise_api.get("endpointgroup", params=params)

@mcp.tool()
def ise_get_authorization_profiles(
    filter_expression: Optional[str] = None,
    page: int = 1,
    size: int = 20
) -> Dict[str, Any]:
    """
    Get authorization profiles for policy enforcement
    
    Args:
        filter_expression: Filter in format 'field.OPERATION.value' (e.g., 'name.CONTAINS.permit')
        page: Page number for pagination (default: 1)
        size: Number of results per page (default: 20, max: 100)
    
    Returns:
        Dict containing authorization profile information
    """
    params = {"page": page, "size": min(size, 100)}
    if filter_expression:
        params["filter"] = filter_expression
    
    return ise_api.get("authorizationprofile", params=params)

@mcp.tool()
def ise_get_network_access_policies(
    filter_expression: Optional[str] = None,
    page: int = 1,
    size: int = 20
) -> Dict[str, Any]:
    """
    Get network access policy sets
    
    Args:
        filter_expression: Filter in format 'field.OPERATION.value' (e.g., 'name.CONTAINS.wireless')
        page: Page number for pagination (default: 1)
        size: Number of results per page (default: 20, max: 100)
    
    Returns:
        Dict containing network access policy information
    """
    params = {"page": page, "size": min(size, 100)}
    if filter_expression:
        params["filter"] = filter_expression
    
    return ise_api.get("networkaccess/policyset", params=params)

@mcp.tool()
def ise_get_endpoints(
    filter_expression: Optional[str] = None,
    page: int = 1,
    size: int = 20
) -> Dict[str, Any]:
    """
    Get endpoints (devices) known to ISE
    
    Args:
        filter_expression: Filter in format 'field.OPERATION.value' (e.g., 'mac.EQ.00:50:56:C0:00:01')
        page: Page number for pagination (default: 1)
        size: Number of results per page (default: 20, max: 100)
    
    Returns:
        Dict containing endpoint device information
    """
    params = {"page": page, "size": min(size, 100)}
    if filter_expression:
        params["filter"] = filter_expression
    
    return ise_api.get("endpoint", params=params)

@mcp.tool()
def ise_get_internal_users(
    filter_expression: Optional[str] = None,
    page: int = 1,
    size: int = 20
) -> Dict[str, Any]:
    """
    Get internal users configured in ISE
    
    Args:
        filter_expression: Filter in format 'field.OPERATION.value' (e.g., 'name.CONTAINS.admin')
        page: Page number for pagination (default: 1)
        size: Number of results per page (default: 20, max: 100)
    
    Returns:
        Dict containing internal user information
    """
    params = {"page": page, "size": min(size, 100)}
    if filter_expression:
        params["filter"] = filter_expression
    
    return ise_api.get("internaluser", params=params)

@mcp.tool()
def ise_get_guest_users(
    filter_expression: Optional[str] = None,
    page: int = 1,
    size: int = 20
) -> Dict[str, Any]:
    """
    Get guest users in ISE
    
    Args:
        filter_expression: Filter in format 'field.OPERATION.value' (e.g., 'sponsorUserName.CONTAINS.sponsor')
        page: Page number for pagination (default: 1)
        size: Number of results per page (default: 20, max: 100)
    
    Returns:
        Dict containing guest user information
    """
    params = {"page": page, "size": min(size, 100)}
    if filter_expression:
        params["filter"] = filter_expression
    
    return ise_api.get("guestuser", params=params)

@mcp.tool()
def ise_get_active_sessions(
    filter_expression: Optional[str] = None,
    page: int = 1,
    size: int = 20
) -> Dict[str, Any]:
    """
    Get active network access sessions via the Monitoring Session API (OpenAPI: getActiveSessionList).

    Uses Session/ActiveList, or Session/MACAddress/{mac} / Session/UserName/{username} when filtered.
    Spec: monitoring-open-api.yaml paths /Session/ActiveList, /Session/MACAddress/{mac}, /Session/UserName/{username}.

    Args:
        filter_expression: Optional. For MnT lookups use 'mac.EQ.00:11:22:33:44:55' or 'userName.EQ.jsmith'.
          Other ERS-style filters are not applied; omit to retrieve ActiveList (typically application/xml).
        page: Not used by MnT ActiveList (included for call compatibility only).
        size: Not used by MnT ActiveList (included for call compatibility only).

    Returns:
        Dict: JSON from ISE when applicable, or MnT payload with body (XML) and content_type.
    """
    _ = (page, size)  # MnT list endpoint does not use ERS pagination parameters

    if filter_expression:
        fe = filter_expression.strip()
        m = re.match(r"(?i)mac\.(?:EQ|eq)\.(.+)", fe)
        if m:
            return ise_api.get_mnt(f"Session/MACAddress/{_normalize_mac_for_mnt(m.group(1))}")
        m = re.match(r"(?i)userName\.(?:EQ|eq)\.(.+)", fe)
        if m:
            return ise_api.get_mnt(f"Session/UserName/{quote(m.group(1), safe='')}")
        out = ise_api.get_mnt(MNT_PATH_SESSION_ACTIVE_LIST)
        if isinstance(out, dict):
            out["_filter_note"] = (
                "filter_expression was not mac.EQ or userName.EQ; returned full ActiveList. "
                "Use mac.EQ.<mac> or userName.EQ.<user> for targeted MnT lookup."
            )
        return out

    return ise_api.get_mnt(MNT_PATH_SESSION_ACTIVE_LIST)


@mcp.tool()
def ise_get_active_session_count() -> Dict[str, Any]:
    """
    Return the count of active sessions (Monitoring OpenAPI: GET /Session/ActiveCount, getActiveSessionCount).
    Response is typically application/xml (schema sessionCount in the spec).
    """
    return ise_api.get_mnt("Session/ActiveCount")


@mcp.tool()
def ise_get_profiler_profiles(
    filter_expression: Optional[str] = None,
    page: int = 1,
    size: int = 20
) -> Dict[str, Any]:
    """
    Get profiler profiles for device classification
    
    Args:
        filter_expression: Filter in format 'field.OPERATION.value' (e.g., 'name.CONTAINS.cisco')
        page: Page number for pagination (default: 1)
        size: Number of results per page (default: 20, max: 100)
    
    Returns:
        Dict containing profiler profile information
    """
    params = {"page": page, "size": min(size, 100)}
    if filter_expression:
        params["filter"] = filter_expression
    
    return ise_api.get("profilerprofile", params=params)

@mcp.tool()
def ise_get_security_groups(
    filter_expression: Optional[str] = None,
    page: int = 1,
    size: int = 20
) -> Dict[str, Any]:
    """
    Get Security Group Tags (SGTs) for TrustSec
    
    Args:
        filter_expression: Filter in format 'field.OPERATION.value' (e.g., 'name.CONTAINS.employee')
        page: Page number for pagination (default: 1)
        size: Number of results per page (default: 20, max: 100)
    
    Returns:
        Dict containing Security Group Tag information
    """
    params = {"page": page, "size": min(size, 100)}
    if filter_expression:
        params["filter"] = filter_expression
    
    return ise_api.get("sgt", params=params)

@mcp.tool()
def ise_get_admin_users(
    filter_expression: Optional[str] = None,
    page: int = 1,
    size: int = 20
) -> Dict[str, Any]:
    """
    Get administrative users in ISE
    
    Args:
        filter_expression: Filter in format 'field.OPERATION.value' (e.g., 'name.CONTAINS.admin')
        page: Page number for pagination (default: 1)
        size: Number of results per page (default: 20, max: 100)
    
    Returns:
        Dict containing administrative user information
    """
    params = {"page": page, "size": min(size, 100)}
    if filter_expression:
        params["filter"] = filter_expression
    
    return ise_api.get("adminuser", params=params)

@mcp.tool()
def ise_get_endpoint_group_by_id(group_id: str) -> Dict[str, Any]:
    """
    Get a specific endpoint group by ID using the direct /id/ path.
    This is often more reliable than filtering. This is the preferred method for retrieving endpoint group details by ID.
    
    Args:
        group_id: ID of the endpoint group
    
    Returns:
        Dict containing endpoint group details
    """
    return ise_api.get(f"endpointgroup/{_safe_path_segment(group_id, 'group_id')}")

@mcp.tool()
def ise_get_endpoint_by_id(endpoint_id: str) -> Dict[str, Any]:
    """
    Get a specific endpoint by ID using the direct /id/ path.
    This is often more reliable than filtering. This is the preferred method for retrieving full endpoint details including description by ID.
    
    Args:
        endpoint_id: ID of the endpoint
    
    Returns:
        Dict containing full endpoint details including description, MAC address, group assignment, profiling info, and custom attributes
    """
    return ise_api.get(f"endpoint/{_safe_path_segment(endpoint_id, 'endpoint_id')}")

@mcp.tool()
def ise_search_endpoint_by_mac(mac_address: str) -> Dict[str, Any]:
    """
    Search for a specific endpoint by MAC address
    
    Args:
        mac_address: MAC address to search for (e.g., '00:50:56:C0:00:01')
    
    Returns:
        Dict containing endpoint information for the specified MAC address
    """
    filter_expr = f"mac.EQ.{mac_address}"
    return ise_api.get("endpoint", params={"filter": filter_expr})

@mcp.tool()
def ise_search_user_sessions(username: str) -> Dict[str, Any]:
    """
    Search for active sessions by username (OpenAPI: GET /Session/UserName/{username}, getFullSDUsernameInfo).

    Args:
        username: Username to search for (case-sensitive per Cisco MnT API)

    Returns:
        Dict containing active session information for the specified user
    """
    return ise_api.get_mnt(f"Session/UserName/{quote(username, safe='')}")

@mcp.tool()
def ise_get_device_compliance_status(mac_address: str) -> Dict[str, Any]:
    """
    Get compliance status for a device by MAC address
    
    Args:
        mac_address: MAC address of the device to check
    
    Returns:
        Dict containing compliance and profiling information for the device
    """
    # Get endpoint information
    endpoint_filter = f"mac.EQ.{mac_address}"
    endpoint_data = ise_api.get("endpoint", params={"filter": endpoint_filter})
    
    return {
        "mac_address": mac_address,
        "endpoint_data": endpoint_data,
        "compliance_status": "Retrieved endpoint data - check profiledBy and groupId fields for compliance"
    }

@mcp.tool()
def ise_get_sxp_connections(
    filter_expression: Optional[str] = None,
    page: int = 1,
    size: int = 20
) -> Dict[str, Any]:
    """
    Get SXP connections for IP-SGT mapping distribution (TrustSec)
    
    Args:
        filter_expression: Filter in format 'field.OPERATION.value' (e.g., 'ipAddress.CONTAINS.192.168')
        page: Page number for pagination (default: 1)
        size: Number of results per page (default: 20, max: 100)
    
    Returns:
        Dict containing SXP connection information for TrustSec
    """
    params = {"page": page, "size": min(size, 100)}
    if filter_expression:
        params["filter"] = filter_expression
    
    return ise_api.get("sxpconnections", params=params)

@mcp.tool()
def ise_get_tacacs_command_sets(
    filter_expression: Optional[str] = None,
    page: int = 1,
    size: int = 20
) -> Dict[str, Any]:
    """
    Get TACACS+ command sets for device administration authorization
    
    Args:
        filter_expression: Filter in format 'field.OPERATION.value' (e.g., 'name.CONTAINS.network')
        page: Page number for pagination (default: 1)
        size: Number of results per page (default: 20, max: 100)
    
    Returns:
        Dict containing TACACS+ command set information
    """
    params = {"page": page, "size": min(size, 100)}
    if filter_expression:
        params["filter"] = filter_expression
    
    return ise_api.get("tacacscommandsets", params=params)

@mcp.tool()
def ise_get_tacacs_profiles(
    filter_expression: Optional[str] = None,
    page: int = 1,
    size: int = 20
) -> Dict[str, Any]:
    """
    Get TACACS+ profiles for device administration authentication
    
    Args:
        filter_expression: Filter in format 'field.OPERATION.value' (e.g., 'name.CONTAINS.admin')
        page: Page number for pagination (default: 1)
        size: Number of results per page (default: 20, max: 100)
    
    Returns:
        Dict containing TACACS+ profile information
    """
    params = {"page": page, "size": min(size, 100)}
    if filter_expression:
        params["filter"] = filter_expression
    
    return ise_api.get("tacacsprofile", params=params)

if __name__ == "__main__":
    print("🚀 Starting Cisco ISE MCP Server...")

    try:
        ise_api.get("networkdevice", params={"size": 1})
        print("✅ Successfully connected to ISE ERS API")
        print(f"📊 ISE Server Version: {ISE_VERSION}")
    except Exception as e:
        print(f"❌ Failed to connect to ISE API: {e}")
        print("💡 Please check your ISE credentials, host connectivity, and ERS API status")
        sys.exit(1)

    mcp_host = apply_mcp_http_security(mcp, mcp_host)
    mcp.run(transport="http", host=mcp_host, port=mcp_port)
