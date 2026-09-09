"""Full-pass social preparation, before strategy execution and record capture."""
from . import confluence


def prepare_social_context(scanner, trader, kolbook, audit, log):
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
    return errors
