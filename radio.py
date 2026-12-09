# Communication UDP qui simule la radio LoRa (repris du dépôt Zigbee).
# Un processus garde le même port pendant toute la simulation.

import socket


TAILLE_MAX = 4096


class Radio:
    def __init__(self, port=0):
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.sock.bind(("", port))

    def envoyer(self, data, addr):
        self.sock.sendto(data, addr)

    def recevoir(self, timeout):
        self.sock.settimeout(timeout)
        try:
            return self.sock.recvfrom(TAILLE_MAX)
        except TimeoutError:
            return None

    def fermer(self):
        self.sock.close()
