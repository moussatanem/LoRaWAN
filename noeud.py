"""
Nœud LoRaWAN simulé, classe A, activé par OTAA.

1. Join : envoie un Join Request signé avec son AppKey, attend le Join Accept
   et en déduit ses clés de session (NwkSKey, AppSKey) et son DevAddr.
2. Toutes les PERIODE secondes : envoie ses mesures (FPort 1), puis ouvre sa fenêtre
   de réception (classe A : le réseau ne peut lui parler que juste après un uplink).
3. Interrogation : un downlink sur le FPort 2 reçu dans cette fenêtre déclenche
   tout de suite un uplink de réponse sur le FPort 2, avec des mesures fraîches.
4. Rejeu (REJEU_RATE) : parfois, la dernière trame est réémise telle quelle, comme
   le ferait un attaquant qui l'a enregistrée. ChirpStack doit la rejeter (FCnt déjà vu).

La "radio" est simulée en UDP : chaque trame est envoyée à toutes les passerelles.

Charge utile (7 octets, même format que le codec de ChirpStack, voir init.py)
    température x100 (int16) | humidité x100 (uint16) | pression x10 (uint16) | batterie (uint8)
"""

import base64
import json
import os
import random
import time

import lorawan
from radio import Radio

DEV_EUI = os.getenv("DEV_EUI", "70b3d57ed0000001")
JOIN_EUI = os.getenv("JOIN_EUI", "0000000000000000")
FICHIER_APPKEY = os.getenv("FICHIER_APPKEY", "/cle/appkey")
# passerelles à portée : "hôte:port,hôte:port"
PASSERELLES = os.getenv("PASSERELLES", "passerelle-1:1680,passerelle-2:1680")
PERIODE = float(os.getenv("PERIODE", "20"))  # secondes entre deux envois de mesures
FAULT_RATE = float(os.getenv("FAULT_RATE", "0"))  # probabilité d'une valeur hors plage
REJEU_RATE = float(os.getenv("REJEU_RATE", "0"))  # probabilité de rejouer la dernière trame

FENETRE_JOIN = 6     # secondes d'attente du Join Accept (JOIN_ACCEPT_DELAY1 = 5 s)
RENVOI_JOIN = 10     # secondes avant un nouveau Join Request
FENETRE_RX = 3       # secondes d'écoute après un uplink (RX1 = 1 s après l'envoi)
FPORT_MESURES = 1
FPORT_INTERRO = 2

# les 3 canaux obligatoires en Europe
FREQUENCES = [868.1, 868.3, 868.5]
DATR = "SF7BW125"


def lire_appkey():
    with open(FICHIER_APPKEY) as f:
        return bytes.fromhex(f.read().strip())


def adresses_passerelles():
    adresses = []
    for texte in PASSERELLES.split(","):
        hote, port = texte.strip().split(":")
        adresses.append((hote, int(port)))
    return adresses


def emettre(radio, phy):
    """Émet une trame LoRa : toutes les passerelles à portée la reçoivent."""
    message = json.dumps({"freq": random.choice(FREQUENCES), "datr": DATR,
                          "data": base64.b64encode(phy).decode()}).encode()
    for addr in adresses_passerelles():
        try:
            radio.envoyer(message, addr)
        except OSError as e:
            print(f"Passerelle {addr[0]} injoignable : {e}", flush=True)


def recevoir_trame(radio, timeout):
    """Attend une trame radio, renvoie le PHYPayload (bytes) ou None."""
    recu = radio.recevoir(timeout)
    if recu is None:
        return None
    try:
        return base64.b64decode(json.loads(recu[0])["data"])
    except (ValueError, KeyError) as e:
        print(f"Trame radio illisible : {e}", flush=True)
        return None


