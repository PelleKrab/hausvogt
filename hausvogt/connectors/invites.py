"""Calendar invites sent from Hausvogt's own mailbox to the owner only.

The recipient comes from configuration, never from the model, so a prompt
injection cannot use this to email anyone else.
"""
from __future__ import annotations

import asyncio
import os
import smtplib
import socket
import ssl
from datetime import datetime, timezone
from email.message import EmailMessage
from email.utils import format_datetime, formataddr, make_msgid
from urllib.parse import urlsplit

SMTP_HOST = 'smtp.gmail.com'
SMTP_PORT = 465
_TIMEOUT = 30


def tunnel(proxy: tuple[str, int], host: str, port: int, timeout: float = _TIMEOUT) -> socket.socket:
    """Open an HTTP CONNECT tunnel to host:port through the local egress proxy."""
    sock = socket.create_connection(proxy, timeout)
    try:
        sock.sendall(f'CONNECT {host}:{port} HTTP/1.1\r\nHost: {host}:{port}\r\n\r\n'.encode('ascii'))
        response = b''
        while b'\r\n\r\n' not in response:
            chunk = sock.recv(1024)
            if not chunk or len(response) > 8192:
                raise OSError('Egress proxy closed the tunnel')
            response += chunk
        status = response.split(b'\r\n', 1)[0].split(b' ')
        if len(status) < 2 or status[1] != b'200':
            raise OSError(f'Egress proxy refused {host}:{port}')
        return sock
    except BaseException:
        sock.close()
        raise


class _SMTP(smtplib.SMTP_SSL):
    def __init__(self, proxy: tuple[str, int] | None, **kwargs):
        self._proxy = proxy
        super().__init__(**kwargs)

    def _get_socket(self, host, port, timeout):
        if self._proxy is None:
            return super()._get_socket(host, port, timeout)
        return self.context.wrap_socket(tunnel(self._proxy, host, port, timeout), server_hostname=host)


def _proxy_from_env() -> tuple[str, int] | None:
    value = os.environ.get('HTTPS_PROXY') or os.environ.get('https_proxy')
    if not value:
        return None
    parts = urlsplit(value)
    return parts.hostname, parts.port or 80


class InviteMailer:
    def __init__(self, user: str, password: str, owner: str):
        self.user = user
        self.password = password
        self.owner = owner

    def build(self, subject: str, text: str, ics: bytes) -> EmailMessage:
        message = EmailMessage()
        message['From'] = formataddr(('Hausvogt', self.user))
        message['To'] = self.owner
        message['Subject'] = subject
        message['Date'] = format_datetime(datetime.now(timezone.utc))
        message['Message-ID'] = make_msgid(domain=self.user.rpartition('@')[2] or None)
        message.set_content(text)
        message.add_alternative(ics.decode('utf-8'), subtype='calendar', params={'method': 'REQUEST'})
        message.add_attachment(ics, maintype='application', subtype='ics', filename='invite.ics')
        return message

    def _send(self, message: EmailMessage):
        context = ssl.create_default_context()
        with _SMTP(_proxy_from_env(), host=SMTP_HOST, port=SMTP_PORT, timeout=_TIMEOUT, context=context) as smtp:
            smtp.login(self.user, self.password)
            smtp.send_message(message, from_addr=self.user, to_addrs=[self.owner])

    async def send(self, subject: str, text: str, ics: bytes):
        await asyncio.to_thread(self._send, self.build(subject, text, ics))
