"""F-262's known failure signature for the full measurement-session tests.

QE ruling (F-631, via the CM): narrow the xfail NOW.
  (1) every stage before filter verification must pass (the measurement,
      the IR files, the filter-gen output; the post-hoc tests check them);
  (2) xfail ONLY F-262's exact signature, in code: the session ends in
      "error" with the F-631 text "Filter verification failed: ..." and
      EVERY failed check is the minimum-phase check (F-262's check);
  (3) strict: the tests use @pytest.mark.xfail(strict=True,
      raises=F262Signature), so any other failure FAILS and an unexpected
      pass turns red (then the xfail goes, and the test asserts the deploy).
The F-614 skip budget does not count xfails, hence the narrow signature.
"""

PREFIX = "Filter verification failed: "
F262_CHECK = "minimum phase:"
XFAIL_REASON = ("F-262: the session's filters fail ONLY the minimum-phase "
                "check (raw room IR as correction filter; F-631 fix pending)")


class F262Signature(Exception):
    """The session failed exactly as F-262 predicts (and nothing else)."""


def failed_checks(error_message: str) -> list[tuple[str, str]] | None:
    """(channel, failure) pairs from the F-631 error text, or None if the
    text is not a filter-verification failure in that format."""
    if not isinstance(error_message, str) or not error_message.startswith(PREFIX):
        return None
    out = []
    for part in error_message[len(PREFIX):].split(" | "):
        channel, sep, rest = part.partition(": ")
        if not sep or not rest:
            return None
        out.extend((channel, f.strip()) for f in rest.split("; "))
    return out or None


def raise_if_f262(status: dict) -> None:
    """Raise F262Signature iff the session ended with F-262's signature."""
    if (status or {}).get("state") != "error":
        return
    checks = failed_checks(status.get("error_message"))
    if checks and all(f.startswith(F262_CHECK) for _, f in checks):
        raise F262Signature(status["error_message"])
