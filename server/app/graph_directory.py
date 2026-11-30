"""Resolve a mailbox to one Entra directory object using app-only Microsoft Graph."""

import base64
import json
import re
import tomllib
from datetime import datetime, timezone
from urllib.error import HTTPError, URLError
from http.client import HTTPException
from urllib.parse import urlencode
from urllib.request import HTTPRedirectHandler, Request, build_opener
from uuid import UUID, uuid4

import jwt
from cryptography import x509
from cryptography.exceptions import UnsupportedAlgorithm
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa


class DirectoryError(Exception):
    def __init__(self, message, status=503):
        super().__init__(message)
        self.status = status


class NoRedirect(HTTPRedirectHandler):
    # Credentials are intended only for the original Microsoft endpoint.
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def request_json(request):
    try:
        with build_opener(NoRedirect()).open(request, timeout=8) as response:
            body = json.load(response)
    except HTTPError as exc:
        exc.close()
        raise DirectoryError(f"Microsoft directory request failed (HTTP {exc.code}).") from None
    except (OSError, URLError, ValueError, HTTPException):
        raise DirectoryError("Microsoft directory service is unavailable.") from None
    if not isinstance(body, dict):
        raise DirectoryError("Unexpected Microsoft directory response.")
    return body


class GraphDirectory:
    def __init__(self, tenant, client_id, secret=None, *, certificate=None, private_key=None):
        self.tenant = str(UUID(tenant))
        self.client_id = str(UUID(client_id))
        self._secret = secret
        self._certificate = certificate
        self._private_key = private_key

    @classmethod
    def from_file(cls, path):
        with path.open("rb") as source:
            config = tomllib.load(source)
        fields = ("tenant_id", "client_id")
        if any(not isinstance(config.get(key), str) or not config[key].strip() for key in fields):
            raise ValueError("Graph credential requires tenant_id and client_id")
        if "client_secret" in config:
            secret = config["client_secret"]
            if "certificate_pem" in config or "private_key_pem" in config or not isinstance(secret, str) or not secret.strip():
                raise ValueError("Configure exactly one Graph authentication method")
            return cls(config["tenant_id"], config["client_id"], secret)
        if any(not isinstance(config.get(key), str) for key in ("certificate_pem", "private_key_pem")):
            raise ValueError("Graph certificate authentication requires certificate_pem and private_key_pem")
        try:
            cert = x509.load_pem_x509_certificate(config["certificate_pem"].encode("ascii"))
            key = serialization.load_pem_private_key(config["private_key_pem"].encode("ascii"), password=None)
        except (ValueError, TypeError, UnsupportedAlgorithm):
            raise ValueError("Invalid Graph certificate or private key") from None
        if not isinstance(key, rsa.RSAPrivateKey) or key.key_size < 2048 or key.public_key() != cert.public_key():
            raise ValueError("Graph requires a matching RSA certificate and key of at least 2048 bits")
        return cls(config["tenant_id"], config["client_id"], certificate=cert, private_key=key)

    def _token_fields(self, token_url):
        fields = {"client_id": self.client_id, "grant_type": "client_credentials",
                  "scope": "https://graph.microsoft.com/.default"}
        if self._certificate is None:
            fields["client_secret"] = self._secret
            return fields
        now = datetime.now(timezone.utc)
        cert = self._certificate
        if not cert.not_valid_before_utc <= now < cert.not_valid_after_utc:
            raise DirectoryError("O certificado de autenticação no Graph está fora do prazo de validade.")
        issued = int(now.timestamp())
        thumbprint = base64.urlsafe_b64encode(cert.fingerprint(hashes.SHA256())).rstrip(b"=").decode("ascii")
        claims = {"aud": token_url, "iss": self.client_id, "sub": self.client_id, "jti": str(uuid4()),
                  "iat": issued, "nbf": issued, "exp": min(issued + 300, int(cert.not_valid_after_utc.timestamp()))}
        fields["client_assertion_type"] = "urn:ietf:params:oauth:client-assertion-type:jwt-bearer"
        fields["client_assertion"] = jwt.encode(claims, self._private_key, algorithm="PS256", headers={"x5t#S256": thumbprint})
        return fields

    def resolve(self, email):
        return self.lookup(email)[0]

    def lookup(self, email):
        """Return an immutable ID and a suggested local name from one exact directory match."""
        if not isinstance(email, str):
            raise DirectoryError("Provide one email address.", 400)
        email = email.strip()
        if len(email) > 254 or not re.fullmatch(r"[^@\s\x00-\x1f\x7f]+@[^@\s\x00-\x1f\x7f]+", email):
            raise DirectoryError("Provide one email address.", 400)
        token_url = f"https://login.microsoftonline.com/{self.tenant}/oauth2/v2.0/token"
        fields = self._token_fields(token_url)
        token = request_json(Request(token_url, data=urlencode(fields).encode("ascii"))).get("access_token")
        if not isinstance(token, str) or not token or not token.isascii() or not token.isprintable():
            raise DirectoryError("Microsoft did not return a usable access token.")

        literal = email.replace("'", "''")
        query = urlencode({"$filter": f"mail eq '{literal}' or userPrincipalName eq '{literal}'",
                           "$select": "id,displayName,mail,userPrincipalName", "$top": 2})
        users = request_json(Request("https://graph.microsoft.com/v1.0/users?" + query,
                                     headers={"Authorization": f"Bearer {token}"}))
        matches = users.get("value")
        if not isinstance(matches, list):
            raise DirectoryError("Unexpected Microsoft Graph user response.")
        if len(matches) > 1 or users.get("@odata.nextLink"):
            raise DirectoryError("Several directory entries may match this email. Resolve it in Entra.", 409)
        if not matches:
            raise DirectoryError("No directory account matches this email in the configured tenant.", 404)
        user = matches[0]
        if not isinstance(user, dict) or not isinstance(user.get("id"), str):
            raise DirectoryError("Microsoft Graph returned an incomplete identity.")
        names = [user.get("mail"), user.get("userPrincipalName")]
        if not any(isinstance(name, str) and email.lower() == name.lower() for name in names):
            raise DirectoryError("Microsoft Graph did not return an exact email or sign-in name match.")
        try:
            oid = UUID(user["id"])
            name = user.get("displayName")
            return oid, name.strip() if isinstance(name, str) and name.strip() else email
        except ValueError:
            raise DirectoryError("Microsoft Graph returned an invalid user Object ID.") from None
