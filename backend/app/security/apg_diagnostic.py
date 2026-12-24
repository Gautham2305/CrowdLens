"""Immutable admission values for the private APG diagnostic."""

import uuid
from pathlib import Path
from urllib.parse import urlsplit

APG_HOST = "apg.crowdlens.invalid"
APG_ORIGIN = f"https://{APG_HOST}"
APG_REVISION = "f14b2490a6728cda85fd7feafbd148b3c3eaf038"
APG_ARCHIVE_SHA256 = "5fb055154dddf1968c66cd07dd948a73d215727d5dad084b6ee66049b0fc3088"
APG_V1_SHA256 = "cb50dd973c0bdec9be7c4bc6fd4b1ae1068a7c069824a6c5c91c2b86f42b8d61"
APG_PROPOSED_SEAL_SHA256 = "171911d3708d410d0bce0b2047e9e91503c9b9501586f7c48e4b0c7c835e1067"
APG_DISCOVERY = f"{APG_ORIGIN}/patterns/disclosure/disclosure-pattern.html"
APG_EXECUTION = f"{APG_ORIGIN}/patterns/tabs/examples/tabs-manual.html"
APG_STAGES = {(APG_DISCOVERY, 6): "A", (APG_EXECUTION, 4): "B", (APG_DISCOVERY, 2): "C"}
APG_HISTORICAL_MICROS = 1_055_821
APG_HISTORICAL_SONNET_HOLD_MICROS = 28_880
APG_NEW_CAP_MICROS = 719_520
APG_COMBINED_CAP_MICROS = APG_HISTORICAL_MICROS + APG_NEW_CAP_MICROS
APG_FINANCIAL_APPROVAL = Path("/study-control/apg-financial-approval.json")
APG_COVERAGE_APPROVAL = Path("/study-control/apg-coverage-approval.json")
APG_STOP_FILE = Path("/study-control/STOP")
APG_HELDOUT = f"{APG_ORIGIN}/patterns/slider/slider-pattern.html"
APG_SWITCH_PREFIX = "/patterns/library/"
APG_SWITCH_ENTRY = f"{APG_ORIGIN}{APG_SWITCH_PREFIX}index.html"
APG_SWITCH_SEAL = "8746e927faab9a026369cdeb87438f4d523e4cf0ca2a11bae1a442197b06bcc8"
APG_SWITCH_PRIOR_RUNS = (
    "1007d34c-4eb0-5eae-b2f8-28959e3bd017", "3b6cabb3-13c3-550f-9608-5bef7b2a8cef",
    "6694dc88-83e3-596f-ac60-2c223c0d0a2e",
)
APG_SWITCH_PRIOR_MICROS = 307_717
APG_SWITCH_MAX_NEW = 853_220
APG_SWITCH_COMBINED = APG_HISTORICAL_MICROS + APG_SWITCH_PRIOR_MICROS + APG_SWITCH_MAX_NEW
APG_SWITCH_FILES = {
    "illustrations.html": "3b2318eab58cfafd75cc20c14772732eee4a7eafe71f64395ccc7ef890e84da8",
    "index.html": "23de5de872700575ff5e21ac52551b2d6a8ba19a4ff0c20fcb65861752b28a00",
    "mark.png": "083d533eb45c69231ca633a4fe6ad908324d8330902f29cf8397ae0499bcd45a",
    "overview.html": "24b285517f66fdf2a4df7aea1d624f68aff9ae64bf95c47e676f491a977735c0",
    "search.html": "d7161a6a9915e112d2fbbaf43ca32ffb7b0703bcc88cbe007afc5458ae511046",
}
APG_LAYOUT_PREFIX = "/patterns/field/"
APG_LAYOUT_ENTRY = f"{APG_ORIGIN}{APG_LAYOUT_PREFIX}index.html"
APG_LAYOUT_SEAL = "8dfe88ef98109707e8db43e10e02a4e1cc5e6f774c6d1cc1ca0b530c5eea4a86"
APG_SWITCH_LIVE_RUN = "2ac7b81a-da0e-5b95-a5e4-6fa3b89b6667"
APG_LAYOUT_PRIOR_MICROS = 378_385
APG_LAYOUT_MAX_NEW = 796_120
APG_LAYOUT_COMBINED = APG_HISTORICAL_MICROS + APG_LAYOUT_PRIOR_MICROS + APG_LAYOUT_MAX_NEW
APG_WIKI_ENTRY = f"{APG_ORIGIN}/patterns/wiki/index.html"
APG_WIKI_SEAL = "b47b91283554146b7b91749c62fe0f0953688effaa118e0e6edcc94c3c1a9f58"
APG_WIKI_ADMISSION_KEY = "antigravity-apg-v2-continuation-L-resilience-v4"
APG_WIKI_SOURCE_SHA = "f161e81d0b25d6902ab259a5a8797c7a2a9abce3dc2d57e63d7a078100084028"
APG_LAYOUT_LIVE_RUN = "65c8344c-88b8-5746-9945-04e1fb32770c"
APG_WIKI_FAILED_RUN = "01558cd0-4d7c-5a4a-87f1-5020de485268"
APG_WIKI_PRIOR_MICROS = 550_078
APG_WIKI_MAX_NEW = 599_500
APG_WIKI_PERSONA_RESERVATION_MICROS = 417_000
APG_WIKI_COMBINED = APG_HISTORICAL_MICROS + APG_WIKI_PRIOR_MICROS + APG_WIKI_MAX_NEW
APG_PLAYGROUND_ENTRY = f"{APG_ORIGIN}/home"
APG_PLAYGROUND_ADMISSION_KEY = "antigravity-apg-real-world-playground-v1"
APG_PLAYGROUND_SEAL = "75f4e6755fa64c16301e821aa8d794f7826620cd2321f2f58497af0998fbc220"
APG_PLAYGROUND_COMBINED = 2_232_897
APG_PLAYGROUND_PERSONA_MICROS = 137_100
APG_PLAYGROUND_MAX_NEW = 419_020
APG_PLAYGROUND_FILES = {
    f"{APG_ORIGIN}/home": ("home.html", "document", "63d71f07d7e7243277cdb53338902616fe177fdaf9c10d11d1816620fd453dab"),
    f"{APG_ORIGIN}/clientdelay": ("clientdelay.html", "document", "2cf502199bdd7ba40dd105f64f85dd5ba80bb273d583017d770fe2e5c1c0dde0"),
    f"{APG_ORIGIN}/static/prism.js": ("static/prism.js", "script", "4ed5294a8de574445121b98a05a895987ab6f90c57e296c47e44e979f34013c7"),
    f"{APG_ORIGIN}/static/prism.css": ("static/prism.css", "stylesheet", "62ed0898dd0fee17ed7e0fcd8d8dd617c65ff0f190914e08e33d33b1fc4c2d28"),
    f"{APG_ORIGIN}/static/style.css": ("static/style.css", "stylesheet", "30a0fe2c5ddc550694c82b12cb8096411b9616d5487101c0f0323619603eef09"),
    "https://maxcdn.bootstrapcdn.com/bootstrap/4.0.0/css/bootstrap.min.css": ("bootstrap.css", "stylesheet", "2c0f3dcfe93d7e380c290fe4ab838ed8cadff1596d62697f5444be460d1f876d"),
    "https://code.jquery.com/jquery-3.2.1.min.js": ("jquery.js", "script", "87083882cc6015984eb0411a99d3981817f5dc5c90ba24f0940420c5548d82de"),
    "https://cdnjs.cloudflare.com/ajax/libs/font-awesome/4.7.0/css/font-awesome.min.css": ("fa.css", "stylesheet", "799aeb25cc0373fdee0e1b1db7ad6c2f6a0e058dfadaa3379689f583213190bd"),
    "https://cdnjs.cloudflare.com/ajax/libs/font-awesome/4.7.0/fonts/fontawesome-webfont.woff2?v=4.7.0": ("fa.woff2", "font", "2adefcbc041e7d18fcf2d417879dc5a09997aa64d675b7a3c4b6ce33da13f3fe"),
}
APG_LAYOUT_FILES = {
    "bulletin.html": "f16e5cca93e4209d774035055e59093c8a0974235866edf6bf17581f9aecd320",
    "handover.html": "e22f15b5c11e5f327a16dc3f071878be9ab986aef84b1f58bf6138abc659218d",
    "index.html": "fd2a47b8e44c9ce5ffcd2a599daf4524c5e45a26ac26df939cdf3a23af2f7c5f",
    "instruments.html": "7a29866818afb9f5e9e23cec1cd6b6b29b6344923122262052461161a82bca9d",
    "reference.html": "c8bcb4ea29f26f23783258da35bae1f02af563313f0b88573aa938e0ad680128",
    "station.html": "9355d83104e0fbec0100913eedebeb6d48d256d378c4bba945941d2989da52dd",
}
APG_CONTINUATION_STAGES = {(APG_DISCOVERY, 6): "A", (APG_DISCOVERY, 2): "C", (APG_HELDOUT, 3): "H"}
APG_CONTINUATION_FINANCE = Path("/study-control/continuation-finance.json")
APG_CONTINUATION_PRIOR_RUNS = (
    "6c9faf5e-bdef-5d09-9454-7876a449f9ee", "7686b936-5b27-51b6-90e5-6dcea72e75e0",
)
APG_CONTINUATION_PRIOR_PAID = 101_986
APG_CONTINUATION_COMBINED = 2_250_000
APG_CONTINUATION_MAX_NEW = 1_075_090
APG_CONTINUATION_LIMITS = {
    "claude-opus-5-5": (50_000, 4_096, 281_920),
    "claude-sonnet-5-5": (16_500, 700, 40_000),
    "claude-haiku-5-5": (12_000, 450, 1_425),
}
APG_CONTINUATION_COUNTS = {
    "A": (1, 0, 0),
    "C": (0, 5, 25),
    "H": (1, 6, 25),
    "J": (1, 13, 36),
    "K": (1, 12, 24),
    "L": (1, 9, 40),
    "M": (1, 3, 12),
}


