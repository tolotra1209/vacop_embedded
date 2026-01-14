#!/usr/bin/env python3
# Deps (DietPi/Debian): apt install -y python3-smbus2 python3-paho-mqtt

import math
import time
import json
from smbus2 import SMBus
import paho.mqtt.client as mqtt

# ==========================
# MQTT CONFIG
# ==========================
MQTT_BROKER = "127.0.0.1"
MQTT_PORT = 1883
MQTT_USERNAME = None
MQTT_PASSWORD = None
MQTT_KEEPALIVE = 60

TOPIC = "TestTopic/VACOP/localisation/imu"
PUBLISH_EVERY_SEC = 0.01  # 100 Hz

# ==========================
# I2C ADDRESSES
# ==========================
BUS_ID = 1
ADDR_LSM303D = 0x1D
ADDR_GYRO = 0x6B

# ==========================
# PHYSICAL CONSTANTS
# ==========================
ACC_COUNTS_PER_G = 17000.0   # à ajuster selon ton full-scale réel
G = 9.80665

GYRO_DPS_PER_LSB = 0.07      # à vérifier selon ton full-scale gyro (250/500/2000 dps)
DEG2RAD = math.pi / 180.0
RAD2DEG = 180.0 / math.pi

# ==========================
# LSM303D REGISTERS
# ==========================
CTRL1 = 0x20
CTRL2 = 0x21
CTRL5 = 0x24
CTRL6 = 0x25
CTRL7 = 0x26

OUT_X_L_A = 0x28
OUT_X_L_M = 0x08

# ==========================
# GYRO REGISTERS
# ==========================
GYRO_CTRL1 = 0x20
GYRO_OUT_X_L = 0x28

# ==========================
# MAG CALIBRATION
# ==========================
M_MIN = (-32767, -32767, -32767)
M_MAX = (32767, 32767, 32767)

FROM_VECTOR = (1.0, 0.0, 0.0)

# ==========================
# FILTRES / SEUILS (réglables)
# ==========================
ACC_DEADBAND_MPS2 = 0.05  # deadband accel linéaire (m/s²) ex: 0.05

# deadband gyro corrigé (rad/s) par axe (0.0 => désactivé sur l'axe)
GYRO_DEADBAND_RADS_X = 0.05
GYRO_DEADBAND_RADS_Y = 0.05
GYRO_DEADBAND_RADS_Z = 0.05

# ==========================
# UTILS
# ==========================
def to_int16(lo, hi):
    v = (hi << 8) | lo
    return v - 65536 if v > 32767 else v

def deadband(x: float, thr: float) -> float:
    return 0.0 if abs(x) < thr else x

class Vec3:
    def __init__(self, x, y, z):
        self.x, self.y, self.z = float(x), float(y), float(z)

    def dot(self, o):
        return self.x * o.x + self.y * o.y + self.z * o.z

    def norm(self):
        return math.sqrt(self.x * self.x + self.y * self.y + self.z * self.z)

    def normalize(self):
        n = self.norm()
        return self if n == 0 else Vec3(self.x / n, self.y / n, self.z / n)

def sub(a: Vec3, b: Vec3) -> Vec3:
    return Vec3(a.x - b.x, a.y - b.y, a.z - b.z)

def cross(a: Vec3, b: Vec3) -> Vec3:
    return Vec3(
        a.y * b.z - a.z * b.y,
        a.z * b.x - a.x * b.z,
        a.x * b.y - a.y * b.x
    )

def accel_counts_to_mps2(a_counts: Vec3) -> Vec3:
    # convertit les counts en m/s²
    scale = G / ACC_COUNTS_PER_G
    return Vec3(a_counts.x * scale, a_counts.y * scale, a_counts.z * scale)

def compute_roll_pitch_from_accel(a_mps2: Vec3):
    """
    Roll/Pitch estimés depuis l'accéléro (gravité).
    Hypothèse: accélérations dynamiques faibles vs g (sinon bruit/erreur).
    Convention:
      roll  = rotation autour X
      pitch = rotation autour Y
    """
    ax, ay, az = a_mps2.x, a_mps2.y, a_mps2.z
    roll = math.atan2(ay, az)
    pitch = math.atan2(-ax, math.sqrt(ay * ay + az * az))
    return roll, pitch

def gravity_vector_from_roll_pitch(roll: float, pitch: float) -> Vec3:
    """
    Vecteur gravité (m/s²) dans le repère capteur à partir de roll/pitch (yaw inutile).
    """
    gx = -G * math.sin(pitch)
    gy =  G * math.sin(roll) * math.cos(pitch)
    gz =  G * math.cos(roll) * math.cos(pitch)
    return Vec3(gx, gy, gz)

def gyro_deadband_per_axis(v: Vec3) -> Vec3:
    return Vec3(
        deadband(v.x, GYRO_DEADBAND_RADS_X) if GYRO_DEADBAND_RADS_X > 0 else v.x,
        deadband(v.y, GYRO_DEADBAND_RADS_Y) if GYRO_DEADBAND_RADS_Y > 0 else v.y,
        deadband(v.z, GYRO_DEADBAND_RADS_Z) if GYRO_DEADBAND_RADS_Z > 0 else v.z,
    )

