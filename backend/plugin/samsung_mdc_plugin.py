#  Samsung_mdc_plugin.py
 
"""
Manual Platform Plugin: SamsungMDCPlugin
"""
import socket
import json
import threading
import time
import re
import asyncio
import subprocess
import platform
import requests
import xml.etree.ElementTree as ET
 
from .base import ManualPlatformPlugin
 
 
class SamsungMDCPlugin(ManualPlatformPlugin):
    """Samsung MDC Protocol Plugin"""
   
    name = "samsung_mdc"
    display_name = "Samsung MDC"
    description = "Samsung MDC Display Control"
    supports_display_id = True
    supports_port = True
    default_port = 1515
   
    # Commands: {key: (bytes, description)}
    COMMANDS = {
        "power_on": (b"\xAA\x11\xFE\x01\x01\x11", "Power ON"),
        "power_off": (b"\xAA\x11\xFE\x01\x00\x10", "Power OFF"),
        "hdmi_1": (b"\xAA\x14\xFE\x01\x21\x34", "HDMI 1"),
        "hdmi_2": (b"\xAA\x14\xFE\x01\x23\x36", "HDMI 2"),
        "hdmi_3": (b"\xAA\x14\xFE\x01\x31\x44", "HDMI 3"),
        "display_port": (b"\xAA\x14\xFE\x01\x0F\x22", "DisplayPort"),
        "dvi": (b"\xAA\x14\xFE\x01\x0C\x1F", "DVI"),
        "pc": (b"\xAA\x14\xFE\x01\x04\x17", "PC (RGB)"),
        "av": (b"\xAA\x14\xFE\x01\x08\x1B", "AV"),
        "volume_up": (b"\xAA\x62\xFE\x01\x00\x61", "Volume Up"),
        "volume_down": (b"\xAA\x62\xFE\x01\x01\x62", "Volume Down"),
        "mute_on": (b"\xAA\x13\xFE\x01\x01\x13", "Mute ON"),
        "mute_off": (b"\xAA\x13\xFE\x01\x00\x12", "Mute OFF"),
        # ✅ Brightness — MDC command 0x52
        "brightness_up":   (b"\xAA\x52\xFE\x01\x01\x52", "Brightness Up"),
        "brightness_down": (b"\xAA\x52\xFE\x01\x00\x51", "Brightness Down"),
    }
   
    QUERY_COMMANDS = {
        "power": b"\xAA\x11\xFE\x00\x11",
        "input": b"\xAA\x14\xFE\x00\x14",
        "volume": b"\xAA\x12\xFE\x00\x12",
        "mute": b"\xAA\x13\xFE\x00\x13",
         # ✅ Brightness query — MDC command 0x52
        "brightness": b"\xAA\x52\xFE\x00\x52",
    }
   
    def get_device_info(self, ip, port=1515, display_id="00"):
        """Get device info via UPnP/SSDP discovery"""
        import subprocess
        import platform
        import requests
        import xml.etree.ElementTree as ET
        import re
       
        def ping_host():
            param = "-n" if platform.system().lower() == "windows" else "-c"
            result = subprocess.run(["ping", param, "1", ip], capture_output=True)
            return result.returncode == 0
       
        def get_mac():
            try:
                if platform.system().lower() == "windows":
                    output = subprocess.check_output(["arp", "-a", ip], text=True)
                    match = re.search(r"([0-9a-fA-F]{2}[-:]){5}[0-9a-fA-F]{2}", output)
                else:
                    output = subprocess.check_output(["arp", "-n", ip], text=True)
                    match = re.search(r"([0-9a-fA-F]{2}:){5}[0-9a-fA-F]{2}", output)
                return match.group(0).lower() if match else None
            except:
                return None
       
        is_online = ping_host()
        mac = get_mac() if is_online else None
       
        # Try UPnP discovery
        upnp_info = self._discover_upnp(ip) if is_online else None
       
        # Get serial - prefer UPnP serial, fallback to MAC
        serial = upnp_info.get("serialNumber") if upnp_info else None
        if not serial or serial == "serialNumber":
            serial = mac  # Use MAC as fallback
       
        return {
            "ip_address": ip,
            "port": port,
            "display_id": display_id,
            "make": "Samsung",
            "model": upnp_info.get("model", "QB Series") if upnp_info else "QB Series",
            "serial_number": serial,
            "mac_address": mac,
            "current_status": "Online" if is_online else "Offline",
        }
   
    def _discover_upnp(self, ip):
        """Discover device via SSDP"""
        MSEARCH = (
            'M-SEARCH * HTTP/1.1\r\n'
            'HOST:239.255.255.250:1900\r\n'
            'MAN:"ssdp:discover"\r\n'
            'MX:2\r\n'
            'ST: ssdp:all\r\n'
            '\r\n'
        )
       
        try:
            sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM, socket.SOCK_DGRAM)
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
            sock.settimeout(3)
            sock.sendto(MSEARCH.encode("utf-8"), ("239.255.255.250", 1900))
           
            location = None
            while True:
                data, addr = sock.recvfrom(65507)
                if addr[0] == ip:
                    response = data.decode("utf-8", errors="ignore")
                    for line in response.split("\r\n"):
                        if line.lower().startswith("location:"):
                            location = line.split(":", 1)[1].strip()
                            break
                    break
            sock.close()
           
            if location:
                resp = requests.get(location, timeout=3)
                if resp.status_code == 200:
                    root = ET.fromstring(resp.text)
                    ns = {'upnp': 'urn:schemas-upnp-org:device-1-0'}
                    device = root.find(".//upnp:device", ns)
                    if device is not None:
                        return {
                            "model": device.findtext("upnp:modelName", ""),
                            "serial": device.findtext("upnp:serialNumber", ""),
                            "name": device.findtext("upnp:friendlyName", ""),
                        }
        except:
            pass
        return {}
   
    def send_command(self, ip, port, display_id, command_key):
        """Send control command to device"""
        if command_key not in self.COMMANDS:
            return False, f"Unknown command: {command_key}"
 
        # Quick reachability check to return a friendly error instead of a long socket timeout
        try:
            socket.create_connection((ip, port), timeout=3).close()
        except Exception as e:
            return False, f"Device unreachable at {ip}:{port} ({e})"
 
        raw_bytes, label = self.COMMANDS[command_key]
       
        # Adjust display ID if needed
        if display_id != "00":
            raw_bytes = bytes([raw_bytes[0], int(display_id, 16)]) + raw_bytes[2:]
       
        try:
            sock = self.connect(ip, port)
            sock.sendall(raw_bytes)
           
            # Try to read response
            try:
                sock.settimeout(2)
                response = sock.recv(64)
                resp_hex = " ".join(f"{b:02X}" for b in response)
            except socket.timeout:
                resp_hex = None
            except Exception:
                resp_hex = None
           
            sock.close()
            return True, f"{label} - Response: {resp_hex or 'None'}"
        except Exception as e:
            return False, f"Send failed: {e}"
   
    def query_status(self, ip, port=1515, display_id="00"):
        """Query device status"""
        status = {}
       
        for label, raw_bytes in self.QUERY_COMMANDS.items():
            # Adjust display ID
            cmd = bytes([raw_bytes[0], int(display_id, 16)]) + raw_bytes[2:] if display_id != "00" else raw_bytes
           
            try:
                sock = self.connect(ip, port)
                sock.sendall(cmd)
                sock.settimeout(3)
                response = sock.recv(64)
                sock.close()
               
                # Parse response
                if len(response) >= 6 and response[0] == 0xAA and response[1] == 0xFF:
                    # Samsung MDC replies: AA FF ID LEN CMD DATA CHK
                    data_byte = None
                    if len(response) >= 7:
                        data_byte = response[5]          # typical data position
                    elif len(response) >= 2:
                        data_byte = response[-2]         # fallback: second last byte
 
                    if label == "power":
                        status["power"] = "ON" if (data_byte or 0) == 0x01 else "OFF"
                        status["is_powered_on"] = status["power"] == "ON"
                    elif label == "input":
                        input_map = {
                            0x14: "HDMI 1", 0x1E: "HDMI 2", 0x0C: "DVI",
                            0x04: "PC", 0x08: "AV", 0x18: "DisplayPort"
                        }
                        status["input"] = input_map.get(data_byte or 0, "Unknown")
                    elif label == "volume":
                        status["volume"] = data_byte or 0
                    elif label == "mute":
                        status["mute"] = "ON" if (data_byte or 0) == 0x01 else "OFF"
                    elif label == "brightness":
                        status["brightness"] = data_byte or 0
            except:
                pass
       
        return status
 
 