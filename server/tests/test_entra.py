"""Signed pilot login, operator migration and legacy rollback against the same database."""
import base64
import hashlib
import subprocess
import zlib
from datetime import datetime, timedelta, timezone
from urllib.parse import parse_qs, urlsplit
from uuid import UUID, uuid4

import pytest
from fastapi.testclient import TestClient
from lxml import etree
from onelogin.saml2.utils import OneLogin_Saml2_Utils
from sqlalchemy import select

from app import account_identity, admin_cli
from app.compatibility import VERSION
from app.main import TEMPLATE, create_app
from test_postgres_branding import postgres_setup
from test_workflow import add_signature, answers, upload
from app.models import AuthInstallation, ClientPublication, Contract, EntraIdentity, User
from app.saml_identity import ACS, METADATA, OBJECT_CLAIM, SAML, TENANT_CLAIM

TENANT = "12345678-1234-4567-8901-123456789012"
ACCOUNT = "Técnico Ângela – ação / English"
TECHNICIAN_ID = "abcd0000-0000-4000-8000-000000000003"
ROLE_CLAIM = "http://schemas.microsoft.com/ws/2008/06/identity/claims/role"
ORIGIN = "https://app-dev.loadingelectricmobility.com:4443"


def signed_form(keys, origin, request_id, *, audience=None, tenant=TENANT,
                valid_seconds=300, signed=True, recipient=None, issuer_tenant=TENANT,
                account=ACCOUNT, roles=(), object_id=TECHNICIAN_ID):
    now = datetime.now(timezone.utc)
    stamp = "%Y-%m-%dT%H:%M:%SZ"
    instant = now.strftime(stamp)
    before = (now - timedelta(minutes=10)).strftime(stamp)
    after = (now + timedelta(seconds=valid_seconds)).strftime(stamp)
    issuer = f"https://sts.windows.net/{issuer_tenant}/"
    acs = origin + ACS
    assertion = f"""
    <saml:Assertion xmlns:saml="{SAML.NS_SAML}" ID="_{uuid4()}" Version="2.0" IssueInstant="{instant}">
      <saml:Issuer>{issuer}</saml:Issuer>
      <saml:Subject>
        <saml:NameID/>
        <saml:SubjectConfirmation Method="{SAML.CM_BEARER}">
          <saml:SubjectConfirmationData Recipient="{recipient or acs}" InResponseTo="{request_id}" NotOnOrAfter="{after}"/>
        </saml:SubjectConfirmation>
      </saml:Subject>
      <saml:Conditions NotBefore="{before}" NotOnOrAfter="{after}">
        <saml:AudienceRestriction><saml:Audience>{audience or origin + METADATA}</saml:Audience></saml:AudienceRestriction>
      </saml:Conditions>
      <saml:AuthnStatement AuthnInstant="{instant}"><saml:AuthnContext>
        <saml:AuthnContextClassRef>urn:oasis:names:tc:SAML:2.0:ac:classes:Password</saml:AuthnContextClassRef>
      </saml:AuthnContext></saml:AuthnStatement>
      <saml:AttributeStatement>
        <saml:Attribute Name="{TENANT_CLAIM}"><saml:AttributeValue>{tenant}</saml:AttributeValue></saml:Attribute>
        <saml:Attribute Name="{OBJECT_CLAIM}"><saml:AttributeValue/></saml:Attribute>
      </saml:AttributeStatement>
    </saml:Assertion>"""
    envelope = f"""
    <samlp:Response xmlns:samlp="{SAML.NS_SAMLP}" xmlns:saml="{SAML.NS_SAML}"
        ID="_{uuid4()}" Version="2.0" IssueInstant="{instant}" Destination="{acs}" InResponseTo="{request_id}">
      <saml:Issuer>{issuer}</saml:Issuer>
      <samlp:Status><samlp:StatusCode Value="{SAML.STATUS_SUCCESS}"/></samlp:Status>
    </samlp:Response>"""
    root = etree.fromstring(envelope.encode())
    identity = etree.fromstring(assertion.encode())
    identity.find("saml:Subject/saml:NameID", SAML.NSMAP).text = account
    attributes = identity.find("saml:AttributeStatement", SAML.NSMAP)
    attributes.find(f"saml:Attribute[@Name='{OBJECT_CLAIM}']/saml:AttributeValue",
                    SAML.NSMAP).text = object_id
    if roles:
        role_claim = etree.SubElement(attributes, f"{{{SAML.NS_SAML}}}Attribute", Name=ROLE_CLAIM)
        for role in roles:
            etree.SubElement(role_claim, f"{{{SAML.NS_SAML}}}AttributeValue").text = role
    payload = etree.tostring(identity)
    if signed:
        payload = OneLogin_Saml2_Utils.add_sign(payload, *keys)
    root.append(etree.fromstring(payload))
    message = etree.tostring(root)
    if signed:
        message = OneLogin_Saml2_Utils.add_sign(message, *keys)
    return {"SAMLResponse": base64.b64encode(message).decode("ascii")}



