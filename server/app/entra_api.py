"""Browser SAML and the native app's one-use PKCE exchange for a single API worker."""
import base64
import hashlib
import os
import re
import secrets
import ssl
from pathlib import Path
from datetime import datetime, timedelta, timezone
from html import escape
from threading import Lock
from time import monotonic
from urllib.parse import urlencode, urlsplit
from uuid import UUID
from zoneinfo import ZoneInfo

from fastapi import Depends, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from lxml.etree import XMLSyntaxError
from onelogin.saml2.auth import OneLogin_Saml2_Auth
from onelogin.saml2.errors import OneLogin_Saml2_Error, OneLogin_Saml2_ValidationError
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import delete, select
from sqlalchemy.exc import IntegrityError

from . import account_identity as identity
from .graph_directory import DirectoryError
from .federation_metadata import FederationKeys, MetadataUnavailable
from .models import (AccountAdminLock, Assignment, Charger, ClientPublication, Contract,
                     ContractTrash, EntraIdentity, Report, SessionToken, User, now)
from .saml_identity import ACS, METADATA, saml_settings, validated_identity

LOGIN = "/auth/saml/login"
HEADERS = {"Cache-Control": "no-store", "Referrer-Policy": "no-referrer", "X-Content-Type-Options": "nosniff",
           "Content-Security-Policy": "default-src 'none'; frame-ancestors 'none'; form-action 'self'"}


def report_day(finished):
    if not finished:
        return ""
    try:
        instant = datetime.fromisoformat(finished.replace("Z", "+00:00"))
        if instant.tzinfo is not None:
            return instant.astimezone(ZoneInfo("Europe/Lisbon")).date().isoformat()
    except (ValueError, OverflowError):
        pass
    # Keep the recorded date for legacy values without a usable timezone.
    return finished[:10]


class OneUse:
    """Bound memory, expiration and consumption atomically. Restart cancels pending logins."""
    def __init__(self, seconds):
        self.seconds = seconds
        self.items = {}
        self.lock = Lock()

    def issue(self, value):
        with self.lock:
            instant = monotonic()
            while self.items:
                oldest = next(iter(self.items))
                if self.items[oldest][0] > instant:
                    break
                del self.items[oldest]
            if len(self.items) >= 512:
                raise HTTPException(429, "Demasiados pedidos de entrada. Tente novamente.")
            key = secrets.token_urlsafe(32)
            self.items[key] = (instant + self.seconds, value)
            return key

    def consume(self, key):
        with self.lock:
            item = self.items.pop(key, None)
        if not item or item[0] <= monotonic():
            raise HTTPException(401, "Pedido expirado ou já utilizado. Volte a entrar.")
        return item[1]


class Exchange(BaseModel):
    code: str = Field(pattern=r"^[A-Za-z0-9_-]{43}$")
    verifier: str = Field(pattern=r"^[A-Za-z0-9_-]{43}$")


class AccountSelection(BaseModel):
    email: str = Field(min_length=3, max_length=254)


