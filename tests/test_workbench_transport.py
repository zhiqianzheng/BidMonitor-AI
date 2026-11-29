import socket
import unittest
from unittest.mock import Mock, patch
from apps.workbench.bidmonitor_workbench.collectors.transport import public_socket, public_session

class TransportTests(unittest.TestCase):
    def test_private_or_mixed_dns_never_opens_a_socket(self):
        connection=Mock(_dns_host='evil.example',port=443)
        for values in [['127.0.0.1'],['8.8.8.8','10.0.0.1'],['169.254.169.254'],['::1']]:
            records=[(socket.AF_INET,socket.SOCK_STREAM,6,'',(ip,443)) for ip in values]
            with patch('socket.getaddrinfo',return_value=records),patch('socket.socket') as sock:
                with self.assertRaises(ValueError):public_socket(connection)
                sock.assert_not_called()

    def test_connect_uses_the_validated_address_without_dns_rebinding(self):
        connection=Mock(_dns_host='official.example',port=443,timeout=3,source_address=None,socket_options=[])
        record=(socket.AF_INET,socket.SOCK_STREAM,6,'',('8.8.8.8',443))
        with patch('socket.getaddrinfo',return_value=[record]) as dns,patch('socket.socket') as sock:
            result=public_socket(connection)
            sock.return_value.connect.assert_called_once_with(('8.8.8.8',443))
            self.assertIs(result,sock.return_value)
            dns.assert_called_once()

    def test_external_proxy_environment_not_inherited(self):
        with public_session() as session:self.assertFalse(session.trust_env)