@pytest.fixture(params=("sqlite", "postgres"))
def pilot(tmp_path, monkeypatch, request):
    cert, key = tmp_path / "idp.pem", tmp_path / "idp.key"
    subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-subj",
                    "/CN=LEM-test", "-days", "1", "-keyout", str(key), "-out", str(cert)],
                   check=True, capture_output=True)
    monkeypatch.setenv("ADMIN_PASSWORD", "StrongPassword123!")
    monkeypatch.setenv("LEM_AUTH_MODE", "legacy")
    db_url = "sqlite:///" + str(tmp_path / "lem.db")
    if request.param == "postgres":
        _, _, _, existing = request.getfixturevalue("postgres_setup")
        db_url = existing.state.factory.kw["bind"].url.render_as_string(hide_password=False)
    legacy = create_app(db_url)
    old = TestClient(legacy, headers={"X-Lem-Client-Version": VERSION})
    old_login = old.post("/api/login", json={"email": "admin@lem.pt", "password": "StrongPassword123!"}).json()
    admin = {"Authorization": "Bearer " + old_login["token"]}
    cid = old.post("/api/contracts", headers=admin,
                   json={"company": "Ângela & Ação / English", "year": 2026, "semester": 1, "kind": "TRE"}).json()["id"]
    assert upload(old, admin, cid, True).status_code == 200
    charger = old.get(f"/api/contracts/{cid}/chargers", headers=admin).json()[0]["id"]
    rid = str(uuid4())
    body = {"charger_id": charger, "base_revision": 0, "checklist_version": TEMPLATE["version"],
            "status": "draft", "payload": {"answers": answers(), "started": "2026-07-14T23:05:00Z"}}
    assert old.put(f"/api/reports/{rid}", headers=admin, json=body).status_code == 200
    add_signature(old, admin, rid, body["payload"])
    body["payload"]["signatures"]["FIN.02"]["signed_at"] = "2026-07-14T23:29:00Z"
    body["payload"]["finished"] = "2026-07-14T23:30:00Z"
    body.update(base_revision=1, status="closed")
    assert old.put(f"/api/reports/{rid}", headers=admin, json=body).status_code == 200
    old_login.update(contract=cid, report=rid)
    # Reproduce the pre-pilot schema in this isolated fixture, with active legacy
    # sessions and signed, closed work. Production migrations only add tables.
    with legacy.state.factory.kw["bind"].begin() as conn:
        for model in (AuthInstallation, EntraIdentity, ClientPublication):
            model.__table__.drop(conn)

    monkeypatch.setenv("LEM_AUTH_MODE", "entra")
    monkeypatch.setenv("LEM_PUBLIC_ORIGIN", ORIGIN)
    monkeypatch.setenv("ENTRA_TENANT_ID", TENANT)
    monkeypatch.setenv("ENTRA_SIGNING_CERT", str(cert))
    app = create_app(db_url)
    c = TestClient(app, base_url=ORIGIN, headers={"X-Lem-Client-Version": VERSION}, follow_redirects=False)
    objects = {"admin@lem.pt": UUID(TECHNICIAN_ID), "guest@example.org": uuid4(), "tech@example.org": uuid4()}

    class Directory:
        def lookup(self, email):
            return objects[email], ACCOUNT

        def resolve(self, email):
            return self.lookup(email)[0]

    monkeypatch.setattr(account_identity, "directory", Directory)
    def cli(*args):
        return admin_cli.execute(app.state.factory, admin_cli.parser().parse_args(args))
    return c, app, (key.read_text(), cert.read_text()), cli, old_login, db_url, objects