def deadband_vec(v: Vec3, thr: float) -> Vec3:
    if thr <= 0.0:
        return v
    return Vec3(deadband(v.x, thr), deadband(v.y, thr), deadband(v.z, thr))

# ==========================
# IMU DRIVER
# ==========================
class IMU:
    def __init__(self, bus):
        self.bus = bus
        self.cx = (M_MIN[0] + M_MAX[0]) / 2
        self.cy = (M_MIN[1] + M_MAX[1]) / 2
        self.cz = (M_MIN[2] + M_MAX[2]) / 2

    def init(self):
        # Accel
        self.bus.write_byte_data(ADDR_LSM303D, CTRL1, 0x57)
        self.bus.write_byte_data(ADDR_LSM303D, CTRL2, 0x00)

        # Mag
        self.bus.write_byte_data(ADDR_LSM303D, CTRL5, 0x64)
        self.bus.write_byte_data(ADDR_LSM303D, CTRL6, 0x20)
        self.bus.write_byte_data(ADDR_LSM303D, CTRL7, 0x00)

        # Gyro L3GD20H: normal mode, XYZ enable
        self.bus.write_byte_data(ADDR_GYRO, GYRO_CTRL1, 0x0F)

    def read_accel_counts(self) -> Vec3:
        d = self.bus.read_i2c_block_data(ADDR_LSM303D, OUT_X_L_A | 0x80, 6)
        return Vec3(
            to_int16(d[0], d[1]),
            to_int16(d[2], d[3]),
            to_int16(d[4], d[5]),
        )

    def read_mag(self) -> Vec3:
        d = self.bus.read_i2c_block_data(ADDR_LSM303D, OUT_X_L_M | 0x80, 6)
        return Vec3(
            to_int16(d[0], d[1]),
            to_int16(d[2], d[3]),
            to_int16(d[4], d[5]),
        )

    def read_gyro_counts(self) -> Vec3:
        d = self.bus.read_i2c_block_data(ADDR_GYRO, GYRO_OUT_X_L | 0x80, 6)
        return Vec3(
            to_int16(d[0], d[1]),
            to_int16(d[2], d[3]),
            to_int16(d[4], d[5]),
        )

    def heading(self):
        """
        Tilt-compensated heading à partir du magnétomètre + direction 'down' issue de l'accéléro.
        Retourne: heading_deg, accel_raw_mps2 (brut), mag_raw, mag_centered
        """
        a_counts = self.read_accel_counts()
        a = accel_counts_to_mps2(a_counts)

        m = self.read_mag()
        mc = Vec3(m.x - self.cx, m.y - self.cy, m.z - self.cz)

        a_n = a.normalize()
        E = cross(mc, a_n).normalize()
        N = cross(a_n, E).normalize()

        f = Vec3(*FROM_VECTOR)
        h = math.degrees(math.atan2(E.dot(f), N.dot(f)))
        if h < 0:
            h += 360

        return h, a, m, mc

# ==========================
# CALIBRATIONS
# ==========================
def calibrate_gyro_bias(imu: IMU, seconds: float = 5.0, hz: float = 200.0) -> Vec3:
    """
    Calibre le biais gyro (rad/s) en supposant IMU immobile pendant 'seconds'.
    """
    n = max(1, int(seconds * hz))
    dt = 1.0 / hz
    sx = sy = sz = 0.0
    for _ in range(n):
        g = imu.read_gyro_counts()
        sx += g.x * GYRO_DPS_PER_LSB * DEG2RAD
        sy += g.y * GYRO_DPS_PER_LSB * DEG2RAD
        sz += g.z * GYRO_DPS_PER_LSB * DEG2RAD
        time.sleep(dt)
    return Vec3(sx / n, sy / n, sz / n)

def calibrate_accel_offset_mps2(imu: IMU, seconds: float = 5.0, hz: float = 200.0) -> Vec3:
    """
    Calibre l'offset accéléro en m/s² en supposant IMU immobile.
    On moyenne la mesure brute, puis on retire la gravité attendue (estimée via roll/pitch moyen).
    Résultat: offset (m/s²) à soustraire aux mesures brutes.
    """
    n = max(1, int(seconds * hz))
    dt = 1.0 / hz

    sax = say = saz = 0.0
    for _ in range(n):
        a_counts = imu.read_accel_counts()
        a = accel_counts_to_mps2(a_counts)
        sax += a.x; say += a.y; saz += a.z
        time.sleep(dt)

    a_mean = Vec3(sax / n, say / n, saz / n)

    roll0, pitch0 = compute_roll_pitch_from_accel(a_mean)
    g0 = gravity_vector_from_roll_pitch(roll0, pitch0)

    # offset = mesure moyenne - gravité attendue
    return Vec3(a_mean.x - g0.x, a_mean.y - g0.y, a_mean.z - g0.z)

