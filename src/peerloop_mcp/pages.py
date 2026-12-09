"""The look of every page a person sees in a browser (consent, repositories, errors). One stylesheet, no scripts, no images:
the Content-Security-Policy of these pages allows inline styles only. Everything passed to these helpers as HTML must already
be escaped by the caller."""

from __future__ import annotations

from html import escape

CSS = """
:root{--bg:#f4f6f9;--card:#fff;--ink:#182230;--muted:#5b6878;--line:#dde3ea;--soft:#f2f5fa;--accent:#1d5fd6;--accent-ink:#fff;
--ok:#0f6b3a;--ok-bg:#eaf6ef;--warn:#8a5a00;--warn-bg:#fff6e0;--err:#9b2222;--err-bg:#fdeeee;--info:#24507f;--info-bg:#eef4fb}
@media (prefers-color-scheme:dark){:root{--bg:#10151c;--card:#171e27;--ink:#e6ebf2;--muted:#9aa7b8;--line:#2b3644;--soft:#1d2631;
--accent:#5b9bff;--accent-ink:#0b1626;--ok:#6fd49b;--ok-bg:#12281d;--warn:#f0c46a;--warn-bg:#2a2210;--err:#ff9a9a;--err-bg:#2c1717;
--info:#9cc4f5;--info-bg:#14222f}}
*{box-sizing:border-box}
body{margin:0;padding:32px 16px 48px;background:var(--bg);color:var(--ink);font:16px/1.55 system-ui,-apple-system,"Segoe UI",sans-serif}
.brand{max-width:640px;margin:0 auto 14px;display:flex;align-items:center;gap:10px;font-weight:700;letter-spacing:.2px}
.brand i{width:22px;height:22px;border-radius:7px;background:var(--accent);display:inline-block;position:relative}
.brand i:after{content:"";position:absolute;inset:6px;border:2px solid var(--accent-ink);border-radius:50%}
.brand span{color:var(--muted);font-weight:500;font-size:14px}
main{max-width:640px;margin:0 auto;background:var(--card);border:1px solid var(--line);border-radius:14px;padding:30px 32px;
box-shadow:0 1px 2px #0000000a,0 10px 30px #0f1d3010}
h1{font-size:24px;line-height:1.25;margin:0 0 6px}
h2{font-size:13px;letter-spacing:.06em;text-transform:uppercase;color:var(--muted);margin:28px 0 10px}
p{margin:10px 0}.lead{color:var(--muted);margin:0 0 6px}.muted{color:var(--muted)}.small{font-size:14px}
a{color:var(--accent)}code{font:13px ui-monospace,Consolas,monospace;background:var(--soft);padding:1px 6px;border-radius:5px;word-break:break-all}
ul.plain{margin:6px 0;padding-left:20px}ul.plain li{margin:6px 0}
.pill{display:inline-block;font-size:12px;font-weight:700;padding:2px 10px;border-radius:99px;background:var(--soft);
border:1px solid var(--line);color:var(--muted);vertical-align:middle;margin-left:6px}
.alert{border-radius:10px;padding:12px 14px;margin:16px 0;font-size:15px;border:1px solid transparent;border-left-width:4px}
.alert.info{background:var(--info-bg);color:var(--info);border-color:var(--info)}
.alert.ok{background:var(--ok-bg);color:var(--ok);border-color:var(--ok)}
.alert.warn{background:var(--warn-bg);color:var(--warn);border-color:var(--warn)}
.alert.error{background:var(--err-bg);color:var(--err);border-color:var(--err)}
.alert strong{color:inherit}
.facts{margin:14px 0;padding:14px 16px;background:var(--soft);border:1px solid var(--line);border-radius:10px;font-size:15px}
.facts div{display:flex;gap:12px;margin:5px 0;align-items:baseline}.facts dt{min-width:112px;color:var(--muted)}.facts dd{margin:0;word-break:break-word}
.repos{list-style:none;margin:8px 0;padding:0;border:1px solid var(--line);border-radius:10px;overflow:hidden}
.repos li{padding:11px 14px;border-top:1px solid var(--line);margin:0}.repos li:first-child{border-top:0}
ol.steps{list-style:none;counter-reset:s;margin:8px 0;padding:0}
ol.steps li{counter-increment:s;position:relative;padding:3px 0 12px 38px;margin:0}
ol.steps li:before{content:counter(s);position:absolute;left:0;top:1px;width:26px;height:26px;border-radius:50%;background:var(--soft);
border:1px solid var(--line);font-size:13px;font-weight:700;display:flex;align-items:center;justify-content:center}
.actions{display:flex;flex-wrap:wrap;gap:10px;margin:16px 0 4px;align-items:center}
.btn,button{font:inherit;font-weight:600;min-height:44px;padding:9px 18px;border-radius:9px;cursor:pointer;border:1px solid var(--line);
background:var(--card);color:var(--ink);text-decoration:none;display:inline-flex;align-items:center;justify-content:center}
.btn:hover,button:hover{border-color:var(--muted)}
.btn.primary,button.primary{background:var(--accent);border-color:var(--accent);color:var(--accent-ink)}
.btn.primary:hover,button.primary:hover{filter:brightness(1.07)}
.btn.quiet,button.quiet{color:var(--muted)}
.btn.danger,button.danger{color:var(--err)}
.btn:focus-visible,button:focus-visible,input:focus-visible,a:focus-visible,summary:focus-visible{outline:3px solid #5b9bff80;outline-offset:2px}
input[type=text]{font:inherit;min-height:44px;padding:9px 12px;border-radius:9px;border:1px solid var(--line);background:var(--card);
color:var(--ink);width:min(100%,340px)}
.default-submit{position:absolute;left:-9999px}
details{margin-top:22px;border-top:1px solid var(--line);padding-top:12px;color:var(--muted);font-size:14px}
summary{cursor:pointer;font-weight:600;color:var(--ink)}
footer{margin-top:24px;padding-top:14px;border-top:1px solid var(--line);color:var(--muted);font-size:13px}
@media (max-width:520px){main{padding:22px 18px}.facts div{flex-direction:column;gap:0}.actions>*{flex:1 1 100%}}
"""


def page(title: str, body: str, subtitle: str = "read-only code review access") -> str:
    """A whole page. `title` is plain text (escaped here); `body` is HTML."""
    return (f'<!doctype html>\n<html lang="en"><head><meta charset="utf-8">'
            f'<meta name="viewport" content="width=device-width, initial-scale=1">'
            f'<meta name="color-scheme" content="light dark"><title>{escape(title)}</title><style>{CSS}</style></head><body>'
            f'<div class="brand"><i></i>Peerloop <span>{escape(subtitle)}</span></div><main>{body}</main></body></html>')


def alert(kind: str, html: str) -> str:
    """kind: info | ok | warn | error."""
    return f'<div class="alert {kind}">{html}</div>'


def message_page(title: str, text: str, kind: str = "info") -> str:
    """A short page for something that ended or failed: the reason, in plain words."""
    return page(title, f"<h1>{escape(title)}</h1>{alert(kind, escape(text))}"
                       '<p class="muted small">You can close this tab and go back to your coding tool.</p>')
