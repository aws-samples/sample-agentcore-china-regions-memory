"""agentcore-cn: glue for Amazon Bedrock AgentCore in AWS China regions."""

from ._routing import (
    CONTROL_PLANE_OPERATIONS,
    DATA_PLANE_OPERATIONS,
    ENDPOINT_ENV,
    IDENTITY_HEADER,
    install,
    register,
)

__all__ = [
    "CONTROL_PLANE_OPERATIONS",
    "DATA_PLANE_OPERATIONS",
    "ENDPOINT_ENV",
    "IDENTITY_HEADER",
    "install",
    "register",
]
__version__ = "0.1.0"
