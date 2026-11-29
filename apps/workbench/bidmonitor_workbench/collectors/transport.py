"""Public-only sockets: DNS results are validated and used without re-resolution."""
import ipaddress
import socket
import threading
import time
from urllib.parse import urlsplit

import requests
from requests.adapters import HTTPAdapter
from urllib3.connection import HTTPConnection, HTTPSConnection
from urllib3.connectionpool import HTTPConnectionPool, HTTPSConnectionPool
from urllib3.exceptions import NewConnectionError

_host_lock=threading.Lock()
_next_request={}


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
        host=urlsplit(request.url).hostname
        with _host_lock:
            now=time.monotonic()
            delay=max(0,_next_request.get(host,0)-now)
            _next_request[host]=now+delay+1
            if len(_next_request)>10000:
                for name in list(_next_request):
                    if _next_request[name]<now-60:_next_request.pop(name,None)
        if delay:time.sleep(delay)
        return super().send(request,**kwargs)


def public_session():
    session=requests.Session();session.trust_env=False
    session.mount('http://',PublicAdapter());session.mount('https://',PublicAdapter())
    return session
