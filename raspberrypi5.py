from flask import Flask, request, jsonify
import RPi.GPIO as GPIO
import socket
import requests
import time
import subprocess
import board
import busio
from adafruit_mcp230xx.mcp23008 import MCP23008
from adafruit_mcp230xx.mcp23017 import MCP23017
from digitalio import Direction, Pull
from threading import Thread, Event
from datetime import datetime
import sys
import os

# Complete silence - no output anywhere
sys.stdout = open(os.devnull, 'w')
sys.stderr = open(os.devnull, 'w')

app = Flask(__name__)
app.logger.disabled = True

# ===== ULTRA-MINIMAL CONFIG FOR PASSIVE COOLING =====
hostname = socket.gethostname()

# Temperature management - aggressive thresholds for no fan
TEMP_WARNING = 65      # Alert early
TEMP_CRITICAL = 75     # Critical before thermal throttling (80°C)
TEMP_SHUTDOWN = 78     # Emergency shutdown before damage
TEMP_CHECK_INTERVAL = 30  # Check frequently

# Ultra-conservative polling to minimize CPU heat
BUTTON_POLL = 0.3           # 300ms - slower but cooler
CONNECTIVITY_CHECK = 30     # Check every 30s (not 10s)
HEARTBEAT_INTERVAL = 300    # 5 minutes (not 2)

# Thermal throttling - stop animations if too hot
thermal_throttled = False

# I2C addresses
I2C_ADDRESS_ORDER = [
    ("0x20", 8), ("0x21", 4), ("0x23", 8), ("0x26", 4),
    ("0x24", 8), ("0x22", 4), ("0x27", 8), ("0x25", 4)
]

i2c = busio.I2C(board.SCL, board.SDA)
mcp_devices = {}
led_status = {}
config = {}
system_health = {'temperature': 0, 'last_alert': 0, 'alert_cooldown': 300}

# ===== TEMPERATURE MONITORING WITH EMERGENCY SHUTDOWN =====
def get_cpu_temperature():
    try:
        with open('/sys/class/thermal/thermal_zone0/temp', 'r') as f:
            return float(f.read()) / 1000.0
    except:
        return 0

def send_alert(alert_type, data):
    try:
        requests.post(
            'http://10.110.30.77:6510/api/alert',
            json={'type': alert_type, 'hostname': hostname, 'data': data, 'time': datetime.now().isoformat()},
            timeout=3
        )
    except:
        pass

def monitor_temperature():
    """Enhanced temperature monitoring with emergency shutdown"""
    global thermal_throttled
    
    while True:
        try:
            temp = get_cpu_temperature()
            system_health['temperature'] = temp
            now = time.time()
            
            # Emergency shutdown if critically hot
            if temp >= TEMP_SHUTDOWN:
                send_alert('temperature_emergency_shutdown', {'temp': temp})
                # Turn off all LEDs to reduce heat
                try:
                    turn_off_all_leds_emergency()
                except:
                    pass
                # Graceful shutdown
                time.sleep(2)
                subprocess.run(['sudo', 'shutdown', '-h', 'now'])
            
            # Enable thermal throttling
            elif temp >= TEMP_CRITICAL:
                thermal_throttled = True
                if now - system_health['last_alert'] > system_health['alert_cooldown']:
                    send_alert('temperature_critical', {'temp': temp, 'throttled': True})
                    system_health['last_alert'] = now
            
            # Warning level
            elif temp >= TEMP_WARNING:
                thermal_throttled = False
                if now - system_health['last_alert'] > system_health['alert_cooldown']:
                    send_alert('temperature_warning', {'temp': temp})
                    system_health['last_alert'] = now
            
            # Normal
            else:
                thermal_throttled = False
                
        except:
            pass
        
        time.sleep(TEMP_CHECK_INTERVAL)

def turn_off_all_leds_emergency():
    """Emergency LED shutdown to reduce heat"""
    if 'led_expander_address' in config:
        for mat, addr in config['led_expander_address'].items():
            try:
                exp = mcp_devices.get(addr)
                if exp:
                    exp.get_pin(config['led_pin'][mat]).value = False
            except:
                pass
    if 'led_pins' in config:
        for pin in config['led_pins'].values():
            try:
                GPIO.output(pin, GPIO.LOW)
            except:
                pass

