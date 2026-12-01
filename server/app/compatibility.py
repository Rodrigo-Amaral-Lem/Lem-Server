# SPDX-License-Identifier: GPL-3.0-only
# Part of LEM. See the accompanying LICENSE for license terms and warranty disclaimer.

"""Server-owned client release policy; never infer compatibility from authentication.

Versionless clients are rejected too, so releases predating the handshake cannot
bypass it by calling login directly. Update policy in .env and recreate the API.
"""

import os
import re
from urllib.parse import urlparse

VERSION = "0.14.0"
# Membership removals require the latest observed revision after a recovery.
MINIMUM_CLIENT = "0.11.2"
HEADER = "X-Lem-Client-Version"


def version_tuple(value):
    if not isinstance(value, str) or not re.fullmatch(
        r"(?:0|[1-9][0-9]{0,5})\.(?:0|[1-9][0-9]{0,5})\.(?:0|[1-9][0-9]{0,5})", value
    ):
        return None
    return tuple(map(int, value.split(".")))


class ClientPolicy:
    def __init__(self, auth_mode="legacy"):
        self.auth_mode = auth_mode
        floor = "0.12.1" if auth_mode == "entra" else MINIMUM_CLIENT
        self.minimum = os.getenv("LEM_MIN_CLIENT_VERSION", MINIMUM_CLIENT)
        self.latest = os.getenv("LEM_LATEST_CLIENT_VERSION", VERSION)
        self.update_url = os.getenv("LEM_UPDATE_URL", "")
        low, high = version_tuple(self.minimum), version_tuple(self.latest)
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
        if not compatible:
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
