"""Short-code generation.

Produces 7-character base62 codes from a cryptographically secure source, and knows which codes
are forbidden. The choice of *random* codes over a monotonic counter is deliberate: a counter is
denser but yields sequential, guessable ids that make the whole corpus of links enumerable — a
privacy and scraping risk. Random codes trade that away for the rare collision, which is
resolved cheaply by a UNIQUE constraint plus retry at the storage layer.
"""

from __future__ import annotations

import secrets

from app.config import RESERVED_CODES

# base62 alphabet. No look-alike stripping (0/O, 1/l): codes are machine-generated and never
# hand-transcribed, so readability buys nothing and shrinking the alphabet only shrinks the
# keyspace. 62**7 ≈ 3.5e12 keeps collisions rare at MVP volumes.
_ALPHABET = "0123456789abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ"
_CODE_LENGTH = 7


def generate_code() -> str:
    """Generate one random, non-reserved base62 code.

    Uses ``secrets`` rather than ``random`` because codes are effectively identifiers in a
    shared namespace: a predictable PRNG would make them guessable, reintroducing the
    enumeration risk that random generation exists to avoid.

    Returns:
        A 7-character base62 string guaranteed not to be a reserved route name. Uniqueness
        against existing rows is *not* checked here — that race is resolved in the database
        (UNIQUE + retry), not in application code.
    """
    while True:
        code = "".join(secrets.choice(_ALPHABET) for _ in range(_CODE_LENGTH))
        # Reject reserved words rather than hoping the odds save us: excluding them costs one
        # comparison and removes the entire class of "a code shadowed /metrics" bug.
        if code not in RESERVED_CODES:
            return code
