# Réseau LoRaWAN simulé (TP RT908)

Serveur réseau ChirpStack v4, deux passerelles et trois nœuds de classe A simulés, et un
pont qui publie les mesures sur le broker de la plateforme au format commun aux trois réseaux.

Aucun matériel : la radio LoRa est simulée en UDP, mais les trames sont de vraies trames
LoRaWAN 1.0.3 (OTAA, chiffrement AES-128 de la charge utile, MIC en AES-CMAC).

## Lancement

Le réseau est inclus par le compose de la plateforme (`../plateforme/docker-compose.yml`) :

```sh
cd ../plateforme && docker compose up -d --build
```

Seul (sans plateforme ni pont), pour le mettre au point : `docker compose up -d --build` ici.
Interface ChirpStack (lecture, debug) : http://127.0.0.1:8090, compte `admin`, mot de passe
généré au premier démarrage :

```sh
docker compose run --rm --no-deps --entrypoint cat init /secrets/admin    # ou depuis ../plateforme
```

Aucune action manuelle : le service `init` crée par l'API gRPC de ChirpStack le profil d'objet
(avec le codec), l'application, les passerelles, les objets et leurs clés, puis s'arrête.

## Architecture

```
capteur-1..3 ──lorawan-radio (UDP)──> passerelle-1, passerelle-2
                                        │ protocole UDP Semtech (packet forwarder)
                                        v
                                   gateway-bridge ──> mosquitto-lorawan <──> chirpstack ── postgres, redis
                                                   (MQTT/TLS 8883)
                                                          │
                                                        pont ──> broker de la plateforme (MQTT/TLS 8883)
```

| Fichier | Rôle |
|---|---|
| `lorawan.py` | trames LoRaWAN 1.0.3 : Join Request / Accept, chiffrement, MIC |
| `noeud.py` | nœud classe A : join OTAA, mesures toutes les 20 s, réponse aux interrogations |
| `passerelle.py` | passerelle : radio UDP côté nœuds, protocole Semtech côté gateway-bridge |
| `init.py` | provisionnement de ChirpStack par l'API gRPC |
| `pont.py` | broker interne de ChirpStack -> broker de la plateforme |
| `radio.py` | socket UDP qui simule la radio |

Les nœuds ne sont que sur le réseau `lorawan-radio` : ils ne voient que les passerelles.
Chaque trame est envoyée aux deux passerelles, avec une qualité de liaison différente
(passerelle-1 proche : RSSI ≈ -75 dBm, passerelle-2 loin : RSSI ≈ -105 dBm).

## Charge utile (FPort 1 : mesures, FPort 2 : réponse à une interrogation)

7 octets, gros-boutiste, décodés par le codec JavaScript du profil d'objet (`init.py`) :

| Octets | Mesure | Codage |
|---|---|---|
| 0-1 | température | °C × 100, entier signé |
| 2-3 | humidité | % × 100 |
| 4-5 | pression | hPa × 10 |
| 6 | batterie | % |

Le codec ne filtre pas les plages : une valeur hors plage (`FAULT_RATE`) est transmise telle
quelle, puis rejetée et comptée par le collecteur de la plateforme.

## Pont vers la plateforme

| Broker interne (ChirpStack) | Sens | Broker plateforme |
|---|---|---|
| `application/+/device/+/event/up` | -> | `tpiot/site/lorawan/up/<dev_eui>` (QoS 1, `seq` = FCnt) |
| | -> | `tpiot/site/lorawan/stats`, `.../driver/status` (LWT), `node/<dev_eui>/status` |
| `application/<app>/device/<dev_eui>/command/down` | <- | `tpiot/site/lorawan/cmd/<dev_eui>` |
| | -> | `tpiot/site/node/<dev_eui>/query` : `pending`, `success`, `timeout` |

Interrogation (classe A) : le pont met un downlink sur le FPort 2 dans la file de ChirpStack
(`pending`). Il part juste après le prochain uplink du nœud, qui répond aussitôt par un uplink
sur le FPort 2 (`success`). Sans réponse en 60 s (une période de 20 s + marge) : `timeout`.

