"""Account, IP, and reauthentication throttling helpers for AuthService."""

from __future__ import annotations

import math
from datetime import datetime, timedelta
from typing import NoReturn

from app.core.security import PasswordOperationCapacityError, hash_auth_throttle_key
from app.domain.auth import RequestContext
from app.domain.enums import LoginThrottleScope
from app.domain.errors import AuthenticationRateLimitedError
from app.models.auth_login_throttle import AuthLoginThrottle
from app.models.user import User


class AuthThrottleMixin:
    """Rate-limiting and reauthentication throttle bucket management."""

    def _check_login_attempt_allowed(
        self,
        buckets: tuple[tuple[LoginThrottleScope, str], ...],
        *,
        now: datetime,
    ) -> None:
        """Atomically inspect completed-failure blocks before verification."""
        try:
            retry_after = 0
            for scope, key_hash in sorted(
                buckets,
                key=lambda item: (item[0].value, item[1]),
            ):
                throttle = self.repository.lock_or_create_throttle(
                    scope,
                    key_hash,
                    now=now,
                )
                self._reset_login_throttle_if_elapsed(throttle, now=now)
                if throttle.blocked_until is not None and throttle.blocked_until > now:
                    retry_after = max(
                        retry_after,
                        math.ceil((throttle.blocked_until - now).total_seconds()),
                    )
                else:
                    max_failures, block_seconds = self._login_throttle_policy(scope)
                    if throttle.failed_count >= max_failures:
                        throttle.blocked_until = now + timedelta(seconds=block_seconds)
                        throttle.updated_at = now
                        retry_after = max(retry_after, block_seconds)

            if retry_after:
                self.db.commit()
                raise AuthenticationRateLimitedError(retry_after_seconds=max(1, retry_after))

            self.db.commit()
        except Exception:
            self.db.rollback()
            raise

    def _record_login_failure(
        self,
        buckets: tuple[tuple[LoginThrottleScope, str], ...],
        *,
        now: datetime,
    ) -> None:
        for scope, key_hash in sorted(buckets, key=lambda item: (item[0].value, item[1])):
            max_failures, block_seconds = self._login_throttle_policy(scope)
            throttle = self.repository.lock_or_create_throttle(
                scope,
                key_hash,
                now=now,
            )
            self._reset_login_throttle_if_elapsed(throttle, now=now)
            throttle.failed_count += 1
            if throttle.failed_count >= max_failures and not (
                throttle.blocked_until is not None and throttle.blocked_until > now
            ):
                throttle.blocked_until = now + timedelta(seconds=block_seconds)
            throttle.updated_at = now

    def _clear_successful_account_throttle(
        self,
        buckets: tuple[tuple[LoginThrottleScope, str], ...],
        *,
        now: datetime,
    ) -> None:
        for scope, key_hash in sorted(buckets, key=lambda item: (item[0].value, item[1])):
            if scope not in {
                LoginThrottleScope.ACCOUNT,
                LoginThrottleScope.REAUTH_ACCOUNT,
            }:
                continue
            self.repository.lock_or_create_throttle(scope, key_hash, now=now)
            self.repository.clear_throttle(scope, key_hash)

    def _record_password_change_failure(
        self,
        *,
        user: User,
        buckets: tuple[tuple[LoginThrottleScope, str], ...],
        context: RequestContext,
        now: datetime,
    ) -> None:
        self.record_reauthentication_failure(
            user=user,
            buckets=buckets,
            context=context,
            now=now,
            action="AUTH_PASSWORD_CHANGE_FAILED",
            description="Current password verification failed",
        )

    # Re-entering the password while signed in (change password, delete account) shares
    # one set of throttle buckets, so guessing through one action cannot bypass the limit
    # set by the other. These three are the public face of that for other services.

    def begin_reauthentication(
        self,
        *,
        username: str,
        context: RequestContext,
        now: datetime,
    ) -> tuple[tuple[LoginThrottleScope, str], ...]:
        """Refuse with 429 while the account or IP is blocked; otherwise return the buckets.

        Commits on its own, like the login check it wraps, so the caller must not hold row
        locks it still needs across this call.
        """
        buckets = self._reauthentication_buckets(username, context)
        self._check_login_attempt_allowed(buckets, now=now)
        return buckets

    def record_reauthentication_failure(
        self,
        *,
        user: User,
        buckets: tuple[tuple[LoginThrottleScope, str], ...],
        context: RequestContext,
        now: datetime,
        action: str,
        description: str,
    ) -> None:
        """Count the failure and commit its audit event before the caller rolls back."""
        self._record_login_failure(buckets, now=now)
        self.audit.append(
            action=action,
            result="FAIL",
            actor_user_id=user.id,
            target_user_id=user.id,
            resource_id=str(user.user_uuid),
            context_ip_address=self._safe_ip(context),
            context_user_agent=self._safe_user_agent(context),
            description=description,
        )
        self.db.commit()

    def clear_reauthentication_throttle(
        self,
        *,
        buckets: tuple[tuple[LoginThrottleScope, str], ...],
        now: datetime,
    ) -> None:
        """A correct password resets the account bucket; the IP bucket keeps counting."""
        self._clear_successful_account_throttle(buckets, now=now)

    def _reject_password_capacity_exhaustion(
        self,
        *,
        cause: PasswordOperationCapacityError,
    ) -> NoReturn:
        """Release current locks and fail without recording an unverified attempt."""
        self.db.rollback()
        raise AuthenticationRateLimitedError(retry_after_seconds=1) from cause

    def _reset_login_throttle_if_elapsed(
        self,
        throttle: AuthLoginThrottle,
        *,
        now: datetime,
    ) -> None:
        window_elapsed = now - throttle.window_started_at >= timedelta(
            seconds=self.settings.AUTH_LOGIN_WINDOW_SECONDS
        )
        active_block = throttle.blocked_until is not None and throttle.blocked_until > now
        block_elapsed = throttle.blocked_until is not None and throttle.blocked_until <= now
        if block_elapsed or (window_elapsed and not active_block):
            throttle.failed_count = 0
            throttle.window_started_at = now
            throttle.blocked_until = None
            throttle.updated_at = now

    def _login_throttle_policy(self, scope: LoginThrottleScope) -> tuple[int, int]:
        if scope == LoginThrottleScope.ACCOUNT:
            return (
                self.settings.AUTH_LOGIN_ACCOUNT_MAX_FAILURES,
                self.settings.AUTH_LOGIN_ACCOUNT_BLOCK_SECONDS,
            )
        if scope == LoginThrottleScope.IP:
            return (
                self.settings.AUTH_LOGIN_IP_MAX_FAILURES,
                self.settings.AUTH_LOGIN_IP_BLOCK_SECONDS,
            )
        if scope == LoginThrottleScope.REAUTH_ACCOUNT:
            return (
                self.settings.AUTH_REAUTH_ACCOUNT_MAX_FAILURES,
                self.settings.AUTH_REAUTH_BLOCK_SECONDS,
            )
        if scope == LoginThrottleScope.REAUTH_IP:
            return (
                self.settings.AUTH_REAUTH_IP_MAX_FAILURES,
                self.settings.AUTH_REAUTH_BLOCK_SECONDS,
            )
        raise ValueError(f"Unsupported login throttle scope: {scope}")

    def _consume_registration_attempt(self, context: RequestContext) -> None:
        ip_address = self._safe_ip(context)
        if not ip_address:
            return

        scope = LoginThrottleScope.REGISTRATION_IP
        key_hash = hash_auth_throttle_key(
            self.settings.SECRET_KEY,
            scope.value,
            ip_address,
        )
        bucket = ((scope, key_hash),)
        try:
            now = self._now()
            blocked_until = self.repository.get_blocked_until(bucket, now=now)
            if blocked_until is not None:
                retry_after = max(1, math.ceil((blocked_until - now).total_seconds()))
                raise AuthenticationRateLimitedError(retry_after_seconds=retry_after)

            throttle = self.repository.lock_or_create_throttle(scope, key_hash, now=now)
            window = timedelta(seconds=self.settings.AUTH_REGISTRATION_WINDOW_SECONDS)
            active_block = throttle.blocked_until is not None and throttle.blocked_until > now
            block_elapsed = throttle.blocked_until is not None and throttle.blocked_until <= now
            if block_elapsed or (now - throttle.window_started_at >= window and not active_block):
                throttle.failed_count = 0
                throttle.window_started_at = now
                throttle.blocked_until = None
            if throttle.blocked_until is not None and throttle.blocked_until > now:
                retry_after = max(
                    1,
                    math.ceil((throttle.blocked_until - now).total_seconds()),
                )
                raise AuthenticationRateLimitedError(retry_after_seconds=retry_after)
            throttle.failed_count += 1
            if throttle.failed_count >= self.settings.AUTH_REGISTRATION_MAX_ATTEMPTS:
                throttle.blocked_until = now + timedelta(
                    seconds=self.settings.AUTH_REGISTRATION_BLOCK_SECONDS
                )
            throttle.updated_at = now
            self.db.commit()
        except Exception:
            self.db.rollback()
            raise

    def _login_buckets(
        self,
        username: str,
        context: RequestContext,
    ) -> tuple[tuple[LoginThrottleScope, str], ...]:
        account_value = username.casefold()
        buckets: list[tuple[LoginThrottleScope, str]] = [
            (
                LoginThrottleScope.ACCOUNT,
                hash_auth_throttle_key(
                    self.settings.SECRET_KEY,
                    LoginThrottleScope.ACCOUNT.value,
                    account_value,
                ),
            )
        ]
        ip_address = self._safe_ip(context)
        if ip_address:
            buckets.append(
                (
                    LoginThrottleScope.IP,
                    hash_auth_throttle_key(
                        self.settings.SECRET_KEY,
                        LoginThrottleScope.IP.value,
                        ip_address,
                    ),
                )
            )
        return tuple(buckets)

    def _reauthentication_buckets(
        self,
        username: str,
        context: RequestContext,
    ) -> tuple[tuple[LoginThrottleScope, str], ...]:
        account_value = username.casefold()
        buckets: list[tuple[LoginThrottleScope, str]] = [
            (
                LoginThrottleScope.REAUTH_ACCOUNT,
                hash_auth_throttle_key(
                    self.settings.SECRET_KEY,
                    LoginThrottleScope.REAUTH_ACCOUNT.value,
                    account_value,
                ),
            )
        ]
        ip_address = self._safe_ip(context)
        if ip_address:
            buckets.append(
                (
                    LoginThrottleScope.REAUTH_IP,
                    hash_auth_throttle_key(
                        self.settings.SECRET_KEY,
                        LoginThrottleScope.REAUTH_IP.value,
                        ip_address,
                    ),
                )
            )
        return tuple(buckets)
