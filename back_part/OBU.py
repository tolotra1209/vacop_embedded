# File: OBU.py
# This file is part of the VACOP project.
# Modified for: FREE WHEEL IN MANUAL (STEER DISABLE), ROBUSTNESS & SAFETY

import os
import json
import time
import threading
import argparse
from dotenv import load_dotenv
import paho.mqtt.client as mqtt

from CAN_system.CANSystem_p import CANSystem
from .DualMotorController import DualMotorController
from .SteerController import SteerController

# Load environment variables
load_dotenv()

# MQTT settings from .env
# MQTT_BROKER_URL = os.getenv("MQTT_BROKER_URL")
# MQTT_USERNAME = os.getenv("MQTT_USERNAME")
# MQTT_PASSWORD = os.getenv("MQTT_PASSWORD")
# MQTT_CLIENT_ID = os.getenv("MQTT_CLIENT_ID")
# MQTT_TOPIC = os.getenv("MQTT_COMMAND_BASE")

# --- CONSTANTES ---
MAX_TORQUE = 8.0        # Couple Max
MIN_START_TORQUE = 5.0  # Boost au démarrage pour vaincre l'inertie
STAY_ERROR_MODE_SLEEP = 5.0
BTN_AUTO_MODE = 0
BTN_MANUAL_MODE = 1

# Paramètres Robustesse
TORQUE_DEADBAND = 0.5   
MAX_RETRIES = 3         
RETRY_DELAY = 0.05      

# Constants for AUTO mode
MAX_AUTO_SPEED = 30.0  # km/h maximum
TORQUE_AT_MAX_SPEED = 15.0  # Nm at max speed

