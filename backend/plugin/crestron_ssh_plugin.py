

"""
crestron_cp4n.py - Crestron CP4N Edge Collector Plugin
Converts your standalone CP4NClient into Edge Collector plugin
"""

import json
import time
import subprocess
import requests
import logging
from requests.auth import HTTPDigestAuth

# Setup logger
logger = logging.getLogger(__name__)

# Try to import paramiko for SSH support
try:
    import paramiko
    PARAMIKO_AVAILABLE = True
except ImportError:
    PARAMIKO_AVAILABLE = False


class CrestronCP4NPlugin:
    """Crestron CP4N Full Management Plugin for Edge Collector."""

    name = "crestron_cp4n"
    display_name = "Crestron CP4N"
    description = "Crestron CP4N Control System Manager"
    default_port = 443  # Changed from 22 to 443 (HTTPS API)
    SUPPORTED_MODELS = ["CP4N", "CP4", "CP3", "MC4", "AV4", "AM-3200", "4-Series"]

    def __init__(self, config=None):
        self.config = config or {}
        self.username = self.config.get("username")
        self.password = self.config.get("password")
        self.session = None
        logger.info(f"[CP4N] Initialized with username: {self.username}")

    # ──────────────────────────────────────────────
    # Authentication (from your standalone CP4NClient)
    # ──────────────────────────────────────────────

    def _login(self, ip):
        """Login and return session (replicates your CP4NClient.login)"""
        base_url = f"https://{ip}"
        login_url = f"{base_url}/userlogin.html"
        session = requests.Session()
        session.verify = False
        session.headers.update({"User-Agent": "Mozilla/5.0"})

        r = session.get(login_url, timeout=8)
        r.raise_for_status()
        trackid = session.cookies.get("TRACKID")
        if not trackid:
            raise Exception("TRACKID cookie not found on login page.")

        r2 = session.post(
            login_url,
            headers={
                "Cookie": f"TRACKID={trackid}",
                "Origin": base_url,
                "Referer": login_url,
                "Content-Type": "application/x-www-form-urlencoded",
                "User-Agent": "Mozilla/5.0",
            },
            data={"login": self.username, "passwd": self.password},
            timeout=10,
        )

        if r2.status_code == 403:
            raise Exception("Invalid credentials (403).")
        if r2.status_code != 200:
            raise Exception(f"Login failed (HTTP {r2.status_code})")

        xsrf = r2.headers.get("CREST-XSRF-TOKEN")
        if xsrf:
            session.headers.update({"CREST-XSRF-TOKEN": xsrf})

        logger.info(f"[CP4N] Login successful for {ip}")
        return session

    def _get(self, session, ip, path):
        """GET request with session"""
        url = f"https://{ip}{path}"
        r = session.get(url, timeout=10)
        r.raise_for_status()
        return r.json()

    def _post(self, session, ip, path, payload):
        """POST request with session"""
        url = f"https://{ip}{path}"
        r = session.post(
            url,
            data=json.dumps(payload),
            headers={"Content-Type": "application/json"},
            timeout=10,
        )
        r.raise_for_status()
        try:
            return r.json()
        except:
            return {"status": r.status_code, "text": r.text}

    # In crestron_cp4n.py, add this missing method:

    def update_ethernet(self, ip, payload):
        """Update Ethernet configuration - works with both digest and session auth"""
        session = None
        try:
            # Try session auth first
            session = self._login(ip)
            result = self._post(session, ip, "/Device/Ethernet/", {"Device": {"Ethernet": payload}})
            return result
        except Exception as e:
            logger.warning(f"[CP4N] Session auth failed for Ethernet update: {e}")
            # Fall back to digest auth
            try:
                url = f"https://{ip}/Device/Ethernet/"
                response = requests.post(
                    url,
                    json={"Device": {"Ethernet": payload}},
                    auth=HTTPDigestAuth(self.username, self.password),
                    verify=False,
                    headers={"Content-Type": "application/json"},
                    timeout=15
                )
                if response.status_code in [200, 202, 204]:
                    try:
                        return response.json()
                    except:
                        return {"status": response.status_code, "text": response.text}
                else:
                    raise Exception(f"HTTP {response.status_code}: {response.text[:200]}")
            except Exception as e2:
                logger.error(f"[CP4N] Both auth methods failed for Ethernet update: {e2}")
                raise
        finally:
            if session:
                try:
                    session.close()
                except:
                    pass
    @staticmethod
    def _clean_network_value(value):
        """Normalize blank or placeholder network values."""
        if value is None:
            return None
        value = str(value).strip()
        if not value or value in {"-", "—", "â€”"}:
            return None
        return value

    # ──────────────────────────────────────────────
    # Core Methods (from your CP4NClient)
    # ──────────────────────────────────────────────

    def get_device_info(self, ip, port=443, display_id=None):
        """Get device information - from print_device_info"""
        if not self.username or not self.password:
            return {
                "ip_address": ip,
                "port": port,
                "display_id": display_id,
                "make": "Crestron",
                "device_type": "Crestron CP4N",
                "current_status": "Offline",
                "error": "Missing credentials",
            }

        session = None
        try:
            session = self._login(ip)
            data = self._get(session, ip, "/Device/DeviceInfo")
            di = (data.get("Device") or {}).get("DeviceInfo") or data.get("DeviceInfo") or {}
            ethernet_root = {}
            current_ip = ip
            try:
                ethernet_data = self._get(session, ip, "/Device/Ethernet")
                ethernet_root = (ethernet_data.get("Device") or {}).get("Ethernet", {}) or {}
                adapters = ethernet_root.get("Adapters", [])
                if adapters:
                    ipv4 = adapters[0].get("IPv4", {})
                    addresses = ipv4.get("Addresses", [])
                    if addresses and addresses[0].get("Address"):
                        current_ip = addresses[0].get("Address")
            except Exception as ethernet_error:
                logger.warning(f"[CP4N] get_device_info ethernet refresh failed: {ethernet_error}")
            
            logger.info(f"[CP4N] Device info retrieved: Model={di.get('Model')}, Serial={di.get('SerialNumber')}")
            
            return {
                "ip_address": current_ip,
                "port": port,
                "display_id": display_id,
                "make": di.get("Manufacturer", "Crestron"),
                "device_name": di.get("Name") or di.get("Model") or "Crestron CP4N",
                "model": di.get("Model"),
                "serial_number": di.get("SerialNumber"),
                "mac_address": di.get("MacAddress") or di.get("DeviceId"),
                "firmware": di.get("DeviceVersion"),
                "puf_version": di.get("PufVersion"),
                "api_version": di.get("Version"),
                "build_date": di.get("BuildDate"),
                "category": di.get("Category"),
                "reboot_reason": di.get("RebootReason"),
                "device_id": di.get("DeviceId"),
                "device_key": di.get("Devicekey"),
                "hostname": self._clean_network_value(ethernet_root.get("HostName")),
                "domain": self._clean_network_value(ethernet_root.get("DomainName")),
                "device_type": "Crestron CP4N",
                "current_status": "Online",
                "raw_data": data,
            }
        except Exception as e:
            logger.error(f"[CP4N] get_device_info failed: {e}")
            return {
                "ip_address": ip,
                "port": port,
                "display_id": display_id,
                "make": "Crestron",
                "device_type": "Crestron CP4N",
                "current_status": "Offline",
                "error": str(e),
            }
        finally:
            if session:
                try:
                    session.close()
                except:
                    pass

    def get_ethernet_info(self, ip, port=443):
        """Get Ethernet/IP settings - from print_ethernet_info"""
        session = None
        try:
            session = self._login(ip)
            data = self._get(session, ip, "/Device/Ethernet")
        except Exception as e:
            logger.error(f"[CP4N] get_ethernet_info failed: {e}")
            return {"error": str(e)}
        finally:
            if session:
                try:
                    session.close()
                except:
                    pass

        eth_root = (data.get("Device") or {}).get("Ethernet", {})
        adapters = eth_root.get("Adapters", [])
        
        current_ip = None
        if adapters:
            ipv4 = adapters[0].get("IPv4", {})
            addresses = ipv4.get("Addresses", [])
            if addresses:
                current_ip = addresses[0].get("Address")

        return {
            "hostname": self._clean_network_value(eth_root.get("HostName")),
            "domain": self._clean_network_value(eth_root.get("DomainName")),
            "ssh_enabled": eth_root.get("IsSshEnabled", False),
            "icmp_ping_enabled": eth_root.get("IsIcmpPingEnabled", False),
            "current_ip": current_ip,
            "adapters": adapters,
            "raw_data": data,
        }

    def get_programs_info(self, ip, port=443):
        """Get programs information - from print_programs"""
        session = None
        try:
            session = self._login(ip)
            data = self._get(session, ip, "/Device/Programs")
        except Exception as e:
            logger.error(f"[CP4N] get_programs_info failed: {e}")
            return {"error": str(e)}
        finally:
            if session:
                try:
                    session.close()
                except:
                    pass

        p = (data.get("Device") or {}).get("Programs") or data.get("Programs") or {}
        
        slots = {}
        for slot, prog in p.get("ProgramInstanceLibrary", {}).items():
            d = prog.get("ProgramDetails", {})
            slots[slot] = {
                "Status": prog.get("Status", "—"),
                "RegistrationStatus": prog.get("RegistrationStatus", "—"),
                "FriendlyName": d.get("FriendlyName", "—"),
                "ProgramFileName": d.get("ProgramFileName", "—"),
                "Programmer": d.get("Programmer", "—"),
                "CompiledOn": d.get("CompiledOn", "—"),
            }

        return {
            "running_count": p.get("ProgramsRunningCount", 0),
            "registered_count": p.get("ProgramsRegisteredCount", 0),
            "licensed_count": p.get("ProgramsLicensedCount", 0),
            "slots": slots,
            "raw_data": data,
        }

    def get_ip_table(self, ip, slot="DeviceSlot1", port=443):
        """Get IP table for a slot - from print_ip_table"""
        slot = self._normalize_slot(slot)
        session = None
        try:
            session = self._login(ip)
            data = self._get(session, ip, f"/Device/Programs/ProgramInstanceLibrary/{slot}/IpTable")
        except Exception as e:
            logger.error(f"[CP4N] get_ip_table failed: {e}")
            return {"error": str(e), "slot": slot, "entries": []}
        finally:
            if session:
                try:
                    session.close()
                except:
                    pass

        entries = (
            (data.get("Device") or {})
            .get("Programs", {})
            .get("ProgramInstanceLibrary", {})
            .get(slot, {})
            .get("IpTable", {})
            .get("Entries")
        )

        if not entries:
            return {"slot": slot, "entries": []}

        # Sort and format entries by IP ID
        sorted_entries = []
        for ip_id, entry in entries.items():
            sorted_entries.append({
                "IpId": entry.get("IpId", ip_id),
                "Address": entry.get("Address", ""),
                "Port": entry.get("Port", ""),
                "ConnectionType": entry.get("ConnectionType", ""),
                "Status": entry.get("Status", ""),
                "Model": entry.get("Model", ""),
                "Description": entry.get("Description", ""),
            })
        
        # Sort by IP ID (hex)
        sorted_entries.sort(key=lambda x: int(x.get("IpId", "0"), 16))
        
        logger.info(f"[CP4N] IP table for {slot}: {len(sorted_entries)} entries")
        return {"slot": slot, "entries": sorted_entries, "raw_data": data}

    def send_program_command(self, ip, command, slot="DeviceSlot1", port=443):
        """Send program command - from run_menu option 6"""
        valid_commands = {"Start", "Stop", "Restart", "Register", "Unregister"}
        if command not in valid_commands:
            raise ValueError(f"Invalid command: {command}")

        slot = self._normalize_slot(slot)
        session = None
        try:
            session = self._login(ip)
            payload = {
                "Device": {
                    "Programs": {
                        "ProgramInstanceLibrary": {slot: {command: True}}
                    }
                }
            }
            result = self._post(session, ip, f"/Device/Programs/ProgramInstanceLibrary/{slot}", payload)
            return result
        finally:
            if session:
                try:
                    session.close()
                except:
                    pass

    def set_static_ip(self, ip, adapter_name, new_ip, subnet_mask, gateway, dns1, dns2, port=443):
        """Set static IP - from run_menu option 3"""
        session = None
        try:
            session = self._login(ip)
            payload = {
                "Device": {
                    "Ethernet": {
                        "Adapters": [
                            {
                                "Name": adapter_name,
                                "IPv4": {
                                    "IsDhcpEnabled": False,
                                    "StaticAddresses": [
                                        {"Address": new_ip, "SubnetMask": subnet_mask}
                                    ],
                                    "StaticDefaultGateway": gateway,
                                    "StaticDns": [dns1, dns2],
                                },
                            }
                        ]
                    }
                }
            }
            return self._post(session, ip, "/Device/Ethernet", payload)
        finally:
            if session:
                try:
                    session.close()
                except:
                    pass

    def set_dhcp(self, ip, adapter_name, port=443):
        """Enable DHCP - from run_menu option 3"""
        session = None
        try:
            session = self._login(ip)
            payload = {
                "Device": {
                    "Ethernet": {
                        "Adapters": [
                            {
                                "Name": adapter_name,
                                "IPv4": {"IsDhcpEnabled": True},
                            }
                        ]
                    }
                }
            }
            return self._post(session, ip, "/Device/Ethernet", payload)
        finally:
            if session:
                try:
                    session.close()
                except:
                    pass

    # ========== NEW: Hostname and Domain Methods ==========

    def set_hostname_digest(self, ip, hostname, port=443):
        """Compatibility wrapper used by send_command."""
        return self.set_hostname(ip, hostname, port)

    def set_domain_digest(self, ip, domain, port=443):
        """Compatibility wrapper used by send_command."""
        return self.set_domain(ip, domain, port)

    def set_hostname(self, ip, hostname, port=443):
        """Set the device hostname using the same Ethernet post style as occupancy."""
        try:
            logger.info(f"[CP4N] Setting hostname to: {hostname}")
            
            # Validate hostname format
            import re
            if not re.match(r'^[a-zA-Z0-9]([a-zA-Z0-9-]*[a-zA-Z0-9])?$', hostname):
                raise Exception("Invalid hostname format. Use only letters, numbers, and hyphens. Cannot start or end with hyphen.")
            
            if len(hostname) > 63:
                raise Exception("Hostname too long. Maximum 63 characters.")
            
            # First try digest auth directly (more reliable)
            url = f"https://{ip}/Device/Ethernet/"
            payload = {"Device": {"Ethernet": {"HostName": hostname}}}
            
            response = requests.post(
                url,
                json=payload,
                auth=HTTPDigestAuth(self.username, self.password),
                verify=False,
                headers={"Content-Type": "application/json"},
                timeout=15
            )
            
            if response.status_code not in [200, 202, 204]:
                raise Exception(f"HTTP {response.status_code}: {response.text[:200]}")
            
            # Refresh ethernet info to confirm
            refreshed_eth = self.get_ethernet_info(ip, port)
            
            return {
                "success": True,
                "hostname": refreshed_eth.get("hostname") or hostname,
                "domain": refreshed_eth.get("domain"),
                "ethernet_info": refreshed_eth,
                "result": {"status": response.status_code}
            }

        except Exception as e:
            logger.error(f"[CP4N] set_hostname failed: {e}")
            raise

    def set_domain(self, ip, domain, port=443):
        """Set the device domain using the same Ethernet post style as occupancy."""
        try:
            logger.info(f"[CP4N] Setting domain to: {domain}")
            
            # First check if DHCP is enabled (domain requires DHCP disabled)
            eth_info = self.get_ethernet_info(ip, port)
            if eth_info.get('dhcp_enabled'):
                logger.warning(f"[CP4N] DHCP is enabled. Domain may not be configurable.")
            
            # Use digest auth directly
            url = f"https://{ip}/Device/Ethernet/"
            payload = {"Device": {"Ethernet": {"DomainName": domain}}}
            
            response = requests.post(
                url,
                json=payload,
                auth=HTTPDigestAuth(self.username, self.password),
                verify=False,
                headers={"Content-Type": "application/json"},
                timeout=15
            )
            
            if response.status_code not in [200, 202, 204]:
                raise Exception(f"HTTP {response.status_code}: {response.text[:200]}")
            
            # Refresh ethernet info
            refreshed_eth = self.get_ethernet_info(ip, port)
            
            return {
                "success": True,
                "hostname": refreshed_eth.get("hostname"),
                "domain": refreshed_eth.get("domain") or domain,
                "ethernet_info": refreshed_eth,
                "result": {"status": response.status_code}
            }

        except Exception as e:
            logger.error(f"[CP4N] set_domain failed: {e}")
            raise

    # ──────────────────────────────────────────────
    # Reboot Methods (from your CP4NClient)
    # ──────────────────────────────────────────────

    def _reboot_via_ssh(self, ip):
        """Reboot via SSH"""
        if not PARAMIKO_AVAILABLE:
            return {"success": False, "method": "ssh", "message": "Paramiko not installed"}

        try:
            ssh = paramiko.SSHClient()
            ssh.set_missing_host_key_policy(paramiko.AutoAddPolicy())
            ssh.connect(ip, username=self.username, password=self.password, timeout=10)
            ssh.exec_command("reboot")
            ssh.close()
            return {"success": True, "method": "ssh", "message": "SSH reboot command sent"}
        except Exception as e:
            return {"success": False, "method": "ssh", "message": str(e)}

    def _reboot_via_api(self, ip):
        """Reboot via API"""
        reboot_url = f"https://{ip}/Device/DeviceOperations/"
        payload = {"Device": {"DeviceOperations": {"Reboot": True}}}
        try:
            response = requests.post(
                reboot_url,
                json=payload,
                auth=HTTPDigestAuth(self.username, self.password),
                verify=False,
                headers={"Content-Type": "application/json"},
                timeout=5,
            )
            if response.status_code in [200, 202, 204]:
                return {"success": True, "method": "api", "message": "API reboot accepted"}
            return {"success": False, "method": "api", "message": f"HTTP {response.status_code}"}
        except (requests.exceptions.ConnectTimeout, requests.exceptions.ConnectionError):
            return {"success": True, "method": "api", "message": "Connection lost - rebooting"}
        except Exception as e:
            return {"success": False, "method": "api", "message": str(e)}

    def reboot_device(self, ip, port=443):
        """Smart reboot - tries SSH first, then API"""
        if not self.username or not self.password:
            return {"success": False, "message": "Missing credentials"}

        if PARAMIKO_AVAILABLE:
            result = self._reboot_via_ssh(ip)
            if result["success"]:
                return result

        return self._reboot_via_api(ip)

    def check_ping(self, ip):
        """Check if device responds to ping"""
        try:
            param = '-n' if subprocess.os.name == 'nt' else '-c'
            response = subprocess.run(
                ["ping", param, "1", "-W", "1000", ip],
                capture_output=True,
                timeout=2,
            )
            return response.returncode == 0
        except:
            return False

    def wait_for_reboot(self, ip, wait_time=180):
        """Wait for device to come back after reboot"""
        # Phase 1: Wait for offline
        offline_detected = False
        start = time.time()
        while time.time() - start < 30:
            if not self.check_ping(ip):
                offline_detected = True
                break
            time.sleep(1)

        if not offline_detected:
            return False

        time.sleep(3)

        # Phase 2: Wait for online
        online_detected = False
        start = time.time()
        while time.time() - start < wait_time:
            if self.check_ping(ip):
                online_detected = True
                break
            time.sleep(2)

        if not online_detected:
            return False

        # Phase 3: Wait for web interface
        time.sleep(5)
        start = time.time()
        while time.time() - start < 60:
            for scheme in ("https", "http"):
                try:
                    r = requests.get(f"{scheme}://{ip}", timeout=3, verify=False)
                    if r.status_code in [200, 401, 403]:
                        return True
                except:
                    pass
            time.sleep(2)

        return True

    # ──────────────────────────────────────────────
    # Helper Methods
    # ──────────────────────────────────────────────

    @staticmethod
    def _normalize_slot(slot):
        """Accept '1' or 'DeviceSlot1' — always return 'DeviceSlot1'"""
        slot = str(slot).strip()
        if slot.isdigit():
            return f"DeviceSlot{slot}"
        return slot

    # ──────────────────────────────────────────────
    # Main Command Handler
    # ──────────────────────────────────────────────

    def send_command(self, ip, port, display_id, command, params=None):
        """
        Handle all CP4N commands.
        This is the main entry point called by cloud_connector.py
        """
        if not self.username or not self.password:
            return False, "Missing credentials"

        logger.info(f"[CP4N] Sending command: {command} to {ip}, params: {params}")
        
        # Handle params as dictionary (preferred method from frontend)
        if params and isinstance(params, dict):
            action = command
            cmd_params = params
        else:
            # Handle legacy string format with colon separation
            if isinstance(command, str) and ':' in command:
                action, param_str = command.split(':', 1)
                params_list = param_str.split(',')
                cmd_params = {'params': params_list}
            else:
                action = command
                cmd_params = {}

        try:
            # ========== Status Commands ==========
            if action == "get_status" or action == "get_device_info":
                device_info = self.get_device_info(ip, port, display_id)
                eth_info = self.get_ethernet_info(ip, port)
                programs_info = self.get_programs_info(ip, port)
                
                result = {
                    "reachable": True,
                    "device_info": device_info,
                    "ethernet_info": eth_info,
                    "programs_info": programs_info,
                    "current_ip": (
                        eth_info.get("current_ip")
                        if isinstance(eth_info, dict) and eth_info.get("current_ip")
                        else device_info.get("ip_address")
                    ),
                    "mac_address": device_info.get("mac_address"),
                    "model": device_info.get("model"),
                    "serial_number": device_info.get("serial_number"),
                    "firmware": device_info.get("firmware"),
                    "api_version": device_info.get("api_version"),
                    "build_date": device_info.get("build_date"),
                    "category": device_info.get("category"),
                    "puf_version": device_info.get("puf_version"),
                    "device_key": device_info.get("device_key"),
                    "hostname": (
                        eth_info.get("hostname")
                        if isinstance(eth_info, dict) and eth_info.get("hostname")
                        else device_info.get("hostname")
                    ),
                    "domain": (
                        eth_info.get("domain")
                        if isinstance(eth_info, dict) and eth_info.get("domain")
                        else device_info.get("domain")
                    ),
                }
                return True, json.dumps(result)

            elif action == "get_ethernet":
                result = self.get_ethernet_info(ip, port)
                return True, json.dumps(result)

            elif action == "get_programs":
                result = self.get_programs_info(ip, port)
                return True, json.dumps(result)

            elif action == "get_iptable":
                if isinstance(cmd_params, dict):
                    slot = cmd_params.get('slot', 'DeviceSlot1')
                else:
                    slot = "DeviceSlot1"
                logger.info(f"[CP4N] Getting IP table for slot: {slot}")
                result = self.get_ip_table(ip, slot, port)
                return True, json.dumps(result)

            # ========== Network Commands ==========
            elif action == "set_static_ip":
                if isinstance(cmd_params, dict):
                    adapter = cmd_params.get('adapter', 'LAN')
                    address = cmd_params.get('address', '')
                    mask = cmd_params.get('mask', '255.255.255.0')
                    gateway = cmd_params.get('gateway', '')
                    dns1 = cmd_params.get('dns1', '8.8.8.8')
                    dns2 = cmd_params.get('dns2', '8.8.4.4')
                else:
                    params_list = cmd_params.get('params', [])
                    adapter = params_list[0] if len(params_list) > 0 else "LAN"
                    address = params_list[1] if len(params_list) > 1 else ""
                    mask = params_list[2] if len(params_list) > 2 else "255.255.255.0"
                    gateway = params_list[3] if len(params_list) > 3 else ""
                    dns1 = params_list[4] if len(params_list) > 4 else "8.8.8.8"
                    dns2 = params_list[5] if len(params_list) > 5 else "8.8.4.4"
                
                result = self.set_static_ip(ip, adapter, address, mask, gateway, dns1, dns2, port)
                return True, json.dumps(result)

            elif action == "set_dhcp":
                if isinstance(cmd_params, dict):
                    adapter = cmd_params.get('adapter', 'LAN')
                else:
                    params_list = cmd_params.get('params', [])
                    adapter = params_list[0] if params_list else "LAN"
                
                result = self.set_dhcp(ip, adapter, port)
                return True, json.dumps(result)

            # ========== NEW: Hostname and Domain Commands ==========
            # In send_command method, update the set_hostname and set_domain handlers:

            elif action == "set_hostname":
                if isinstance(cmd_params, dict):
                    hostname = cmd_params.get('hostname', '')
                else:
                    hostname = cmd_params.get('params', [''])[0] if cmd_params.get('params') else ''
                
                if hostname:
                    try:
                        result = self.set_hostname_digest(ip, hostname, port)
                        return True, json.dumps({
                            "success": True,
                            "message": f"Hostname set to {result.get('hostname') or hostname}",
                            "hostname": result.get("hostname") or hostname,
                            "domain": result.get("domain"),
                            "ethernet_info": result.get("ethernet_info"),
                            "result": result.get("result", result),
                        })
                    except Exception as e:
                        return False, f"Failed to set hostname: {e}"
                return False, "Missing hostname"

            elif action == "set_domain":
                if isinstance(cmd_params, dict):
                    domain = cmd_params.get('domain', '')
                else:
                    domain = cmd_params.get('params', [''])[0] if cmd_params.get('params') else ''
                
                if domain:
                    try:
                        result = self.set_domain_digest(ip, domain, port)
                        return True, json.dumps({
                            "success": True,
                            "message": f"Domain set to {result.get('domain') or domain}",
                            "hostname": result.get("hostname"),
                            "domain": result.get("domain") or domain,
                            "ethernet_info": result.get("ethernet_info"),
                            "result": result.get("result", result),
                        })
                    except Exception as e:
                        return False, f"Failed to set domain: {e}"
                return False, "Missing domain"

            # ========== Program Commands ==========
            elif action == "program_command":
                if isinstance(cmd_params, dict):
                    command_name = cmd_params.get('command', '')
                    slot = cmd_params.get('slot', 'DeviceSlot1')
                else:
                    params_list = cmd_params.get('params', [])
                    command_name = params_list[0] if len(params_list) > 0 else ""
                    slot = params_list[1] if len(params_list) > 1 else "DeviceSlot1"
                
                if command_name:
                    result = self.send_program_command(ip, command_name, slot, port)
                    return True, json.dumps(result)
                return False, "Missing program command"

            # ========== Reboot Commands ==========
            elif action == "reboot":
                result = self.reboot_device(ip, port)
                return result.get("success", False), result.get("message", "")

            elif action == "wait_reboot":
                if isinstance(cmd_params, dict):
                    wait_time = cmd_params.get('wait_time', 180)
                else:
                    wait_time = 180
                result = self.wait_for_reboot(ip, wait_time)
                return result, "Reboot completed" if result else "Reboot timeout"

            else:
                return False, f"Unknown command: {action}"

        except Exception as e:
            logger.error(f"[CP4N] Command failed: {e}")
            import traceback
            traceback.print_exc()
            return False, str(e)

    def query_status(self, ip, port=443, display_id=None):
        """Quick status query for device list - returns full data for frontend"""
        try:
            logger.info(f"[CP4N] query_status called for {ip}:{port}")
            
            device_info = self.get_device_info(ip, port, display_id)
            eth_info = self.get_ethernet_info(ip, port)
            programs_info = self.get_programs_info(ip, port)
            
            result = {
                "reachable": device_info.get("current_status") == "Online",
                "power": "ON",
                "device_name": device_info.get("device_name"),
                "model": device_info.get("model"),
                "serial_number": device_info.get("serial_number"),
                "firmware": device_info.get("firmware"),
                "current_ip": (
                    eth_info.get("current_ip")
                    if isinstance(eth_info, dict) and eth_info.get("current_ip")
                    else device_info.get("ip_address")
                ),
                "mac_address": device_info.get("mac_address"),
                "hostname": (
                    eth_info.get("hostname")
                    if isinstance(eth_info, dict) and eth_info.get("hostname")
                    else device_info.get("hostname")
                ),
                "domain": (
                    eth_info.get("domain")
                    if isinstance(eth_info, dict) and eth_info.get("domain")
                    else device_info.get("domain")
                ),
                # CRITICAL: These nested objects are needed by frontend
                "device_info": device_info,
                "ethernet_info": eth_info,
                "programs_info": programs_info,
                "error": device_info.get("error"),
            }
            
            logger.info(f"[CP4N] query_status returning with device_info: {bool(result.get('device_info'))}")
            return result
            
        except Exception as e:
            logger.error(f"[CP4N] query_status failed: {e}")
            import traceback
            traceback.print_exc()
            return {
                "reachable": False,
                "error": str(e),
                "device_info": {},
                "ethernet_info": {},
                "programs_info": {}
            }
