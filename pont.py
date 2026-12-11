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

Les deux connexions sont en TLS (port 8883) : le pont vérifie chaque broker avec la CA
qui l'a signé avant d'envoyer son mot de passe.

Reprise après un redémarrage du pont, comme une vraie passerelle :
  - broker de la plateforme : session MQTT 5 persistante (Clean Start à 0). Le broker garde
    les demandes publiées pendant l'arrêt et transmet leur durée de vie restante (Message
    Expiry Interval), qui sert d'échéance. Le PUBACK n'est envoyé qu'une fois la demande
    enregistrée (acquittement manuel) ;
  - broker interne : session persistante aussi (ChirpStack publie en QoS 1), donc les
    uplinks reçus pendant l'arrêt sont remis à la reconnexion ;
  - les interrogations en cours et les applications des nœuds sont enregistrées dans
    FICHIER_ETAT : une réponse qui arrive après le redémarrage est rattachée à sa demande.
"""

import json
import os
import threading
import time
from datetime import datetime, timezone

import paho.mqtt.client as paho
from paho.mqtt.packettypes import PacketTypes
from paho.mqtt.properties import Properties


def lire_fichier(chemin):
    with open(chemin) as f:
        return f.read().strip()


# broker interne du réseau LoRaWAN (ChirpStack)
LNS_HOST = os.getenv("LNS_HOST", "mosquitto-lorawan")
LNS_USER = os.getenv("LNS_USER", "pont")
LNS_PASS_FILE = os.getenv("LNS_PASS_FILE", "/secrets-lns/mqtt")
LNS_PORT = int(os.getenv("LNS_PORT", "8883"))
LNS_CA_FILE = os.getenv("LNS_CA_FILE", "/secrets-lns/ca.crt")
# broker de la plateforme
MQTT_HOST = os.getenv("MQTT_HOST", "mosquitto")
MQTT_USER = os.getenv("MQTT_USER", "lorawan")
MQTT_PASS_FILE = os.getenv("MQTT_PASS_FILE", "/secrets/mot_de_passe")
MQTT_PORT = int(os.getenv("MQTT_PORT", "8883"))
MQTT_CA_FILE = os.getenv("MQTT_CA_FILE", "/secrets/ca.crt")
PREFIX = os.getenv("MQTT_PREFIX", "tpiot/site")

DELAI_INTERRO = float(os.getenv("DELAI_INTERRO", "60"))  # 1 période (20 s) + marge
DELAI_PERDU = float(os.getenv("DELAI_PERDU", "90"))      # nœud muet depuis ce délai : offline

# durée pendant laquelle un broker garde la session du pont après une déconnexion
SESSION_EXPIRY = int(os.getenv("MQTT_SESSION_EXPIRY", "3600"))
FICHIER_ETAT = os.getenv("FICHIER_ETAT", "/data/pont.json")

FPORT_MESURES = 1
FPORT_INTERRO = 2
METRIQUES = ("temperature", "humidity", "pressure", "battery")

VERROU = threading.Lock()
APPLICATIONS = {}   # dev_eui -> application_id (appris des uplinks, sert pour les downlinks)
DERNIER_UPLINK = {}  # dev_eui -> time.time()
EN_LIGNE = {}       # dev_eui -> True / False (dernier état publié)
INTERROS = {}       # dev_eui -> {"request_id", "echeance"} : une interrogation à la fois par nœud
TRAITEES = {}       # request_id -> time.time() : demandes déjà prises (QoS 1 peut les remettre)
COMPTEURS = {"received": 0, "rejected": 0, "duplicates": 0}


def charger_etat():
    try:
        with open(FICHIER_ETAT) as f:
            etat = json.load(f)
    except FileNotFoundError:
        return
    except ValueError as e:
        print(f"État {FICHIER_ETAT} illisible, ignoré : {e}", flush=True)
        return
    APPLICATIONS.update(etat.get("applications", {}))
    INTERROS.update(etat.get("interrogations", {}))
    TRAITEES.update(etat.get("traitees", {}))
    if INTERROS:
        print(f"{len(INTERROS)} interrogation(s) en cours reprise(s)", flush=True)


def sauver_etat():
    """Écriture atomique : un arrêt brutal ne laisse jamais un fichier à moitié écrit."""
    os.makedirs(os.path.dirname(FICHIER_ETAT), exist_ok=True)
    temporaire = FICHIER_ETAT + ".tmp"
    with open(temporaire, "w") as f:
        json.dump({"applications": APPLICATIONS, "interrogations": INTERROS,
                   "traitees": TRAITEES}, f)
        f.flush()
        os.fsync(f.fileno())
    os.replace(temporaire, FICHIER_ETAT)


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
    if APPLICATIONS.get(dev_eui) != evenement["deviceInfo"]["applicationId"]:
        APPLICATIONS[dev_eui] = evenement["deviceInfo"]["applicationId"]
        sauver_etat()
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
        sauver_etat()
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

def traiter_commande(dev_eui, demande, restant=None):
    """`restant` : durée de vie MQTT restante de la demande (temps passé en file déduit)."""
    request_id = str(demande.get("request_id", ""))[:64]
    if not request_id:
        return
    if request_id in TRAITEES:
        # QoS 1 = au moins une fois : la même demande peut être remise après un redémarrage
        print(f"Interrogation {request_id} déjà prise en compte, ignorée", flush=True)
        return
    TRAITEES[request_id] = time.time()
    application_id = APPLICATIONS.get(dev_eui)
    if application_id is None:
        sauver_etat()
        publier(f"node/{dev_eui}/query", dev_eui,
                {"request_id": request_id, "status": "error", "reason": "nœud LoRaWAN inconnu"})
        return

    # FPort 2, 1 octet : le nœud répond par un uplink sur le FPort 2
    downlink = {"devEui": dev_eui, "confirmed": False, "fPort": FPORT_INTERRO, "data": "AQ=="}
    lns.publish(f"application/{application_id}/device/{dev_eui}/command/down",
                json.dumps(downlink), qos=1)
    delai = DELAI_INTERRO if restant is None else min(DELAI_INTERRO, restant)
    INTERROS[dev_eui] = {"request_id": request_id, "echeance": time.time() + delai}
    sauver_etat()
    # classe A : le downlink attend le prochain uplink du nœud
    publier(f"node/{dev_eui}/query", dev_eui, {"request_id": request_id, "status": "pending",
                                               "reason": "en file, délivré après le prochain uplink"})
    print(f"Interrogation {request_id} : downlink en file pour {dev_eui}", flush=True)


def on_message_plateforme(client, userdata, msg):
    dev_eui = msg.topic.split("/")[-1]
    # le broker transmet la durée de vie qui reste à la demande
    restant = getattr(msg.properties, "MessageExpiryInterval", None) if msg.properties else None
    try:
        demande = json.loads(msg.payload)
    except ValueError:
        demande = None
    if isinstance(demande, dict):
        with VERROU:
            traiter_commande(dev_eui, demande, restant)
    # PUBACK seulement maintenant : la demande est enregistrée (ou illisible, donc inutile
    # à redonner). Si le pont s'arrête avant, le broker la remet à la reconnexion.
    if msg.qos > 0:
        client.ack(msg.mid, msg.qos)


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

def client_mqtt(client_id, utilisateur, fichier, fichier_ca, on_connect, on_message, **options):
    client = paho.Client(paho.CallbackAPIVersion.VERSION2, client_id=client_id, **options)
    client.username_pw_set(utilisateur, lire_fichier(fichier))
    # TLS : le certificat du broker doit être signé par la CA donnée et porter son nom
    client.tls_set(ca_certs=fichier_ca)
    client.on_connect = on_connect
    client.on_message = on_message
    client.reconnect_delay_set(min_delay=1, max_delay=10)
    return client


# broker de la plateforme : MQTT 5 (durée de vie des demandes), PUBACK envoyé à la main
plateforme = client_mqtt("pont-lorawan", MQTT_USER, MQTT_PASS_FILE, MQTT_CA_FILE,
                         on_connect_plateforme, on_message_plateforme,
                         protocol=paho.MQTTv5, manual_ack=True)
# broker interne : MQTT 3.1.1, session persistante (clean_session=False)
lns = client_mqtt("pont-lorawan", LNS_USER, LNS_PASS_FILE, LNS_CA_FILE,
                  on_connect_lns, on_message_lns, protocol=paho.MQTTv311, clean_session=False)


def main():
    # si le pont disparaît, le broker de la plateforme publie "offline" à sa place
    plateforme.will_set(f"{PREFIX}/lorawan/driver/status",
                        json.dumps({"network": "lorawan", "node_id": "driver", "status": "offline",
                                    "source": "lwt"}), qos=1, retain=True)
    charger_etat()
    # session persistante sur le broker de la plateforme (Clean Start à 0)
    proprietes = Properties(PacketTypes.CONNECT)
    proprietes.SessionExpiryInterval = SESSION_EXPIRY
    plateforme.connect_async(MQTT_HOST, MQTT_PORT, clean_start=False, properties=proprietes)
    lns.connect_async(LNS_HOST, LNS_PORT)
    for client in (plateforme, lns):
        client.loop_start()
    print("Pont LoRaWAN démarré", flush=True)

    # toutes les secondes : interrogations expirées, nœuds muets
    while True:
        time.sleep(1)
        with VERROU:
            t = time.time()
            for request_id, vu in list(TRAITEES.items()):
                if t - vu > 2 * SESSION_EXPIRY:  # plus aucune redélivrance possible
                    del TRAITEES[request_id]
            for dev_eui, interro in list(INTERROS.items()):
                if t > interro["echeance"]:
                    del INTERROS[dev_eui]
                    sauver_etat()
                    publier(f"node/{dev_eui}/query", dev_eui,
                            {"request_id": interro["request_id"], "status": "timeout",
                             "reason": f"pas de réponse du nœud en {DELAI_INTERRO:.0f} s"})
                    print(f"Interrogation {interro['request_id']} expirée ({dev_eui})", flush=True)
            for dev_eui, vu in DERNIER_UPLINK.items():
                if t - vu > DELAI_PERDU:
                    publier_etat(dev_eui, False)


if __name__ == "__main__":
    main()
