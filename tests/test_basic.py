from collections.abc import Callable
from datetime import timedelta
from unittest.mock import patch

import pytest
from django.contrib.auth.models import User
from django.test import Client
from django.urls import reverse
from django.utils import timezone
from pytest_djangoapp.fixtures.messages import DjangoappMessageStorage

from sitegate import settings
from sitegate.models import EmailConfirmation, BlacklistedDomain
from sitegate.signup_flows.base import SignupFlow
from sitegate.signup_flows.modern import ModernSignup


@pytest.fixture
def url_verify_email() -> Callable[[str], str]:
    return lambda code: reverse("verify_email", args=[code])


def test_verify_email(
        user: User, request_client: Callable[..., Client],
        messages: DjangoappMessageStorage, url_verify_email: Callable[[str], str],
) -> None:
    result = request_client().get(url_verify_email("42"))

    headers = getattr(result, 'headers', None)
    if headers is None:
        # pre Django 3.2
        location = result._headers['location'][1]
    else:
        location = headers['location']

    assert location.endswith('/')
    assert len(messages) == 1
    assert 'Unable to verify' in messages

    user.is_active = False
    user.save()
    confirmation = EmailConfirmation.add(user)

    request_client().get(url_verify_email(confirmation.code))

    assert 'successfully verified' in messages
    assert len(messages) == 2
    user.refresh_from_db()
    assert user.is_active
    confirmation.refresh_from_db()
    assert confirmation.expired
    assert confirmation.time_accepted


def test_activation_expires_only_same_users_codes(user: User, user_create: Callable[..., User]) -> None:
    confirmation = EmailConfirmation.add(user)
    spare = EmailConfirmation.add(user)
    other = EmailConfirmation.add(user_create())

    assert confirmation.activate()

    assert not EmailConfirmation.is_valid(spare.code)
    assert EmailConfirmation.is_valid(other.code)

    user.is_active = False
    user.save()
    assert not spare.activate()
    user.refresh_from_db()
    assert not user.is_active
    spare.refresh_from_db()
    assert spare.expired
    assert spare.time_accepted is None


def test_reject_old_confirmation(
        user: User, request_client: Callable[..., Client],
        messages: DjangoappMessageStorage, url_verify_email: Callable[[str], str],
) -> None:
    user.is_active = False
    user.save()
    old = EmailConfirmation.add(user)
    old.time_created -= timedelta(days=3)
    old.save()
    fresh = EmailConfirmation.add(user)

    request_client().get(url_verify_email(old.code))

    assert "Unable to verify" in messages
    user.refresh_from_db()
    assert not user.is_active
    assert not EmailConfirmation.is_valid(old.code)
    assert EmailConfirmation.is_valid(fresh.code)


def test_confirmation_timeout(user: User, monkeypatch: pytest.MonkeyPatch) -> None:
    confirmation = EmailConfirmation.add(user)
    confirmation.time_created -= timedelta(hours=2)
    confirmation.save()
    assert EmailConfirmation.is_valid(confirmation.code)

    monkeypatch.setattr(settings, "SIGNUP_VERIFY_EMAIL_TIMEOUT", 3600)

    assert not EmailConfirmation.is_valid(confirmation.code)
    assert not confirmation.activate()


def test_activation_rollback(user: User) -> None:
    confirmation = EmailConfirmation.add(user)
    spare = EmailConfirmation.add(user)

    with (
        patch.object(User, "save", side_effect=RuntimeError("save failed")),
        pytest.raises(RuntimeError, match="save failed"),
    ):
        confirmation.activate()

    assert EmailConfirmation.is_valid(confirmation.code)
    assert EmailConfirmation.is_valid(spare.code)


def test_cleanup_abandoned_signups() -> None:
    now = timezone.now()
    old = now - timedelta(days=10)

    def add_code(user: User, *, days: int = 10, accepted: bool = False) -> None:
        code = EmailConfirmation.add(user)
        code.time_created = now - timedelta(days=days)
        code.time_accepted = old if accepted else None
        code.expired = accepted
        code.save()

    abandoned = User.objects.create(username="abandoned", is_active=False)
    add_code(abandoned)
    add_code(abandoned, days=8)
    add_code(User.objects.create(username="active", is_active=True))
    add_code(User.objects.create(username="returning", is_active=False, last_login=old))
    User.objects.create(username="no-code", is_active=False)
    suspended = User.objects.create(username="suspended", is_active=False)
    add_code(suspended, accepted=True)
    add_code(suspended, days=9)
    recent = User.objects.create(username="recent", is_active=False)
    add_code(recent)
    add_code(recent, days=5)

    assert EmailConfirmation.cleanup(ago=7) == 1
    assert not EmailConfirmation.objects.filter(user=abandoned).exists()
    assert set(User.objects.values_list("username", flat=True)) == {
        "active", "returning", "no-code", "suspended", "recent",
    }
    assert EmailConfirmation.cleanup(ago=7) == 0


def test_cleanup_keeps_valid_codes(user: User, monkeypatch: pytest.MonkeyPatch) -> None:
    user.is_active = False
    user.save()
    code = EmailConfirmation.add(user)
    code.time_created -= timedelta(days=10)
    code.save()
    monkeypatch.setattr(settings, "SIGNUP_VERIFY_EMAIL_TIMEOUT", 14 * 86400)

    assert EmailConfirmation.cleanup(ago=7) == 0
    assert EmailConfirmation.is_valid(code.code)


@pytest.mark.parametrize("ago", [0, -1, True])
def test_cleanup_requires_positive_days(ago: int) -> None:

    with pytest.raises(ValueError, match="positive integer"):
        EmailConfirmation.cleanup(ago=ago)


def test_is_blacklisted():

    domain = BlacklistedDomain(domain='denied1.com', enabled=False)
    assert 'denied1.com' in f'{domain}'

    BlacklistedDomain.objects.bulk_create([
        domain,
        BlacklistedDomain(domain='denied2.com', enabled=True),
        BlacklistedDomain(domain='denied3.com', enabled=True),
        BlacklistedDomain(domain='denied4.co.uk', enabled=True)
    ])

    assert not BlacklistedDomain.is_blacklisted('example1@denied1.com')
    assert BlacklistedDomain.is_blacklisted('example2@denied2.com')
    assert BlacklistedDomain.is_blacklisted('example3@some.denied3.com')
    assert BlacklistedDomain.is_blacklisted('example3@some.denied3.COM')
    assert not BlacklistedDomain.is_blacklisted('example4@co.uk')
    assert BlacklistedDomain.is_blacklisted('example4@denied4.co.UK')
    assert BlacklistedDomain.is_blacklisted('example4@some.Denied4.co.UK')

    # The last domain component is checked, malformed emails are safe.
    BlacklistedDomain.objects.create(domain='uk', enabled=True)
    assert BlacklistedDomain.is_blacklisted('example5@some.denied4.co.uk')
    assert not BlacklistedDomain.is_blacklisted('not-an-email')


class TestGenericSignupFlow:

    def test_init_exception(self):

        with pytest.raises(NotImplementedError):
            SignupFlow()

    def test_getflow_name(self):
        assert ModernSignup.get_flow_name() == 'ModernSignup'
