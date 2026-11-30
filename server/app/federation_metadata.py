"""Refresh the tenant application's IdP signing keys over authenticated HTTPS."""
import asyncio
import base64
import logging
from datetime import datetime, timezone
from http.client import HTTPException
from threading import Lock
from time import monotonic
from urllib.error import HTTPError
from urllib.parse import urlsplit
from urllib.request import build_opener
from uuid import UUID
from xml.etree.ElementTree import ParseError

from cryptography import x509
from cryptography.hazmat.primitives.serialization import Encoding
from defusedxml.ElementTree import fromstring

from .graph_directory import NoRedirect

NS = {"md": "urn:oasis:names:tc:SAML:2.0:metadata", "ds": "http://www.w3.org/2000/09/xmldsig#"}
PROTOCOL = "urn:oasis:names:tc:SAML:2.0:protocol"
MAX_BYTES = 1024 * 1024
REFRESH_SECONDS = 3600
RETRY_SECONDS = 60
MAX_STALE_SECONDS = 24 * 3600
logger = logging.getLogger(__name__)


class MetadataUnavailable(Exception):
    """The SP cannot establish a currently usable signing key."""


def fetch_metadata(url):
    try:
        with build_opener(NoRedirect()).open(url, timeout=5) as response:
            document = response.read(MAX_BYTES + 1)
    except HTTPError as exc:
        exc.close()
        raise
    if len(document) > MAX_BYTES:
        raise ValueError("Federation metadata exceeds the size limit")
    return document


def read_signing_keys(document, tenant):
    root = fromstring(document, forbid_dtd=True)
    if root.tag != "{%s}EntityDescriptor" % NS["md"] or root.get("entityID") != f"https://sts.windows.net/{tenant}/":
        raise ValueError("Unexpected federation metadata issuer")
    roles = [role for role in root.findall("md:IDPSSODescriptor", NS)
             if PROTOCOL in role.get("protocolSupportEnumeration", "").split()]
    if len(roles) != 1:
        raise ValueError("Expected a SAML 2.0 identity provider descriptor")
    role = roles[0]
    deadlines = []
    for element in (root, role):
        if "validUntil" in element.attrib:
            deadline = datetime.fromisoformat(element.attrib["validUntil"].replace("Z", "+00:00"))
            if deadline.tzinfo is None:
                raise ValueError("Federation metadata expiry requires a timezone")
            deadlines.append(deadline)
    certificates = []
    for key in role.findall("md:KeyDescriptor", NS):
        if key.get("use", "signing") != "signing":
            continue
        for data in key.findall("ds:KeyInfo/ds:X509Data", NS):
            # Only the end-entity certificate identifies the signing key, not its chain.
            text = data.findtext("ds:X509Certificate", "", NS)
            if text:
                der = base64.b64decode("".join(text.split()), validate=True)
                certificates.append(x509.load_der_x509_certificate(der))
    return certificates, min(deadlines, default=None)


class FederationKeys:
    def __init__(self, url, tenant):
        app_id = urlsplit(url).query.removeprefix("appid=")
        expected_url = (f"https://login.microsoftonline.com/{tenant}/federationmetadata/2007-06/"
                        f"federationmetadata.xml?appid={UUID(app_id)}")
        if url != expected_url:
            raise ValueError("Use the tenant-specific HTTPS App Federation Metadata URL")
        self.url = url
        self.tenant = tenant
        self._lock = Lock()
        self._certificates = []
        self._valid_until = None
        self._last_success = float("-inf")
        self._next_refresh = self._next_retry = float("-inf")

    def signing_pems(self, *, refresh=False):
        """Refresh on use, including a rate-limited retry after a rejected signature."""
        with self._lock:
            now = monotonic()
            if now >= self._next_refresh or (refresh and now >= self._next_retry):
                try:
                    certificates, expiry = read_signing_keys(fetch_metadata(self.url), self.tenant)
                except (OSError, HTTPException, ValueError, ParseError) as exc:
                    logger.warning("Entra federation metadata refresh failed (%s)", type(exc).__name__)
                    self._next_refresh = now + RETRY_SECONDS
                else:
                    # Replace atomically: stop accepting a removed key after a successful fetch.
                    self._certificates, self._valid_until = certificates, expiry
                    self._last_success = now
                    self._next_refresh = now + REFRESH_SECONDS
                    if expiry is not None:
                        remaining = (expiry - datetime.now(timezone.utc)).total_seconds()
                        self._next_refresh = min(self._next_refresh, now + max(RETRY_SECONDS, remaining))
                self._next_retry = now + RETRY_SECONDS

            utc = datetime.now(timezone.utc)
            if now - self._last_success >= MAX_STALE_SECONDS or (self._valid_until and utc >= self._valid_until):
                raise MetadataUnavailable()
            pems = tuple(cert.public_bytes(Encoding.PEM).decode("ascii") for cert in self._certificates
                         if cert.not_valid_before_utc <= utc < cert.not_valid_after_utc)
            if not pems:
                self._next_refresh = min(self._next_refresh, self._next_retry)
                raise MetadataUnavailable()
            return pems

    async def maintain(self, stop):
        """Keep the in-memory keys warm even when nobody is signing in."""
        while not stop.is_set():
            try:
                await asyncio.to_thread(self.signing_pems)
            except MetadataUnavailable:
                # Requests fail closed while the next scheduled refresh is pending.
                pass
            try:
                await asyncio.wait_for(stop.wait(), timeout=RETRY_SECONDS)
            except TimeoutError:
                pass
