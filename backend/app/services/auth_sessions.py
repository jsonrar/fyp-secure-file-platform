"""Session lifecycle, rotation, and snapshot helpers for AuthService."""

from __future__ import annotations

from datetime import datetime, timedelta
from uuid import UUID

from app.core.security import hash_session_token
from app.core.time import to_api_utc
from app.domain.auth import ActorContext, RequestContext, SessionSnapshot, TokenPair
from app.domain.enums import SessionStatus
from app.domain.errors import AuthenticationError, SessionNotFoundError
from app.models.session_refresh_token import SessionRefreshToken
from app.models.user import User
from app.models.user_session import UserSession


class AuthSessionMixin:
    """Server-side session creation, rotation, listing, and revocation."""

    def list_sessions(self, *, actor: ActorContext) -> tuple[SessionSnapshot, ...]:
        now = self._now()
        sessions = self.repository.list_sessions(actor.user_id)
        return tuple(self._session_snapshot(item, actor=actor, now=now) for item in sessions)

    def revoke_session(
        self,
        *,
        actor: ActorContext,
        session_id: UUID,
        context: RequestContext,
    ) -> None:
        try:
            now = self._now()
            user_session = self.repository.lock_session_for_user(actor.user_id, session_id)
            if user_session is None:
                raise SessionNotFoundError()

            changed = self.repository.revoke_session_family(
                user_session,
                now=now,
                reason="user_revoked",
            )
            if changed:
                self.audit.append(
                    action="AUTH_SESSION_REVOKED",
                    result="SUCCESS",
                    actor_user_id=actor.user_id,
                    target_user_id=actor.user_id,
                    resource_id=str(session_id),
                    context_ip_address=self._safe_ip(context),
                    context_user_agent=self._safe_user_agent(context),
                )
            self.db.commit()
        except Exception:
            self.db.rollback()
            raise

    def _create_session(
        self,
        user: User,
        *,
        context: RequestContext,
        now: datetime,
    ) -> TokenPair:
        session_public_id = self.uuid_factory()
        absolute_expires_at = now + timedelta(hours=self.settings.SESSION_ABSOLUTE_EXPIRE_HOURS)
        access_token = f"at_{self.token_factory()}"
        refresh_token = f"rt_{self.token_factory()}"
        access_expires_at = min(
            now + timedelta(minutes=self.settings.ACCESS_TOKEN_EXPIRE_MINUTES),
            absolute_expires_at,
        )
        refresh_expires_at = min(
            now + timedelta(days=self.settings.REFRESH_TOKEN_EXPIRE_DAYS),
            absolute_expires_at,
        )
        user_session = UserSession(
            session_uuid=str(session_public_id),
            user_id=user.id,
            access_token_hash=hash_session_token(access_token),
            status=SessionStatus.ACTIVE,
            ip_address=self._safe_ip(context),
            user_agent=self._safe_user_agent(context),
            created_at=now,
            updated_at=now,
            access_expires_at=access_expires_at,
            absolute_expires_at=absolute_expires_at,
        )
        self.repository.add_session(user_session)
        self.repository.flush()
        self.repository.add_refresh_token(
            SessionRefreshToken(
                session_id=user_session.id,
                token_hash=hash_session_token(refresh_token),
                generation=0,
                created_at=now,
                expires_at=refresh_expires_at,
            )
        )
        return TokenPair(
            session_id=session_public_id,
            access_token=access_token,
            refresh_token=refresh_token,
            access_expires_at=to_api_utc(access_expires_at),
            refresh_expires_at=to_api_utc(refresh_expires_at),
        )

    def _rotate_session(
        self,
        user_session: UserSession,
        *,
        next_generation: int,
        now: datetime,
    ) -> TokenPair:
        access_token = f"at_{self.token_factory()}"
        refresh_token = f"rt_{self.token_factory()}"
        access_expires_at = min(
            now + timedelta(minutes=self.settings.ACCESS_TOKEN_EXPIRE_MINUTES),
            user_session.absolute_expires_at,
        )
        refresh_expires_at = min(
            now + timedelta(days=self.settings.REFRESH_TOKEN_EXPIRE_DAYS),
            user_session.absolute_expires_at,
        )
        user_session.access_token_hash = hash_session_token(access_token)
        user_session.access_expires_at = access_expires_at
        self.repository.add_refresh_token(
            SessionRefreshToken(
                session_id=user_session.id,
                token_hash=hash_session_token(refresh_token),
                generation=next_generation,
                created_at=now,
                expires_at=refresh_expires_at,
            )
        )
        return TokenPair(
            session_id=UUID(str(user_session.session_uuid)),
            access_token=access_token,
            refresh_token=refresh_token,
            access_expires_at=to_api_utc(access_expires_at),
            refresh_expires_at=to_api_utc(refresh_expires_at),
        )

    def _enforce_session_limit(self, user_id: int, *, now: datetime) -> int:
        active_sessions = self.repository.lock_active_sessions(user_id)
        current_sessions: list[UserSession] = []
        for user_session in active_sessions:
            if user_session.absolute_expires_at <= now:
                self.repository.expire_session_family(user_session, now=now)
            else:
                current_sessions.append(user_session)

        excess = max(0, len(current_sessions) - self.settings.AUTH_MAX_ACTIVE_SESSIONS + 1)
        for user_session in current_sessions[:excess]:
            self.repository.revoke_session_family(
                user_session,
                now=now,
                reason="session_limit",
            )
        return excess

    def _session_snapshot(
        self,
        user_session: UserSession,
        *,
        actor: ActorContext,
        now: datetime,
    ) -> SessionSnapshot:
        status = SessionStatus(user_session.status)
        if status == SessionStatus.ACTIVE and user_session.absolute_expires_at <= now:
            status = SessionStatus.EXPIRED
        return SessionSnapshot(
            id=UUID(str(user_session.session_uuid)),
            status=status,
            current=user_session.id == actor.session_id,
            created_at=to_api_utc(user_session.created_at),
            access_expires_at=to_api_utc(user_session.access_expires_at),
            absolute_expires_at=to_api_utc(user_session.absolute_expires_at),
            ip_address=user_session.ip_address,
            user_agent=user_session.user_agent,
            revoked_at=to_api_utc(user_session.revoked_at),
        )

    @staticmethod
    def _validate_token_shape(token: str) -> None:
        if not 32 <= len(token) <= 512:
            raise AuthenticationError()