Un nœud sans uplink depuis 90 s est publié `offline`, puis `online` à son retour.

Reprise après un redémarrage du pont, comme une vraie passerelle :

- broker de la plateforme : session MQTT 5 persistante ; une demande publiée pendant l'arrêt
  est remise à la reconnexion avec sa durée de vie restante, qui sert d'échéance. Le PUBACK
  n'est envoyé qu'une fois la demande enregistrée ; une demande remise deux fois est
  reconnue à son `request_id` ;
- broker interne : session persistante aussi, et ChirpStack publie ses événements en QoS 1
  (`qos=1`) : les uplinks reçus pendant l'arrêt du pont lui sont remis à la reconnexion ;
- interrogations en cours et application de chaque nœud enregistrées dans `FICHIER_ETAT`
  (volume `pont-lorawan-data`) : la réponse d'un nœud arrivée après le redémarrage est
  rattachée à sa demande.

## Scénarios

| Scénario | Mécanisme | Où le voir |
|---|---|---|
| Deux passerelles reçoivent la trame | ChirpStack dédoublonne (`deduplication_delay` 200 ms) ; le pont compte les copies écartées | `rxInfo` à 2 entrées, compteur « Dédoublonnés » LoRaWAN |
| Rejeu d'une trame | `REJEU_RATE` (capteur-1) réémet la dernière trame telle quelle ; ChirpStack la refuse car son FCnt est déjà vu (`skip_fcnt_check=false`) et publie un événement `log` `UPLINK_F_CNT_RETRANSMISSION`, que le pont compte comme rejeté | `docker compose logs capteur-1 pont-lorawan`, compteur « Rejetés » LoRaWAN |
| Arrêt d'un nœud | plus d'uplink : en retard (45 s), perdu (90 s) ; au redémarrage, nouveau join (DevNonce aléatoire), FCnt repart de 0 | dashboard |
| Redémarrage d'un broker | reconnexion automatique du pont, de ChirpStack et du gateway-bridge, réabonnement à chaque connexion | `docker compose restart mosquitto-lorawan` |
| Redémarrage du pont | sessions persistantes sur les deux brokers, interrogations sur disque | `docker compose kill pont-lorawan` pendant une interrogation |

## Sécurité

- Aucun secret dans le dépôt : le service `secrets` tire au premier démarrage les mots de passe
  (postgres, broker interne, clé de l'API, admin ChirpStack) dans le volume `lorawan-secrets` ;
  chaque service ne monte que son dossier, en lecture seule.
- Le mot de passe `admin/admin` de ChirpStack est remplacé au premier démarrage.
- Une AppKey aléatoire par nœud (volume `lorawan-cles`) ; un nœud ne monte que la sienne.
- Broker interne : authentification, un compte par service, droits par topic (`mosquitto/acl`).
- Broker interne en **TLS uniquement** (8883) : le service `secrets` crée une autorité de
  certification propre au réseau et le certificat du broker (nom `mosquitto-lorawan`).
  ChirpStack, le gateway-bridge et le pont vérifient ce certificat avec `ca.crt` avant
  d'envoyer leur mot de passe. La clé de la CA ne quitte pas `lorawan-secrets/ca`.

### Non protégé

- La radio simulée est de l'UDP en clair : tout conteneur du réseau `lorawan-radio` peut
  émettre ou écouter (le contenu reste chiffré et signé par LoRaWAN).
- Pas de TLS sur PostgreSQL, Redis, l'API gRPC ni l'interface web de ChirpStack (réseau
  interne ; l'interface n'écoute que sur 127.0.0.1).
- Passerelles → gateway-bridge en protocole UDP Semtech, sans chiffrement de transport
  (c'est le protocole ; les trames LoRaWAN restent chiffrées).
- JoinEUI à zéro, pas de serveur de join séparé : ChirpStack détient toutes les AppKey.
- Le downlink d'interrogation n'est pas confirmé ; la réponse du nœud fait office d'accusé.
- LoRaWAN 1.0.3 : une seule clé racine par nœud (pas de NwkKey / AppKey séparées comme en 1.1).