def apg_stages(continuation: bool, switch_holdout: bool = False, layout_holdout: bool = False,
               wiki_workload: bool = False, playground_workload: bool = False):
    if playground_workload:
        return {(APG_PLAYGROUND_ENTRY, 2): "M"} if continuation and not any((switch_holdout, layout_holdout, wiki_workload)) else {}
    if wiki_workload:
        return {(APG_WIKI_ENTRY, 20): "L"} if continuation and not switch_holdout and not layout_holdout else {}
    if layout_holdout:
        return {(APG_LAYOUT_ENTRY, 5): "K"} if continuation and not switch_holdout else {}
    if switch_holdout:
        return {(APG_SWITCH_ENTRY, 5): "J"} if continuation else {}
    return APG_CONTINUATION_STAGES if continuation else APG_STAGES


def configured_apg_stages(settings):
    return apg_stages(settings.validation_apg_continuation, settings.validation_apg_switch_holdout,
                      settings.validation_apg_layout_holdout, getattr(settings, "validation_apg_wiki_workload", False),
                      getattr(settings, "validation_apg_playground_workload", False))


def wiki_resilience_run_id(org_id):
    return uuid.uuid5(uuid.NAMESPACE_URL, f"urn:crowdlens:run:{org_id}:interactive:{APG_WIKI_ADMISSION_KEY}")