def start(c, native=True, selected_email=None, android_return=False):
    verifier = "a" * 43
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip("=")
    params = dict(challenge=challenge, port=49231, state=str(uuid4())) if native else {}
    if android_return:
        params["android_return"] = "true"
    if selected_email is not None:
        choice = c.post("/api/entra/account-selection", json={"email": selected_email})
        assert choice.status_code == 200 and choice.headers["cache-control"] == "no-store"
        params["selection"] = choice.json()["selection"]
    location = c.get("/auth/saml/login", params=params).headers["location"]
    query = parse_qs(urlsplit(location).query)
    xml = etree.fromstring(zlib.decompress(base64.b64decode(query["SAMLRequest"][0]), -15))
    assert xml.get("AssertionConsumerServiceURL") == ORIGIN + ACS
    if selected_email is None:
        assert xml.get("ForceAuthn") is None and "login_hint" not in query
    else:
        assert xml.get("ForceAuthn") == "true" and query["login_hint"] == [selected_email.strip()]
        assert c.get("/auth/saml/login", params=params).status_code == 401
    return xml.get("ID"), verifier


@pytest.mark.parametrize("android_return", [False, True])
def test_choose_another_account(pilot, android_return):
    c, _, keys, cli, old, _, objects = pilot
    admin_email, tech_email = "admin@lem.pt", "tech@example.org"
    cli("entra", "bind", old["user"]["id"], "--email", admin_email, "--role", "admin",
        "--object-id", str(objects[admin_email]))
    cli("entra", "create", "--role", "tech", "--email", tech_email, "--name", "Técnico de QA")
    for selected, actual, expected_role in [(None, tech_email, "tech"),
                                             (tech_email, tech_email, "tech"),
                                             (admin_email.upper(), admin_email, "admin"),
                                             (admin_email, tech_email, None)]:
        request_id, verifier = start(c, selected_email=selected, android_return=android_return)
        response = c.post(ACS, data=signed_form(keys, ORIGIN, request_id, object_id=str(objects[actual])))
        if expected_role is None:
            assert response.status_code == 403 and "location" not in response.headers
        else:
            if android_return:
                assert response.status_code == 200 and response.headers["cache-control"] == "no-store"
                link, = etree.HTML(response.content).xpath("//a/@href")
                redirect = urlsplit(link)
                assert (redirect.scheme, redirect.netloc, redirect.path) == ("com.loadingelectricmobility.lem", "signin", "/return")
            else:
                assert response.status_code == 303
                redirect = urlsplit(response.headers["location"])
                assert redirect.netloc == "127.0.0.1:49231"
            params = parse_qs(redirect.query)
            assert UUID(params["state"][0]).version == 4
            code = params["code"][0]
            user = c.post("/api/entra/exchange", json={"code": code, "verifier": verifier}).json()["user"]
            assert (user["email"], user["role"]) == (actual, expected_role)
    assert c.post("/api/entra/account-selection", json={"email": "invalid"}).status_code == 422


