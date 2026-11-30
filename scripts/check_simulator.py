#!/usr/bin/env python3
"""Rejoue contre le simulateur les scenarios qui ont deja casse en production.

    docker compose up -d --build
    python3 scripts/check_simulator.py

Dure une douzaine de minutes : le temps est reel, et un programme ne se
declenche qu'a la minute pleine. Le temps accelere (phase 2) ramenera cela a quelques
secondes et permettra de le lancer dans le CI.
"""
import json
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timedelta

API = "http://127.0.0.1:8080/api"
SIM = "http://127.0.0.1:8090/sim"
results = []


def http(method, url, body=None):
    req = urllib.request.Request(
        url, method=method,
        data=json.dumps(body).encode() if body is not None else None,
        headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=10) as r:
            return r.status, json.loads(r.read().decode())
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read().decode() or "{}")


def lamp():
    return http("GET", f"{API}/lamp")[1]


def check(label, ok, detail=""):
    results.append(ok)
    print(f"  [{'OK' if ok else 'ECHEC'}] {label}" + (f" — {detail}" if detail else ""))


def hhmm(moment):
    return moment.strftime("%H:%M")


def next_minute(margin=8):
    """Prochaine minute pleine, assez loin pour que le reglage soit pose avant."""
    now = datetime.now()
    target = now.replace(second=0, microsecond=0) + timedelta(minutes=1)
    if (target - now).total_seconds() < margin:
        target += timedelta(minutes=1)
    return target


def wait_until(moment, extra=0):
    delay = (moment - datetime.now()).total_seconds() + extra
    if delay > 0:
        time.sleep(delay)


def watch(seconds, step=2):
    """Releve les etats successifs de la lampe pendant une duree."""
    seen, end = [], time.time() + seconds
    while time.time() < end:
        s = lamp()
        cur = (s["on"], s["source"])
        if not seen or seen[-1] != cur:
            seen.append(cur)
        time.sleep(step)
    return seen


def jobs():
    """Programmes poses sur la prise simulee, tels que la box les voit."""
    return http("GET", f"{SIM}/state")[1]["jobs"]


def on_job_enabled():
    """Etat du programme d'allumage : le premier pose, comme dans le backend."""
    posed = jobs()
    return posed[0]["enabled"] if posed else None


def quiet_window_around_now():
    now = datetime.now()
    start = (now - timedelta(hours=1)).replace(minute=0)
    end = (now + timedelta(hours=2)).replace(minute=0)
    return hhmm(start), hhmm(end)


