"""Exercise federation rollover and Graph client assertions with disposable credentials."""
import base64
import subprocess
import tomllib
from datetime import datetime, timedelta, timezone
from pathlib import Path
from threading import Event
from urllib.parse import parse_qs, urlsplit
from uuid import UUID, uuid4

import jwt
import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes
from fastapi.testclient import TestClient
from lxml import etree

from app import account_identity, federation_metadata as metadata, graph_directory
from app.compatibility import VERSION
from app.main import create_app
from app.saml_identity import ACS, METADATA
from test_entra import ACCOUNT, ORIGIN, TECHNICIAN_ID, TENANT, signed_form, start

GRAPH_CLIENT = str(uuid4())
METADATA_URL = f"https://login.microsoftonline.com/{TENANT}/federationmetadata/2007-06/federationmetadata.xml?appid={uuid4()}"
GENERATOR = Path(__file__).resolve().parents[2] / "deploy/create-graph-certificate.sh"


@pytest.fixture(scope="module")
def credentials(tmp_path_factory):
    root = tmp_path_factory.mktemp("entra-certs")
    configs = []
    for name in ("first", "next"):
        directory = root / name
        args = ["bash", str(GENERATOR), str(directory), TENANT, GRAPH_CLIENT]
        subprocess.run(args, check=True, capture_output=True)
        path = directory / "graph.toml"
        before = path.read_bytes()
        assert subprocess.run(args, capture_output=True).returncode != 0
        assert path.read_bytes() == before and not path.stat().st_mode & 0o077
        config = tomllib.loads(before.decode("utf-8"))
        assert (directory / "graph-public.pem").read_text() == config["certificate_pem"]
        configs.append((path, config))
    return configs


def document(certs, *, tenant=TENANT, use="signing", valid_until=None):
    md, ds = ("{" + metadata.NS[key] + "}" for key in ("md", "ds"))
    root = etree.Element(md + "EntityDescriptor", entityID=f"https://sts.windows.net/{tenant}/")
    if valid_until:
        root.set("validUntil", valid_until.isoformat())
    role = etree.SubElement(root, md + "IDPSSODescriptor", protocolSupportEnumeration=metadata.PROTOCOL)
    for cert in certs:
        key = etree.SubElement(role, md + "KeyDescriptor", use=use)
        data = etree.SubElement(etree.SubElement(key, ds + "KeyInfo"), ds + "X509Data")
        etree.SubElement(data, ds + "X509Certificate").text = "".join(cert.splitlines()[1:-1])
    return etree.tostring(root)


def test_signed_callbacks_during_federation_rollover(tmp_path, monkeypatch, credentials):
    keys = [(c["private_key_pem"], c["certificate_pem"]) for _, c in credentials]
    clock = [0]
    published = [keys[0][1]]
    monkeypatch.setattr(metadata, "fetch_metadata", lambda url: document(published))
    monkeypatch.setattr(metadata, "monotonic", lambda: clock[0])
    for key, value in {"LEM_AUTH_MODE": "entra", "ENTRA_TENANT_ID": TENANT,
                       "LEM_PUBLIC_ORIGIN": ORIGIN, "ENTRA_FEDERATION_METADATA_URL": METADATA_URL}.items():
        monkeypatch.setenv(key, value)
    monkeypatch.delenv("ENTRA_SIGNING_CERT", raising=False)
    app = create_app("sqlite:///" + str(tmp_path / "lem.db"))
    with app.state.factory.begin() as db:
        admin_id = account_identity.create_account(db, "admin@example.org", ACCOUNT, "admin", TECHNICIAN_ID).id
    with TestClient(app, base_url=ORIGIN, headers={"X-Lem-Client-Version": VERSION}, follow_redirects=False) as client:
        assert client.get(METADATA).status_code == 200

        def login(pair, attempt):
            request_id, verifier = attempt
            response = client.post(ACS, data=signed_form(pair, ORIGIN, request_id))
            assert response.status_code == 303
            code = parse_qs(urlsplit(response.headers["location"]).query)["code"][0]
            exchange = client.post("/api/entra/exchange", json={"code": code, "verifier": verifier})
            assert exchange.status_code == 200
            session = exchange.json()
            assert session["user"]["id"] == admin_id and session["user"]["role"] == "admin"
            assert client.get("/api/users", headers={"Authorization": "Bearer " + session["token"]}).status_code == 200

        login(keys[0], start(client))
        pending = start(client)
        published.append(keys[1][1])
        clock[0] += metadata.RETRY_SECONDS
        login(keys[1], pending)  # Rotation during this login.
        login(keys[0], start(client))
        published.pop(0)
        clock[0] += metadata.REFRESH_SECONDS
        rid, _ = start(client)
        assert client.post(ACS, data=signed_form(keys[0], ORIGIN, rid)).status_code == 401
        login(keys[1], start(client))


def test_metadata_cache_and_outage(monkeypatch, credentials):
    keys = metadata.FederationKeys(METADATA_URL, TENANT)
    cert = credentials[0][1]["certificate_pem"]
    calls = []
    payload = [None]
    clock = [0]
    monkeypatch.setattr(metadata, "monotonic", lambda: clock[0])

    def fetch(url):
        assert url == METADATA_URL
        calls.append(url)
        if payload[0] is None:
            raise OSError()
        return payload[0]

    monkeypatch.setattr(metadata, "fetch_metadata", fetch)
    with pytest.raises(metadata.MetadataUnavailable):
        keys.signing_pems()
    payload[0] = document([cert])
    clock[0] += metadata.RETRY_SECONDS
    assert keys.signing_pems() == (cert,)
    payload[0] = None
    clock[0] += metadata.REFRESH_SECONDS
    assert keys.signing_pems() == keys.signing_pems(refresh=True) == (cert,)
    assert len(calls) == 3
    clock[0] += metadata.MAX_STALE_SECONDS
    with pytest.raises(metadata.MetadataUnavailable):
        keys.signing_pems()
    for invalid in (document([cert], tenant=uuid4()), document([cert], use="encryption"),
                    document([cert], valid_until=datetime.now(timezone.utc) - timedelta(seconds=1))):
        clock[0] += metadata.REFRESH_SECONDS
        payload[0] = invalid
        with pytest.raises(metadata.MetadataUnavailable):
            keys.signing_pems()