def test_existing_db_round_trip(pilot, monkeypatch):
    c, app, keys, cli, old, db_url, objects = pilot
    uid = old["user"]["id"]
    with app.state.factory() as db:
        before = db.get(User, uid).password
    assert c.get(METADATA).status_code == 200
    assert c.get("/api/contracts", headers={"Authorization": "Bearer " + old["token"]}).status_code == 401
    assert c.post("/api/login", json={}).status_code == 403
    assert c.post("/api/login", headers={"X-Lem-Client-Version": "0.12.0"}, json={}).status_code == 426
    for method, path in [("PUT", "/api/account/password"),
                         ("PUT", f"/api/users/{uid}/password"), ("POST", "/api/users")]:
        assert c.request(method, path, json={}).status_code in (404, 405)
    assert c.get("/api/client-compatibility", headers={"X-Lem-Client-Version": "0.12.0"}).json()["compatible"] is False
    assert cli("entra", "plan")[0]["status"] == "aguarda aprovação"
    args = ("entra", "bind", uid, "--email", "admin@lem.pt", "--role", "admin", "--object-id", TECHNICIAN_ID)
    assert cli(*args) == cli(*args)
    assert cli("entra", "plan")[0]["status"] == "associada"
    def code(**kwargs):
        rid, verifier = start(c)
        response = c.post(ACS, data=signed_form(keys, ORIGIN, rid, **kwargs))
        assert response.status_code == 303, response.text
        redirect = urlsplit(response.headers["location"])
        assert redirect.netloc == "127.0.0.1:49231"
        return parse_qs(redirect.query)["code"][0], verifier
    bad, _ = code()
    assert c.post("/api/entra/exchange", json={"code": bad, "verifier": "b"*43}).status_code == 401
    value, verifier = code()
    exchange = {"code": value, "verifier": verifier}
    login = c.post("/api/entra/exchange", json=exchange).json()
    assert login["user"] == old["user"]
    assert c.post("/api/entra/exchange", json=exchange).status_code == 401
    admin = {"Authorization": "Bearer " + login["token"]}
    body = {"email": "tech@example.org"}
    assert c.post("/api/entra/technicians", json={**body, "role": "admin"}, headers=admin).status_code == 422
    user_id = c.post("/api/entra/technicians", json=body, headers=admin).json()["id"]
    assert c.post("/api/entra/technicians", json=body, headers=admin).status_code == 409
    with app.state.factory() as db:
        assert db.get(User, user_id).name == ACCOUNT
        assert db.get(EntraIdentity, user_id).object_id == str(objects[body["email"]])
        assert db.get(User, uid).password == before
    monkeypatch.delenv("LEM_AUTH_MODE")
    with pytest.raises(ValueError, match="explicitamente"):
        create_app(db_url)
    monkeypatch.setenv("LEM_AUTH_MODE", "legacy")
    legacy = TestClient(create_app(db_url), headers={"X-Lem-Client-Version": VERSION})
    assert legacy.get("/api/contracts", headers=admin).status_code == 401
    assert legacy.get("/api/contracts", headers={"Authorization": "Bearer " + old["token"]}).status_code == 401
    assert legacy.post("/api/login", json={"email": "admin@lem.pt", "password": "StrongPassword123!"}).json()["user"] == old["user"]


