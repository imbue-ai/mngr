from imbue.imbue_common.public_email_domains import HAND_KEPT_PUBLIC_EMAIL_DOMAINS
from imbue.imbue_common.public_email_domains import PUBLIC_EMAIL_DOMAINS


def test_every_domain_kept_by_hand_is_public_whether_or_not_a_copied_list_names_it() -> None:
    # A copied list can lose a domain at any refresh, and that must never make it grantable.
    assert HAND_KEPT_PUBLIC_EMAIL_DOMAINS <= PUBLIC_EMAIL_DOMAINS