# ===== NETWORK =====
def wait_for_network(timeout=60):
    start = time.time()
    while time.time() - start < timeout:
        try:
            result = subprocess.run(
                ["ping", "-c", "1", "-W", "2", "10.110.30.77"],
                capture_output=True,
                timeout=5
            )
            if result.returncode == 0:
                return True
        except:
            pass
        time.sleep(10)  # Longer sleep while waiting
    return False

def ping_server(host="10.110.30.15"):
    try:
        subprocess.check_output(["ping", "-c", "1", "-W", "2", host], stderr=subprocess.DEVNULL)
        return True
    except:
        return False

# ===== LED FUNCTIONS =====
def turn_on_led_with_verification(address, pin):
    result = {"success": False, "address": address, "pin": pin}
    try:
        if address in mcp_devices:
            device = mcp_devices[address]
            led_pin = device.get_pin(pin)
            led_pin.value = True
            time.sleep(0.05)
            result["success"] = led_pin.value == True
    except:
        pass
    return result

def activate_led_with_verification(material):
    if material in config.get('led_expander_address', {}):
        led_addr = config['led_expander_address'][material]
        led_pin_num = config['led_pin'][material]
        result = turn_on_led_with_verification(led_addr, led_pin_num)
        if result["success"]:
            led_status[material] = True
        return result["success"]
    return False

# ===== CONNECTIVITY MONITORING (DISABLED IF TOO HOT) =====
def monitor_connectivity():
    """Simplified connectivity monitor with thermal awareness"""
    connected = True
    animation_active = False
    stop_animation = Event()
    connection_lost_time = None
    animation_thread = None
    
    def run_wave_animation(stop_event):
        """SLOW animation to minimize CPU heat"""
        device_pins = {}
        for addr, num_pairs in I2C_ADDRESS_ORDER:
            if addr in mcp_devices:
                device_pins[addr] = [0, 2, 4, 6, 8, 10, 12, 14] if num_pairs == 8 else [0, 2, 4, 6]
        
        while not stop_event.is_set():
            # Skip animation if thermally throttled
            if thermal_throttled:
                time.sleep(5)
                continue
            
            # Very slow animation
            for addr, pins in device_pins.items():
                if stop_event.is_set() or thermal_throttled:
                    break
                if addr in mcp_devices:
                    device = mcp_devices[addr]
                    for pin in pins:
                        if stop_event.is_set() or thermal_throttled:
                            break
                        try:
                            device.get_pin(pin).value = True
                            time.sleep(0.25)  # Even slower
                        except:
                            pass
            
            time.sleep(0.8)
            if stop_event.is_set():
                break
            
            for addr, pins in device_pins.items():
                if stop_event.is_set() or thermal_throttled:
                    break
                if addr in mcp_devices:
                    device = mcp_devices[addr]
                    for pin in reversed(pins):
                        if stop_event.is_set() or thermal_throttled:
                            break
                        try:
                            device.get_pin(pin).value = False
                            time.sleep(0.25)
                        except:
                            pass
            time.sleep(0.8)
        
        # Cleanup
        for addr, pins in device_pins.items():
            if addr in mcp_devices:
                device = mcp_devices[addr]
                for pin in pins:
                    try:
                        device.get_pin(pin).value = False
                    except:
                        pass
    
    while True:
        try:
            # Skip connectivity checks if thermally throttled
            if thermal_throttled:
                if animation_active:
                    stop_animation.set()
                    time.sleep(0.5)
                    animation_active = False
                time.sleep(30)
                continue
            
            current_connected = ping_server()
            
            if not current_connected and connected:
                connected = False
                connection_lost_time = time.time()
                send_alert('connection_lost', {})
            
            elif not current_connected and not connected:
                if (connection_lost_time and 
                    (time.time() - connection_lost_time >= 120) and  # Wait 2 minutes (not 1)
                    not animation_active and 
                    not thermal_throttled):
                    stop_animation.clear()
                    animation_thread = Thread(target=run_wave_animation, args=(stop_animation,), daemon=True)
                    animation_thread.start()
                    animation_active = True
            
            elif current_connected and not connected:
                connected = True
                connection_lost_time = None
                if animation_active:
                    stop_animation.set()
                    time.sleep(0.5)
                    animation_active = False
                send_alert('connection_restored', {})
        except:
            pass
        
        time.sleep(CONNECTIVITY_CHECK)