# Count, input token ceiling, output token ceiling, uncached reservation in microdollars.
APG_MODEL_LIMITS = {
    "claude-opus-5-5": (1, 48_000, 4_096, 273_920),
    "claude-sonnet-5-5": (10, 16_500, 700, 40_000),
    "claude-haiku-5-5": (32, 12_000, 450, 1_425),
}

_ASSET_TYPES = {
    "document": {".html"},
    "script": {".js"},
    "stylesheet": {".css"},
    "font": {".woff", ".woff2", ".ttf"},
    "image": {".png", ".gif", ".jpg", ".jpeg", ".webp", ".svg", ".ico"},
}


def apg_asset_path(path: str, resource_type: str | None = None) -> bool:
    if not path.startswith("/") or any(mark in path for mark in ("%", "\\", ":", "//")):
        return False
    if any(not part or part.startswith(".") for part in path[1:].split("/")):
        return False
    suffix = Path(path).suffix.lower()
    if path.startswith("/images/"):
        return resource_type in {None, "image"} and suffix in _ASSET_TYPES["image"]
    if not path.startswith(("/patterns/", "/shared/", "/practices/", "/index.html")):
        return False
    return suffix in _ASSET_TYPES.get(resource_type, ()) if resource_type else any(
        suffix in suffixes for suffixes in _ASSET_TYPES.values())


def apg_request_allowed(url: str, method: str, resource_type: str) -> bool:
    try:
        parts = urlsplit(url)
        return (parts.scheme == "https" and parts.netloc == APG_HOST and not parts.query
                and method in {"GET", "HEAD"} and apg_asset_path(parts.path, resource_type))
    except ValueError:
        return False
