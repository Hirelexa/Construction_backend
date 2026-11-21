"""A small deny list of the most common passwords, plus patterns that are trivially guessed.

Compared in lower case. Trailing digits and symbols are stripped before the lookup, so "Password1!"
and "password123456" are both caught. Breached-password checking (HIBP k-anonymity) is a stage-2
improvement; see docs/AUTH_REQUIREMENTS.md section 4.
"""

COMMON_PASSWORDS: frozenset[str] = frozenset(
    {
        "password",
        "passw0rd",
        "p@ssw0rd",
        "p@ssword",
        "pass",
        "welcome",
        "letmein",
        "login",
        "admin",
        "administrator",
        "root",
        "changeme",
        "change-me",
        "default",
        "secret",
        "qwerty",
        "qwertyuiop",
        "qwertyuiopasdfghjkl",
        "asdfghjkl",
        "zxcvbnm",
        "1qaz2wsx",
        "1q2w3e4r",
        "iloveyou",
        "monkey",
        "dragon",
        "master",
        "sunshine",
        "princess",
        "football",
        "baseball",
        "superman",
        "batman",
        "trustno",
        "trustno1",
        "freedom",
        "whatever",
        "shadow",
        "michael",
        "jennifer",
        "charlie",
        "access",
        "starwars",
        "computer",
        "internet",
        "hello",
        "abc",
        "abcdef",
        "construction",
        "constructionos",
        "company",
        "demo",
        "test",
        "testing",
        "user",
        "temp",
        "guest",
        "service",
        "support",
        "system",
    }
)

# Runs that are trivially guessed. A password that is a slice of one of these is rejected.
SEQUENCES: tuple[str, ...] = (
    "01234567890123456789",
    "abcdefghijklmnopqrstuvwxyz",
    "qwertyuiopasdfghjklzxcvbnm",
    "zyxwvutsrqponmlkjihgfedcba",
    "09876543210987654321",
)
