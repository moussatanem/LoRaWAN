"""
Trames LoRaWAN 1.0.3 (couche MAC) : construction, chiffrement et MIC.

Dans LoRaWAN, les champs sur plusieurs octets sont en petit-boutiste (little endian),
y compris les EUI : on les retourne donc avant de les mettre dans la trame.

Join Request (nœud -> réseau, en clair, signée avec l'AppKey)
    MHDR(1) | JoinEUI(8) | DevEUI(8) | DevNonce(2) | MIC(4)

Join Accept (réseau -> nœud, chiffrée et signée avec l'AppKey)
    MHDR(1) | JoinNonce(3) | NetID(3) | DevAddr(4) | DLSettings(1) | RxDelay(1) | [CFList(16)] | MIC(4)

Données (dans les deux sens)
    MHDR(1) | DevAddr(4) | FCtrl(1) | FCnt(2) | FOpts(0..15) | FPort(1) | FRMPayload | MIC(4)
    FRMPayload est chiffré avec l'AppSKey, le MIC est calculé avec la NwkSKey.
"""

import os

from cryptography.hazmat.primitives import cmac
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

# type de message : 3 bits de poids fort du MHDR (les 2 bits de poids faible = version 0)
JOIN_REQUEST = 0x00
JOIN_ACCEPT = 0x20
UNCONFIRMED_UP = 0x40
UNCONFIRMED_DOWN = 0x60
CONFIRMED_UP = 0x80
CONFIRMED_DOWN = 0xA0

MONTANT = 0     # nœud -> réseau
DESCENDANT = 1  # réseau -> nœud


# --- primitives cryptographiques

def aes_chiffrer(cle, bloc):
    """AES-128 en mode ECB sur des blocs de 16 octets."""
    chiffreur = Cipher(algorithms.AES(cle), modes.ECB()).encryptor()
    return chiffreur.update(bloc) + chiffreur.finalize()


def calculer_mic(cle, message):
    """MIC = 4 premiers octets de l'AES-CMAC du message."""
    c = cmac.CMAC(algorithms.AES(cle))
    c.update(message)
    return c.finalize()[:4]


def chiffrer_payload(cle, payload, dev_addr, fcnt, sens):
    """
    Chiffrement de FRMPayload (le même calcul sert à déchiffrer) :
    on chiffre des blocs A_i avec la clé, et on fait un XOR avec le payload.
        A_i = 0x01 | 0x00 x4 | sens | DevAddr | FCnt(4) | 0x00 | i
    """
    flux = b""
    i = 1
    while len(flux) < len(payload):
        bloc_a = (bytes([0x01, 0, 0, 0, 0, sens]) + dev_addr.to_bytes(4, "little")
                  + fcnt.to_bytes(4, "little") + bytes([0x00, i]))
        flux += aes_chiffrer(cle, bloc_a)
        i += 1
    return bytes(p ^ f for p, f in zip(payload, flux))


def mic_donnees(nwk_s_key, message, dev_addr, fcnt, sens):
    """MIC d'une trame de données : CMAC de B0 | message.
        B0 = 0x49 | 0x00 x4 | sens | DevAddr | FCnt(4) | 0x00 | longueur(message)
    """
    b0 = (bytes([0x49, 0, 0, 0, 0, sens]) + dev_addr.to_bytes(4, "little")
          + fcnt.to_bytes(4, "little") + bytes([0x00, len(message)]))
    return calculer_mic(nwk_s_key, b0 + message)


# --- Join

def join_request(app_key, join_eui, dev_eui, dev_nonce):
    """join_eui et dev_eui en texte hexadécimal (ordre habituel), dev_nonce en entier."""
    message = (bytes([JOIN_REQUEST]) + bytes.fromhex(join_eui)[::-1] + bytes.fromhex(dev_eui)[::-1]
               + dev_nonce.to_bytes(2, "little"))
    return message + calculer_mic(app_key, message)


