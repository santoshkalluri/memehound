"""Full-pass social preparation, before strategy execution and record capture."""
import time

from . import confluence


def prepare_social_context(scanner, trader, kolbook, audit, log,
                           kol_presence=None):
    errors = 0
    try:
        kolbook.poll(scanner.tokens, trader.shadow, audit)
    except Exception:
        errors += 1
    try:
        count = confluence.annotate(scanner.tokens, trader.shadow.marks,
                                   scanner.v2hot.mints())
        if count:
            log(f"confluence: {count} token(s) with 2+ signal families active")
    except Exception:
        errors += 1
    # Category 3 part 2b: per coin, which KOL-tagged wallets are in, when
    # they bought, whether they are still in; the insider tag or "not
    # available". Record/card/trace only — no decision reads it.
    if kol_presence is not None:
        try:
            from .field_provenance import write_fields
            now = time.time()
            for mint, tok in list(scanner.tokens.items()):
                write_fields(tok, {"kol_in": kol_presence.for_mint(mint),
                                   "insider_in": kol_presence.insiders_for(
                                       mint)},
                             source="kol", received_at=now, now=now,
                             allow_zero=("kol_in", "insider_in"))
        except Exception:
            errors += 1
    return errors