def main():
    code, first = http("GET", f"{API}/lamp")
    if code != 200 or "simulator" not in first.get("host", ""):
        sys.exit(f"refus : le backend ne parle pas au simulateur (host={first.get('host')})")

    print("1. Prise hors réseau")
    http("POST", f"{SIM}/offline", {"offline": True})
    code, body = http("GET", f"{API}/lamp")
    check("le tableau de bord signale la prise injoignable",
          code == 502 and body.get("error") == "prise_injoignable", f"HTTP {code}")
    http("POST", f"{SIM}/offline", {"offline": False})
    check("retour à la normale", http("GET", f"{API}/lamp")[0] == 200)

    print("2. Bouton physique de la prise")
    if lamp()["on"]:
        http("POST", f"{SIM}/button")
    http("POST", f"{SIM}/button")
    s = lamp()
    check("la lampe s'allume, origine « button »", s["on"] and s["source"] == "button",
          f"on={s['on']} source={s['source']}")
    http("POST", f"{SIM}/button")
    check("second appui : elle s'éteint", not lamp()["on"])

    print("3. Programme exécuté par la prise, absent")
    code, sent = http("POST", f"{SIM}/presence", {"state": "away"})
    check("« je pars » accepté par le serveur", sent.get("ok") is True, str(sent.get("detail")))
    t_on = next_minute()
    t_off = t_on + timedelta(minutes=1)
    http("PUT", f"{API}/schedule", {"enabled": True, "on_time": hhmm(t_on), "off_time": hhmm(t_off)})
    wait_until(t_on, extra=3)
    s = lamp()
    check(f"allumage à {hhmm(t_on)}, origine « loopback »",
          s["on"] and s["source"] == "loopback", f"on={s['on']} source={s['source']}")
    wait_until(t_off, extra=3)
    check(f"extinction à {hhmm(t_off)}", not lamp()["on"])

    print("4. Présent en plage de silence : le programme d'allumage est suspendu sur la prise")
    q_start, q_end = quiet_window_around_now()
    http("PUT", f"{API}/presence", {"enabled": True, "quiet_start": q_start, "quiet_end": q_end})
    http("POST", f"{SIM}/presence", {"state": "home"})
    t_on = next_minute()
    http("PUT", f"{API}/schedule", {"enabled": True, "on_time": hhmm(t_on),
                                    "off_time": hhmm(t_on + timedelta(minutes=20))})
    check("l'enregistrement ne rallume pas la lampe", not lamp()["on"])
    time.sleep(3)                      # le superviseur est reveille par l'enregistrement
    check("le programme d'allumage est suspendu sur la prise", on_job_enabled() is False,
          f"jobs : {jobs()}")
    wait_until(t_on, extra=-1)
    seen = watch(45, step=1)
    check(f"à {hhmm(t_on)}, la lampe reste éteinte, sans clignotement",
          all(on is False for on, _ in seen), f"états : {seen}")

    print("5. Allumage manuel conservé quand le programme déclenche (incident du 28/09)")
    http("POST", f"{SIM}/presence", {"state": "away"})
    time.sleep(3)
    check("au départ, le programme d'allumage est réactivé sur la prise", on_job_enabled() is True,
          f"jobs : {jobs()}")
    t_on = next_minute(margin=50)      # laisse le temps au superviseur de voir le geste
    http("PUT", f"{API}/schedule", {"enabled": True, "on_time": hhmm(t_on),
                                    "off_time": hhmm(t_on + timedelta(minutes=20))})
    http("POST", f"{API}/lamp", {"on": True})
    check("allumage manuel depuis le tableau de bord", lamp()["on"])
    wait_until(t_on, extra=-1)
    seen = watch(45, step=1)
    check("l'origine passe en « loopback » et la lampe reste allumée",
          (True, "loopback") in seen and all(on for on, _ in seen), f"états : {seen}")

    print("6. Fin de plage de silence : la reprise du programme n'est pas un geste manuel (incident du 30/09)")
    http("POST", f"{API}/lamp", {"on": False})
    http("POST", f"{SIM}/presence", {"state": "home"})
    t_on = next_minute()
    http("PUT", f"{API}/schedule", {"enabled": True, "on_time": hhmm(t_on),
                                    "off_time": hhmm(t_on + timedelta(minutes=30))})
    wait_until(t_on, extra=5)
    check("présent en plage de silence, le programme n'allume pas la lampe", not lamp()["on"])
    t_end = next_minute()
    http("PUT", f"{API}/presence", {"enabled": True,
                                    "quiet_start": hhmm(t_end - timedelta(hours=1)),
                                    "quiet_end": hhmm(t_end)})
    wait_until(t_end, extra=70)        # deux cycles : la reprise, puis son observation
    s, p = lamp(), http("GET", f"{API}/presence")[1]
    check("fin de plage : le programme est repris, origine « HTTP_in »",
          s["on"] and s["source"] == "HTTP_in", f"on={s['on']} source={s['source']}")
    check("cette reprise n'est pas comptée comme un allumage manuel",
          p.get("manual_on") is False, f"manual_on={p.get('manual_on')}")
    check("le programme d'allumage est de nouveau actif sur la prise", on_job_enabled() is True,
          f"jobs : {jobs()}")
    t_quiet = next_minute()
    http("PUT", f"{API}/presence", {"enabled": True, "quiet_start": hhmm(t_quiet),
                                    "quiet_end": hhmm(t_quiet + timedelta(hours=2))})
    wait_until(t_quiet, extra=-1)
    seen = watch(45, step=1)
    check("nouvelle plage de silence : la lampe s'éteint",
          seen[-1][0] is False, f"états : {seen}")

    print("7. Capteur de la box : le battement transporte les mesures")
    http("POST", f"{SIM}/sensor", {"connected": True, "temperature_c": 31.5, "humidity_pct": 64})
    # Debrancher puis rebrancher la carte la fait battre aussitot, comme le
    # firmware au retour du Wi-Fi : pas besoin d'attendre la minute.
    http("POST", f"{SIM}/board", {"plugged": False})
    http("POST", f"{SIM}/board", {"plugged": True})
    time.sleep(2)
    b = http("GET", f"{API}/box")[1]
    check("la carte est en ligne et transmet sa mesure",
          b.get("online") is True and b.get("temperature_c") == 31.5 and b.get("humidity_pct") == 64,
          f"online={b.get('online')} {b.get('temperature_c')} °C {b.get('humidity_pct')} %HR")
    board = http("GET", f"{SIM}/state")[1]["board"]
    check("à 31,5 °C, au-delà du dégradé, sa LED est rouge franc",
          board["led"] == "hot" and board["led_rgb"] == [1.0, 0.0, 0.0],
          f"led={board['led']} rgb={board['led_rgb']}")
    check("hors des bornes, sa LED clignote", board["led_blink"] is True)
    http("POST", f"{SIM}/sensor", {"temperature_c": 25})
    board = http("GET", f"{SIM}/state")[1]["board"]
    check("dans les bornes, elle est fixe", board["led_blink"] is False)
    points = http("GET", f"{API}/climate?hours=1")[1]["points"]
    check("la mesure est historisée", bool(points) and points[-1]["t"] >= time.time() - 120,
          f"{len(points)} point(s)")
    http("POST", f"{SIM}/sensor", {"connected": False})
    http("POST", f"{SIM}/board", {"plugged": False})
    http("POST", f"{SIM}/board", {"plugged": True})
    time.sleep(2)
    b = http("GET", f"{API}/box")[1]
    check("capteur débranché : la carte bat toujours, sans mesure",
          b.get("online") is True and b.get("temperature_c") is None,
          f"online={b.get('online')} temperature_c={b.get('temperature_c')}")

    print("8. Arrivée et départ : la lampe prend aussitôt l'état voulu")
    now = datetime.now()
    q_start, q_end = quiet_window_around_now()
    http("PUT", f"{API}/presence", {"enabled": True, "quiet_start": q_start, "quiet_end": q_end})
    http("POST", f"{SIM}/presence", {"state": "away"})
    http("PUT", f"{API}/schedule", {"enabled": True, "on_time": hhmm(now - timedelta(hours=1)),
                                    "off_time": hhmm(now + timedelta(hours=2))})
    time.sleep(3)
    http("POST", f"{API}/lamp", {"on": True})          # allumage manuel, absent
    http("POST", f"{SIM}/presence", {"state": "home"})
    time.sleep(3)
    check("arrivée en plage de silence : la lampe s'éteint, même allumée à la main",
          not lamp()["on"])
    http("POST", f"{SIM}/presence", {"state": "away"})
    time.sleep(3)
    check("départ en pleine plage d'allumage : la lampe se rallume aussitôt", lamp()["on"])
    http("POST", f"{API}/lamp", {"on": False})         # extinction manuelle, absent
    # Reenregistrer la presence reveille le superviseur : un cycle sans borne.
    http("PUT", f"{API}/presence", {"enabled": True, "quiet_start": q_start, "quiet_end": q_end})
    time.sleep(3)
    check("entre deux bornes, l'extinction manuelle est respectée", not lamp()["on"])
    http("POST", f"{SIM}/presence", {"state": "home"})
    time.sleep(3)
    http("POST", f"{SIM}/presence", {"state": "away"})
    time.sleep(3)
    check("départ suivant : même éteinte à la main, la lampe se rallume", lamp()["on"])

    print("9. Début de plage de silence, présent : la lampe s'éteint, même allumée à la main")
    t_quiet = next_minute(margin=20)   # laisse passer les deux attentes ci-dessous
    http("PUT", f"{API}/presence", {"enabled": True, "quiet_start": hhmm(t_quiet),
                                    "quiet_end": hhmm(t_quiet + timedelta(hours=2))})
    http("POST", f"{SIM}/presence", {"state": "home"})
    time.sleep(3)
    http("POST", f"{API}/lamp", {"on": True})
    time.sleep(3)
    check("avant la plage, présent, l'allumage manuel tient", lamp()["on"])
    wait_until(t_quiet, extra=35)      # un cycle du superviseur au plus
    check(f"à {hhmm(t_quiet)}, la lampe s'éteint", not lamp()["on"])

    # Retour aux reglages par defaut.
    http("POST", f"{SIM}/sensor", {"connected": True, "temperature_c": 24, "humidity_pct": 55})
    http("POST", f"{API}/lamp", {"on": False})
    http("PUT", f"{API}/presence", {"enabled": True, "quiet_start": "20:00", "quiet_end": "11:00"})
    http("PUT", f"{API}/schedule", {"enabled": True, "on_time": "11:00", "off_time": "23:00"})
    http("POST", f"{SIM}/presence", {"state": "away"})

    print(f"\n{sum(results)} / {len(results)} vérifications réussies")
    sys.exit(0 if all(results) else 1)


if __name__ == "__main__":
    main()
