"""
Passerelle LoRaWAN simulée.

Côté radio (UDP, port RADIO_PORT) : les nœuds envoient leurs trames LoRaWAN en JSON
    {"freq": 868.1, "datr": "SF7BW125", "data": "<PHYPayload en base64>"}
et la passerelle leur renvoie les downlinks dans le même format.

Côté réseau : vrai protocole UDP de Semtech (packet forwarder) vers le gateway-bridge.
    PUSH_DATA  passerelle -> bridge   trames reçues (rxpk) ou statistiques (stat)
    PUSH_ACK   bridge -> passerelle   accusé de réception du PUSH_DATA
    PULL_DATA  passerelle -> bridge   "je suis là", toutes les 10 s : ouvre le chemin des downlinks
    PULL_ACK   bridge -> passerelle   réponse au PULL_DATA
    PULL_RESP  bridge -> passerelle   downlink à émettre (txpk)
    TX_ACK     passerelle -> bridge   le downlink a été émis
Chaque paquet commence par : version (2), jeton (2 octets), identifiant (1 octet).
"""

import base64
import json
import os
import random
import select
import time
from datetime import datetime, timezone

from radio import Radio

GATEWAY_ID = os.getenv("GATEWAY_ID", "0016c001f0000001")
BRIDGE_HOST = os.getenv("BRIDGE_HOST", "gateway-bridge")
BRIDGE_PORT = int(os.getenv("BRIDGE_PORT", "1700"))
RADIO_PORT = int(os.getenv("RADIO_PORT", "1680"))
# qualité de liaison simulée : chaque passerelle est plus ou moins loin des nœuds
RSSI_MOYEN = float(os.getenv("RSSI_MOYEN", "-80"))
SNR_MOYEN = float(os.getenv("SNR_MOYEN", "7"))

VERSION = 2
PUSH_DATA, PUSH_ACK, PULL_DATA, PULL_RESP, PULL_ACK, TX_ACK = 0, 1, 2, 3, 4, 5

PERIODE_PULL = 10     # secondes entre deux PULL_DATA
PERIODE_STATS = 30    # secondes entre deux statistiques (= stats_interval dans ChirpStack)
DELAI_OUBLI = 120     # un nœud muet depuis ce délai ne reçoit plus les downlinks

EUI = bytes.fromhex(GATEWAY_ID)
# nœuds entendus récemment : NOEUDS[(ip, port)] = dernière trame reçue (time.time())
NOEUDS = {}
COMPTEURS = {"rxnb": 0, "rxok": 0, "rxfw": 0, "ackr": 0, "dwnb": 0, "txnb": 0}
pull_ack_recu = False


def entete(identifiant):
    """version + jeton au hasard + identifiant du paquet"""
    return bytes([VERSION]) + os.urandom(2) + bytes([identifiant])


def envoyer_bridge(reseau, paquet):
    reseau.envoyer(paquet, (BRIDGE_HOST, BRIDGE_PORT))


def envoyer_pull_data(reseau):
    envoyer_bridge(reseau, entete(PULL_DATA) + EUI)


def envoyer_stats(reseau):
    stat = {
        "time": datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S GMT"),
        "rxnb": COMPTEURS["rxnb"], "rxok": COMPTEURS["rxok"], "rxfw": COMPTEURS["rxfw"],
        "ackr": 100.0, "dwnb": COMPTEURS["dwnb"], "txnb": COMPTEURS["txnb"],
    }
    envoyer_bridge(reseau, entete(PUSH_DATA) + EUI + json.dumps({"stat": stat}).encode())


def compteur_us():
    """Horloge interne de la concentratrice en microsecondes (sur 32 bits)."""
    return int(time.monotonic() * 1_000_000) & 0xFFFFFFFF


