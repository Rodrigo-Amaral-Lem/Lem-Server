"""Entra service provider settings and validation of signed identity claims."""
from uuid import UUID

from onelogin.saml2.constants import OneLogin_Saml2_Constants as SAML
from onelogin.saml2.response import OneLogin_Saml2_Response
from onelogin.saml2.settings import OneLogin_Saml2_Settings

METADATA = "/auth/saml/metadata"
ACS = "/auth/saml/acs"
TENANT_CLAIM = "http://schemas.microsoft.com/identity/claims/tenantid"
OBJECT_CLAIM = "http://schemas.microsoft.com/identity/claims/objectidentifier"

def saml_settings(origin, tenant=None, signing_pems=()):
    config = {
        "strict": True,
        "debug": False,
        "sp": {
            "entityId": origin + METADATA,
            "assertionConsumerService": {"url": origin + ACS},
        },
        "security": {
            "wantMessagesSigned": True,
            "wantAssertionsSigned": True,
            "rejectDeprecatedAlgorithm": True,
            # Entra Conditional Access decides which authentication method to use.
            "requestedAuthnContext": False,
        },
    }
    if tenant:
        config["idp"] = {
            "entityId": f"https://sts.windows.net/{tenant}/",
            "singleSignOnService": {"url": f"https://login.microsoftonline.com/{tenant}/saml2"},
            "x509certMulti": {"signing": list(signing_pems)},
        }
    return OneLogin_Saml2_Settings(config, sp_validation_only=not tenant)


def validated_identity(settings, request_data, encoded, request_id, tenant):
    response = OneLogin_Saml2_Response(settings, encoded)
    if not response.is_valid(request_data, request_id=request_id):
        return None

    sp = settings.get_sp_data()
    acs = sp["assertionConsumerService"]["url"]
    if (response.get_in_response_to() != request_id
            or response.document.get("Destination") != acs
            or response.get_audiences() != [sp["entityId"]]):
        return None

    # Entra issues a single bearer confirmation. Require its exact recipient,
    # request binding and expiry in addition to the toolkit's validity checks.
    confirmations = response.document.findall(
        "saml:Assertion/saml:Subject/saml:SubjectConfirmation", SAML.NSMAP
    )
    if len(confirmations) != 1 or confirmations[0].get("Method") != SAML.CM_BEARER:
        return None
    data = confirmations[0].find("saml:SubjectConfirmationData", SAML.NSMAP)
    if (data is None or data.get("Recipient") != acs or data.get("InResponseTo") != request_id
            or not response.get_assertion_not_on_or_after()):
        return None

    claims = response.get_attributes()
    tenant_ids = claims.get(TENANT_CLAIM, [])
    object_ids = claims.get(OBJECT_CLAIM, [])
    if len(tenant_ids) != 1 or not isinstance(tenant_ids[0], str):
        return None
    if str(UUID(tenant_ids[0])) != tenant:
        return None
    if len(object_ids) != 1 or not isinstance(object_ids[0], str):
        return None
    account = response.get_nameid()
    if not account:
        return None
    return account, UUID(object_ids[0])
