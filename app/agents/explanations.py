"""Localized recommendation explanations.

The reasoner may only choose from the allowlisted English sentences (see market_reasoner).
Each sentence has a fixed, reviewed translation, so localization never invents facts and
never changes a number: financial values are carried in structured fields, not in this text.
If a translation is missing, that sentence is shown in English and a warning is added.
"""

from typing import Literal

Language = Literal["en", "si", "ta"]
LANGUAGES: tuple[Language, ...] = ("en", "si", "ta")

TRANSLATIONS: dict[str, dict[str, str]] = {
    "This option has the highest estimated net proceeds among the eligible markets.": {
        "si": "සුදුසු වෙළඳපොළවල් අතරින් ඇස්තමේන්තුගත ශුද්ධ ආදායම වැඩිම විකල්පය මෙයයි.",
        "ta": "தகுதியான சந்தைகளில் மதிப்பிடப்பட்ட நிகர வருமானம் அதிகமுள்ள தேர்வு இதுவாகும்.",
    },
    "The ranking uses recorded observations, not guaranteed future selling prices.": {
        "si": "මෙම ශ්‍රේණිගත කිරීම වාර්තාගත මිල නිරීක්ෂණ මත පදනම් වේ; එය සහතික කළ අනාගත විකුණුම් මිලක් නොවේ.",
        "ta": "இந்த தரவரிசை பதிவுசெய்யப்பட்ட விலை அவதானிப்புகளை அடிப்படையாகக் கொண்டது; இது உத்தரவாதமான எதிர்கால விற்பனை விலை அல்ல.",  # noqa: E501
    },
    "The result depends on the stated transport and quantity-loss assumptions.": {
        "si": "ප්‍රතිඵලය සඳහන් කළ ප්‍රවාහන සහ ප්‍රමාණ අලාභ උපකල්පන මත රඳා පවතී.",
        "ta": "முடிவு குறிப்பிடப்பட்ட போக்குவரத்து மற்றும் அளவு இழப்பு அனுமானங்களைப் பொறுத்தது.",
    },
    "Review the data timestamps, exclusions and hard selling deadline before deciding.": {
        "si": "තීරණය කිරීමට පෙර දත්ත කාල සටහන්, බැහැර කළ වෙළඳපොළ සහ අවසන් විකුණුම් කාලසීමාව පරීක්ෂා කරන්න.",
        "ta": "முடிவெடுப்பதற்கு முன் தரவு நேரங்கள், விலக்கப்பட்ட சந்தைகள் மற்றும் இறுதி விற்பனைக் காலக்கெடுவைச் சரிபார்க்கவும்.",  # noqa: E501
    },
}

FALLBACK_WARNING = "Explanation translation unavailable for the selected language; English shown."


def localize(sentences: list[str], language: str | None) -> tuple[str, Language, bool]:
    """Return (text, language actually used, whether a fallback happened)."""
    language = language if language in LANGUAGES else "en"
    english = " ".join(sentences)
    if language == "en":
        return english, "en", False
    try:
        translated = [TRANSLATIONS[sentence][language] for sentence in sentences]
    except (KeyError, TypeError):
        return english, "en", True
    if any(not text.strip() for text in translated):
        return english, "en", True
    return " ".join(translated), language, False
