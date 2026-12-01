"""Operator-approved migration of existing LEM users and read-only client publications."""
from sqlalchemy import select
from uuid import UUID

from . import account_identity as identity
from .models import Assignment, Charger, ClientPublication, EntraIdentity, User


def arguments(groups):
    commands = groups.add_parser("entra", help="Contas Entra e portal de clientes").add_subparsers(dest="action", required=True)
    commands.add_parser("plan", help="Simular a resolução de todas as contas ativas")
    bind = commands.add_parser("bind", help="Associar a conta aprovada, mantendo o ID e o perfil LEM")
    bind.add_argument("user", help="UUID da conta LEM")
    bind.add_argument("--email", required=True)
    bind.add_argument("--object-id", required=True, type=UUID)
    bind.add_argument("--role", required=True, choices=("admin", "tech", "client"))
    bind.add_argument("--replace-object", type=UUID, help="Substituição explícita do Object ID anterior")
    create = commands.add_parser("create", help="Criar conta por email no diretório")
    create.add_argument("--role", choices=("admin", "tech", "client"), required=True)
    create.add_argument("--email", required=True)
    create.add_argument("--name", default="", help="Nome LEM (por omissão, o nome no diretório)")
    for action in ("grant-contract", "revoke-contract"):
        cmd = commands.add_parser(action)
        cmd.add_argument("user")
        cmd.add_argument("contract")
    for action in ("publish", "unpublish"):
        commands.add_parser(action).add_argument("report")


def execute(db, args):
    from .admin_cli import account_write_guard, active_contract, audit, locked_report
    if identity.auth_mode() != "entra":
        raise ValueError("O comando exige LEM_AUTH_MODE=entra.")
    tenant = identity.tenant_id()
    if args.action == "plan":
        graph = identity.directory()
        rows = []
        matched = {}
        for user in db.scalars(select(User).where(User.role.in_(("admin", "tech", "client"))).order_by(User.email)):
            row = dict(user=user.id, role=user.role, email=user.email, tenant_id=tenant)
            try:
                oid = str(graph.resolve(user.email))
                current = db.get(EntraIdentity, user.id)
                matched.setdefault(oid, []).append(row)
                row.update(object_id=oid, status=identity.binding_conflict(db, user.id, tenant, oid)
                           or ("associada" if current else "aguarda aprovação"))
            except identity.DirectoryError as exc:
                row["status"] = str(exc)
            rows.append(row)
        for candidates in matched.values():
            if len(candidates) > 1:
                for row in candidates:
                    row['status'] = 'Conflito: várias contas LEM correspondem ao mesmo Object ID.'
        return rows

    if args.action in ("bind", "create"):
        object_id, display_name = identity.directory().lookup(args.email)
        oid = str(object_id)
        account_write_guard(db)
        if args.action == "create":
            user = identity.create_account(db, args.email, args.name.strip() or display_name, args.role, oid)
        else:
            user = db.scalar(select(User).where(User.id == args.user).with_for_update())
            if (not user or user.email.casefold() != args.email.strip().casefold() or user.role != args.role
                    or str(args.object_id) != oid):
                raise ValueError("Os dados mudaram. Repita a simulação e confirme a conta e o perfil.")
            if args.replace_object:
                previous = db.get(EntraIdentity, user.id)
                if not previous or previous.tenant_id != tenant or previous.object_id != str(args.replace_object):
                    raise ValueError("A associação anterior não corresponde à indicada.")
                db.delete(previous)
                db.flush()
                audit(db, "entra.unlink", user.id + ":" + str(args.replace_object))
            identity.bind(db, user, tenant, oid)
        audit(db, "entra." + args.action, user.id + ":" + oid)
        return dict(user=user.id, role=user.role, object_id=oid)

    if args.action in ("grant-contract", "revoke-contract"):
        user = db.scalar(select(User).where(User.id == args.user, User.role == "client").with_for_update())
        if not user:
            raise ValueError("Cliente inexistente")
        active_contract(db, args.contract)
        grant = db.get(Assignment, (user.id, args.contract))
        if args.action == "grant-contract" and not grant:
            db.add(Assignment(user_id=user.id, contract_id=args.contract))
        elif args.action == "revoke-contract" and grant:
            db.delete(grant)
        audit(db, "entra." + args.action, user.id + ":" + args.contract)
        return dict(user=user.id, contract=args.contract)

    report = locked_report(db, args.report, transferring=False)
    publication = db.get(ClientPublication, report.id)
    if args.action == "publish":
        if report.status != "closed":
            raise ValueError("Só pode publicar relatórios fechados.")
        contract = db.get(Charger, report.charger_id).contract_id
        db.merge(ClientPublication(report_id=report.id, contract_id=contract, revision=report.revision))
    elif publication:
        db.delete(publication)
    audit(db, "entra." + args.action, report.id)
    return dict(report=report.id, revision=report.revision)