# ===== CONFIGURATION =====
def get_ip_address():
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(("8.8.8.8", 80))
        ip = s.getsockname()[0]
    except:
        ip = "127.0.0.1"
    finally:
        s.close()
    return ip

def fetch_configuration():
    ip_address = get_ip_address()
    for attempt in range(3):
        try:
            response = requests.post(
                'http://10.110.30.77:6510/api/get_raspberry_config',
                json={'ip_address': ip_address},
                timeout=10
            )
            if response.status_code == 200:
                config_data = response.json()
                config_data.pop('status', None)
                return config_data
        except:
            if attempt < 2:
                time.sleep(5)
    return {}

def initialize_gpio(config):
    try:
        GPIO.setmode(GPIO.BCM)
        GPIO.setwarnings(False)

        if 'led_pins' in config:
            for pin in config['led_pins'].values():
                GPIO.setup(pin, GPIO.OUT)
                GPIO.output(pin, GPIO.LOW)
            for pin in config['button_pins'].values():
                GPIO.setup(pin, GPIO.IN, pull_up_down=GPIO.PUD_UP)

        if 'led_expander_address' in config:
            for material, led_addr in config['led_expander_address'].items():
                if led_addr not in mcp_devices:
                    try:
                        if led_addr in ["0x20", "0x23", "0x24", "0x27"]:
                            mcp_devices[led_addr] = MCP23017(i2c, address=int(led_addr, 16))
                        elif led_addr in ["0x21", "0x22", "0x25", "0x26"]:
                            mcp_devices[led_addr] = MCP23008(i2c, address=int(led_addr, 16))
                    except:
                        continue

                led_expander = mcp_devices.get(led_addr)
                button_expander = mcp_devices.get(config['button_expander_address'][material])

                if led_expander and button_expander:
                    led_pin = led_expander.get_pin(config['led_pin'][material])
                    led_pin.direction = Direction.OUTPUT
                    led_pin.value = False
                    button_pin = button_expander.get_pin(config['button_pin'][material])
                    button_pin.direction = Direction.INPUT
                    button_pin.pull = Pull.UP
                    led_status[material] = False
    except:
        pass

# ===== FLASK ROUTES (THERMALLY AWARE) =====

