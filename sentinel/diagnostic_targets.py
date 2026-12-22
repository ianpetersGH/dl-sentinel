"""Operator-approved numeric diagnostic targets, including public-IP rooms."""

import ipaddress


def approved_target(value, config):
    if not isinstance(value, str):
        return False
    try:
        address = ipaddress.ip_address(value)
    except ValueError:
        return False
    if address.is_unspecified or address.is_multicast:
        return False
    # No DNS lookup: a supplied hostname cannot change its destination later.
    approved = [d.ip for d in config.devices] + list(config.web.diagnostic_targets)
    for target in approved:
        try:
            if address in ipaddress.ip_network(target, strict=False):
                return True
        except (ValueError, TypeError):
            continue
    return False
