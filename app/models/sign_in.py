"""The one place a proven first factor turns into a signed-in browser.

A login link, an invite link and a password all end here, inside the
transaction that spent them. An account with two-factor on gets a short-lived
challenge instead of a session, so a way of signing in cannot forget to ask
for the code: there is no other path to a session for an existing account.
(Joining through an invite link makes a new account, which has no 2FA yet.)

A challenge is shaped "<id>.<secret>" like every other credential, and it is
sha256'd for the same reason: the secret is random, there is nothing to brute
force. It lives for CHALLENGE_TTL_SECONDS and is used once.
"""
from __future__ import annotations

from dataclasses import dataclass

from app.core.db import BUCKET_SESSIONS, Transaction
from app.models.sessions import new_session
from app.models.users import ServiceAccountError, User



@dataclass(frozen=True)
class SignInRules:
    """What decides how a sign-in ends, from the running configuration."""

    session_ttl_seconds: int
    # The API key that made the link being redeemed, carried to the session
    # (and through a two-factor challenge) so revoking the key ends it.
    # redeem_login_token fills it in; callers leave it empty.
    minted_by_key: str = ""
    # The admin who reissued that link (LoginToken.issued_by), carried the
    # same way. redeem_login_token fills it in too.
    issued_by: int = 0


@dataclass
class SignIn:
    """A first factor that was accepted."""

    user_id: int
    session_credential: str = ""
    # See SignInRules.issued_by. The route logs it.
    issued_by: int = 0


def start_sign_in_tx(tx: Transaction, user: User, rules: SignInRules) -> SignIn:
    """Store a session, or a challenge if this account has to give a code.
    Every way in comes through here, so a service account is refused once
    for all of them."""
    if user.is_service:
        raise ServiceAccountError()
    session_id, session_credential, session = new_session(tx.store, user.id, rules.session_ttl_seconds)
    session.minted_by_key = rules.minted_by_key
    session.issued_by = rules.issued_by
    tx.put(BUCKET_SESSIONS, session_id, session.to_record())
    return SignIn(user_id=user.id, session_credential=session_credential, issued_by=rules.issued_by)