# ==========================
# MAIN LOOP
# ==========================
def main():
    mqtt_client = mqtt.Client()
    if MQTT_USERNAME:
        mqtt_client.username_pw_set(MQTT_USERNAME, MQTT_PASSWORD)

    mqtt_client.connect(MQTT_BROKER, MQTT_PORT, MQTT_KEEPALIVE)
    mqtt_client.loop_start()

    with SMBus(BUS_ID) as bus:
        imu = IMU(bus)
        imu.init()

        print("Calibration gyro: ne pas bouger pendant 5 s...")
        gyro_bias = calibrate_gyro_bias(imu, seconds=5.0, hz=200.0)
        print(f"GYRO_BIAS_RADS = ({gyro_bias.x:.6f}, {gyro_bias.y:.6f}, {gyro_bias.z:.6f})")

        print("Calibration accel: ne pas bouger pendant 5 s...")
        accel_offset = calibrate_accel_offset_mps2(imu, seconds=5.0, hz=200.0)
        print(f"ACC_OFFSET_MPS2 = ({accel_offset.x:.6f}, {accel_offset.y:.6f}, {accel_offset.z:.6f})")

        print("IMU → MQTT (accel offset + deadband + gravité, gyro bias + deadband)")

        while True:
            t0 = time.time()

            # Heading (utilise accel+mag en interne)
            heading, a_raw_mps2_for_heading, m, mc = imu.heading()

            # Relire accel pour la chaîne accel (évite que heading "cache" le flux)
            a_counts = imu.read_accel_counts()
            a_raw_mps2 = accel_counts_to_mps2(a_counts)

            # Accel corrigée offset (brute corrigée)
            a_corr = sub(a_raw_mps2, accel_offset)

            # Pour stabiliser roll/pitch, on peut deadbander légèrement l'entrée
            a_corr_f = deadband_vec(a_corr, ACC_DEADBAND_MPS2)

            # Roll/pitch depuis accel corrigée
            roll_rad, pitch_rad = compute_roll_pitch_from_accel(a_corr_f)
            roll_deg = roll_rad * RAD2DEG
            pitch_deg = pitch_rad * RAD2DEG

            # Gravité attendue dans repère capteur
            g_vec = gravity_vector_from_roll_pitch(roll_rad, pitch_rad)

            # Accel linéaire = (accel corrigée) - gravité
            a_lin = Vec3(
                a_corr.x - g_vec.x,
                a_corr.y - g_vec.y,
                a_corr.z - g_vec.z,
            )
            a_lin_f = deadband_vec(a_lin, ACC_DEADBAND_MPS2)

            # Gyro counts -> rad/s
            g_counts = imu.read_gyro_counts()
            g_rads_raw = Vec3(
                g_counts.x * GYRO_DPS_PER_LSB * DEG2RAD,
                g_counts.y * GYRO_DPS_PER_LSB * DEG2RAD,
                g_counts.z * GYRO_DPS_PER_LSB * DEG2RAD,
            )

            # Gyro corrigé bias + deadband (par axe)
            g_rads_corr = sub(g_rads_raw, gyro_bias)
            g_rads_corr = gyro_deadband_per_axis(g_rads_corr)

            payload = {
                "timestamp": t0,
                "heading_deg": round(heading, 2),

                "roll_deg": round(roll_deg, 2),
                "pitch_deg": round(pitch_deg, 2),

                "accel_raw_mps2": {"x": a_raw_mps2.x, "y": a_raw_mps2.y, "z": a_raw_mps2.z},
                "accel_offset_mps2": {"x": accel_offset.x, "y": accel_offset.y, "z": accel_offset.z},
                "accel_corr_mps2": {"x": a_corr.x, "y": a_corr.y, "z": a_corr.z},
                "accel_corr_mps2_f": {"x": a_corr_f.x, "y": a_corr_f.y, "z": a_corr_f.z},

                "gravity_mps2": {"x": g_vec.x, "y": g_vec.y, "z": g_vec.z},

                "accel_linear_mps2": {"x": a_lin.x, "y": a_lin.y, "z": a_lin.z},
                "accel_linear_mps2_f": {"x": a_lin_f.x, "y": a_lin_f.y, "z": a_lin_f.z},

                "gyro_bias_rads": {"x": gyro_bias.x, "y": gyro_bias.y, "z": gyro_bias.z},
                "gyro_rads_raw": {"x": g_rads_raw.x, "y": g_rads_raw.y, "z": g_rads_raw.z},
                "gyro_rads": {"x": g_rads_corr.x, "y": g_rads_corr.y, "z": g_rads_corr.z},
            }

            mqtt_client.publish(TOPIC, json.dumps(payload), qos=0, retain=False)

            # garder ~PUBLISH_EVERY_SEC (sans dériver trop)
            dt = time.time() - t0
            sleep_s = PUBLISH_EVERY_SEC - dt
            if sleep_s > 0:
                time.sleep(sleep_s)

if __name__ == "__main__":
    main()
