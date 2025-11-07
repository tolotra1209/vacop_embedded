import time
import RPi.GPIO as GPIO

# === Pins BCM ===
DIR_PIN  = 17   # DIR
STEP_PIN = 26   # STEP / PUL
ENA_PIN  = 16   # ENA

# LOW = enable, HIGH = disable
ENA_ACTIVE_LOW = True

def ena(on: bool):
    """Active/désactive le driver."""
    if ENA_ACTIVE_LOW:
        GPIO.output(ENA_PIN, GPIO.LOW if on else GPIO.HIGH)
    else:
        GPIO.output(ENA_PIN, GPIO.HIGH if on else GPIO.LOW)

def step_train(seconds: float, hz: float):
    """Envoie des pulses STEP pendant x secondes à 'hz' pulses/sec."""
    delay = 0.5 / hz
    n = int(seconds * hz)
    for _ in range(n):
        GPIO.output(STEP_PIN, 1); time.sleep(delay)
        GPIO.output(STEP_PIN, 0); time.sleep(delay)
    print(f"[STEP] {n} pulses @ {hz} Hz (~{seconds:.1f}s)")

def main():
    print("[INIT] GPIO BCM setup")
    GPIO.setmode(GPIO.BCM)

    # Etats initiaux sûrs
    GPIO.setup(ENA_PIN,  GPIO.OUT, initial=GPIO.HIGH)  # disable au départ
    GPIO.setup(DIR_PIN,  GPIO.OUT, initial=GPIO.LOW)
    GPIO.setup(STEP_PIN, GPIO.OUT, initial=GPIO.LOW)

    try:
        print("\n[TEST 1] DISABLE 5s -> volant doit être libre")
        ena(False)
        time.sleep(2)

        print("\n[TEST 2] ENABLE 8s -> volant doit devenir DUR (couple de maintien)")
        ena(True)
        time.sleep(2)

        print("\n[TEST 3] (DIR=1) 1000Hz, 2s")
        GPIO.output(DIR_PIN, 1)
        step_train(seconds=2.0, hz=1000)
        time.sleep(5)

        print("\n[TEST 4] (DIR=0 1000 Hz, 2s")
        GPIO.output(DIR_PIN, 0)
        step_train(seconds=2.0, hz=1000)
        time.sleep(5)

        print("\n[END] DISABLE driver")
        ena(False)
        time.sleep(2)

    finally:
        # sécurité
        ena(False)
        GPIO.output(STEP_PIN, 0)
        GPIO.cleanup()
        print("[CLEANUP] Done.")

if __name__ == "__main__":
    main()

