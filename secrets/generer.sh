#!/bin/sh
# Génère les secrets du réseau LoRaWAN au premier démarrage (service "secrets").
#
# Aucun mot de passe dans le dépôt ni de mot de passe par défaut :
#   - un secret déjà présent dans le volume est réutilisé (redémarrage) ;
#   - sinon il est tiré au hasard.
# Chaque service ne monte que son propre dossier du volume, en lecture seule.
#
#   /secrets/postgres/mot_de_passe        base de données
#   /secrets/chirpstack/postgres          même mot de passe, lu par ChirpStack
#   /secrets/chirpstack/api_secret        clé de signature des jetons de l'API ChirpStack
#   /secrets/chirpstack/mqtt              compte "chirpstack" du broker interne
#   /secrets/gateway-bridge/mqtt          compte "gateway-bridge" du broker interne
#   /secrets/pont/mqtt                    compte "pont" du broker interne (pont vers la plateforme)
#   /secrets/mosquitto/passwd             mots de passe hachés pour le broker interne
#   /secrets/init/admin                   mot de passe du compte admin de ChirpStack

set -eu
umask 077

# tire_au_hasard <fichier> <longueur> : crée le fichier s'il n'existe pas encore
tire_au_hasard() {
    if [ ! -s "$1" ]; then
        tr -dc 'A-Za-z0-9' < /dev/urandom | head -c "$2" > "$1"
        echo "secrets : $1 généré"
    fi
}

mkdir -p /secrets/commun /secrets/postgres /secrets/chirpstack /secrets/gateway-bridge /secrets/mosquitto /secrets/init /secrets/pont

# valeurs de référence, jamais montées dans un autre conteneur
tire_au_hasard /secrets/commun/postgres 32
tire_au_hasard /secrets/commun/api_secret 64
tire_au_hasard /secrets/commun/mqtt_chirpstack 32
tire_au_hasard /secrets/commun/mqtt_gateway_bridge 32
tire_au_hasard /secrets/commun/mqtt_pont 32
tire_au_hasard /secrets/commun/admin 24

# copie dans le dossier de chaque service
cp /secrets/commun/postgres /secrets/postgres/mot_de_passe
cp /secrets/commun/postgres /secrets/chirpstack/postgres
cp /secrets/commun/api_secret /secrets/chirpstack/api_secret
cp /secrets/commun/mqtt_chirpstack /secrets/chirpstack/mqtt
cp /secrets/commun/mqtt_gateway_bridge /secrets/gateway-bridge/mqtt
cp /secrets/commun/mqtt_pont /secrets/pont/mqtt
cp /secrets/commun/admin /secrets/init/admin

# fichier de mots de passe du broker interne (refait à chaque démarrage)
rm -f /secrets/mosquitto/passwd && : > /secrets/mosquitto/passwd
mosquitto_passwd -b /secrets/mosquitto/passwd chirpstack "$(cat /secrets/commun/mqtt_chirpstack)"
mosquitto_passwd -b /secrets/mosquitto/passwd gateway-bridge "$(cat /secrets/commun/mqtt_gateway_bridge)"
mosquitto_passwd -b /secrets/mosquitto/passwd pont "$(cat /secrets/commun/mqtt_pont)"

# chaque dossier appartient à l'utilisateur du service qui le lit
chown -R 70:70 /secrets/postgres            # postgres (image alpine)
chown -R 65534:65533 /secrets/chirpstack     # nobody:nogroup
chown -R 65534:65533 /secrets/gateway-bridge
chown -R mosquitto:mosquitto /secrets/mosquitto

echo "secrets : prêts"
