"""
Provisionnement automatique de ChirpStack par son API gRPC.

Lancé une fois au démarrage (service "init"), il :
  1. remplace le mot de passe admin par défaut (admin/admin) par un mot de passe aléatoire ;
  2. crée le profil d'objet (EU868, LoRaWAN 1.0.3, classe A, OTAA) avec le codec ;
  3. crée l'application, les passerelles et les objets ;
  4. donne à chaque objet sa propre AppKey, gardée dans /cles/<dev_eui>/appkey.

Relancé, il retrouve ce qui existe déjà et ne crée pas de doublons.
"""

import os
import secrets
import time

import grpc
from chirpstack_api import api, common
from google.protobuf.empty_pb2 import Empty

CHIRPSTACK = os.getenv("CHIRPSTACK", "chirpstack:8080")
FICHIER_ADMIN = os.getenv("FICHIER_ADMIN", "/secrets/admin")
DOSSIER_CLES = os.getenv("DOSSIER_CLES", "/cles")

NOM_PROFIL = "capteur-classe-a"
NOM_APPLICATION = "capteurs"

PASSERELLES = {
    "0016c001f0000001": "passerelle-1",
    "0016c001f0000002": "passerelle-2",
}

NOEUDS = {
    "70b3d57ed0000001": "capteur-1",
    "70b3d57ed0000002": "capteur-2",
    "70b3d57ed0000003": "capteur-3",
}

# Codec exécuté par ChirpStack : transforme les 7 octets de la charge utile en mesures.
#   octets 0-1 : température en °C x 100 (signé)
#   octets 2-3 : humidité en % x 100
#   octets 4-5 : pression en hPa x 10
#   octet  6   : batterie en %
CODEC = """
function decodeUplink(input) {
  var b = input.bytes;
  if (b.length != 7) {
    return { errors: ["charge utile de " + b.length + " octets, 7 attendus"] };
  }
  var t = (b[0] << 8) | b[1];
  if (t > 32767) { t = t - 65536; }
  return {
    data: {
      temperature: t / 100,
      humidity: ((b[2] << 8) | b[3]) / 100,
      pressure: ((b[4] << 8) | b[5]) / 10,
      battery: b[6]
    }
  };
}
"""


def connexion(canal, mot_de_passe):
    """Renvoie le jeton (JWT) de l'admin, ou None si le mot de passe est refusé."""
    try:
        reponse = api.InternalServiceStub(canal).Login(api.LoginRequest(email="admin", password=mot_de_passe))
        return reponse.jwt
    except grpc.RpcError as e:
        if e.code() == grpc.StatusCode.UNAUTHENTICATED:
            return None
        raise


def attendre_chirpstack(canal):
    """ChirpStack met quelques secondes à démarrer : on réessaie toutes les 2 s."""
    while True:
        try:
            connexion(canal, "")
            return
        except grpc.RpcError as e:
            print(f"ChirpStack pas encore prêt ({e.code().name}), nouvel essai dans 2 s", flush=True)
            time.sleep(2)


def changer_mot_de_passe_admin(canal):
    """Renvoie l'autorisation à passer à chaque appel de l'API."""
    with open(FICHIER_ADMIN) as f:
        mot_de_passe = f.read().strip()

    jeton = connexion(canal, mot_de_passe)
    if jeton is None:
        # premier démarrage : le compte a encore le mot de passe par défaut
        jeton = connexion(canal, "admin")
        if jeton is None:
            raise SystemExit("Connexion admin impossible : ni le mot de passe généré, ni celui par défaut")
        auth = [("authorization", f"Bearer {jeton}")]
        profil = api.InternalServiceStub(canal).Profile(Empty(), metadata=auth)
        api.UserServiceStub(canal).UpdatePassword(
            api.UpdateUserPasswordRequest(user_id=profil.user.id, password=mot_de_passe), metadata=auth)
        print("Mot de passe admin par défaut remplacé", flush=True)
    else:
        print("Mot de passe admin déjà changé", flush=True)
    return [("authorization", f"Bearer {jeton}")]


def existe(appel, requete, auth):
    """Vrai si l'objet demandé existe (Get ne renvoie pas NOT_FOUND)."""
    try:
        appel(requete, metadata=auth)
        return True
    except grpc.RpcError as e:
        if e.code() == grpc.StatusCode.NOT_FOUND:
            return False
        raise


def trouver_tenant(canal, auth):
    # ChirpStack crée un tenant par défaut au premier démarrage : on l'utilise
    tenants = api.TenantServiceStub(canal).List(api.ListTenantsRequest(limit=10), metadata=auth)
    return tenants.result[0].id


