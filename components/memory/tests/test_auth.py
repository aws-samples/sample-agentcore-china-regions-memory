import base64
import json

import httpx
import pytest

from agentcore_cn_memory.auth import Authenticator
from agentcore_cn_memory.config import Settings
from agentcore_cn_memory.errors import AccessDeniedException

STS_OK = """<GetCallerIdentityResponse xmlns="https://sts.amazonaws.com/doc/2011-06-15/">
<GetCallerIdentityResult><Arn>{arn}</Arn><UserId>X</UserId><Account>123456789012</Account></GetCallerIdentityResult>
</GetCallerIdentityResponse>"""


def header(url):
    return base64.b64encode(json.dumps({"url": url, "headers": {}}).encode()).decode()


def make(arn="arn:aws-cn:sts::123456789012:assumed-role/AgentRole/s", status=200, **settings):
    calls = []

    def handler(request):
        calls.append(str(request.url))
        return httpx.Response(status, text=STS_OK.format(arn=arn))

    base = {"auth_disabled": False, "account_id": "123456789012",
            "allowed_principals": ["arn:aws-cn:sts::123456789012:assumed-role/AgentRole/*"]}
    auth = Authenticator(Settings(**{**base, **settings}), http=httpx.Client(transport=httpx.MockTransport(handler)))
    return auth, calls


URL = "https://sts.cn-north-1.amazonaws.com.cn/?Action=GetCallerIdentity&Version=2011-06-15&X-Amz-Signature=abc"


def test_valid_identity_is_cached():
    auth, calls = make()
    assert auth.authenticate(header(URL)).endswith("AgentRole/s")
    auth.authenticate(header(URL))
    assert len(calls) == 1


@pytest.mark.parametrize("url", [
    "https://evil.example.com/?Action=GetCallerIdentity",
    "http://sts.cn-north-1.amazonaws.com.cn/?Action=GetCallerIdentity",
    "https://sts.cn-north-1.amazonaws.com.cn/?Action=AssumeRole",
])
def test_rejects_non_sts_urls(url):
    auth, calls = make()
    with pytest.raises(AccessDeniedException):
        auth.authenticate(header(url))
    assert not calls


def test_rejects_bad_signature_and_missing_header():
    auth, _ = make(status=403)
    with pytest.raises(AccessDeniedException):
        auth.authenticate(header(URL))
    with pytest.raises(AccessDeniedException):
        auth.authenticate(None)


def test_other_account_is_denied():
    auth, _ = make(arn="arn:aws-cn:sts::999999999999:assumed-role/Other/s")
    with pytest.raises(AccessDeniedException):
        auth.authenticate(header(URL))


def test_empty_allow_list_denies_everyone():
    auth, _ = make(allowed_principals=[])
    with pytest.raises(AccessDeniedException):
        auth.authenticate(header(URL))


def test_allowlist_patterns():
    auth, _ = make(allowed_principals=["arn:aws-cn:sts::123456789012:assumed-role/AgentRole/*"])
    assert auth.authenticate(header(URL))
    auth, _ = make(allowed_principals=["arn:aws-cn:sts::123456789012:assumed-role/Admin/*"])
    with pytest.raises(AccessDeniedException):
        auth.authenticate(header(URL))