def lire_join_accept(app_key, phy, dev_nonce):
    """
    Déchiffre et vérifie un Join Accept. Renvoie la session (dev_addr, nwk_s_key, app_s_key),
    ou lève ValueError si la trame n'est pas pour nous (MIC faux).

    Le réseau "chiffre" avec un déchiffrement AES : le nœud déchiffre donc avec un chiffrement AES.
    """
    if len(phy) not in (17, 33) or phy[0] != JOIN_ACCEPT:
        raise ValueError("pas un Join Accept")
    clair = aes_chiffrer(app_key, phy[1:])
    contenu, mic = clair[:-4], clair[-4:]
    if calculer_mic(app_key, phy[:1] + contenu) != mic:
        raise ValueError("MIC du Join Accept invalide")

    join_nonce = contenu[0:3]
    net_id = contenu[3:6]
    dev_addr = int.from_bytes(contenu[6:10], "little")

    # clés de session LoRaWAN 1.0.x, dérivées de l'AppKey :
    #   NwkSKey = aes(AppKey, 0x01 | JoinNonce | NetID | DevNonce | 0x00...)
    #   AppSKey = aes(AppKey, 0x02 | JoinNonce | NetID | DevNonce | 0x00...)
    fin = join_nonce + net_id + dev_nonce.to_bytes(2, "little")
    bourrage = bytes(16 - 1 - len(fin))
    nwk_s_key = aes_chiffrer(app_key, bytes([0x01]) + fin + bourrage)
    app_s_key = aes_chiffrer(app_key, bytes([0x02]) + fin + bourrage)
    return dev_addr, nwk_s_key, app_s_key


# --- trames de données

def uplink(session, fcnt, fport, payload, confirme=False):
    """Construit une trame montante chiffrée et signée (sans FOpts)."""
    dev_addr = session["dev_addr"]
    mhdr = CONFIRMED_UP if confirme else UNCONFIRMED_UP
    fctrl = 0x00  # pas d'ADR, pas d'ACK, pas de FOpts
    chiffre = chiffrer_payload(session["app_s_key"], payload, dev_addr, fcnt, MONTANT)
    message = (bytes([mhdr]) + dev_addr.to_bytes(4, "little") + bytes([fctrl])
               + (fcnt & 0xFFFF).to_bytes(2, "little") + bytes([fport]) + chiffre)
    return message + mic_donnees(session["nwk_s_key"], message, dev_addr, fcnt, MONTANT)


def lire_downlink(session, phy):
    """
    Vérifie et déchiffre une trame descendante. Renvoie un dict
    {fcnt, fport, payload, ack, confirme, fopts}, ou lève ValueError si elle n'est pas pour nous.
    """
    if len(phy) < 12 or phy[0] not in (UNCONFIRMED_DOWN, CONFIRMED_DOWN):
        raise ValueError("pas une trame descendante")
    dev_addr = int.from_bytes(phy[1:5], "little")
    if dev_addr != session["dev_addr"]:
        raise ValueError("trame pour un autre nœud")

    fctrl = phy[5]
    fcnt = int.from_bytes(phy[6:8], "little")
    taille_fopts = fctrl & 0x0F
    message, mic = phy[:-4], phy[-4:]
    if mic_donnees(session["nwk_s_key"], message, dev_addr, fcnt, DESCENDANT) != mic:
        raise ValueError("MIC invalide")

    fopts = message[8:8 + taille_fopts]
    reste = message[8 + taille_fopts:]
    fport = None
    payload = b""
    if reste:
        fport = reste[0]
        # FPort 0 : commandes MAC chiffrées avec la NwkSKey, sinon données avec l'AppSKey
        cle = session["nwk_s_key"] if fport == 0 else session["app_s_key"]
        payload = chiffrer_payload(cle, reste[1:], dev_addr, fcnt, DESCENDANT)
    return {"fcnt": fcnt, "fport": fport, "payload": payload, "ack": bool(fctrl & 0x20),
            "confirme": phy[0] == CONFIRMED_DOWN, "fopts": fopts}


def nouveau_dev_nonce():
    """LoRaWAN 1.0.3 : DevNonce aléatoire, ChirpStack refuse une valeur déjà utilisée."""
    return int.from_bytes(os.urandom(2), "little")
