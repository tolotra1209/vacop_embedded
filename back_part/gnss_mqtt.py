#!/usr/bin/env python3
# pip install paho-mqtt

import json
import time
import paho.mqtt.client as mqtt

# -------- Source (Mosquitto interne) --------
SRC_BROKER = "127.0.0.1"
SRC_PORT = 1883
SRC_USERNAME = None
SRC_PASSWORD = None
SRC_TOPIC = "TestTopic/VACOP/localisation/gnss"

# -------- Destination (broker neocampus) --------
MQTT_BROKER_URL = "neocampus.univ-tlse3.fr"
MQTT_BROKER_PORT = 10883
MQTT_USERNAME = "test"
MQTT_PASSWORD = "test"
MQTT_CLIENT_ID = "mqtt_realtime_map"
DST_TOPIC = "TestTopic/VACOP/localisation/gnss2"

KEEPALIVE = 60
QOS = 0
RETAIN = False


def make_client(client_id: str, host: str, port: int, username: str | None, password: str | None):
    c = mqtt.Client(client_id=client_id, callback_api_version=mqtt.CallbackAPIVersion.VERSION2)
    if username is not None:
        c.username_pw_set(username, password)
    c.connect(host, port, KEEPALIVE)
    c.loop_start()
    return c


def main():
    dst = make_client(
        client_id=MQTT_CLIENT_ID,
        host=MQTT_BROKER_URL,
        port=MQTT_BROKER_PORT,
        username=MQTT_USERNAME,
        password=MQTT_PASSWORD,
    )

    src = mqtt.Client(client_id=f"{MQTT_CLIENT_ID}_src", callback_api_version=mqtt.CallbackAPIVersion.VERSION2)

    if SRC_USERNAME is not None:
        src.username_pw_set(SRC_USERNAME, SRC_PASSWORD)

    def on_connect(client, userdata, flags, reason_code, properties):
        print(f"[SRC] connected: {reason_code} -> subscribe {SRC_TOPIC}")
        client.subscribe(SRC_TOPIC, qos=QOS)

    def on_disconnect(client, userdata, disconnect_flags, reason_code, properties):
        print(f"[SRC] disconnected: {reason_code}")

    def on_message(client, userdata, msg):
        try:
            payload_bytes = msg.payload or b""
            payload_str = payload_bytes.decode("utf-8", errors="replace")

            # Optionnel: valider que c'est du JSON, sinon on relaie brut
            try:
                obj = json.loads(payload_str)
                if isinstance(obj, dict) and "timestamp" not in obj:
                    obj["timestamp"] = time.time()
                out = json.dumps(obj, separators=(",", ":"))
            except Exception:
                out = payload_str

            dst.publish(DST_TOPIC, out, qos=QOS, retain=RETAIN)
        except Exception as e:
            print(f"[ERR] relay failed: {e}")

    src.on_connect = on_connect
    src.on_disconnect = on_disconnect
    src.on_message = on_message

    print(f"[RELAY] {SRC_BROKER}:{SRC_PORT} ({SRC_TOPIC}) -> {MQTT_BROKER_URL}:{MQTT_BROKER_PORT} ({DST_TOPIC})")
    src.connect(SRC_BROKER, SRC_PORT, KEEPALIVE)
    src.loop_forever()


if __name__ == "__main__":
    main()