def traiter_radio(reseau, data, addr):
    """Trame reçue d'un nœud : on l'ajoute dans un rxpk et on la pousse au bridge."""
    COMPTEURS["rxnb"] += 1
    try:
        trame = json.loads(data)
        phy = base64.b64decode(trame["data"])
    except (ValueError, KeyError, TypeError) as e:
        print(f"Trame radio illisible de {addr} : {e}", flush=True)
        return

    NOEUDS[addr] = time.time()
    COMPTEURS["rxok"] += 1
    rxpk = {
        "time": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
        "tmst": compteur_us(),
        "chan": 0,
        "rfch": 0,
        "freq": trame.get("freq", 868.1),
        "stat": 1,              # CRC correct
        "modu": "LORA",
        "datr": trame.get("datr", "SF7BW125"),
        "codr": "4/5",
        "rssi": int(RSSI_MOYEN + random.uniform(-4, 4)),
        "lsnr": round(SNR_MOYEN + random.uniform(-2, 2), 1),
        "size": len(phy),
        "data": trame["data"],
    }
    envoyer_bridge(reseau, entete(PUSH_DATA) + EUI + json.dumps({"rxpk": [rxpk]}).encode())
    COMPTEURS["rxfw"] += 1
    print(f"Uplink de {addr[0]} ({len(phy)} octets, RSSI {rxpk['rssi']}) transmis au bridge", flush=True)


def traiter_pull_resp(reseau, radio, paquet):
    """Downlink demandé par ChirpStack : diffusé à tous les nœuds proches, puis TX_ACK."""
    COMPTEURS["dwnb"] += 1
    jeton = paquet[1:3]
    try:
        txpk = json.loads(paquet[4:])["txpk"]
    except (ValueError, KeyError) as e:
        print(f"PULL_RESP illisible : {e}", flush=True)
        return

    # La vraie passerelle attendrait l'instant "tmst" (fenêtre RX1 du nœud).
    # Ici on émet tout de suite : le nœud garde sa fenêtre de réception ouverte quelques secondes.
    # Comme une vraie radio, on émet pour tout le monde : chaque nœud garde ce qui lui est destiné.
    message = json.dumps({"freq": txpk.get("freq"), "datr": txpk.get("datr"), "data": txpk["data"]}).encode()
    maintenant = time.time()
    for addr, vu in list(NOEUDS.items()):
        if maintenant - vu > DELAI_OUBLI:
            del NOEUDS[addr]
        else:
            radio.envoyer(message, addr)
    COMPTEURS["txnb"] += 1

    # TX_ACK reprend le jeton du PULL_RESP
    ack = {"txpk_ack": {"error": "NONE"}}
    envoyer_bridge(reseau, bytes([VERSION]) + jeton + bytes([TX_ACK]) + EUI + json.dumps(ack).encode())
    print(f"Downlink de {txpk.get('size')} octets émis vers {len(NOEUDS)} nœud(s)", flush=True)


def traiter_bridge(reseau, radio, paquet):
    global pull_ack_recu
    if len(paquet) < 4 or paquet[0] != VERSION:
        print("Paquet du bridge ignoré : version inconnue", flush=True)
        return
    identifiant = paquet[3]
    if identifiant == PULL_ACK:
        if not pull_ack_recu:
            print("Connectée au gateway-bridge (PULL_ACK reçu)", flush=True)
            pull_ack_recu = True
    elif identifiant == PUSH_ACK:
        pass
    elif identifiant == PULL_RESP:
        traiter_pull_resp(reseau, radio, paquet)
    else:
        print(f"Paquet du bridge ignoré : identifiant {identifiant}", flush=True)


def main():
    radio = Radio(RADIO_PORT)    # côté nœuds
    reseau = Radio()             # côté gateway-bridge (port choisi par le système)
    print(f"Passerelle {GATEWAY_ID} : radio sur UDP :{RADIO_PORT}, bridge {BRIDGE_HOST}:{BRIDGE_PORT}",
          flush=True)

    dernier_pull = 0
    derniere_stat = 0
    while True:
        maintenant = time.time()
        try:
            if maintenant - dernier_pull >= PERIODE_PULL:
                envoyer_pull_data(reseau)
                dernier_pull = maintenant
            if maintenant - derniere_stat >= PERIODE_STATS:
                envoyer_stats(reseau)
                derniere_stat = maintenant
        except OSError as e:
            # bridge pas encore démarré (nom inconnu) : on réessaiera au prochain tour
            print(f"Bridge injoignable : {e}", flush=True)

        # attend un paquet sur l'une des deux sockets, au plus 1 s
        prets, _, _ = select.select([radio.sock, reseau.sock], [], [], 1)
        if radio.sock in prets:
            data, addr = radio.recevoir(0)
            traiter_radio(reseau, data, addr)
        if reseau.sock in prets:
            recu = reseau.recevoir(0)
            if recu is not None:
                traiter_bridge(reseau, radio, recu[0])


if __name__ == "__main__":
    main()
