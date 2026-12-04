import os
from dataclasses import dataclass
from secrets import compare_digest
from typing import Annotated, Literal

from fastapi import Depends, HTTPException
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer


@dataclass(frozen=True)
class Actor:
    id: str
    role: Literal["customer", "staff"]


ALICE = Actor("alice", "customer")
BOB = Actor("bob", "customer")
SUPPORT = Actor("support", "staff")


def demo_auth_enabled() -> bool:
    return os.getenv("AFTERSALES_ENABLE_DEMO_AUTH", "false").strip().lower() == "true"


def authenticator(demo_auth: bool):
    bearer = HTTPBearer(auto_error=False, scheme_name="DemoBearerToken")
    demo_tokens = ((b"demo-alice", ALICE), (b"demo-bob", BOB), (b"demo-support", SUPPORT))

    def current_actor(
        credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(bearer)],
    ) -> Actor:
        if demo_auth and credentials is not None:
            token = credentials.credentials.encode("utf-8")
            for expected_token, actor in demo_tokens:
                if compare_digest(token, expected_token):
                    return actor
        raise HTTPException(
            status_code=401,
            detail="Invalid or missing bearer token",
            headers={"WWW-Authenticate": "Bearer"},
        )

    return current_actor
