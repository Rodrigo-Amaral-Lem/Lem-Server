# SPDX-License-Identifier: GPL-3.0-only
# Part of LEM. See the accompanying LICENSE for license terms and warranty disclaimer.

"""Server-owned client release policy; never infer compatibility from authentication.

Versionless clients are rejected too, so releases predating the handshake cannot
bypass it by calling login directly. Update policy in .env and recreate the API.
"""

import os
import re
from urllib.parse import urlparse

VERSION = "0.15.0"
# Membership removals require the latest observed revision after a recovery.
MINIMUM_CLIENT = "0.11.2"
HEADER = "X-Lem-Client-Version"


CORE = r"(?:0|[1-9][0-9]{0,5})"
IDENTIFIERS = r"[0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*"
CLIENT_VERSION = re.compile(rf"({CORE}\.{CORE}\.{CORE})(?:-({IDENTIFIERS}))?(?:\+{IDENTIFIERS})?")


def version_tuple(value):
    """Order SemVer client headers, keeping deployment bounds readable by older apps."""
    match = CLIENT_VERSION.fullmatch(value) if isinstance(value, str) else None
    if not match:
        return None
    core, prerelease = match.groups()
    identifiers = []
    for field in prerelease.split(".") if prerelease else ():
        if field.isdigit():
            if len(field) > 1 and field.startswith("0"):
                return None
            identifiers.append((0, len(field), field))
        else:
            identifiers.append((1, 0, field))
    return (*map(int, core.split(".")), prerelease is None, tuple(identifiers))


def deployment_version_tuple(value):
    """Keep deployment bounds numeric for clients reading an older policy format."""
    if not re.fullmatch(rf"{CORE}\.{CORE}\.{CORE}", value):
        return None
    return version_tuple(value)


class ClientPolicy:
    def __init__(self, auth_mode="legacy"):
        self.auth_mode = auth_mode
        floor = "0.12.1" if auth_mode == "entra" else MINIMUM_CLIENT
        self.minimum = os.getenv("LEM_MIN_CLIENT_VERSION", MINIMUM_CLIENT)
        self.latest = os.getenv("LEM_LATEST_CLIENT_VERSION", VERSION)
        self.update_url = os.getenv("LEM_UPDATE_URL", "")
        low, high = deployment_version_tuple(self.minimum), deployment_version_tuple(self.latest)
        if low is None or high is None or low > high:
            raise ValueError(
                "Invalid Lem client policy: require minimum <= latest (major.minor.patch)"
            )
        # A stale deployment can still name a release without the draft deletion guard.
        # Keep valid operator limits. An obsolete ceiling below the protocol floor
        # cannot admit any supported client, so use the shipped release instead.
        if low < version_tuple(floor):
            self.minimum = floor
        if high < version_tuple(self.minimum):
            self.latest = VERSION
        if self.update_url:
            url = urlparse(self.update_url)
            if url.scheme != "https" or not url.netloc or url.username or url.password:
                raise ValueError("LEM_UPDATE_URL must be an HTTPS download/instructions URL")

    def evaluate(self, version):
        current = version_tuple(version)
        compatible = current is not None and version_tuple(
            self.minimum
        ) <= current <= version_tuple(self.latest)
        update = compatible and current < version_tuple(self.latest)
        if current is not None and current > version_tuple(self.latest):
            message = f"A versão instalada ({version}) é superior à que o servidor admite ({self.latest}). Contacte a administração."
        elif not compatible:
            message = f"Esta versão da app ({version or 'não identificada'}) não é compatível com o servidor. Instale a versão {self.latest} para iniciar sessão."
        elif update:
            message = f"Está disponível a versão {self.latest}. Pode continuar a trabalhar; atualize a app quando possível."
        else:
            message = "A app está atualizada e é compatível com o servidor."
        return dict(
            policy_version=1,
            auth_mode=self.auth_mode,
            current_version=version or "",
            minimum_version=self.minimum,
            latest_version=self.latest,
            compatible=compatible,
            update_available=update,
            update_url=self.update_url,
            message=message,
        )
