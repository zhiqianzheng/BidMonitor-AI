import socket
import unittest
from collections import OrderedDict
from contextlib import nullcontext
from unittest.mock import Mock, patch
import requests
from urllib3.exceptions import MaxRetryError, NewConnectionError
from apps.workbench.bidmonitor_workbench.collectors import transport
from apps.workbench.bidmonitor_workbench.collectors.detail import fetch_page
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

    def test_repeated_connection_failures_pause_only_that_endpoint_then_recover(self):
        adapter = transport.PublicAdapter()
        request = requests.Request('GET', 'https://one.example/notice').prepare()
        other = requests.Request('GET', 'https://one.example:8443/notice').prepare()
        failure = requests.ConnectionError(MaxRetryError(None, '/', NewConnectionError(None, 'unreachable')))
        with (patch.object(transport, '_connect_failures', OrderedDict()),
              patch.object(transport, '_next_request', {}),
              patch.object(transport.time, 'monotonic', return_value=1000) as clock,
              patch.object(transport.time, 'sleep'),
              patch.object(requests.adapters.HTTPAdapter, 'send') as send):
            send.side_effect = failure
            for _ in range(3):
                with self.assertRaises(requests.ConnectionError):
                    adapter.send(request)
            with self.assertRaises(transport.SourceConnectionCooldown):
                adapter.send(request)
            self.assertEqual(send.call_count, 3)
            send.side_effect = None
            self.assertIs(adapter.send(other), send.return_value)
            clock.return_value += transport.CONNECT_COOLDOWN_SECONDS
            self.assertIs(adapter.send(request), send.return_value)
            self.assertFalse(transport._connect_failures)
            send.side_effect = requests.ConnectionError('individual request interrupted')
            for _ in range(4):
                with self.assertRaises(requests.ConnectionError):
                    adapter.send(request)
            self.assertFalse(transport._connect_failures)

    def test_invalid_http_charset_falls_back_to_document_charset(self):
        url = 'https://university.example/notice'
        for header, codec, declared in [('utf-8,gbk', 'utf-8', 'utf-8'), ('yaml.null', 'gb18030', 'gb2312')]:
            with self.subTest(header=header), patch('apps.workbench.bidmonitor_workbench.collectors.detail.public_url', return_value=url):
                text = f'<html><head><meta charset="{declared}"></head><body>设备采购𠀀</body></html>'
                response = Mock(encoding=header, status_code=200, is_redirect=False,
                                headers={'Content-Type': 'text/html; charset=' + header})
                response.iter_content.return_value = [text.encode(codec)]
                session = Mock()
                session.get.return_value = nullcontext(response)
                page, final = fetch_page(url, session=session)
                self.assertEqual(page, text)
                self.assertEqual(final, url)
