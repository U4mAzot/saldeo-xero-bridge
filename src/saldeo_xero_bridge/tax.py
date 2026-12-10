"""Polish VAT rates and their mapping to Xero tax types.

Xero tax types are organisation specific (each org defines its own tax rates), so the
mapping always comes from configuration. An unmapped rate is a validation error: the
bridge never guesses a tax type.
"""

from __future__ import annotations

from saldeo_xero_bridge.errors import ValidationError

# Canonical codes used in configuration and in the document model.
KNOWN_RATES = ("23", "22", "8", "7", "5", "4", "3", "0", "zw", "np", "oo")

_ALIASES = {
    "zw.": "zw",
    "zwolniony": "zw",
    "zwolnione": "zw",
    "exempt": "zw",
    "np.": "np",
    "nie podlega": "np",
    "niepodlega": "np",
    "outside scope": "np",
    "o.o.": "oo",
    "o.o": "oo",
    "odwrotne obciazenie": "oo",
    "reverse charge": "oo",
    "reverse_charge": "oo",
}


def normalize_vat_rate(raw: str) -> str:
    """Normalise how a VAT rate is written: '23%', '23.00', '0,23' -> '23'; 'ZW', 'zw.' -> 'zw'.

    >>> normalize_vat_rate("23%")
    '23'
    >>> normalize_vat_rate("0.08")
    '8'
    >>> normalize_vat_rate("ZW")
    'zw'
    """
    text = raw.strip().lower().replace("%", "").replace(",", ".").strip()
    if text in _ALIASES:
        return _ALIASES[text]
    try:
        number = float(text)
    except ValueError:
        return text
    if 0 < number < 1:  # written as a fraction, e.g. 0.23
        number *= 100
    if number == int(number):
        return str(int(number))
    return f"{number:g}"


def tax_type_for(rate: str, direction: str, mapping: dict[str, dict[str, str]]) -> str:
    """Return the Xero tax type for a VAT rate, or raise ValidationError when it is not configured."""
    code = normalize_vat_rate(rate)
    table = mapping.get(direction, {})
    if code not in table:
        configured = ", ".join(sorted(table)) or "none"
        raise ValidationError(
            f"VAT rate '{rate}' ({direction}) has no Xero tax type in the configuration "
            f"(configured: {configured}). Add it under tax_types.{direction}."
        )
    return table[code]
