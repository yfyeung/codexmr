"""Local filter checks and an optional Responses API smoke test."""
import json
from pathlib import Path
import re
import tomllib
import urllib.request

from .catalog import LOCAL_HTTP

MASK = re.compile(r"\{\{[A-Z][A-Z0-9_]*_[a-z0-9]+\}\}")


def preview(cfg, terms):
    base = f"http://127.0.0.1:{cfg.web_port}"
    web_key = (cfg.root / "config/magpie/web.key").read_text().strip()
    request = urllib.request.Request(base + "/api/masking/preview",
                                     data=json.dumps({"text": "\n".join(terms)}).encode(),
                                     headers={"Content-Type": "application/json", "Origin": base,
                                              "Cookie": f"magpie_web_{cfg.web_port}=" + web_key})
    with LOCAL_HTTP.open(request, timeout=30) as response:
        return json.load(response)["text"].splitlines()


def check_installation(cfg, options, catalog):
    from .cli import local_key
    from .retry import retry_proxy
    words_path = cfg.root / "defaults/wordlist.json"
    if not words_path.exists():
        words_path = Path(__file__).with_name("assets") / "wordlist.json"
    words = json.loads(words_path.read_text())
    active = words["active"] if options.all_words else words["active"][:1]
    removed = words["removed"] if options.all_words else words["removed"][:1]
    for start in range(0, len(active), 150):
        batch = active[start:start + 150]
        masked = preview(cfg, batch)
        if len(masked) != len(batch) or not all(MASK.fullmatch(word) for word in masked):
            raise RuntimeError(f"滤网检查失败，请检查第 {start + 1} 至 {start + len(batch)} 条规则样例")
    if preview(cfg, removed) != removed:
        raise RuntimeError("滤网例外检查失败")
    print(f"滤网检查通过（{len(active)} 条有效词，{len(removed)} 条例外）", flush=True)
    if options.online:
        model = tomllib.loads(cfg.profile_path.read_text()).get("model") or catalog["models"][0]["slug"]
        payload = {"model": model, "input": "Reply with OK.", "store": False, "stream": True}
        with retry_proxy(cfg.gateway_url, catalog=catalog) as endpoint:
            request = urllib.request.Request(endpoint + "/responses", data=json.dumps(payload).encode(),
                                             headers={"Content-Type": "application/json",
                                                      "Authorization": "Bearer " + local_key()})
            with LOCAL_HTTP.open(request, timeout=None) as response:
                for line in response:
                    if line.startswith(b"data:") and line[5:].strip() not in (b"", b"[DONE]"):
                        event = json.loads(line[5:])
                        if event.get("type") == "response.completed":
                            print("在线检查通过")
                            return
                        if event.get("type") in {"error", "response.failed", "response.incomplete"}:
                            break
        raise RuntimeError("在线检查未收到完成事件")