def creer_profil(canal, auth, tenant_id):
    service = api.DeviceProfileServiceStub(canal)
    profils = service.List(api.ListDeviceProfilesRequest(tenant_id=tenant_id, search=NOM_PROFIL, limit=10),
                           metadata=auth)
    for p in profils.result:
        if p.name == NOM_PROFIL:
            print(f"Profil {NOM_PROFIL} déjà présent", flush=True)
            return p.id

    profil = api.DeviceProfile(
        tenant_id=tenant_id,
        name=NOM_PROFIL,
        description="Capteur simulé température / humidité / pression / batterie",
        region=common.Region.EU868,
        mac_version=common.MacVersion.LORAWAN_1_0_3,
        reg_params_revision=common.RegParamsRevision.A,
        adr_algorithm_id="default",
        supports_otaa=True,
        supports_class_b=False,
        supports_class_c=False,
        # au-delà, ChirpStack considère l'objet comme inactif
        uplink_interval=60,
        payload_codec_runtime=api.CodecRuntime.JS,
        payload_codec_script=CODEC,
    )
    reponse = service.Create(api.CreateDeviceProfileRequest(device_profile=profil), metadata=auth)
    print(f"Profil {NOM_PROFIL} créé", flush=True)
    return reponse.id


def creer_application(canal, auth, tenant_id):
    service = api.ApplicationServiceStub(canal)
    applications = service.List(api.ListApplicationsRequest(tenant_id=tenant_id, search=NOM_APPLICATION, limit=10),
                                metadata=auth)
    for a in applications.result:
        if a.name == NOM_APPLICATION:
            print(f"Application {NOM_APPLICATION} déjà présente", flush=True)
            return a.id

    application = api.Application(tenant_id=tenant_id, name=NOM_APPLICATION)
    reponse = service.Create(api.CreateApplicationRequest(application=application), metadata=auth)
    print(f"Application {NOM_APPLICATION} créée", flush=True)
    return reponse.id


def creer_passerelles(canal, auth, tenant_id):
    service = api.GatewayServiceStub(canal)
    for gateway_id, nom in PASSERELLES.items():
        if existe(service.Get, api.GetGatewayRequest(gateway_id=gateway_id), auth):
            print(f"Passerelle {nom} ({gateway_id}) déjà présente", flush=True)
            continue
        passerelle = api.Gateway(gateway_id=gateway_id, name=nom, tenant_id=tenant_id, stats_interval=30)
        service.Create(api.CreateGatewayRequest(gateway=passerelle), metadata=auth)
        print(f"Passerelle {nom} ({gateway_id}) créée", flush=True)


def lire_ou_creer_appkey(dev_eui):
    """AppKey propre au nœud : tirée au hasard une fois, puis relue dans son dossier."""
    dossier = os.path.join(DOSSIER_CLES, dev_eui)
    fichier = os.path.join(dossier, "appkey")
    os.makedirs(dossier, exist_ok=True)
    if not os.path.exists(fichier):
        with open(fichier, "w") as f:
            f.write(secrets.token_hex(16))
        os.chmod(fichier, 0o600)
    with open(fichier) as f:
        return f.read().strip()


def creer_noeuds(canal, auth, application_id, profil_id):
    service = api.DeviceServiceStub(canal)
    for dev_eui, nom in NOEUDS.items():
        if existe(service.Get, api.GetDeviceRequest(dev_eui=dev_eui), auth):
            print(f"Objet {nom} ({dev_eui}) déjà présent", flush=True)
        else:
            objet = api.Device(dev_eui=dev_eui, name=nom, application_id=application_id,
                               device_profile_id=profil_id,
                               # vérification du compteur de trames : un rejeu est rejeté
                               skip_fcnt_check=False)
            service.Create(api.CreateDeviceRequest(device=objet), metadata=auth)
            print(f"Objet {nom} ({dev_eui}) créé", flush=True)

        # en LoRaWAN 1.0.x, ChirpStack attend l'AppKey dans le champ nwk_key
        cles = api.DeviceKeys(dev_eui=dev_eui, nwk_key=lire_ou_creer_appkey(dev_eui))
        if existe(service.GetKeys, api.GetDeviceKeysRequest(dev_eui=dev_eui), auth):
            service.UpdateKeys(api.UpdateDeviceKeysRequest(device_keys=cles), metadata=auth)
        else:
            service.CreateKeys(api.CreateDeviceKeysRequest(device_keys=cles), metadata=auth)
        print(f"AppKey de {nom} enregistrée", flush=True)


def main():
    canal = grpc.insecure_channel(CHIRPSTACK)
    attendre_chirpstack(canal)
    auth = changer_mot_de_passe_admin(canal)

    tenant_id = trouver_tenant(canal, auth)
    profil_id = creer_profil(canal, auth, tenant_id)
    application_id = creer_application(canal, auth, tenant_id)
    creer_passerelles(canal, auth, tenant_id)
    creer_noeuds(canal, auth, application_id, profil_id)
    print("Provisionnement terminé", flush=True)


if __name__ == "__main__":
    main()
