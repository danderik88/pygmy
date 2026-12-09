"""Announce Pygmy on the local network over mDNS so Home Assistant can find it."""
import socket
import threading

from zeroconf import ServiceInfo, Zeroconf

SERVICE_TYPE = "_pygmy._tcp.local."


def lan_ip():
    """The address other machines on the LAN reach this one at (no packet is sent)."""
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        sock.connect(("192.0.2.1", 9))
        return sock.getsockname()[0]


class Announcer:
    def __init__(self):
        self._zc = None
        self._info = None
        self._lock = threading.Lock()

    def start(self, host, port, instance):
        """Register the service. Returns None, or why it could not be announced."""
        with self._lock:
            return self._start(host, port, instance)

    def _start(self, host, port, instance):
        if self._zc is not None:
            return None
        zc = None
        try:
            address = lan_ip() if host in ("", "0.0.0.0") else host
            info = ServiceInfo(SERVICE_TYPE, f"Pygmy {instance[:4]}.{SERVICE_TYPE}", port=port,
                               properties={"id": instance, "path": "/"},
                               addresses=[socket.inet_aton(address)])
            zc = Zeroconf()
            zc.register_service(info)
        except Exception as err:
            if zc is not None:
                try:
                    zc.close()
                except Exception:
                    pass
            return f"could not announce on the network: {err}"
        self._zc, self._info = zc, info
        return None

    def stop(self):
        with self._lock:
            zc, info, self._zc, self._info = self._zc, self._info, None, None
            self._close(zc, info)

    @staticmethod
    def _close(zc, info):
        if zc is None:
            return
        try:
            zc.unregister_service(info)
        finally:
            zc.close()
