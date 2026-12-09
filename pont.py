"""
Pont LoRaWAN -> plateforme : l'équivalent du coordinateur Zigbee ou du pilote Thread.

Il est connecté à deux brokers :
  - le broker interne du réseau LoRaWAN, où ChirpStack publie les événements des objets ;
  - le broker de la plateforme, où il publie au format commun aux trois réseaux.

Broker interne (intégration MQTT de ChirpStack, en JSON)
    application/<app>/device/<dev_eui>/event/up        uplink déchiffré et décodé par le codec
    application/<app>/device/<dev_eui>/event/log       trame refusée (FCnt déjà vu : rejeu, ...)
    application/<app>/device/<dev_eui>/command/down    downlink à mettre en file (interrogation)

Broker de la plateforme
    tpiot/site/lorawan/up/<dev_eui>       mesures (QoS 1)          seq = FCnt de la trame
    tpiot/site/lorawan/stats              compteurs (QoS 1, retenu)
    tpiot/site/lorawan/driver/status      online / offline du pont (QoS 1, retenu, LWT)
    tpiot/site/node/<dev_eui>/status      online / offline du nœud (QoS 1, retenu)
    tpiot/site/lorawan/cmd/<dev_eui>      demande d'interrogation {"request_id": "..."}
    tpiot/site/node/<dev_eui>/query       état : pending, success ou timeout

Interrogation (classe A) : le pont met un downlink sur le FPort 2 dans la file de ChirpStack
("pending"). ChirpStack l'envoie juste après le prochain uplink du nœud, et le nœud répond
par un uplink sur le FPort 2 ("success"). Sans réponse après DELAI_INTERRO : "timeout".
"""

import json
import os
import threading
import time
from datetime import datetime, timezone

import paho.mqtt.client as paho


def lire_fichier(chemin):
    with open(chemin) as f:
        return f.read().strip()


# broker interne du réseau LoRaWAN (ChirpStack)
LNS_HOST = os.getenv("LNS_HOST", "mosquitto-lorawan")
LNS_USER = os.getenv("LNS_USER", "pont")
LNS_PASS_FILE = os.getenv("LNS_PASS_FILE", "/secrets-lns/mqtt")
# broker de la plateforme
MQTT_HOST = os.getenv("MQTT_HOST", "mosquitto")
MQTT_USER = os.getenv("MQTT_USER", "lorawan")
MQTT_PASS_FILE = os.getenv("MQTT_PASS_FILE", "/secrets/mot_de_passe")
PREFIX = os.getenv("MQTT_PREFIX", "tpiot/site")

DELAI_INTERRO = float(os.getenv("DELAI_INTERRO", "60"))  # 1 période (20 s) + marge
DELAI_PERDU = float(os.getenv("DELAI_PERDU", "90"))      # nœud muet depuis ce délai : offline

FPORT_MESURES = 1
FPORT_INTERRO = 2
METRIQUES = ("temperature", "humidity", "pressure", "battery")

VERROU = threading.Lock()
APPLICATIONS = {}   # dev_eui -> application_id (appris des uplinks, sert pour les downlinks)
DERNIER_UPLINK = {}  # dev_eui -> time.time()
EN_LIGNE = {}       # dev_eui -> True / False (dernier état publié)
INTERROS = {}       # dev_eui -> {"request_id", "debut"} : une interrogation à la fois par nœud
COMPTEURS = {"received": 0, "rejected": 0, "duplicates": 0}


def maintenant_iso():
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def publier(topic, node_id, contenu, retain=False):
    """Publie sur le broker de la plateforme, avec les champs communs."""
    message = {"network": "lorawan", "node_id": node_id, "timestamp": maintenant_iso()}
    message.update(contenu)
    plateforme.publish(f"{PREFIX}/{topic}", json.dumps(message), qos=1, retain=retain)


def publier_compteurs():
    publier("lorawan/stats", "driver", dict(COMPTEURS), retain=True)