def joindre(radio, app_key):
    """Recommence le Join tant qu'aucun Join Accept valide n'est reçu. Renvoie la session."""
    while True:
        dev_nonce = lorawan.nouveau_dev_nonce()
        emettre(radio, lorawan.join_request(app_key, JOIN_EUI, DEV_EUI, dev_nonce))
        print(f"Join Request envoyé (DevNonce {dev_nonce})", flush=True)

        fin = time.time() + FENETRE_JOIN
        while time.time() < fin:
            phy = recevoir_trame(radio, max(0.01, fin - time.time()))
            if phy is None:
                continue
            try:
                dev_addr, nwk_s_key, app_s_key = lorawan.lire_join_accept(app_key, phy, dev_nonce)
            except ValueError:
                # Join Accept d'un autre nœud ou trame de données : la radio entend tout
                continue
            return {"dev_addr": dev_addr, "nwk_s_key": nwk_s_key, "app_s_key": app_s_key}

        print(f"Pas de Join Accept, nouvel essai dans {RENVOI_JOIN} s", flush=True)
        time.sleep(RENVOI_JOIN)


def generer_mesures(batterie):
    """Valeurs simulées : une base + du bruit. Parfois une valeur hors plage (FAULT_RATE)."""
    mesures = {
        "temperature": random.gauss(21, 0.5),
        "humidite": random.gauss(50, 2),
        "pression": random.gauss(1013, 2),
        "batterie": batterie,
    }
    if random.random() < FAULT_RATE:
        # hors plage, mais encodable dans la charge utile
        nom, valeur = random.choice([("temperature", 100), ("pression", 1200), ("humidite", 150)])
        mesures[nom] = valeur
        print(f"Défaut injecté : {nom} = {valeur}", flush=True)
    return mesures


def encoder_mesures(mesures):
    return (round(mesures["temperature"] * 100).to_bytes(2, "big", signed=True)
            + round(mesures["humidite"] * 100).to_bytes(2, "big")
            + round(mesures["pression"] * 10).to_bytes(2, "big")
            + bytes([round(mesures["batterie"])]))


def ecouter(radio, session, duree):
    """Fenêtre de réception de classe A. Renvoie les trames qui nous sont destinées."""
    trames = []
    fin = time.time() + duree
    while time.time() < fin:
        phy = recevoir_trame(radio, max(0.01, fin - time.time()))
        if phy is None:
            continue
        try:
            trame = lorawan.lire_downlink(session, phy)
        except ValueError:
            continue
        print(f"Downlink reçu : FCnt {trame['fcnt']}, FPort {trame['fport']}, "
              f"payload {trame['payload'].hex()}, FOpts {trame['fopts'].hex()}", flush=True)
        trames.append(trame)
    return trames


def main():
    app_key = lire_appkey()
    radio = Radio()
    print(f"Nœud {DEV_EUI} démarré, passerelles : {PASSERELLES}", flush=True)

    session = joindre(radio, app_key)
    print(f"Join accepté : DevAddr {session['dev_addr']:08x}", flush=True)

    fcnt = 0
    batterie = 100.0
    while True:
        debut = time.time()
        mesures = generer_mesures(batterie)
        trame = lorawan.uplink(session, fcnt, FPORT_MESURES, encoder_mesures(mesures))
        emettre(radio, trame)
        print(f"Mesures envoyées (FCnt {fcnt}) : "
              f"{mesures['temperature']:.2f} °C, {mesures['humidite']:.1f} %, "
              f"{mesures['pression']:.1f} hPa, batterie {mesures['batterie']:.0f} %", flush=True)
        fcnt += 1
        # batterie simulée : baisse lentement, puis "rechargée" à 100 % une fois vide
        batterie = batterie - 0.1 if batterie > 5 else 100.0

        trames = ecouter(radio, session, FENETRE_RX)
        if random.random() < REJEU_RATE:
            # même octets, donc même FCnt et MIC valide : seul le compteur trahit le rejeu
            emettre(radio, trame)
            print(f"Rejeu de la trame FCnt {fcnt - 1}", flush=True)
        if any(t["fport"] == FPORT_INTERRO for t in trames):
            # réponse à l'interrogation : un nouvel uplink, suivi de sa propre fenêtre RX
            mesures = generer_mesures(batterie)
            emettre(radio, lorawan.uplink(session, fcnt, FPORT_INTERRO, encoder_mesures(mesures)))
            print(f"Réponse à l'interrogation envoyée (FCnt {fcnt})", flush=True)
            fcnt += 1
            ecouter(radio, session, FENETRE_RX)

        # le reste de la période : radio éteinte (classe A), les trames reçues sont perdues
        time.sleep(max(0.0, PERIODE - (time.time() - debut)))
        while radio.recevoir(0.01) is not None:
            pass


if __name__ == "__main__":
    main()
