

import socketio 
import logging
import time 
import threading 
import platform 
import psutil 
import socket 
import json
import base64
import io
import os
import shutil
import tempfile
import zipfile
import hashlib
import subprocess
import sys
 
from socketio import exceptions as sio_exceptions
 
from utils.config import Config
 
from utils.state import EdgeState
 
logger = logging.getLogger(__name__)
 
 
class CloudConnector:
 
    def __init__(self, config: dict):
 
        self.config        = config
 
        self.cloud_url     = config.get('CLOUD_URL', '')
 
        self.api_key       = config.get('API_KEY', '')
 
        self.edge_name     = config.get('EDGE_NAME', 'Edge-Collector')
 
        self.location      = config.get('LOCATION', 'Unknown')
 
        self.socketio_path = config.get('SOCKETIO_PATH', 'socket.io') or 'socket.io'
 
        self.namespace     = config.get('SOCKETIO_NAMESPACE') or '/'
 
        self.sio = socketio.Client(
 
            reconnection=True,
 
            reconnection_attempts=0,
 
            reconnection_delay=5,
 
            reconnection_delay_max=60
 
        )
 
        self.connected        = False
 
        self.edge_id          = None
 
        self.command_handlers = {}
 
        # Watchlist: list of dicts pushed by cloud via sync_devices
 
        # Each entry: { ip_address, port, protocol, plugin_name, plugin_config? }
 
        self._watchlist      = []
 
        self._watchlist_lock = threading.Lock()
 
        # Status polling thread
 
        self._polling_thread = None
 
        self._polling_active = False
 
        # Store backend dir for plugin loading
        _current_file = os.path.abspath(__file__)
        _services_dir = os.path.dirname(_current_file)
        _backend_dir  = os.path.dirname(_services_dir)
        _root_dir     = os.path.dirname(_backend_dir)
 
        self.backend_dir   = _backend_dir
        self.edge_root_dir = _root_dir
 
        if _root_dir not in sys.path:
            sys.path.insert(0, _root_dir)
        if _backend_dir not in sys.path:
            sys.path.insert(0, _backend_dir)
 
        self._setup_socket_events()
 
 
   
 
    # ════════════════════════════════════════════════════════════
    # SOCKET.IO EVENT SETUP
    # ════════════════════════════════════════════════════════════
 
   
 
    def _setup_socket_events(self):
 
        @self.sio.event(namespace=self.namespace)
 
        def connect():
 
            self.connected = True
 
            EdgeState.set('cloud_connected', True)
 
            logger.info(f"Connected to cloud: {self.cloud_url}")
 
            self._register_edge()
 
        @self.sio.event(namespace=self.namespace)
 
        def disconnect():
 
            self.connected       = False
 
            self._polling_active = False
 
            EdgeState.set('cloud_connected', False)
 
            logger.warning("Disconnected from cloud. Will reconnect...")
 
        @self.sio.on('registered', namespace=self.namespace)
 
        def on_registered(data):
 
            edge_id = (data or {}).get('edge_id')
 
            if not edge_id:
 
                logger.warning("Registered event received without edge_id; keeping existing edge_id")
 
                return
 
            self.edge_id = edge_id
 
            EdgeState.set('edge_id', self.edge_id)
 
            logger.info(f"Registered with cloud. edge_id={self.edge_id}")
 
            self._start_polling()
 
            threading.Thread(
                target=self._check_plugin_version,
                daemon=True
            ).start()
 
        @self.sio.on('registration_failed', namespace=self.namespace)
 
        def on_registration_failed(data):
 
            logger.error(f"Registration failed: {data.get('error')}. Check your API key.")
 
            self.sio.disconnect()
 
        @self.sio.on('sync_devices', namespace=self.namespace)
 
        def on_sync_devices(data):
 
            """
 
            Cloud pushes the full device list for this edge to monitor.
 
            data = {
 
                devices: [
 
                    { ip_address, port, protocol, plugin_name, plugin_config? },
 
                    ...
 
                ]
 
            }
 
            """
 
            devices = data.get('devices', [])
 
            with self._watchlist_lock:
 
                self._watchlist = devices
 
            EdgeState.set('watchlist', devices)
 
            # Log watchlist summary for debugging which devices are edge-managed.
            try:
                summary = []
                for d in devices:
                    summary.append({
                        "ip": d.get("ip_address"),
                        "port": d.get("port"),
                        "plugin": d.get("plugin_name"),
                        "protocol": d.get("protocol"),
                    })
                logger.info(
                    f"Watchlist synced: {len(devices)} devices to monitor | "
                    f"devices={summary}"
                )
            except Exception:
                logger.info(f"Watchlist synced: {len(devices)} devices to monitor")
 
        @self.sio.on('plugin_update_bundle', namespace=self.namespace)
        def on_plugin_update_bundle(data):
            threading.Thread(
                target=self._apply_plugin_update,
                args=(data,),
                daemon=True
            ).start()
 
        @self.sio.on('command', namespace=self.namespace)
 
        def on_command(data):
 
            """
 
            Cloud sends a command. Runs in a separate thread so
 
            the socket event loop is never blocked.
 
            """
 
            logger.info(f"Received command: {data.get('command_type')}")
 
            threading.Thread(
 
                target=self._handle_command,
 
                args=(data,),
 
                daemon=True
 
            ).start()
 
        @self.sio.on('ping_edge', namespace=self.namespace)
 
        def on_ping(data):
 
            self._emit_safe('pong_edge', {
 
                'edge_id':   self.edge_id,
 
                'timestamp': time.time()
 
            })
 
 
   
    # ════════════════════════════════════════════════════════════
    # REGISTRATION
    # ════════════════════════════════════════════════════════════
 
   
 
    def _register_edge(self):
 
        """Send registration payload to cloud right after connecting."""
 
        payload = {
 
            'api_key':         self.api_key,
 
            'edge_name':       self.edge_name,
 
            'location':        self.location,
 
            'os':              platform.system(),
 
            'os_version':      platform.version(),
 
            'hostname':        platform.node(),
 
            'cpu_count':       psutil.cpu_count(),
 
            'total_memory_gb': round(psutil.virtual_memory().total / (1024**3), 2),
 
            'agent_version':   '1.0.0',
 
        }
 
        self._emit_safe('register_edge', payload)
 
        logger.info("Registration payload sent")
 
 
    # ════════════════════════════════════════════════════════════
    # PLUGIN NAME RESOLUTION
    # ════════════════════════════════════════════════════════════
 
    # ── Model → plugin key map for same-make devices ─────────────
    _MODEL_PLUGIN_MAP = {
        # Occupancy Sensors
        "CEN-ODT-C-POE":   "crestron_occupancy_sensor",
        "CEN-ODT-C-POE-W": "crestron_occupancy_sensor",
        "GLS-ODT-C-CN":    "crestron_occupancy_sensor",
        # CP4N / 4-Series Control Systems (Full Management)
        "CP4N":     "crestron_ssh",
        "CP4":      "crestron_ssh",
        "CP3":      "crestron_ssh",
        "MC4":      "crestron_ssh",
        "AV4":      "crestron_ssh",
        "AM-3200":  "crestron_ssh",
        "RMC4":     "crestron_ssh",
        "RMC3":     "crestron_ssh",
        "4-SERIES": "crestron_ssh",
        "MMX4X2-HDMI":         "lightware_mmx",
        "MMX4X2-HT200":        "lightware_mmx",
        "MMX4X2-HDMI-USB20-L": "lightware_mmx",
        "TesiraFORTE": "tesira",
        "TesiraFORTE X": "tesira",
        "Tesira SERVER": "tesira",
        "Tesira SERVER-IO": "tesira",
        "TesiraLUX": "tesira",
        "TesiraAMP": "tesira",
        "Voltera": "tesira",




    }
 
    # ── Make / plugin-name aliases ────────────────────────────────
    _PLUGIN_ALIASES = {
        # Samsung
        "samsung":     "samsung_mdc",
        "samsung_mdc": "samsung_mdc",
 
        # LG
        "lg":         "lg_55ef5gl",
        "lg_55ef5gl": "lg_55ef5gl",
 
        # Sennheiser
        "sennheiser":      "sennheiser_tccm",
        "sennheiser_tccm": "sennheiser_tccm",
        "tcc m":           "sennheiser_tccm",
        "tccm":            "sennheiser_tccm",
 
        # Shure
        "shure":        "shure_mxa920",
        "shure_mxa920": "shure_mxa920",
 
        # BrightSign
        "brightsign": "brightsign",
 
        # Crestron
        "crestron_occupancy_sensor": "crestron_occupancy_sensor",
        "crestron_cp4n":             "crestron_ssh",
        "crestron_ssh":              "crestron_ssh",
        "cp4n":                      "crestron_ssh",
        "crestron":                  "crestron_ssh",  # Default; overridden by model-based resolution

        "barco": "barco_clickshare",
        "barco_clickshare": "barco_clickshare",
        "barco_clickshare_c_series": "barco_clickshare",
        "barco_clickshare_cx_series": "barco_clickshare",

        "lightware_ucx": "lightware",
        "lightware_mmx": "lightware_mmx",

        "poly_videoos": "poly_videoos",
        "poly": "poly_videoos",

        "tesira": "tesira",
        "biamp": "tesira",


        "power_conditioner": "power_conditioner",
        "vector":            "power_conditioner",
        "powerconditioner":  "power_conditioner",
                
    }

    # def _model_plugin_match(self, params: dict = None) -> str:
    #     """Return a model-selected plugin key when command metadata is precise enough."""
    #     if not params:
    #         return ""

    #     config = params.get("plugin_config") if isinstance(params.get("plugin_config"), dict) else {}
    #     values = [
    #         params.get("model"),
    #         params.get("device_type"),
    #         params.get("device_name"),
    #         config.get("model"),
    #         config.get("device_type"),
    #         config.get("device_name"),
    #     ]
    #     haystack = " ".join(str(v or "").upper() for v in values)

    #     for model, plugin_key in self._MODEL_PLUGIN_MAP.items():
    #         if model.upper() in haystack:
    #             logger.debug(f"[PLUGIN] Model-based resolution: '{model}' -> '{plugin_key}'")
    #             return plugin_key

    #     oem_name = str(params.get("oem_name") or config.get("oem_name") or "").lower()
    #     if "occupancy" in oem_name:
    #         return "crestron_occupancy_sensor"
    #     if "cp4n" in oem_name or "crestron_ssh" in oem_name or "crestron_cp4n" in oem_name:
    #         return "crestron_ssh"

    #     return ""
    
    def _model_plugin_match(self, params: dict = None) -> str:
        if not params:
            return ""

        config = params.get("plugin_config") if isinstance(params.get("plugin_config"), dict) else {}
        values = [
            params.get("model"),
            params.get("device_type"),
            params.get("device_name"),
            config.get("model"),
            config.get("device_type"),
            config.get("device_name"),
        ]
        # Normalise: uppercase, strip dashes and spaces for comparison
        haystack = " ".join(
            str(v or "").upper().replace("-", "").replace(" ", "") for v in values
        )

        for model, plugin_key in self._MODEL_PLUGIN_MAP.items():
            normalised_model = model.upper().replace("-", "").replace(" ", "")
            if normalised_model in haystack:
                logger.debug(f"[PLUGIN] Model-based resolution: '{model}' -> '{plugin_key}'")
                return plugin_key

        oem_name = str(params.get("oem_name") or config.get("oem_name") or "").lower()
        if "occupancy" in oem_name:
            return "crestron_occupancy_sensor"
        if "cp4n" in oem_name or "crestron_ssh" in oem_name:
            return "crestron_ssh"
        # ── ADD THIS ──
        if "mmx" in oem_name:
            return "lightware_mmx"
        # ──────────────

        return ""

    def _normalize_plugin_name(self, raw_name: str, params: dict = None) -> str:
        """
        Resolve a raw plugin name / make string to the exact plugin registry key.
 
        Resolution order:
          1. If raw_name is already a known specific key → return it directly.
          2. If raw_name is a generic make (e.g. 'crestron') AND a model is present
             in params → look up model in _MODEL_PLUGIN_MAP for precision.
          3. Fall back to _PLUGIN_ALIASES generic make entry.
          4. Return the cleaned name as-is.
        """
        name = (raw_name or "").strip().lower().replace("manual_", "")
        model_plugin = self._model_plugin_match(params)
 
        # Step 1: direct alias lookup
        if name in self._PLUGIN_ALIASES:
            resolved = self._PLUGIN_ALIASES[name]
            # Model-based resolution for generic fallback
            if model_plugin and name in ("crestron", "crestron_cp4n", "crestron_ssh"):
                return model_plugin
            if params and resolved == self._PLUGIN_ALIASES.get("crestron"):
                model = (params.get("model") or "").strip()
                if model and model in self._MODEL_PLUGIN_MAP:
                    logger.debug(
                        f"[PLUGIN] Model-based resolution: '{model}' → "
                        f"'{self._MODEL_PLUGIN_MAP[model]}'"
                    )
                    return self._MODEL_PLUGIN_MAP[model]
            return resolved
 
        if model_plugin:
            return model_plugin

        # Step 2: try model-based resolution directly
        if params:
            model = (params.get("model") or "").strip()
            if model and model in self._MODEL_PLUGIN_MAP:
                logger.debug(
                    f"[PLUGIN] Model-based resolution (no alias): '{model}' → "
                    f"'{self._MODEL_PLUGIN_MAP[model]}'"
                )
                return self._MODEL_PLUGIN_MAP[model]
 
        # Step 3: return cleaned name as-is
        logger.debug(f"[PLUGIN] No alias found for '{name}', using as-is")
        return name
 
 
    # ════════════════════════════════════════════════════════════
    # COMMAND HANDLING
    # ════════════════════════════════════════════════════════════
 
    #
 
    def _handle_command(self, data: dict):
 
        """Route incoming command to the correct handler."""
 
        command_type = data.get('command_type', '')
 
        command_id   = data.get('command_id')
 
        params       = data.get('params', {})
 
        try:
 
            if command_type == 'probe_device':
 
                self._handle_probe_device(command_id, params)
 
                return
 
            # ── Device status query ──────────────────────────────────────────
            if command_type in ('query_device_status', 'device_status', 'query_status',
                               'get_status', 'device_query', 'query_device', 'status'):
                self._handle_device_status(command_id, params)
                return
 
            # ── Device control command ────────────────────────────────────────
            if command_type in ('device_command', 'device_control', 'send_command',
                               'control_device', 'execute_command', 'run_command', 'command'):
                self._handle_device_control(command_id, params)
                return
 
            # Other command types use registered handlers
 
            handler = self.command_handlers.get(command_type)
 
            if handler:
 
                try:
 
                    result = handler(data.get('device_id'), params)
 
                    self.send_command_result(command_id, 'success', result)
 
                except Exception as e:
 
                    logger.error(f"Command '{command_type}' failed: {e}")
 
                    self.send_command_result(command_id, 'failed', str(e))
 
            else:
 
                logger.warning(f"No handler registered for command: {command_type}")
 
                self.send_command_result(command_id, 'failed', f'Unknown command: {command_type}')
 
        except Exception as e:
 
            logger.exception(f"Command '{command_type}' failed")
 
            self.send_command_result(command_id, 'failed', {'error': str(e)})
 
 
    def _load_plugin_for_command(self, params: dict):
        """
        Load the appropriate plugin based on command parameters.
        """
        plugin_name   = params.get('plugin_name') or params.get('make') or ''
        clean_name    = self._normalize_plugin_name(plugin_name, params)
        plugin_config = params.get('plugin_config') if isinstance(params.get('plugin_config'), dict) else {}

        # Fallback credential extraction for clients that send auth fields
        # outside plugin_config (common in control panel payloads).
        if "serial_number" not in plugin_config:
            plugin_config["serial_number"] = (
                params.get("serial_number")
                or params.get("serialNumber")
                or params.get("serial")
                or params.get("x_api_key")
                or params.get("xApiKey")
            )
        if "x_api_key" not in plugin_config:
            plugin_config["x_api_key"] = (
                params.get("x_api_key")
                or params.get("xApiKey")
                or plugin_config.get("serial_number")
            )

        # Remove empty values so merged config stays clean.
        plugin_config = {
            k: v for k, v in plugin_config.items()
            if v is not None and str(v).strip() != ""
        }

        # Watchlist fallback: if cloud didn't include plugin_config in this
        # command, recover it from the last synced watchlist entry by IP/plugin.
        if not plugin_config:
            ip = params.get("ip")
            if ip:
                try:
                    with self._watchlist_lock:
                        watchlist = list(self._watchlist)
                    for dev in watchlist:
                        if str(dev.get("ip_address") or "").strip() != str(ip).strip():
                            continue
                        dev_plugin_name = self._normalize_plugin_name(
                            dev.get("plugin_name") or dev.get("make") or "",
                            {"plugin_config": dev.get("plugin_config") or {}},
                        )
                        if dev_plugin_name != clean_name:
                            continue
                        wl_cfg = dev.get("plugin_config") if isinstance(dev.get("plugin_config"), dict) else {}
                        if wl_cfg:
                            plugin_config = {**wl_cfg}
                            break
                except Exception as e:
                    logger.debug(f"[PLUGIN] watchlist credential fallback failed: {e}")
 
        local_plugin_configs = self.config.get('PLUGIN_CONFIGS', {})
        merged_config = {**local_plugin_configs.get(clean_name, {}), **plugin_config}

        if "power_conditioner" in clean_name:
            logger.info(
                "[PLUGIN] power_conditioner config presence: has_serial=%s has_x_api_key=%s keys=%s",
                bool(merged_config.get("serial_number")),
                bool(merged_config.get("x_api_key")),
                sorted(list(merged_config.keys())),
            )
 
        logger.debug(f"[PLUGIN] Loading plugin: raw='{plugin_name}' → resolved='{clean_name}'")
 
        try:
            if self.backend_dir not in sys.path:
                sys.path.insert(0, self.backend_dir)
            from plugin import get_plugin
            logger.info(f"[PLUGIN] Successfully imported get_plugin from backend/plugin")
        except ImportError as e:
            logger.error(f"Failed to import from backend.plugin: {e}")
            try:
                import importlib.util
                plugin_init_path = os.path.join(self.backend_dir, 'plugin', '__init__.py')
                logger.info(f"[PLUGIN] Trying to load from: {plugin_init_path}")
                if os.path.exists(plugin_init_path):
                    spec = importlib.util.spec_from_file_location("plugin_module", plugin_init_path)
                    plugin_module = importlib.util.module_from_spec(spec)
                    spec.loader.exec_module(plugin_module)
                    get_plugin = plugin_module.get_plugin
                    logger.info(f"[PLUGIN] Loaded from file: {plugin_init_path}")
                else:
                    raise ImportError(f"plugin __init__.py not found at {plugin_init_path}")
            except Exception as e2:
                logger.error(f"All import attempts failed: {e2}")
                raise RuntimeError(f"Plugin system not available: {e2}")
 
        plugin = get_plugin(clean_name, config=merged_config)
        if not plugin:
            raise RuntimeError(f"Plugin not found for '{plugin_name}' (normalized='{clean_name}')")
 
        return plugin, clean_name
 
    def _handle_device_status(self, command_id: str, params: dict):
        """Handle device status query command."""
        try:
            plugin, clean_name = self._load_plugin_for_command(params)
 
            ip = params.get('ip')
            if not ip:
                self.send_command_result(command_id, 'failed', {'error': 'ip is required'})
                return
 
            port       = int(params.get('port') or getattr(plugin, 'default_port', 443))
            display_id = str(params.get('display_id') or "00")
 
            logger.info(f"Querying status for {ip}:{port} using plugin '{clean_name}'")
 
            status = plugin.query_status(ip=ip, port=port, display_id=display_id)
 
            if not status:
                status = {}
 
            if 'reachable' not in status:
                status['reachable'] = status.get('current_status') in ('Normal', 'Online', 'Ready')
 
            self.send_command_result(command_id, 'success', status)
            logger.info(f"Status query success for {ip}: reachable={status.get('reachable')}")
 
        except Exception as e:
            logger.error(f"Device status query failed: {e}")
            self.send_command_result(command_id, 'failed', {'error': str(e)})
 
    def _handle_device_control(self, command_id: str, params: dict):
        """Handle device control command."""
        try:
            plugin, clean_name = self._load_plugin_for_command(params)
 
            ip      = params.get('ip')
            command = params.get('command_key') or params.get('command')
 
            if not ip or not command:
                self.send_command_result(
                    command_id, 'failed',
                    {'error': 'ip and command are required'}
                )
                return
 
            port       = int(params.get('port') or getattr(plugin, 'default_port', 443))
            display_id = str(params.get('display_id') or "00")
            cmd_params = params.get('params') or {}
 
            logger.info(
                f"Executing command '{command}' on {ip}:{port} "
                f"using plugin '{clean_name}' with params={cmd_params}"
            )
 
            # ── Route to correct send_command signature per plugin ───────────
            if "samsung" in clean_name:
                ok, msg = plugin.send_command(
                    ip=ip, port=port, display_id=display_id,
                    command_key=command
                )
            elif "brightsign" in clean_name:
                ok, msg = plugin.send_command(
                    ip=ip, port=port, display_id=display_id,
                    command={"action": command, "params": cmd_params}
                )
            elif "lg" in clean_name:
                # LG plugin does NOT accept params parameter
                ok, msg = plugin.send_command(
                    ip=ip, port=port, display_id=display_id,
                    command=command
                )
            elif "crestron" in clean_name:
                ok, msg = plugin.send_command(
                    ip=ip, port=port, display_id=display_id,
                    command=command, params=cmd_params
                )
            elif "barco" in clean_name:
                ok, msg = plugin.send_command(
                    ip=ip, port=port, display_id=display_id,
                    command=command
                )
            elif "lightware" in clean_name:
                ok, msg = plugin.send_command(
                    ip=ip, port=port, display_id=display_id,
                    command=command, params=cmd_params
                )
            elif "poly" in clean_name:
                ok, msg = plugin.send_command(
                    ip=ip, port=port, display_id=display_id,
                    command=command, params=cmd_params
                )
            elif "tesira" in clean_name:
                ok, msg = plugin.send_command(
                    ip=ip, port=port, display_id=display_id,
                    command=command, params=cmd_params
                ) 


            elif "power_conditioner" in clean_name:
                ok, msg = plugin.send_command(
                    ip=ip, port=port, display_id=display_id,
                    command=command, params=cmd_params
    )          
            else:
                # Sennheiser, Shure and any future plugin: command + params
                ok, msg = plugin.send_command(
                    ip=ip, port=port, display_id=display_id,
                    command=command, params=cmd_params
                )

            
 
            if ok:
                if isinstance(msg, (dict, list)):
                    # Rich payload (schedules, reports, status dicts) — send directly
                    self.send_command_result(command_id, 'success', msg)
                else:
                    self.send_command_result(command_id, 'success', {'message': str(msg)})
                logger.info(f"Command '{command}' succeeded on {ip}")
            else:
                self.send_command_result(command_id, 'failed', {'error': str(msg)})
                logger.warning(f"Command '{command}' failed on {ip}: {msg}")
        except Exception as e:
            logger.error(f"Device control command failed: {e}")
            self.send_command_result(command_id, 'failed', {'error': str(e)})
               
    def _handle_probe_device(self, command_id: str, params: dict):
 
        """
 
        Cloud asks edge to probe a local device and return its full info.
 
        params = {
 
            ip,
 
            port,
 
            protocol,
 
            plugin_name,       e.g. "manual_qsys" or "manual_samsung_mdc"
 
            plugin_config      optional dict: { username, password, ... }\
            
 
        }
 
        Sends command_result back to cloud:
 
          success → full device_info dict (model, serial, firmware, status, etc.)
 
          failed  → { error, ip_address, current_status: "Offline" }
 
        """
 
        ip            = params.get('ip')
 
        port          = params.get('port')

        display_id     = str(params.get('display_id') or "00")
 
        plugin_name   = params.get('plugin_name', '')
 
        plugin_config = params.get('plugin_config') or {}
 
        # DEBUG: Log the probe request
        logger.info(f"=== PROBE REQUEST === IP: {ip}, Port: {port}, Plugin: {plugin_name}")
 
        logger.info(f"Probing device: {ip}:{port} plugin={plugin_name}")
 
        try:
 
            device_info = self._probe_device(ip, port, plugin_name, display_id, plugin_config)
 
            logger.info(f"=== PROBE RESULT === Model: {device_info.get('model')}, Status: {device_info.get('current_status')}")
 
            self.send_command_result(command_id, 'success', device_info)
 
            logger.info(
 
                f"Probe success: {ip} -> "
 
                f"model={device_info.get('model', '?')} "
 
                f"serial={device_info.get('serial_number', '?')} "
 
                f"status={device_info.get('current_status', '?')}"
 
            )
 
            logger.info(f"Probe device_info: {device_info}")
 
        except Exception as e:
 
            logger.error(f"Probe failed for {ip}:{port} — {e}")
 
            self.send_command_result(command_id, 'failed', {
 
                'error':          str(e),
 
                'ip_address':     ip,
 
                'current_status': 'Offline'
 
            })
 
 
    def _probe_device(self, ip: str, port, plugin_name: str, display_id: str, plugin_config: dict) -> dict:
        """
        Use the real plugin (from plugin package) to probe the device.
        """
        # Step 1: clean plugin name
        clean_name = self._normalize_plugin_name(plugin_name, {"plugin_config": plugin_config})
 
        # DEBUG: Log the plugin name resolution
        logger.info(f"=== PROBE DEVICE === IP: {ip}, Display ID: {display_id}, Original plugin: {plugin_name}, Clean name: {clean_name}")
 
        # Step 2: merge credentials
        local_plugin_configs = self.config.get('PLUGIN_CONFIGS', {})
        local_config         = local_plugin_configs.get(clean_name, {})
        merged_config        = {**local_config, **plugin_config}
 
        # Step 3: load plugin from plugin package
        try:
            from plugin import get_plugin, PLUGIN_REGISTRY
        except ImportError:
            logger.error("[PROBE] plugin package not found in backend/. Falling back to TCP ping.")
            return self._tcp_only_probe(ip, port)
 
        plugin = get_plugin(clean_name, config=merged_config)
 
        if not plugin:
            available = list(PLUGIN_REGISTRY.keys())
            logger.warning(
                f"[PROBE] Plugin '{clean_name}' not found in registry. "
                f"Available plugins: {available}. Falling back to TCP ping."
            )
            return self._tcp_only_probe(ip, port)
 
        # Step 4: resolve port — use plugin default if not provided
        if port is None or str(port).strip() == '' or int(port) <= 0:
            port = getattr(plugin, 'default_port', 1515)
        port = int(port)
 
        # Step 5: call plugin
        logger.info(f"[PROBE] Running plugin '{clean_name}' on {ip}:{port}")
        try:
            device_info = plugin.get_device_info(ip, port, display_id)
 
            logger.info(f"=== DEVICE INFO === {device_info}")
           
            # Always ensure ip_address is in result
            if not device_info.get('ip_address'):
                device_info['ip_address'] = ip
               
            return device_info
        except Exception as e:
            logger.error(f"[PROBE] Plugin '{clean_name}' execution failed: {e}")
            raise
 
 
    def _tcp_only_probe(self, ip: str, port) -> dict:
 
        """
 
        Fallback when no matching plugin found.
 
        Just checks TCP reachability and returns minimal device info.
 
        """
 
        port = int(port) if port else 80
 
        try:
 
            sock = socket.create_connection((ip, port), timeout=5)
 
            sock.close()
 
            status = 'Online'
 
        except Exception:
 
            status = 'Offline'
 
        return {
 
            'device_name':    f"Device at {ip}",
 
            'make':           'Unknown',
 
            'model':          'Unknown',
 
            'serial_number':  '',
 
            'firmware':       '',
 
            'mac_address':    '',
 
            'ip_address':     ip,
 
            'current_status': status,
 
        }
 
 
 
    # ════════════════════════════════════════════════════════════
    # STATUS POLLING LOOP
    # ════════════════════════════════════════════════════════════
 
    #
 
    def _start_polling(self):
 
        """Start background thread that polls watchlist devices every 60s."""
 
        if self._polling_thread and self._polling_thread.is_alive():
 
            return
 
        self._polling_active = True
 
        self._polling_thread = threading.Thread(
 
            target=self._polling_loop,
 
            daemon=True
 
        )
 
        self._polling_thread.start()
 
        logger.info("Status polling loop started (every 60s)")
 
 
    def _polling_loop(self):
 
        """
 
        Every 60 seconds:
 
        1. Snapshot current watchlist
 
        2. TCP ping each device — fast Online/Offline check
 
        3. Push status_update to cloud
 
        """
 
        while self._polling_active and self.connected:
 
            try:
 
                with self._watchlist_lock:
 
                    watchlist = list(self._watchlist)
 
                if watchlist:
 
                    statuses = self._poll_all_devices(watchlist)
 
                    self._send_status_update(statuses)
 
                    online_count = sum(1 for s in statuses if s['status'] == 'Online')
 
                    logger.info(f"Status poll: {online_count}/{len(statuses)} devices online")
 
                else:
 
                    logger.debug("Watchlist empty, skipping poll")
 
            except Exception as e:
 
                logger.error(f"Polling loop error: {e}")
 
            # Wait 60s, wake every second to check stop signal
 
            for _ in range(60):
 
                if not self._polling_active or not self.connected:
 
                    break
 
                time.sleep(1)
 
 
    def _poll_all_devices(self, watchlist: list) -> list:
 
        """
 
        TCP ping every device in the watchlist.
 
        Fast check only — full plugin probe only happens on onboarding.
 
        Returns list of { ip_address, status } dicts.
 
        """
 
        statuses = []
 
        for dev in watchlist:
 
            ip   = dev.get('ip_address')
 
            port = dev.get('port')
 
            if not ip:
 
                continue
 
            if not port or int(port) <= 0:
 
                port = 443
 
            port = int(port)
 
            reachable = self._tcp_ping(ip, port)
 
            statuses.append({
 
                'ip_address': ip,
 
                'status':     'Online' if reachable else 'Offline',
 
            })
 
        return statuses
 
 
    def _tcp_ping(self, ip: str, port: int, timeout: int = 3) -> bool:
 
        """TCP connect check. Returns True if reachable, False if not."""
 
        try:
 
            sock = socket.create_connection((ip, port), timeout=timeout)
 
            sock.close()
 
            return True
 
        except (socket.timeout, ConnectionRefusedError, OSError):
 
            return False
 
 
    def _send_status_update(self, statuses: list):
 
        """Push status_update event to cloud."""
 
        if self.connected and self.edge_id:
            try:
                logger.info(
                    f"Emitting status_update edge_id={self.edge_id} devices={statuses}"
                )
            except Exception:
                logger.info(
                    f"Emitting status_update edge_id={self.edge_id} devices_count={len(statuses)}"
                )
 
            self._emit_safe('status_update', {
 
                'edge_id': self.edge_id,
 
                'devices': statuses,
 
            })
 
 
    # ════════════════════════════════════════════════════════════
    # PLUGIN UPDATE
    # ════════════════════════════════════════════════════════════
 
    def _get_plugin_dir(self):
        return os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "plugin"))
 
    def _get_local_plugin_version(self):
        version_path = os.path.join(self._get_plugin_dir(), "version.json")
        if not os.path.exists(version_path):
            return ""
        try:
            with open(version_path, "r", encoding="utf-8") as f:
                data = json.load(f)
            if isinstance(data, dict):
                return data.get("version", "")
        except Exception as e:
            logger.warning(f"[EDGE] Failed to read local plugin version: {e}")
        return ""
 
    def _check_plugin_version(self):
        if not self.connected:
            return
        current_version = self._get_local_plugin_version()
        self._emit_safe('plugin_version_check', {
            'version': current_version,
            'timestamp': time.time(),
        })
 
    def _apply_plugin_update(self, payload: dict):
        if not payload:
            return
        version = payload.get('version') or ''
        zip_b64 = payload.get('zip_b64')
        manifest = payload.get('manifest') or []
        if not zip_b64:
            return
 
        plugin_dir = self._get_plugin_dir()
        os.makedirs(plugin_dir, exist_ok=True)
        temp_dir = tempfile.mkdtemp(prefix="plugin_update_")
        added_files = []
        updated_files = []
        try:
            def _hash_file(path):
                h = hashlib.sha256()
                with open(path, "rb") as fh:
                    for chunk in iter(lambda: fh.read(8192), b""):
                        h.update(chunk)
                return h.hexdigest()
 
            zip_bytes = base64.b64decode(zip_b64.encode('ascii'))
            with zipfile.ZipFile(io.BytesIO(zip_bytes)) as zf:
                zf.extractall(temp_dir)
 
            for root, _, files in os.walk(temp_dir):
                for name in files:
                    if name == "__init__.py":
                        continue
                    if not (name.endswith(".py") or name == "version.json"):
                        continue
                    src = os.path.join(root, name)
                    dst = os.path.join(plugin_dir, name)
                    if name.endswith(".py"):
                        if os.path.exists(dst):
                            try:
                                if _hash_file(src) != _hash_file(dst):
                                    updated_files.append(name)
                            except Exception:
                                # If hashing fails, fall back to marking as updated.
                                updated_files.append(name)
                        else:
                            added_files.append(name)
                    shutil.copy2(src, dst)
 
            if version:
                version_path = os.path.join(plugin_dir, "version.json")
                version_doc = {
                    "version": version,
                    "updated_at": time.strftime("%Y-%m-%d %H:%M:%S")
                }
                if manifest:
                    version_doc["manifest"] = manifest
                with open(version_path, "w", encoding="utf-8") as f:
                    json.dump(version_doc, f, indent=2)
 
            if manifest:
                self._write_plugin_init(manifest)
 
            added_files_label = ",".join(sorted(set(added_files))) if added_files else "none"
            updated_files_label = ",".join(sorted(set(updated_files))) if updated_files else "none"
            logger.info(
                f"[EDGE] Plugin update applied: version={version} added_files={added_files_label} updated_files={updated_files_label}"
            )
 
            # Auto-restart when plugin code changed so the new plugins are loaded.
            if (added_files or updated_files) and self.config.get("RESTART_ON_PLUGIN_UPDATE", True):
                logger.info("[EDGE] Plugin update detected changes; restarting Edge Collector")
                self._restart_self()
        except Exception as e:
            logger.error(f"[EDGE] Plugin update failed: {e}")
        finally:
            try:
                shutil.rmtree(temp_dir)
            except Exception:
                pass
 
    def _restart_self(self):
        """Restart the Edge Collector process after plugin updates."""
        try:
            # Run from backend directory so relative paths (main.py) resolve.
            backend_dir = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
            args = [sys.executable] + sys.argv
            subprocess.Popen(args, cwd=backend_dir)
        except Exception as e:
            logger.error(f"[EDGE] Failed to restart Edge Collector: {e}")
            return
        # Exit current process after spawning the new one.
        os._exit(0)
 
    def _write_plugin_init(self, manifest):
        """Write a dynamic __init__.py for the plugin package."""
        plugin_dir = self._get_plugin_dir()
       
        content = (
            "\"\"\"\n"
            "Manual Platform Plugin SDK\n"
            "==========================\n"
            "Package for manual platform plugins (Samsung MDC, Q-SYS, etc.)\n"
            "\"\"\"\n\n"
            "import os\n"
            "import pkgutil\n"
            "import importlib\n"
            "import inspect\n"
            "import logging\n\n"
            "from .base import ManualPlatformPlugin\n\n"
            "logger = logging.getLogger(__name__)\n\n"
            "# Plugin registry (populated dynamically)\n"
            "PLUGIN_REGISTRY = {}\n\n"
            "def discover_plugins():\n"
            "    \"\"\"Dynamically discover and register all plugin classes in this package.\"\"\"\n"
            "    global PLUGIN_REGISTRY\n"
            "    PLUGIN_REGISTRY = {}\n"
            "    plugin_dir = os.path.dirname(__file__)\n"
            "    for loader, module_name, is_pkg in pkgutil.walk_packages([plugin_dir]):\n"
            "        if module_name in [\"base\", \"__init__\"]:\n"
            "            continue\n"
            "        try:\n"
            "            module = importlib.import_module(f\".{module_name}\", package=__package__)\n"
            "            for name, obj in inspect.getmembers(module):\n"
            "                if (inspect.isclass(obj) and issubclass(obj, ManualPlatformPlugin) and obj is not ManualPlatformPlugin):\n"
            "                    plugin_key = getattr(obj, \"name\", module_name.replace(\"_plugin\", \"\"))\n"
            "                    PLUGIN_REGISTRY[plugin_key] = obj\n"
            "        except Exception as e:\n"
            "            logger.error(f\"Failed to load plugin module {module_name}: {e}\")\n\n"
            "discover_plugins()\n"
            "logger.info(f\"Loaded {len(PLUGIN_REGISTRY)} plugins: {', '.join(sorted(PLUGIN_REGISTRY.keys()))}\")\n\n"
            "def get_plugin(plugin_name, config=None):\n"
            "    plugin_class = PLUGIN_REGISTRY.get(plugin_name)\n"
            "    if plugin_class:\n"
            "        plugin = plugin_class(config)\n"
            "        _wrap_plugin_device_info(plugin)\n"
            "        return plugin\n"
            "    return None\n\n"
            "def get_available_plugins():\n"
            "    plugins = []\n"
            "    for name, plugin_class in PLUGIN_REGISTRY.items():\n"
            "        try:\n"
            "            instance = plugin_class()\n"
            "            plugins.append({\n"
            "                \"name\": getattr(instance, \"name\", name),\n"
            "                \"display_name\": getattr(instance, \"display_name\", name),\n"
            "                \"description\": getattr(instance, \"description\", \"\"),\n"
            "                \"supports_display_id\": getattr(instance, \"supports_display_id\", True),\n"
            "                \"supports_port\": getattr(instance, \"supports_port\", True),\n"
            "                \"default_port\": getattr(instance, \"default_port\", 1515),\n"
            "                \"supported_models\": getattr(instance, \"SUPPORTED_MODELS\", []),\n"
            "            })\n"
            "        except Exception: pass\n"
            "    return plugins\n\n"
            "def _normalize_device_info(info, ip, port, display_id, plugin):\n"
            "    if info is None: info = {}\n"
            "    info.setdefault(\"ip_address\", ip)\n"
            "    info.setdefault(\"port\", port)\n"
            "    info.setdefault(\"display_id\", display_id)\n"
            "    make = info.get(\"make\") or getattr(plugin, \"display_name\", None) or \"Unknown\"\n"
            "    info[\"make\"] = make\n"
            "    model = info.get(\"model\") or \"Unknown\"\n"
            "    info[\"model\"] = model\n"
            "    if not info.get(\"device_name\"):\n"
            "        if make and model and model != \"Unknown\": info[\"device_name\"] = f\"{make} {model}\"\n"
            "        elif make and make != \"Unknown\": info[\"device_name\"] = f\"{make} Device\"\n"
            "        else: info[\"device_name\"] = f\"Device {ip}\"\n"
            "    if not info.get(\"serial_number\") and info.get(\"mac_address\"): info[\"serial_number\"] = info.get(\"mac_address\")\n"
            "    if \"current_status\" not in info or not info.get(\"current_status\"):\n"
            "        reachable = info.get(\"reachable\")\n"
            "        if reachable is True: info[\"current_status\"] = \"Online\"\n"
            "        elif reachable is False: info[\"current_status\"] = \"Offline\"\n"
            "        else: info[\"current_status\"] = \"Unknown\"\n"
            "    return info\n\n"
            "def _wrap_plugin_device_info(plugin):\n"
            "    if hasattr(plugin, \"_device_info_wrapped\") and plugin._device_info_wrapped: return\n"
            "    original = getattr(plugin, \"get_device_info\", None)\n"
            "    if not callable(original): return\n"
            "    def _wrapped_get_device_info(ip, port=None, display_id=None):\n"
            "        info = original(ip, port, display_id)\n"
            "        return _normalize_device_info(info, ip, port, display_id, plugin)\n"
            "    plugin.get_device_info = _wrapped_get_device_info\n"
            "    plugin._device_info_wrapped = True\n\n"
            "__all__ = [\"ManualPlatformPlugin\", \"PLUGIN_REGISTRY\", \"get_plugin\", \"get_available_plugins\", \"discover_plugins\"]\n"
        )
 
        init_path = os.path.join(plugin_dir, "__init__.py")
        with open(init_path, "w", encoding="utf-8") as f:
            f.write(content)
 
    # ════════════════════════════════════════════════════════════
    # SEND HELPERS
    # ════════════════════════════════════════════════════════════
 
 
    def register_command_handler(self, command_type: str, handler):
 
        """Register a handler for a custom command type."""
 
        self.command_handlers[command_type] = handler
 
    def send_command_result(self, command_id: str, status: str, result):
 
        """Send command execution result back to cloud."""
 
        if self.connected:
 
            self._emit_safe('command_result', {
 
                'command_id': command_id,
 
                'status':     status,
 
                'result':     result,
 
                'timestamp':  time.time(),
 
            })
 
    def send_heartbeat(self):
 
        """Send heartbeat to cloud every 30s."""
 
        if self.connected and self.edge_id:
 
            self._emit_safe('heartbeat', {
 
                'edge_id':        self.edge_id,
 
                'cpu_percent':    psutil.cpu_percent(interval=1),
 
                'memory_percent': psutil.virtual_memory().percent,
 
                'timestamp':      time.time(),
 
            })
 
    def _get_connected_namespace(self) -> str:
 
        """
 
        Return a namespace that is actually connected.
 
        Falls back to any connected namespace if configured one isn't connected.
 
        """
 
        try:
 
            namespaces = getattr(self.sio, 'namespaces', {}) or {}
 
            if self.namespace in namespaces:
 
                return self.namespace
 
            if namespaces:
 
                return next(iter(namespaces.keys()))
 
        except Exception:
 
            pass
 
        return self.namespace
 
    def _emit_safe(self, event: str, payload: dict):
 
        """Emit using a connected namespace to avoid BadNamespaceError."""
 
        ns = self._get_connected_namespace()
 
        try:
 
            self.sio.emit(event, payload, namespace=ns)
 
        except sio_exceptions.BadNamespaceError:
 
            logger.warning(
 
                f"[EDGE] Emit failed: namespace '{ns}' not connected. "
 
                f"Configured namespace='{self.namespace}'."
 
            )
 
 
   
 
    def start(self):
 
        """Connect to cloud and maintain connection forever with auto-reconnect."""
 
        while True:
 
            # Reload config each attempt — picks up any settings changes
 
            self.config        = Config.load()
 
            self.cloud_url     = self.config.get('CLOUD_URL', '')
 
            self.api_key       = self.config.get('API_KEY', '')
 
            self.socketio_path = self.config.get('SOCKETIO_PATH', 'socket.io') or 'socket.io'
 
            self.namespace     = self.config.get('SOCKETIO_NAMESPACE') or '/'
 
            if not self.cloud_url or not self.api_key:
 
                logger.warning("Cloud URL or API Key not configured. Retrying in 30s...")
 
                time.sleep(30)
 
                continue
 
            try:
 
                if self.connected or getattr(self.sio, "connected", False):
                    time.sleep(5)
                    continue
 
                logger.info(f"Connecting to cloud: {self.cloud_url}")
 
                connect_kwargs = {
 
                    'headers':       {'X-API-Key': self.api_key},
 
                    'transports':    ['websocket','polling'],
 
                    'socketio_path': self.socketio_path,
 
                }
 
                if self.namespace != '/':
 
                    connect_kwargs['namespaces'] = [self.namespace]
 
                self.sio.connect(self.cloud_url, **connect_kwargs)
 
                # Keep sending heartbeats while connected
 
                while self.connected:
 
                    self.send_heartbeat()
 
                    time.sleep(30)
 
            except Exception as e:
 
                logger.error(f"Cloud connection error: {e}")
 
                self.connected       = False
 
                self._polling_active = False
 
                EdgeState.set('cloud_connected', False)
 
                time.sleep(10)
 
 
 