def publier_etat(dev_eui, en_ligne):
    if EN_LIGNE.get(dev_eui) != en_ligne:
        EN_LIGNE[dev_eui] = en_ligne
        publier(f"node/{dev_eui}/status", dev_eui, {"status": "online" if en_ligne else "offline"},
                retain=True)
        print(f"Nœud {dev_eui} : {'online' if en_ligne else 'offline'}", flush=True)


# ---------------------------------------------------------------- broker interne -> plateforme

def traiter_uplink(evenement):
    dev_eui = evenement["deviceInfo"]["devEui"]
    APPLICATIONS[dev_eui] = evenement["deviceInfo"]["applicationId"]
    DERNIER_UPLINK[dev_eui] = time.time()
    publier_etat(dev_eui, True)

    COMPTEURS["received"] += 1
    # ChirpStack a déjà gardé une seule copie : les autres passerelles sont des doublons écartés
    passerelles = evenement.get("rxInfo", [])
    COMPTEURS["duplicates"] += max(0, len(passerelles) - 1)

    mesures = evenement.get("object")
    if not isinstance(mesures, dict):
        # le codec a refusé la charge utile (mauvaise taille, ...)
        COMPTEURS["rejected"] += 1
        print(f"REJET {dev_eui} FCnt {evenement.get('fCnt')} : charge utile non décodée", flush=True)
        publier_compteurs()
        return
    mesures = {k: v for k, v in mesures.items() if k in METRIQUES}

    fport = evenement.get("fPort")
    if fport == FPORT_INTERRO and dev_eui in INTERROS:
        interro = INTERROS.pop(dev_eui)
        publier(f"node/{dev_eui}/query", dev_eui,
                {"request_id": interro["request_id"], "status": "success", "metrics": mesures})
        print(f"Interrogation {interro['request_id']} réussie ({dev_eui})", flush=True)

    # les deux ports portent des mesures : on les conserve toutes
    meilleure = max(passerelles, key=lambda r: r.get("rssi", -999), default={})
    liaison = {k: meilleure[k] for k in ("rssi", "snr") if k in meilleure}
    publier(f"lorawan/up/{dev_eui}", dev_eui, {
        # horodatage réseau (réception par la passerelle) si ChirpStack le donne
        "timestamp": evenement.get("time") or maintenant_iso(),
        "seq": evenement.get("fCnt", 0),
        "metrics": mesures,
        "link_quality": liaison,
    })
    publier_compteurs()


def traiter_log(evenement):
    """ChirpStack signale une trame refusée : on la compte comme rejetée."""
    code = evenement.get("code", "")
    if code.startswith("UPLINK_F_CNT"):
        COMPTEURS["rejected"] += 1
        print(f"REJET {evenement['deviceInfo']['devEui']} par ChirpStack : {code} "
              f"({evenement.get('description', '')})", flush=True)
        publier_compteurs()


def on_message_lns(client, userdata, msg):
    try:
        evenement = json.loads(msg.payload)
        with VERROU:
            if msg.topic.endswith("/event/log"):
                traiter_log(evenement)
            else:
                traiter_uplink(evenement)
    except (ValueError, KeyError, TypeError) as e:
        print(f"Événement ChirpStack illisible sur {msg.topic} : {e}", flush=True)


def on_connect_lns(client, userdata, flags, reason_code, properties):
    print(f"Broker interne {LNS_HOST} : {reason_code}", flush=True)
    if not reason_code.is_failure:
        client.subscribe([("application/+/device/+/event/up", 1), ("application/+/device/+/event/log", 1)])


# ---------------------------------------------------------------- plateforme -> réseau

