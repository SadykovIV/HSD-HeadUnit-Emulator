"""Built-in localization catalogs."""

from . import en, ru, zh_cn, zh_tw

CATALOGS = {
    "ru": ru.STRINGS,
    "en": en.STRINGS,
    "zh-CN": zh_cn.STRINGS,
    "zh-TW": zh_tw.STRINGS,
}