class OBU:
    def __init__(self, verbose=False):
        self.verbose = verbose
        self.readyComponents = set()
        self.mode = "INIT"
        self.state = None
        self.running = True

        self.motors_initialized = False
        self.motor_lock = threading.Lock()

        self.canSystem = CANSystem(verbose=self.verbose, device_name='OBU')
        self.canSystem.set_callback(self.on_can_message)

        self.motors = None
        self.steer = SteerController(self.canSystem, kp=0.8, max_step=30, verbose=self.verbose)

        self.last_torque_sent = -999.0
        self.current_direction = None
        self.btn_auto_manu = None
        self.btn_reverse   = None

        self.btn_reverse = 1 

        self.canSystem.start_listening()

        self._brake_ready_evt = threading.Event()
        self._steer_ready_evt = threading.Event()
        self._motor_ready_evt = threading.Event()

        self.shutdown_acks = set()
        self.shutdown_evt = threading.Event()

        self._change_mode("INITIALIZE")

    # === MQTT Callbacks ===
    # def on_mqtt_connect(self, client, userdata, flags, rc):
    #     print(f"[MQTT] Connected with result code {rc}")
    #     client.subscribe(MQTT_TOPIC)

    # def on_mqtt_disconnect(self, client, userdata, reason_code, properties):
    #     try:
    #         rc_val = int(reason_code)
    #     except Exception:
    #         rc_val = reason_code
    #     print(f"[MQTT] Disconnected (reason_code={rc_val})")

    #     self.motors.set_torque(0.0)
    #     self.mqtt_client.on_mqtt_connect()

    # def on_mqtt_message(self, client, userdata, msg):
    #     try:
    #         data = json.loads(msg.payload.decode("utf-8"))
    #         throttle = float(data["vector"]["throttle"])
    #         steering = float(data["vector"]["steering"])
    #         ts = int(data["ts"])
            
    #         self.last_throttle = throttle
    #         self.last_steering = steering
    #         self.last_ts = ts
    #         self.apply_gamepad_command(throttle, steering)
    #     except Exception as e:
    #         print(f"[MQTT] Command handling failed: {e}")

    # === CAN message Reception ===
    def on_can_message(self, _, messageType, data):
        match messageType:
            case "brake_rdy": self._handle_brake_ready()
            case "steer_rdy": self._handle_steer_ready()
            case "accel_pedal": self._handle_accel_pedal(data)
            case "brake_enable": self.shutdown()
            case "bouton_park": self._handle_bouton_reverse(data)
            case "bouton_auto_manu": self._handle_bouton_auto_manu(data)
            case "bouton_on_off": self._handle_bouton_on_off(data)
            # case "bouton_reverse": self._handle_bouton_reverse(data)
            case "steer_pos_real": self.steer.on_feedback(data)
            case "steer_target":
                if self.mode == "AUTO": self.steer.set_target(data)
            case "ack_shutdown":
                if int(data) == 0:
                    print(f"[OBU] ack_shutdown received from {device_id}")
                    self.shutdown_acks.add(device_id)

                    if {"BRAKE", "STEER"} <= self.shutdown_acks:
                        print("[OBU] All shutdown ACK received")
                        self.shutdown_evt.set()
            case _: pass

    # === CAN Handlers ===
    def _handle_brake_ready(self):
        print("[OBU] brake_rdy received")
        self.readyComponents.add("brake_rdy")
        self.canSystem.can_send("BRAKE", "ready_ack", 0)
        self._brake_ready_evt.set()
        if self.mode == "START":
            self.canSystem.can_send("BRAKE", "start", 0)

    def _handle_steer_ready(self):
        print("[OBU] steer_rdy received")
        self.readyComponents.add("steer_rdy")
        self.canSystem.can_send("STEER", "ready_ack", 0)
        self._steer_ready_evt.set()
        if self.mode == "START":
            self.canSystem.can_send("STEER", "start", 0)

    def _handle_accel_pedal(self, data):
        if self.mode != "MANUAL": return
        try:
            raw_val = float(data)
            # Calcul du couple avec boost
            if raw_val > 5.0:
                ratio = raw_val / 1023.0
                if ratio > 1.0: ratio = 1.0
                val = MIN_START_TORQUE + (ratio * (MAX_TORQUE - MIN_START_TORQUE))
            else:
                val = 0.0
            self._safe_set_torque(val)
        except: pass

    def _handle_bouton_on_off(self, data):
        val = int(data)

        if val == 0:  # OFF
            print("[OBU] OFF detected → shutdown sequence")

            self.shutdown_acks.clear()
            self.shutdown_evt.clear()

            # Envoi shutdown
            self.canSystem.can_send("BRAKE", "shutdown", 1)
            self.canSystem.can_send("STEER", "shutdown", 1)

            print("[OBU] Waiting for shutdown ACKs...")

            # Attente ACK (timeout sécurité)
            if self.shutdown_evt.wait(timeout=3.0):
                print("[OBU] All ACK received → shutting down OBU")
            else:
                print("[OBU] Timeout waiting ACK → forced shutdown")

            # Sécurité OBU
            self.stop_all()
            time.sleep(0.2)

            os.system("sudo shutdown -h now")
            # pass # à coder        

    def _handle_bouton_auto_manu(self, data):
        try:
            val = int(data)
            self.btn_auto_manu = int(data)
            if self.mode not in ["INITIALIZE", "ERROR", "RESTART"]:
                newMode = "MANUAL" if int(data) == 1 else "AUTO"
                if self.mode != newMode:
                    self._change_mode(newMode)
        except: pass

    def _handle_bouton_reverse(self, data):
        """
        Transforme le bouton poussoir PARK en interrupteur à mémoire (Toggle).
        Appui (1) -> Change de sens (Avant <-> Arrière).
        Relâche (0) -> Ne fait rien.
        """
        try:
            val = int(data)
            
            # On agit UNIQUEMENT sur l'appui (Front Montant = 1)
            if val == 1:
                # 1. On inverse l'état actuel mémorisé
                # Si c'était 1 (Avant) -> ça devient 0 (Arrière)
                # Si c'était 0 (Arrière) -> ça devient 1 (Avant)
                self.btn_reverse = 0 if self.btn_reverse == 1 else 1
                
                direction_name = "FORWARD" if self.btn_reverse == 1 else "REVERSE"
                print(f"[OBU] PARK BUTTON PRESSED -> Toggling Direction to {direction_name}")

                # 2. Si on est en manuel, on applique le changement immédiatement
                if self.mode == "MANUAL":
                    self._apply_direction_from_button()
                    
        except Exception as e:
            print(f"[OBU] Error Toggle Reverse: {e}")

    # === Mode Management ===
    def _change_mode(self, newMode):
        # SECURITE SORTIE AUTO
        if self.mode == "AUTO" and newMode != "AUTO":
            print("\n!!! EXITING AUTO MODE -> SAFETY STOP !!!\n")
            self._safe_set_torque(0.0)

        # Protection Moteurs HS
        if newMode in ["START", "AUTO", "MANUAL"] and not self.motors_initialized:
            print(f"[OBU] CANNOT ENTER {newMode}: Motors not initialized -> Going to ERROR")
            threading.Thread(target=self._change_mode, args=("ERROR",)).start()
            return

        print(f"\n==========================================")
        print(f"=== ENTERING MODE: {newMode} ===")
        print(f"==========================================\n")
        self.mode = newMode

        match newMode:
            case "INITIALIZE":
                self._brake_ready_evt.clear()
                self._steer_ready_evt.clear()
                self._motor_ready_evt.clear()
                self._initialize_components()
                self._wait_for_ready()
                self._change_mode("START")

            case "START":
                if not self.motors_initialized:
                    self._change_mode("ERROR")
                    return
                self._enter_start_mode()
                
                if self.btn_auto_manu == BTN_AUTO_MODE:
                    print(f"[OBU] Switch is AUTO -> GOING AUTO")
                    self._change_mode("AUTO")
                else:
                    print(f"[OBU] Switch is MANUAL/UNKNOWN -> GOING MANUAL")
                    self._change_mode("MANUAL")

            case "RESTART":
                self.canSystem.can_send("BRAKE", "restart", 0)
                self.canSystem.can_send("STEER", "restart", 0)
                time.sleep(1.0)
                self._change_mode("INITIALIZE")

            case "MANUAL":
                # --- GESTION ROUE LIBRE (FREE WHEEL) ---
                print("[OBU] [DEBUG] Setting STEER to FREE WHEEL (Enable=0)...")
                
                # 1. Désactiver le PID logiciel
                self.steer.enable(False)
                
                # 2. Forcer le message CAN "Désactiver Moteur"
                # On l'envoie pour être sûr que le moteur coupe son courant (pas de résistance)
                self.canSystem.can_send("STEER", "steer_enable", 0)
                
                # 3. Sécurité Moteur Propulsion
                self._safe_set_torque(0.0)
                
                # 4. Relâcher le frein (pour pouvoir pousser la voiture si besoin)
                print("[OBU] [DEBUG] Releasing Brake...")
                self.apply_release_brake()
                
                # 5. Appliquer la direction (Avant/Arrière) choisie par le bouton
                self._apply_direction_from_button()

            case "AUTO":
                # --- GESTION ASSERVISSEMENT ---
                print("[OBU] [DEBUG] Activating STEER Control (Enable=1)...")
                self.steer.enable(True)
                # Redondance
                self.canSystem.can_send("STEER", "steer_enable", 1)

                self._safe_set_torque(0.0)
                threading.Thread(target=self.apply_trajectory, daemon=True).start()

            case "ERROR":
                print(f"[OBU] !!! SYSTEM ERROR !!! waiting {STAY_ERROR_MODE_SLEEP}s.")
                self.stop_all() 
                time.sleep(STAY_ERROR_MODE_SLEEP)
                self._change_mode("RESTART")

            case "OFF":
                self.shutdown()

            case _:
                self._change_mode("OFF")

    # === Initialisation ===
    def _wait_for_ready(self):
        print("[OBU] Waiting for components (max 60s)...")
        events = {"BRAKE": self._brake_ready_evt, "STEER": self._steer_ready_evt, "MOTOR": self._motor_ready_evt}
        pending = set(events.keys())
        timeout = time.time() + 20 
        
        while pending and time.time() < timeout:
            for name in list(pending):
                if events[name].wait(timeout=0.1):
                    print(f"[OBU] {name} ready")
                    pending.remove(name)
        if pending: print(f"[OBU] WARN: Timeout waiting for {pending}")

    def _initialize_components(self):
        print("[OBU] Init Motors...")
        self.motors_initialized = False
        try:
            if self.motors is None:
                self.motors = DualMotorController(verbose=self.verbose)
            self.motors.configure()
            print("[OBU] Motors Initialized Successfully.")
            self.motors_initialized = True
            self._motor_ready_evt.set()
        except Exception as e:
            print(f"[OBU] MOTOR INIT FAILED: {e}")
            self.motors = None
            self.motors_initialized = False
            self._motor_ready_evt.set()

    def display_speed(self):
        speed1, speed2 = self.motors.display_speed()        
        print(f"[OBU] Measured RPM: {-speed1}, {speed2}")

    def _enter_start_mode(self):
        self.canSystem.can_send("BRAKE", "start", 0)
        time.sleep(0.2)
        if "steer_rdy" in self.readyComponents:
            self.canSystem.can_send("STEER", "start", 0)

    # === Gestion Direction ===
    def _change_state(self, newState):
        print(f"[OBU] Changing Direction: {self.state} -> {newState}")
        if self.state is not None and self.state != newState:
             self._safe_set_torque(0.0)
             time.sleep(0.1)
        self.state = newState
        if newState == "FORWARD": self._execute_motor_command("set_forward")
        elif newState == "REVERSE": self._execute_motor_command("set_reverse")
        elif newState == "ERROR": self._change_mode("ERROR")

    def _apply_direction_from_button(self):
        desired_state = "FORWARD"
        if self.btn_reverse is not None:
            desired_state = "FORWARD" if self.btn_reverse == 1 else "REVERSE"
        
        if self.state != desired_state or self.state is None:
            print(f"[OBU] Applying Direction: {desired_state}")
            self._change_state(desired_state)

    # === Commande Moteur ===
    def _execute_motor_command(self, command_type, value=None):
        if not self.motors: 
            if self.mode not in ["ERROR", "RESTART", "INITIALIZE"]:
                self._change_mode("ERROR")
            return

        with self.motor_lock: 
            attempts = 0
            while attempts < MAX_RETRIES:
                try:
                    if command_type == "set_torque": self.motors.set_torque(value)
                    elif command_type == "set_forward": self.motors.set_forward()
                    elif command_type == "set_reverse": self.motors.set_reverse()
                    elif command_type == "stop": self.motors.stop_motor()
                    return 
                except Exception as e:
                    attempts += 1
                    print(f"[OBU] UART Fail ({attempts}/{MAX_RETRIES}): {e}")
                    time.sleep(RETRY_DELAY)
            
            print(f"[OBU] CRITICAL: Cannot execute {command_type} -> GOING TO ERROR MODE")
            threading.Thread(target=self._change_mode, args=("ERROR",)).start()

    def _safe_set_torque(self, torque_val):
        if abs(torque_val - self.last_torque_sent) < TORQUE_DEADBAND and torque_val != 0.0: return
        self._execute_motor_command("set_torque", torque_val)
        self.last_torque_sent = torque_val

    # === Trajectoire ===
    def _responsive_sleep(self, duration):
        steps = int(duration / 0.1)
        for _ in range(steps):
            if self.mode != "AUTO": return False
            time.sleep(0.1)
        return True 

    def apply_trajectory(self):
        print("[OBU] Applying trajectory sequence...")
        try:
            if not self._responsive_sleep(1.0): return
            self._execute_motor_command("set_forward")
            self._safe_set_torque(MAX_TORQUE) 
            
            if not self._responsive_sleep(6.0): return
            self._safe_set_torque(0.0)

            self.apply_extend_brake()
            if not self._responsive_sleep(5.0): return

            self.apply_release_brake()
            if not self._responsive_sleep(0.01): return

            if not self._responsive_sleep(1.0): return
            self._execute_motor_command("set_reverse")
            self._safe_set_torque(MAX_TORQUE)
            
            if not self._responsive_sleep(6.0): return
            self._safe_set_torque(0.0)

            self.apply_extend_brake()
            if not self._responsive_sleep(5.0): return

            self.apply_release_brake()
            if not self._responsive_sleep(0.01): return
            
            self._execute_motor_command("set_forward")
            print("[OBU] Trajectory complete.")

        except Exception as e:
            print(f"[OBU] Trajectory Error: {e}")
            self._change_mode("ERROR")

    # === Helpers ===
    def apply_extend_brake(self):
        self.canSystem.can_send("BRAKE", "brake_pos_set", 670)
        
    def apply_release_brake(self):
        self.canSystem.can_send("BRAKE", "brake_pos_set", 288)

    def stop_all(self):
        print("[OBU] STOP ALL")
        try:
            if self.motors:
                self.motors.stop_motor()
        except: pass
        try: 
            self.steer.enable(False)
            self.canSystem.can_send("STEER", "steer_enable", 0)
        except: pass

    def shutdown(self):
        if not self.running: return
        self.running = False
        try:
            self.stop_all()
            self.canSystem.can_send("BRAKE", "stop", 0)
            self.canSystem.can_send("STEER", "stop", 0)
            self.canSystem.stop()
        except: pass
        print("Shutdown complete.")

if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument('-v', '--verbose', action='store_true')
    args = parser.parse_args()
    TICK = 0.05
    try:
        obu = OBU(verbose=args.verbose)
        while obu.running:
            obu.display_speed()
            time.sleep(TICK)
    except KeyboardInterrupt:
        print("\nKeyboardInterrupt -> Stopping.")
        obu.shutdown()
    except Exception as e:
        print(f"\nCRITICAL ERROR: {e}")
        if 'obu' in locals(): obu.shutdown()