@app.route('/activate_led', methods=['POST'])
def activate_led():
    """LED activation with thermal protection"""
    
    # Reject if too hot to prevent further heat
    if thermal_throttled:
        return jsonify({
            'error': 'System thermally throttled',
            'temperature': system_health['temperature'],
            'message': 'System too hot - cooling down'
        }), 503
    
    data = request.json
    materials = data.get('materials', [])
    machine_name = data.get('machine_name')
    picking_mode = data.get('picking_mode', 'one_by_one')
    
    if not materials or not machine_name:
        return jsonify({'error': 'Missing data'}), 400

    if picking_mode == 'all_together':
        led_pins_to_monitor = {}
        
        for material in materials:
            if material in config.get('led_expander_address', {}):
                if activate_led_with_verification(material):
                    led_addr = config['led_expander_address'][material]
                    button_addr = config['button_expander_address'][material]
                    led_expander = mcp_devices.get(led_addr)
                    button_expander = mcp_devices.get(button_addr)
                    
                    if led_expander and button_expander:
                        led_pins_to_monitor[material] = {
                            'led_pin': led_expander.get_pin(config['led_pin'][material]),
                            'button_pin': button_expander.get_pin(config['button_pin'][material]),
                            'type': 'mcp'
                        }

            elif material in config.get('led_pins', {}):
                led_pin = config['led_pins'][material]
                button_pin = config['button_pins'][material]
                GPIO.output(led_pin, GPIO.HIGH)
                led_status[material] = True
                led_pins_to_monitor[material] = {
                    'led_pin': led_pin,
                    'button_pin': button_pin,
                    'type': 'gpio'
                }
        
        pressed_materials = set()
        while len(pressed_materials) < len(led_pins_to_monitor):
            # Emergency exit if temperature spikes
            if thermal_throttled:
                turn_off_all_leds_emergency()
                return jsonify({
                    'error': 'Aborted due to high temperature',
                    'temperature': system_health['temperature']
                }), 503
            
            for material, pins_info in led_pins_to_monitor.items():
                if material in pressed_materials:
                    continue
                
                button_pressed = False
                if pins_info['type'] == 'mcp':
                    button_pressed = not pins_info['button_pin'].value
                else:
                    button_pressed = GPIO.input(pins_info['button_pin']) == GPIO.LOW
                
                if button_pressed:
                    if pins_info['type'] == 'mcp':
                        pins_info['led_pin'].value = False
                    else:
                        GPIO.output(pins_info['led_pin'], GPIO.LOW)
                    
                    led_status[material] = False
                    pressed_materials.add(material)
                    send_confirmation(material, machine_name)
            
            time.sleep(BUTTON_POLL)

    else:  # one_by_one
        for material in materials:
            # Check temperature before each material
            if thermal_throttled:
                turn_off_all_leds_emergency()
                return jsonify({
                    'error': 'Aborted due to high temperature',
                    'temperature': system_health['temperature']
                }), 503
            
            if material in config.get('led_expander_address', {}):
                if not activate_led_with_verification(material):
                    continue

                led_addr = config['led_expander_address'][material]
                button_addr = config['button_expander_address'][material]
                led_expander = mcp_devices.get(led_addr)
                button_expander = mcp_devices.get(button_addr)

                if led_expander and button_expander:
                    led_pin = led_expander.get_pin(config['led_pin'][material])
                    button_pin = button_expander.get_pin(config['button_pin'][material])

                    while button_pin.value:
                        if thermal_throttled:
                            led_pin.value = False
                            return jsonify({'error': 'Thermal abort'}), 503
                        time.sleep(BUTTON_POLL)
                    
                    led_pin.value = False
                    led_status[material] = False
                    send_confirmation(material, machine_name)

            elif material in config.get('led_pins', {}):
                led_pin = config['led_pins'][material]
                button_pin = config['button_pins'][material]
                GPIO.output(led_pin, GPIO.HIGH)
                led_status[material] = True

                while GPIO.input(button_pin) == GPIO.HIGH:
                    if thermal_throttled:
                        GPIO.output(led_pin, GPIO.LOW)
                        return jsonify({'error': 'Thermal abort'}), 503
                    time.sleep(BUTTON_POLL)
                
                GPIO.output(led_pin, GPIO.LOW)
                led_status[material] = False
                send_confirmation(material, machine_name)
    
    return jsonify({'status': 'success'}), 200

@app.route('/health', methods=['GET'])
def health_check():
    return jsonify({
        'status': 'online' if not thermal_throttled else 'throttled',
        'timestamp': datetime.now().isoformat(),
        'hostname': hostname,
        'ip': get_ip_address(),
        'temp': system_health['temperature'],
        'thermal_throttled': thermal_throttled,
        'active_leds': sum(1 for s in led_status.values() if s),
        'total_leds': len(led_status)
    }), 200

@app.route('/turn_on_leds', methods=['POST'])
def turn_on_leds():
    if thermal_throttled:
        return jsonify({'error': 'Thermally throttled'}), 503
    try:
        data = request.json or {}
        material = data.get('material')
        
        if not material:
            if 'led_expander_address' in config:
                for mat, addr in config['led_expander_address'].items():
                    exp = mcp_devices.get(addr)
                    if exp:
                        exp.get_pin(config['led_pin'][mat]).value = True
                        led_status[mat] = True
            if 'led_pins' in config:
                for pin in config['led_pins'].values():
                    GPIO.output(pin, GPIO.HIGH)
            return jsonify({'status': 'success'}), 200
    except:
        return jsonify({'status': 'error'}), 500

@app.route('/turn_off_leds', methods=['POST'])
def turn_off_leds():
    try:
        if 'led_expander_address' in config:
            for mat, addr in config['led_expander_address'].items():
                exp = mcp_devices.get(addr)
                if exp:
                    exp.get_pin(config['led_pin'][mat]).value = False
                    led_status[mat] = False
        if 'led_pins' in config:
            for pin in config['led_pins'].values():
                GPIO.output(pin, GPIO.LOW)
        return jsonify({'status': 'success'}), 200
    except:
        return jsonify({'status': 'error'}), 500

