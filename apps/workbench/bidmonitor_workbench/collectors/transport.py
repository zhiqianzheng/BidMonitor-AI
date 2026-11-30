"""Public-only sockets: DNS results are validated and used without re-resolution."""
import ipaddress
import socket
import threading
import time
from collections import OrderedDict
from urllib.parse import urlsplit

import requests
from requests.adapters import HTTPAdapter
from urllib3.connection import HTTPConnection, HTTPSConnection
from urllib3.connectionpool import HTTPConnectionPool, HTTPSConnectionPool
from urllib3.exceptions import NewConnectionError

_host_lock=threading.Lock()
_next_request={}
_connect_failures = OrderedDict()
CONNECT_COOLDOWN_SECONDS = 60


class SourceConnectionCooldown(requests.ConnectionError):
    """Multiple channels could not establish a connection to this endpoint."""


def is_public_address(address):
    ip=ipaddress.ip_address(address)
    return ip.is_global and not ip.is_multicast


def public_socket(connection):
    addresses=socket.getaddrinfo(connection._dns_host,connection.port,type=socket.SOCK_STREAM)
    if not addresses or any(not is_public_address(item[4][0]) for item in addresses):
        raise ValueError('不能连接本机、内网或非公开地址')
    last=None
    for family,kind,protocol,_,address in addresses:
        sock=socket.socket(family,kind,protocol)
        try:
            for option in connection.socket_options or []:sock.setsockopt(*option)
            sock.settimeout(connection.timeout if isinstance(connection.timeout,(float,int)) else None)
            if connection.source_address:sock.bind(connection.source_address)
            sock.connect(address)
            return sock
        except OSError as error:
            last=error;sock.close()
    raise NewConnectionError(connection,'公开来源连接失败') from last


class PublicHTTPConnection(HTTPConnection):
    def _new_conn(self):return public_socket(self)

class PublicHTTPSConnection(HTTPSConnection):
    def _new_conn(self):return public_socket(self)

class PublicHTTPPool(HTTPConnectionPool):
    ConnectionCls=PublicHTTPConnection

class PublicHTTPSPool(HTTPSConnectionPool):
    ConnectionCls=PublicHTTPSConnection

class PublicAdapter(HTTPAdapter):
    def init_poolmanager(self,*args,**kwargs):
        super().init_poolmanager(*args,**kwargs)
        self.poolmanager.pool_classes_by_scheme={'http':PublicHTTPPool,'https':PublicHTTPSPool}

    def send(self,request,**kwargs):
        parsed = urlsplit(request.url)
        host = parsed.hostname
        endpoint = (host, parsed.port or (443 if parsed.scheme == 'https' else 80))
        with _host_lock:
            now=time.monotonic()
            count, last_failure = _connect_failures.get(endpoint, (0, 0))
            if count >= 3 and now - last_failure < CONNECT_COOLDOWN_SECONDS:
                raise SourceConnectionCooldown('同一来源服务器连续连接失败，暂缓连接')
            delay=max(0,_next_request.get(host,0)-now)
            _next_request[host]=now+delay+1
            if len(_next_request)>10000:
                for name in list(_next_request):
                    if _next_request[name]<now-60:_next_request.pop(name,None)
        if delay:time.sleep(delay)
        try:
            response = super().send(request, **kwargs)
        except requests.ConnectionError as error:
            # urllib3 attaches the actual connection failure to MaxRetryError.reason.
            # A missing page, slow response or TLS error is not a host-wide outage.
            reason = getattr(error.args[0], 'reason', None) if error.args else None
            if isinstance(reason, NewConnectionError) or isinstance(error, requests.ConnectTimeout):
                with _host_lock:
                    now = time.monotonic()
                    count, previous = _connect_failures.pop(endpoint, (0, 0))
                    _connect_failures[endpoint] = (count + 1 if now - previous < 300 else 1, now)
                    if len(_connect_failures) > 2048:
                        _connect_failures.popitem(last=False)
            raise
        with _host_lock:
            _connect_failures.pop(endpoint, None)
        return response


def public_session():
    session=requests.Session();session.trust_env=False
    session.mount('http://',PublicAdapter());session.mount('https://',PublicAdapter())
    return session
