"""Fictitious tokens, at least one for each shape in ``evalwright.security.secrets``.

Each is put together here at run time, so that no complete token-shaped literal is committed.
"""

_LOWER = "abcdefghijklmnopqrstuvwxyz"
_MIXED = "Fake0Example1" * 8


def _pem(label: str) -> str:
    dashes = "-" * 5
    lines = [f"{dashes}BEGIN {label}{dashes}", _MIXED[:64], _MIXED[:20], f"{dashes}END {label}"]
    return "\n".join(lines) + dashes


# (shape name, token)
FAKE_TOKENS: list[tuple[str, str]] = [
    *(("github", f"gh{kind}_" + _MIXED[:36]) for kind in "oprsu"),
    ("github-fine-grained", "github_" + "pat_" + _MIXED[:22] + "_" + _MIXED[:59]),
    ("gitlab", "glpat" + "-" + _MIXED[:20]),
    ("gitlab", "glpat" + "-" + _MIXED[:27] + ".01." + _LOWER[:9]),
    ("anthropic", "sk-" + "ant-" + "api03-" + _MIXED[:40] + "-_" + _MIXED[:40]),
    ("openai", "sk-" + _MIXED[:48]),
    *(
        ("openai", "sk-" + f"{kind}-" + _MIXED[:40] + "_-" + _MIXED[:40])
        for kind in ("proj", "svcacct", "admin")
    ),
    ("aws-access-key-id", "AK" + "IA" + _LOWER[:16].upper()),
    ("aws-access-key-id", "AS" + "IA" + _LOWER[:16].upper()),
    ("google-api-key", "AI" + "za" + _MIXED[:35]),
    ("google-oauth", "ya" + "29." + _MIXED[:60]),
    ("google-oauth", "ya" + "29." + "c." + _MIXED[:60]),
    ("slack", "xo" + "xb-" + "0" * 12 + "-" + _MIXED[:24]),
    ("slack", "xa" + "pp-" + "1-" + _MIXED[:24]),
    ("stripe", "sk_" + "live_" + _MIXED[:24]),
    ("stripe", "rk_" + "test_" + _MIXED[:24]),
    ("npm", "np" + "m_" + _MIXED[:36]),
    ("pypi", "py" + "pi-" + "AgE" + _MIXED[:80]),
    ("hugging-face", "h" + "f_" + _MIXED[:34]),
    ("jwt", ".".join(["ey" + "J" + _MIXED[:20], "ey" + "J" + _MIXED[:40], _MIXED[:43]])),
    *(
        ("private-key", _pem(kind + "PRIVATE" + " KEY" + suffix))
        for kind, suffix in [("", ""), ("RSA ", ""), ("OPENSSH ", ""), ("PGP ", " BLOCK")]
    ),
]

# (shape name, how its tokens start), at least one for each shape.
TOKEN_PREFIXES: list[tuple[str, str]] = [
    ("github", "ghp_"),
    ("github-fine-grained", "github_pat_"),
    ("gitlab", "glpat-"),
    ("anthropic", "sk-ant-"),
    ("openai", "sk-"),
    ("openai", "sk-proj-"),
    ("aws-access-key-id", "AKIA"),
    ("google-api-key", "AIza"),
    ("google-oauth", "ya29."),
    ("slack", "xoxb-"),
    ("stripe", "sk_live_"),
    ("npm", "npm_"),
    ("pypi", "pypi-AgE"),
    ("hugging-face", "hf_"),
    ("jwt", "eyJ"),
    ("private-key", "-----BEGIN "),
    ("private-key", "-----BEGIN " + "PRIVATE" + " KEY-----"),
]