def traiter_commande(dev_eui, demande):
    request_id = str(demande.get("request_id", ""))[:64]
    if not request_id:
        return
    application_id = APPLICATIONS.get(dev_eui)
    if application_id is None:
        publier(f"node/{dev_eui}/query", dev_eui,
                {"request_id": request_id, "status": "error", "reason": "nœud LoRaWAN inconnu"})
        return

    # FPort 2, 1 octet : le nœud répond par un uplink sur le FPort 2
    downlink = {"devEui": dev_eui, "confirmed": False, "fPort": FPORT_INTERRO, "data": "AQ=="}
    lns.publish(f"application/{application_id}/device/{dev_eui}/command/down",
                json.dumps(downlink), qos=1)
    INTERROS[dev_eui] = {"request_id": request_id, "debut": time.time()}
    # classe A : le downlink attend le prochain uplink du nœud
    publier(f"node/{dev_eui}/query", dev_eui, {"request_id": request_id, "status": "pending",
                                               "reason": "en file, délivré après le prochain uplink"})
    print(f"Interrogation {request_id} : downlink en file pour {dev_eui}", flush=True)


def on_message_plateforme(client, userdata, msg):
    dev_eui = msg.topic.split("/")[-1]
    try:
        demande = json.loads(msg.payload)
    except ValueError:
        return
    if isinstance(demande, dict):
        with VERROU:
            traiter_commande(dev_eui, demande)


def on_connect_plateforme(client, userdata, flags, reason_code, properties):
    print(f"Broker plateforme {MQTT_HOST} : {reason_code}", flush=True)
    if not reason_code.is_failure:
        # refait à chaque connexion : reprise après un redémarrage du broker
        client.subscribe(f"{PREFIX}/lorawan/cmd/+", qos=1)
        publier("lorawan/driver/status", "driver", {"status": "online"}, retain=True)
        with VERROU:
            for dev_eui, en_ligne in EN_LIGNE.items():
                publier(f"node/{dev_eui}/status", dev_eui,
                        {"status": "online" if en_ligne else "offline"}, retain=True)
            publier_compteurs()


# ---------------------------------------------------------------- connexions

def client_mqtt(client_id, utilisateur, fichier, on_connect, on_message):
    client = paho.Client(paho.CallbackAPIVersion.VERSION2, client_id=client_id)
    client.username_pw_set(utilisateur, lire_fichier(fichier))
    client.on_connect = on_connect
    client.on_message = on_message
    client.reconnect_delay_set(min_delay=1, max_delay=10)
    return client


plateforme = client_mqtt("pont-lorawan", MQTT_USER, MQTT_PASS_FILE,
                         on_connect_plateforme, on_message_plateforme)
lns = client_mqtt("pont-lorawan", LNS_USER, LNS_PASS_FILE, on_connect_lns, on_message_lns)


def main():
    # si le pont disparaît, le broker de la plateforme publie "offline" à sa place
    plateforme.will_set(f"{PREFIX}/lorawan/driver/status",
                        json.dumps({"network": "lorawan", "node_id": "driver", "status": "offline",
                                    "source": "lwt"}), qos=1, retain=True)
    for client, hote in ((plateforme, MQTT_HOST), (lns, LNS_HOST)):
        client.connect_async(hote, 1883)
        client.loop_start()
    print("Pont LoRaWAN démarré", flush=True)

    # toutes les secondes : interrogations expirées, nœuds muets
    while True:
        time.sleep(1)
        with VERROU:
            t = time.time()
            for dev_eui, interro in list(INTERROS.items()):
                if t - interro["debut"] > DELAI_INTERRO:
                    del INTERROS[dev_eui]
                    publier(f"node/{dev_eui}/query", dev_eui,
                            {"request_id": interro["request_id"], "status": "timeout",
                             "reason": f"pas de réponse du nœud en {DELAI_INTERRO:.0f} s"})
                    print(f"Interrogation {interro['request_id']} expirée ({dev_eui})", flush=True)
            for dev_eui, vu in DERNIER_UPLINK.items():
                if t - vu > DELAI_PERDU:
                    publier_etat(dev_eui, False)


if __name__ == "__main__":
    main()
