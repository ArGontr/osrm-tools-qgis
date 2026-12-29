# -*- coding: utf-8 -*-
"""Apertura HTTP/HTTPS con validación también en redirecciones."""
import urllib.error
import urllib.parse
import urllib.request


class _HttpOnlyRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):  # noqa: N802
        parsed = urllib.parse.urlparse(newurl)
        if parsed.scheme not in ('http', 'https') or not parsed.netloc:
            raise urllib.error.HTTPError(
                req.full_url, code, 'Redirección a un esquema no permitido', headers, fp)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def open_http(request, timeout):
    """Abre únicamente URL HTTP/HTTPS, sin usar el atajo auditado urlopen."""
    if isinstance(request, str):
        request = urllib.request.Request(request)
    if request.type not in ('http', 'https') or not request.host:
        raise ValueError('URL HTTP/HTTPS inválida')
    opener = urllib.request.build_opener(_HttpOnlyRedirectHandler())
    return opener.open(request, timeout=timeout)