class Technician(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str = Field(default="", max_length=200)
    email: str = Field(min_length=3, max_length=254)
    role: str = Field(default="tech", pattern="^tech$")


def register(app, scope, db_dep, admin, audit, pdf, export_admission):
    origin, tenant = identity.public_origin(), identity.tenant_id()
    metadata_url = os.getenv("ENTRA_FEDERATION_METADATA_URL")
    federation = FederationKeys(metadata_url, tenant) if metadata_url else None
    static_pems = ()
    if federation is None:
        pem = Path(os.environ["ENTRA_SIGNING_CERT"]).read_text(encoding="ascii")
        ssl.create_default_context(cadata=pem)
        static_pems = (pem,)
    sp_settings = saml_settings(origin)

    def signing_keys(*, refresh=False):
        if federation is None:
            return static_pems
        try:
            return federation.signing_pems(refresh=refresh)
        except MetadataUnavailable:
            raise HTTPException(503, "Certificados de assinatura do Entra indisponíveis. Tente novamente.") from None

    attempts, grants = OneUse(300), OneUse(60)
    account_selections = OneUse(300)
    suffix = str(urlsplit(origin).port)
    pending_cookie = "__Host-lem-login-" + suffix
    client_cookie = "__Host-lem-client-" + suffix

    def saml_request(path):
        return {"https": "on", "http_host": urlsplit(origin).netloc, "script_name": path, "get_data": {}}

    def bound_user(db, oid):
        identity.check_active(db, scope)
        user = db.scalar(select(User).join(EntraIdentity).where(
            EntraIdentity.tenant_id == tenant, EntraIdentity.object_id == oid).with_for_update(read=True))
        if not user or user.role not in ("admin", "tech", "client"):
            raise HTTPException(403, "Identidade sem acesso atribuído no LEM.")
        return user

    def issue_session(db, user):
        token = secrets.token_urlsafe(32)
        expires = datetime.now(timezone.utc) + timedelta(hours=8)
        db.execute(delete(SessionToken).where(SessionToken.expires <= now()))
        db.add(SessionToken(digest=identity.token_digest(scope, token), user_id=user.id, expires=expires.isoformat()))
        db.commit()
        return token

    @app.get("/")
    def home():
        return RedirectResponse("/client", status_code=303, headers=HEADERS)

    # Keep the compatibility handshake on direct calls from older native apps.
    # The pilot never parses or checks a password submitted to this route.
    @app.post("/api/login", include_in_schema=False)
    def password_login_unavailable():
        raise HTTPException(403, "Este servidor exige entrada com Microsoft.")

    @app.get(METADATA)
    def metadata():
        return Response(sp_settings.get_sp_metadata(), media_type="application/samlmetadata+xml", headers=HEADERS)

    @app.post("/api/entra/account-selection")
    def select_account(body: AccountSelection, response: Response):
        email = body.email.strip()
        if not re.fullmatch(r"[^\s@]+@[^\s@]+", email):
            raise HTTPException(422, "Indique o email da conta LEM.")
        # Keep the address out of the LEM browser URL and its access logs.
        response.headers.update(HEADERS)
        return {"selection": account_selections.issue(email)}

    @app.get(LOGIN)
    def login(challenge: str = "", port: int = 0, state: str = "", selection: str | None = None,
              android_return: bool = False):
        native = bool(challenge or port or state)
        if native and (not re.fullmatch(r"[A-Za-z0-9_-]{43}", challenge)
                       or not 1024 <= port <= 65535 or not re.fullmatch(r"[a-fA-F0-9-]{36}", state)):
            raise HTTPException(400, "Pedido da app inválido.")
        auth = OneLogin_Saml2_Auth(saml_request(LOGIN), saml_settings(origin, tenant, signing_keys()))
        if selection is not None and not native:
            raise HTTPException(400, "A seleção de conta requer um pedido da app.")
        if android_return and not native:
            raise HTTPException(400, "O regresso ao Android requer um pedido da app.")
        email = account_selections.consume(selection) if selection is not None else None
        location = auth.login(return_to=origin, set_nameid_policy=False, force_authn=email is not None)
        if email is not None:
            location += "&" + urlencode({"login_hint": email})
        handle = attempts.issue((auth.get_last_request_id(), challenge, port, state, email, android_return))
        response = RedirectResponse(location, status_code=303, headers=HEADERS)
        response.set_cookie(pending_cookie, handle, max_age=300, secure=True, httponly=True, samesite="none")
        return response

    @app.post(ACS)
    def callback(request: Request, db=Depends(db_dep), form=Depends(_saml_form)):
        request_id, challenge, port, state, selected_email, android_return = attempts.consume(request.cookies.get(pending_cookie))
        def verify(keys):
            try:
                return validated_identity(saml_settings(origin, tenant, keys), saml_request(ACS), form, request_id, tenant)
            except (ValueError, XMLSyntaxError, OneLogin_Saml2_Error, OneLogin_Saml2_ValidationError):
                return None

        keys = signing_keys()
        validated = verify(keys)
        if not validated and federation is not None:
            updated_keys = signing_keys(refresh=True)
            if updated_keys != keys:
                validated = verify(updated_keys)
        if not validated:
            raise HTTPException(401, "Resposta SAML inválida.")
        oid = str(validated[1])
        user = bound_user(db, oid)
        if challenge:
            # The hint is advisory for Entra. Issue a grant only for the selected LEM account.
            if selected_email is not None and user.email.casefold() != selected_email.casefold():
                raise HTTPException(403, "A conta autenticada não corresponde à escolhida na app. Volte a entrar.")
            if user.role == "client":
                raise HTTPException(403, "Utilize o portal de clientes no navegador.")
            code = grants.issue((challenge, oid, user.id))
            query = urlencode({"state": state, "code": code})
            if android_return:
                # A user gesture lets the browser hand the code to Android without opening a
                # TCP connection to another app. The original client still has to prove PKCE.
                href = escape(f"com.loadingelectricmobility.lem://signin/return?{query}", quote=True)
                response = HTMLResponse(
                    '<!doctype html><html lang="pt"><meta charset="utf-8">'
                    '<meta name="viewport" content="width=device-width, initial-scale=1">'
                    '<title>Entrada na LEM</title><main><h1>Entrada na LEM</h1>'
                    '<p>Conclua a entrada na aplicação que iniciou este pedido.</p>'
                    f'<p><a href="{href}">Regressar à LEM</a></p></main></html>', headers=HEADERS)
            else:
                response = RedirectResponse(f"http://127.0.0.1:{port}/lem/callback?{query}", 303, headers=HEADERS)
        else:
            if user.role != "client":
                raise HTTPException(403, "Para entrar como técnico ou administrador, abra a app LEM.")
            response = RedirectResponse("/client", 303, headers=HEADERS)
            response.set_cookie(client_cookie, issue_session(db, user), max_age=28800, secure=True,
                                httponly=True, samesite="lax")
        response.delete_cookie(pending_cookie, secure=True, httponly=True, samesite="none")
        return response

    @app.post("/api/entra/exchange")
    def exchange(body: Exchange, response: Response, db=Depends(db_dep)):
        challenge, oid, local_id = grants.consume(body.code)
        proof = base64.urlsafe_b64encode(hashlib.sha256(body.verifier.encode("ascii")).digest()).rstrip(b"=")
        if not secrets.compare_digest(proof, challenge.encode("ascii")):
            raise HTTPException(401, "Prova de autenticação inválida.")
        db.scalar(select(AccountAdminLock.id).with_for_update(read=True))
        user = bound_user(db, oid)
        if user.id != local_id or user.role not in ("admin", "tech"):
            raise HTTPException(403, "Conta indisponível.")
        response.headers.update(HEADERS)
        return {"token": issue_session(db, user),
                "user": {"id": user.id, "email": user.email, "name": user.name, "role": user.role}}

    @app.post("/api/entra/technicians", status_code=201)
    def provision(body: Technician, actor=Depends(admin), db=Depends(db_dep)):
        try:
            oid, display_name = identity.directory().lookup(body.email)
            user = identity.create_account(db, body.email, body.name.strip() or display_name, "tech", oid)
            audit(db, actor, "entra.create.tech", user.id)
            db.commit()
        except DirectoryError as exc:
            raise HTTPException(exc.status, str(exc)) from None
        except (IntegrityError, ValueError):
            raise HTTPException(409, "Nome inválido, conta existente ou identidade já atribuída.") from None
        return {"id": user.id}

    def client(request: Request, db=Depends(db_dep)):
        token = request.cookies.get(client_cookie)
        session = identity.lookup_session(db, scope, token) if token else None
        user = db.get(User, session.user_id) if session and session.expires > now() else None
        if not user or user.role != "client":
            raise HTTPException(303, headers={"Location": LOGIN, **HEADERS})
        return user

    def contracts_for(user):
        return select(Contract.id).join(Assignment).where(
            Assignment.user_id == user.id, ~Contract.id.in_(select(ContractTrash.contract_id)))

    def publications_for(user):
        return select(Report.id, Report.finished, Charger.contract_id).join(Charger).join(
            ClientPublication, ClientPublication.report_id == Report.id).where(
            ClientPublication.contract_id == Charger.contract_id, Report.status == "closed",
            ClientPublication.revision == Report.revision, Charger.contract_id.in_(contracts_for(user)))

    @app.get("/client")
    def portal(user=Depends(client), db=Depends(db_dep)):
        lines = ["<!doctype html><html lang='pt'><meta charset='utf-8'><meta name='viewport' "
                 "content='width=device-width,initial-scale=1'><title>Contratos LEM</title><h1>Os meus contratos</h1>"]
        reports = {}
        for rid, finished, cid in db.execute(publications_for(user)):
            reports.setdefault(cid, []).append(
                f'<li><a href="/client/reports/{UUID(rid)}/pdf">Relatório de {escape(report_day(finished))} · {escape(rid)}</a></li>')
        for contract in db.scalars(select(Contract).where(Contract.id.in_(contracts_for(user))).order_by(Contract.name)):
            lines.extend([f"<h2>{escape(contract.name)}</h2>", "<ul>", *reports.get(contract.id, []), "</ul>"])
        if len(lines) == 1:
            lines.append("<p>Ainda não tem contratos atribuídos.</p>")
        lines.append('<form action="/client/logout" method="post"><button>Sair</button></form></html>')
        return HTMLResponse("".join(lines), headers=HEADERS)

    @app.post("/client/logout")
    def client_logout(request: Request, user=Depends(client), db=Depends(db_dep)):
        db.execute(delete(SessionToken).where(SessionToken.digest == identity.token_digest(scope, request.cookies[client_cookie])))
        db.commit()
        response = HTMLResponse("Sessão terminada.", headers=HEADERS)
        response.delete_cookie(client_cookie, secure=True, httponly=True, samesite="lax")
        return response

    @app.get("/client/reports/{rid}/pdf")
    def client_pdf(rid: UUID, user=Depends(client), db=Depends(db_dep), slot=Depends(export_admission)):
        report_id = str(rid)
        if not db.execute(publications_for(user).where(Report.id == report_id).with_for_update(read=True)).first():
            raise HTTPException(404, "Relatório indisponível.")
        result = pdf(report_id, slot, user, db)
        result.headers.update(HEADERS)
        return result

    return federation


async def _saml_form(request: Request):
    if request.headers.get("content-type", "").split(";")[0].lower() != "application/x-www-form-urlencoded":
        raise HTTPException(415, "Esperado formulário SAML.")
    form = await request.form()
    encoded = form.getlist("SAMLResponse")
    if len(encoded) != 1 or not isinstance(encoded[0], str):
        raise HTTPException(400, "Resposta SAML ausente ou duplicada.")
    return encoded[0]
