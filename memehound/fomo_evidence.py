"""Not part of the public version: evidence from a private data feed."""
DEFAULT_FRESHNESS_S = 300.0


def source_label(store_source: str) -> str:
    named = {"trending": "fomo:trending", "graduated": "fomo:graduated", "most-held": "fomo:most-held"}
    return named.get(str(store_source or ""), "fomo:ranked-list")


class FomoEvidenceAttacher:
    def __init__(self, *args, **kwargs):
        raise RuntimeError("category2.fomo_evidence needs a data feed that is not part of the public "
                           "version; set it to false")