@app.route('/refresh_configuration', methods=['POST'])
def refresh_configuration():
    try:
        global config
        new_config = fetch_configuration()
        if not new_config:
            return jsonify({'error': 'Config fetch failed'}), 503
        config = new_config
        initialize_gpio(config)
        
        # Quick flash (no extended animation to prevent heat)
        for _ in range(2):  # Only 2 times, not 3
            if 'led_expander_address' in config:
                for mat, addr in config['led_expander_address'].items():
                    exp = mcp_devices.get(addr)
                    if exp:
                        exp.get_pin(config['led_pin'][mat]).value = True
            if 'led_pins' in config:
                for pin in config['led_pins'].values():
                    GPIO.output(pin, GPIO.HIGH)
            time.sleep(0.3)
            
            if 'led_expander_address' in config:
                for mat, addr in config['led_expander_address'].items():
                    exp = mcp_devices.get(addr)
                    if exp:
                        exp.get_pin(config['led_pin'][mat]).value = False
            if 'led_pins' in config:
                for pin in config['led_pins'].values():
                    GPIO.output(pin, GPIO.LOW)
            time.sleep(0.3)
        
        return jsonify({'status': 'success'}), 200
    except:
        return jsonify({'error': 'Refresh failed'}), 500

@app.route('/test_led_control', methods=['POST'])
def test_led_control():
    if thermal_throttled:
        return jsonify({'error': 'Thermally throttled'}), 503
    try:
        data = request.get_json() or {}
        material = data.get('material')
        action = data.get('action', 'on')
        
        if not material or not config:
            return jsonify({'status': 'error'}), 400
        
        is_on = action.lower() == 'on'
        
        if material in config.get('led_expander_address', {}):
            led_addr = config['led_expander_address'][material]
            if led_addr not in mcp_devices:
                return jsonify({'status': 'error', 'message': 'Device not found'}), 503
            
            led_expander = mcp_devices.get(led_addr)
            led_pin = led_expander.get_pin(config['led_pin'][material])
            led_pin.value = is_on
            led_status[material] = is_on
            time.sleep(0.1)
            return jsonify({'status': 'success', 'material': material}), 200
        
        elif material in config.get('led_pins', {}):
            led_pin = config['led_pins'][material]
            GPIO.output(led_pin, GPIO.HIGH if is_on else GPIO.LOW)
            led_status[material] = is_on
            time.sleep(0.1)
            return jsonify({'status': 'success', 'material': material}), 200
        
        return jsonify({'status': 'error', 'message': 'Material not found'}), 404
    except:
        return jsonify({'status': 'error'}), 500

def send_confirmation(material, machine_name):
    try:
        requests.post(
            'http://10.110.30.77:6510/confirmation_material',
            json={'material': material, 'hostname': hostname, 'machine_name': machine_name},
            timeout=3
        )
    except:
        pass

def send_heartbeat():
    while True:
        try:
            requests.post(
                'http://10.110.30.77:6510/api/raspberry_heartbeat',
                json={
                    'ip_address': get_ip_address(),
                    'machine_name': config.get('machine_name', 'Unknown'),
                    'temperature': system_health['temperature'],
                    'thermal_throttled': thermal_throttled,
                    'led_count': len(config.get('led_expander_address', {})) + len(config.get('led_pins', {})),
                    'active_leds': sum(1 for s in led_status.values() if s)
                },
                timeout=5
            )
        except:
            pass
        time.sleep(HEARTBEAT_INTERVAL)

def main():
    global config
    
    if wait_for_network(timeout=120):
        try:
            config = fetch_configuration()
            if config:
                initialize_gpio(config)
        except:
            config = {}
    
    # Start monitoring threads
    Thread(target=monitor_connectivity, daemon=True).start()
    Thread(target=send_heartbeat, daemon=True).start()
    Thread(target=monitor_temperature, daemon=True).start()
    
    try:
        # Run Flask in production mode (less overhead)
        app.run(host='0.0.0.0', port=5000, threaded=True, debug=False, use_reloader=False)
    except KeyboardInterrupt:
        pass
    finally:
        GPIO.cleanup()

if __name__ == '__main__':
    main()
