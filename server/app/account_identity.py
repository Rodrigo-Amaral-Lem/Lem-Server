"""Local account bindings and the authentication boundary of a LEM installation."""
import os
import secrets
from pathlib import Path
from urllib.parse import urlsplit
from uuid import UUID, uuid4

from fastapi import HTTPException
from sqlalchemy import delete, select
from .graph_directory import DirectoryError, GraphDirectory
from .models import AccountAdminLock, AuthInstallation, EntraIdentity, SessionToken, User
from .security import digest, hash_password


def auth_mode():
    mode = os.getenv("LEM_AUTH_MODE", "legacy")
    if mode not in ("legacy", "entra"):
        raise ValueError("LEM_AUTH_MODE deve ser legacy ou entra")
    return mode


def tenant_id():
    return str(UUID(os.environ["ENTRA_TENANT_ID"]))


def public_origin():
    origin = os.environ["LEM_PUBLIC_ORIGIN"]
    url = urlsplit(origin)
    if (url.scheme != "https" or not url.hostname or url.port != 4443
            or origin != f"https://{url.hostname}:{url.port}"):
        raise ValueError("LEM_PUBLIC_ORIGIN exige um endereço HTTPS com porta 4443")
    return origin


def session_scope(mode):
    return "legacy" if mode == "legacy" else f"{tenant_id()}|{public_origin()}"


def token_digest(scope, token):
    # Old legacy sessions keep their existing representation until a cutover.
    return digest(token if scope == "legacy" else scope + "|" + token)


def activate(factory, scope):
    with factory.begin() as db:
        if db.get_bind().dialect.name == "sqlite":
            db.connection().exec_driver_sql("BEGIN IMMEDIATE")
        db.scalar(select(AccountAdminLock).with_for_update())
        previous = db.get(AuthInstallation, 1)
        previous_scope = previous.scope if previous else "legacy"
        if previous_scope != "legacy" and scope == "legacy" and os.getenv("LEM_AUTH_MODE") != "legacy":
            raise ValueError("Para regressar a legacy, defina LEM_AUTH_MODE=legacy explicitamente.")
        if previous_scope != scope:
            db.execute(delete(SessionToken))
        if previous is None:
            db.add(AuthInstallation(id=1, scope=scope))
        else:
            previous.scope = scope


def lookup_session(db, scope, token):
    # Validate and lock the installation in the existing token lookup, keeping
    # the catalogue's query budget independent of the selected provider.
    return db.scalar(select(SessionToken).select_from(SessionToken)
                     .join(AuthInstallation, AuthInstallation.id == 1)
                     .where(AuthInstallation.scope == scope, SessionToken.digest == token_digest(scope, token))
                     .with_for_update(read=True, of=AuthInstallation))


def check_active(db, scope):
    current = db.scalar(select(AuthInstallation.scope).where(AuthInstallation.id == 1).with_for_update(read=True))
    if current != scope:
        raise HTTPException(503, "O modo de autenticação desta instalação mudou.")


def directory():
    path = os.getenv("LEM_GRAPH_CREDENTIAL")
    if not path:
        raise DirectoryError("Credencial do Microsoft Graph por configurar.")
    try:
        graph = GraphDirectory.from_file(Path(path))
    except (ValueError, KeyError, OSError) as error:
        raise DirectoryError("Credencial do Microsoft Graph inválida ou indisponível.") from error
    if graph.tenant != tenant_id():
        raise DirectoryError("O tenant da credencial Graph é diferente do tenant SAML.")
    return graph


def binding_conflict(db, user_id, tenant, oid):
    current = db.get(EntraIdentity, user_id)
    if current and (current.tenant_id, current.object_id) != (tenant, oid):
        return "A conta LEM já tem outra identidade."
    owner = db.scalar(select(EntraIdentity.user_id).where(
        EntraIdentity.tenant_id == tenant, EntraIdentity.object_id == oid))
    if owner and owner != user_id:
        return "A identidade Entra já está associada a outra conta LEM."
    return None


def bind(db, user, tenant, oid):
    conflict = binding_conflict(db, user.id, tenant, oid)
    if conflict:
        raise ValueError(conflict)
    if db.get(EntraIdentity, user.id) is None:
        db.add(EntraIdentity(user_id=user.id, tenant_id=tenant, object_id=oid))
        db.execute(delete(SessionToken).where(SessionToken.user_id == user.id))
        db.flush()


def create_account(db, email, name, role, oid):
    email = email.strip().lower()
    name = name.strip()
    if not name or len(name) > 200 or role not in ("admin", "tech", "client"):
        raise ValueError("Nome ou perfil inválido")
    # Legacy imports may retain case. SQLite lower() is ASCII-only for accented mailboxes.
    if any(existing.casefold() == email.casefold() for existing in db.scalars(select(User.email))):
        raise ValueError("Email existente. Migre a conta para preservar o ID LEM.")
    # A legacy-compatible salted hash of an unrecoverable random password.
    user = User(id=str(uuid4()), email=email, name=name, role=role,
                password=hash_password(secrets.token_urlsafe(48)))
    db.add(user)
    db.flush()
    bind(db, user, tenant_id(), str(oid))
    return user