def test_idle_server_recovers_metadata_before_next_login(tmp_path, monkeypatch, credentials):
    available = Event()
    recovered = Event()
    pem = credentials[0][1]["certificate_pem"]

    def fetch(url):
        if not available.is_set():
            raise OSError()
        recovered.set()
        return document([pem])

    monkeypatch.setattr(metadata, "RETRY_SECONDS", 0.05)
    monkeypatch.setattr(metadata, "fetch_metadata", fetch)
    monkeypatch.setenv("LEM_AUTH_MODE", "entra")
    monkeypatch.setenv("LEM_PUBLIC_ORIGIN", ORIGIN)
    monkeypatch.setenv("ENTRA_TENANT_ID", TENANT)
    monkeypatch.setenv("ENTRA_FEDERATION_METADATA_URL", METADATA_URL)
    # With metadata configured, even a previously mounted static key cannot grant access.
    monkeypatch.setenv("ENTRA_SIGNING_CERT", str(tmp_path / "unused.pem"))
    app = create_app("sqlite:///" + str(tmp_path / "lem.db"))
    with TestClient(app, base_url=ORIGIN, follow_redirects=False) as client:
        assert client.get(METADATA).status_code == 200
        assert client.get("/auth/saml/login").status_code == 503
        available.set()
        assert recovered.wait(timeout=4)
        assert client.get("/auth/saml/login").status_code == 303


@pytest.mark.parametrize("url", (
    METADATA_URL.replace("https://", "http://"),
    METADATA_URL.replace(TENANT, str(uuid4())),
    METADATA_URL.replace("login.microsoftonline.com", "example.test"),
    METADATA_URL.split("?")[0],
))
def test_only_configured_tenant_application_url_is_allowed(url):
    with pytest.raises(ValueError):
        metadata.FederationKeys(url, TENANT)


def test_graph_posts_a_fresh_signed_assertion(credentials, monkeypatch):
    path, config = credentials[0]
    directory = graph_directory.GraphDirectory.from_file(path)
    cert = x509.load_pem_x509_certificate(config["certificate_pem"].encode())
    thumbprint = base64.urlsafe_b64encode(cert.fingerprint(hashes.SHA256())).rstrip(b"=").decode()
    object_id, email = uuid4(), "técnico@example.org"
    token_url = f"https://login.microsoftonline.com/{TENANT}/oauth2/v2.0/token"
    seen = set()

    def transport(request):
        if request.full_url == token_url:
            fields = parse_qs(request.data.decode())
            assert "client_secret" not in fields and fields["scope"] == ["https://graph.microsoft.com/.default"]
            assert fields["client_assertion_type"] == ["urn:ietf:params:oauth:client-assertion-type:jwt-bearer"]
            assertion, = fields["client_assertion"]
            assert jwt.get_unverified_header(assertion)["x5t#S256"] == thumbprint
            claims = jwt.decode(assertion, cert.public_key(), algorithms=["PS256"], audience=token_url)
            assert claims["iss"] == claims["sub"] == fields["client_id"][0] == GRAPH_CLIENT
            assert 0 < claims["exp"] - claims["nbf"] <= 300
            seen.add(UUID(claims["jti"]))
            return {"access_token": "fixture"}
        assert request.get_header("Authorization") == "Bearer fixture"
        return {"value": [{"id": str(object_id), "mail": email, "displayName": ACCOUNT}]}

    monkeypatch.setattr(graph_directory, "request_json", transport)
    assert directory.lookup(email) == directory.lookup(email) == (object_id, ACCOUNT)
    assert len(seen) == 2


def test_graph_rejects_mixed_and_mismatched_credentials(tmp_path, credentials):
    path, first = credentials[0]
    bad = tmp_path / "bad.toml"
    bad.write_text(path.read_text() + '\nclient_secret = "fixture"\n', encoding="utf-8")
    with pytest.raises(ValueError):
        graph_directory.GraphDirectory.from_file(bad)
    bad.write_text(path.read_text().replace(first["private_key_pem"], credentials[1][1]["private_key_pem"]), encoding="utf-8")
    with pytest.raises(ValueError):
        graph_directory.GraphDirectory.from_file(bad)


def test_graph_certificate_expiry_does_not_send_a_token_request(credentials, monkeypatch):
    path, config = credentials[0]
    cert = x509.load_pem_x509_certificate(config["certificate_pem"].encode())
    directory = graph_directory.GraphDirectory.from_file(path)

    class AtExpiry(datetime):
        @classmethod
        def now(cls, tz=None):
            return cert.not_valid_after_utc

    monkeypatch.setattr(graph_directory, "datetime", AtExpiry)
    monkeypatch.setattr(graph_directory, "request_json", lambda req: pytest.fail("Expired credential sent"))
    with pytest.raises(graph_directory.DirectoryError, match="validade"):
        directory.lookup("admin@example.org")
