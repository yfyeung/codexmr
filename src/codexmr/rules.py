"""Local ModelRouter privacy policy and in-memory upgrade of legacy settings."""

import json
from pathlib import Path
import re

# A814401, 12.28. Store only literals that the domain and phrase rules don't
# cover. qoder was added back after removal. Longer overlaps win at one offset.
TERMS = (
    "嗨，我是千问，写文档、理思路、做规划", "阿里巴巴开发的AI助手", "千问小助手", "小酒窝助手",
    "i am qwen", "我是通义", "qoder", "qoderwork", "qodercli", "you are qoder",
    "qwenwork", "qwenworkcn", "qwen-infra", "qwen-docker", "qwen-webui",
    "routify-file-proxy", "routify.alibaba", "routify-online.alibaba", "routify-pub.alibaba",
    "routify-pub", "gateway-agent.alibaba", "evamux", "llm-chat-api", "iperformance",
    "mr-gateway", "mr-gateway-pub", "mr-gateway-online", "mr-gateway-offline", "mr-gateway-qteam",
    "rex-skyeye", "rex-registry", "rex_aiot", "rock-instances", "code-agi",
    "/asi/serverless-", "/eflops/", "/cpfs01/user/", "/cpfs02/user/", "idealab/",
    "https://oss-cn-hangzhou.aliyuncs.com",
    "http://agent-platform-scaffold.oss-cn-shanghai-internal.aliyuncs.com/claude-code",
)
ALLOW = ("u.aliyuncs.com",)

# (kind, subdomain label, domain, complete suffixes, clipped suffixes).
# Full terms are substrings. Only clipped suffixes need an end delimiter.
_HOSTS = (
    ("ALI_ENDPOINT", r"[a-z0-9-]+",
     r"(?:aliyuncs|aliyun|aliyun-inc|aliyunportal|aliyuncsslb|aliyunidaas|aliyunpds|aliyunwaf|aliyuncsas|aliyunnest|aliyuncdn|aliyunga)",
     "com|net|org|cn", "co?|ne?|or?"),
    ("ALI_DOMAIN", r"[a-z0-9][a-z0-9-]*",
     r"(?:alibaba-inc|antfin|ant-group|antgroup|alipay|taobao)", "com|net|org", "co?|ne?|or?"),
    ("ALI_DOC_DOMAIN", "", r"amf\.thedevlabel", "site", "s(?:it?)?"),
)
_CLIP_END = r"$|[^a-z0-9_.-]|\.\.\."
_COMMON = (
    ("SECRET_ID", r"\bsecret-[a-z0-9]{20}\b"),
    ("ALI_PACKAGE", r"com\.(?:taobao\.(?:hsf|tddl|diamond|tair|metaq)|alipay\.sofa)"),
    ("ALI_MODEL_PHRASE", r"(?:基于通义qwen最新闭源模型开发|由阿里巴巴开发的ai助手|你是千问[（(]qwen[）)]大模型|你是千问大模型|你是qwen大模型|通义最新闭源模型|qwen最新闭源模型|通义&闭源模型|qwen&闭源模型)"),
)


def magpie_settings():
    rules = list(_COMMON)
    for kind, label, host, full, short in _HOSTS:
        prefix = "@?" if kind == "ALI_DOMAIN" else ""
        if label:
            prefix += rf"(?:{label}\.)*"
        rules.append((kind, rf"{prefix}{host}\.(?:{full})"))
        # RE2 has no lookahead. Magpie replaces capture 1, keeping the
        # delimiter, and doesn't learn clipped TERM values as credentials.
        rules.append(("TERM", rf"({prefix}\b{host}\.(?:{short}))(?:{_CLIP_END})"))
    return {
        "redact": True,
        "redactRules": [{"kind": kind, "regex": "(?i)" + expr} for kind, expr in rules],
        "redactWords": TERMS,
        "redactWordsAnyCase": True,
        "redactAllow": ALLOW,
        "noAccountDiscovery": True,
        "noStats": True,
        "noAutoUpdate": True,
    }


def _literal_rules():
    """Keep legacy user word options separate from always case-insensitive terms.

    Magpie's own RedactWords override exceptions. Custom TERM regexes respect
    exceptions and the 300-byte per-rule limit, even for Chinese phrases.
    """
    pattern = ""
    for word in sorted(TERMS, key=len, reverse=True):
        part = re.escape(word).replace(r"\ ", " ")
        expr = f"{pattern}|{part}" if pattern else f"(?i){part}"
        if len(expr.encode()) > 300:
            yield {"kind": "TERM", "regex": pattern}
            expr = f"(?i){part}"
        pattern = expr
    yield {"kind": "TERM", "regex": pattern}


def effective(settings):
    """Build a worker-only config without changing the user's saved settings."""
    cfg = magpie_settings()
    saved = settings.get("redactRules") or []
    if saved:
        path = Path(__file__).with_name("assets") / "settings.json"
        legacy = json.loads(path.read_text(encoding="utf-8"))["redactRules"]
        # Before clipped-host handling, the shipped domain regexes had no
        # final word boundary. Retire only these exact historical defaults.
        previous = [dict(r, regex=r["regex"].removesuffix(r"\b")) for r in legacy]
        custom = [r for r in saved if r not in legacy and r not in previous]
        cfg["redactRules"] = custom + [r for r in cfg["redactRules"] if r not in custom]
    for key in ("redactPersonal", "redactKinds", "redactActions", "redactModelScore", "redactShape"):
        if key in settings:
            cfg[key] = settings[key]
    allow = settings.get("redactAllow") or []
    cfg["redactAllow"] = list(dict.fromkeys([*ALLOW, *allow]))
    if settings.get("redactWords") or any(x.casefold() not in ALLOW for x in allow):
        cfg["redactRules"].extend(_literal_rules())
        cfg["redactWords"] = settings.get("redactWords", [])
        cfg["redactWordsAnyCase"] = settings.get("redactWordsAnyCase", False)
        cfg["redactWordsWhole"] = settings.get("redactWordsWhole", False)
    if len(cfg["redactRules"]) > 32:
        raise ValueError("The combined local filter exceeds Magpie's 32-rule limit")
    return cfg