def test_signature_scope_and_client_boundaries(pilot):
    c, app, keys, cli, old, db_url, objects = pilot
    guest = cli("entra", "create", "--email", "guest@example.org", "--name", ACCOUNT, "--role", "client")
    for options, status in [({"signed": False}, 401), ({"audience": "https://app.loadingelectricmobility.com:4443/auth/saml/metadata"}, 401),
                            ({"recipient": "https://app.loadingelectricmobility.com:4443/auth/saml/acs"}, 401),
                            ({"object_id": str(uuid4()), "account": "admin@lem.pt"}, 403)]:
        rid, _ = start(c)
        assert c.post(ACS, data=signed_form(keys, ORIGIN, rid, **options)).status_code == status
    rid, _ = start(c, native=False)
    form = signed_form(keys, ORIGIN, rid, object_id=str(objects["guest@example.org"]))
    assert c.post(ACS, data=form).headers["location"] == "/client"
    assert c.post(ACS, data=form).status_code == 401
    assert c.get("/api/contracts", headers={"Authorization": "Bearer " + c.cookies.get("__Host-lem-client-4443")}).status_code == 401
    allowed, forbidden = old["contract"], str(uuid4())
    with app.state.factory.begin() as db:
        db.add(Contract(id=forbidden, company="Privado", name="Privado", year=2026, semester=1, kind="TRE"))
    cli("entra", "grant-contract", guest["user"], allowed)
    html = c.get("/client")
    assert html.status_code == 200 and "Ângela &amp; Ação / English" in html.text and "Privado" not in html.text
    assert c.get(f"/client/reports/{uuid4()}/pdf").status_code == 404
    rid = old["report"]
    assert c.get(f"/client/reports/{rid}/pdf").status_code == 404
    cli("entra", "publish", rid)
    assert f"Relatório de 2026-07-15 · {rid}" in c.get("/client").text
    downloaded = c.get(f"/client/reports/{rid}/pdf")
    assert downloaded.status_code == 200 and downloaded.content.startswith(b"%PDF")
    cli("entra", "revoke-contract", guest["user"], allowed)
    assert c.get(f"/client/reports/{rid}/pdf").status_code == 404
    assert "Ainda não tem contratos" in c.get("/client").text
    assert c.post("/client/logout").status_code == 200
    assert c.get("/client").status_code == 303


def test_provisioning_conflicts_and_approved_replacement(pilot):
    c, app, keys, cli, old, _, objects = pilot
    uid = old["user"]["id"]
    email = "admin@lem.pt"
    first = str(objects[email])
    params = ("entra", "bind", uid, "--email", email, "--role", "admin")
    with pytest.raises(ValueError):
        cli(*params, "--object-id", str(uuid4()))
    # Historical imports can preserve email case. Enrolment must not rewrite it.
    with app.state.factory.begin() as db:
        db.get(User, uid).email = "Admin@LEM.pt"
    assert cli(*params, "--object-id", first)["user"] == uid
    with app.state.factory() as db:
        assert db.get(User, uid).email == "Admin@LEM.pt"
    objects["tech@example.org"] = objects[email]
    with pytest.raises(ValueError):
        cli("entra", "create", "--role", "tech", "--email", "tech@example.org", "--name", "João")
    with app.state.factory() as db:
        assert db.scalar(select(User.id).where(User.email == "tech@example.org")) is None
        assert db.get(EntraIdentity, uid).object_id == first

    objects[email] = uuid4()
    with pytest.raises(ValueError):
        cli(*params, "--object-id", str(objects[email]))
    assert cli(*params, "--object-id", str(objects[email]), "--replace-object", first)["user"] == uid
    rid, _ = start(c)
    assert c.post(ACS, data=signed_form(keys, ORIGIN, rid, object_id=first)).status_code == 403
    cli("users", "update", uid, "--name", "Administração / English")
    tech = cli("entra", "create", "--role", "tech", "--email", "guest@example.org")
    assert cli("users", "update", tech["user"], "--role", "admin")["role"] == "admin"
    with pytest.raises(ValueError):
        cli("users", "password", uid, "--generate")


def test_graph_lookup_requires_one_exact_directory_object(monkeypatch):
    from app import graph_directory
    email = "tecnica@example.org"
    reply = {"value": [{"id": TECHNICIAN_ID, "mail": email, "displayName": ACCOUNT}]}
    def transport(request):
        if request.full_url.startswith("https://login.microsoftonline.com/"):
            return {"access_token": "fixture-token"}
        assert request.full_url.startswith("https://graph.microsoft.com/v1.0/users?")
        fields = parse_qs(urlsplit(request.full_url).query)
        assert "displayName" in fields["$select"][0]
        return reply
    monkeypatch.setattr(graph_directory, "request_json", transport)
    graph = graph_directory.GraphDirectory(TENANT, str(uuid4()), "synthetic-fixture")
    assert graph.lookup(email) == (UUID(TECHNICIAN_ID), ACCOUNT)
    reply["value"] *= 2
    with pytest.raises(graph_directory.DirectoryError, match="Several"):
        graph.lookup(email)
