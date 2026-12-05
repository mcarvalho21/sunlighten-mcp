"""Server-rendered HTML for the consent + link page. No JavaScript, no third-party assets."""
from __future__ import annotations

from html import escape

CSS = """
:root{--bg:#f7f5f2;--card:#fff;--fg:#1d1b19;--muted:#6b645c;--line:#e4ded6;--acc:#b4462b;--accfg:#fff;--err:#a3201c;--errbg:#fdecea;--ok:#1f6b3a}
@media (prefers-color-scheme:dark){:root{--bg:#141210;--card:#1f1c19;--fg:#f1ece6;--muted:#a89f95;--line:#38322c;--acc:#e0714f;--accfg:#1a0f0b;--err:#ffb4ab;--errbg:#3a1714;--ok:#7fd69a}}
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--fg);font:16px/1.5 system-ui,-apple-system,Segoe UI,Roboto,sans-serif}
main{max-width:560px;margin:0 auto;padding:24px 16px 48px}
h1{font-size:1.45rem;margin:.2rem 0 .4rem}h2{font-size:1.05rem;margin:0 0 .5rem}
p{margin:.4rem 0}.muted{color:var(--muted);font-size:.92rem}
.card{background:var(--card);border:1px solid var(--line);border-radius:14px;padding:18px;margin:14px 0}
label{display:block;font-weight:600;margin:.7rem 0 .25rem}
input[type=text],input[type=email],input[type=password],textarea{width:100%;padding:.65rem .75rem;border:1px solid var(--line);border-radius:10px;background:var(--bg);color:var(--fg);font:inherit}
textarea{min-height:92px;resize:vertical;font-family:ui-monospace,Menlo,monospace;font-size:.85rem}
button{appearance:none;border:0;border-radius:10px;padding:.7rem 1rem;font:inherit;font-weight:600;cursor:pointer;background:var(--acc);color:var(--accfg);width:100%;margin-top:.9rem}
button.secondary{background:transparent;color:var(--fg);border:1px solid var(--line)}
.err{background:var(--errbg);color:var(--err);border-radius:10px;padding:.6rem .8rem;margin:10px 0}
.okmsg{color:var(--ok);font-weight:600}
.row{display:flex;gap:8px;align-items:center}.row input{width:auto}
ol{padding-left:1.2rem;margin:.3rem 0}a{color:var(--acc)}
.badge{display:inline-block;font-size:.75rem;border:1px solid var(--line);border-radius:999px;padding:.05rem .5rem;color:var(--muted)}
"""


def page(title: str, body: str) -> str:
    return (f"<!doctype html><html lang=en><head><meta charset=utf-8><meta name=viewport content='width=device-width,initial-scale=1'>"
            f"<meta name=robots content='noindex,nofollow'><title>{escape(title)}</title><style>{CSS}</style></head>"
            f"<body><main>{body}</main></body></html>")


def _hidden(fields: dict) -> str:
    return "".join(f"<input type=hidden name='{escape(k)}' value='{escape(str(v))}'>" for k, v in fields.items())


def link_forms(*, action: str, hidden: dict, google_url: str, error: str = "", email: str = "", consent: dict | None = None,
               caps: str = "") -> str:
    head = "<span class=badge>Private beta · invite only</span>"
    if consent:
        head += (f"<h1>Connect {escape(consent['client_name'])} to your sauna</h1>"
                 f"<p><b>{escape(consent['client_name'])}</b> wants to view and control the saunas on your Sunlighten account. "
                 f"After you approve, you'll go back to <b>{escape(consent['redirect_host'])}</b>.</p>"
                 f"<p class=muted>{escape(caps)} Starting or heating always needs your explicit OK in the chat.</p>")
    else:
        head += "<h1>Link your Sunlighten account</h1><p class=muted>Use this to re-link after your Sunlighten sign-in expires.</p>"
    err = f"<div class=err role=alert>{escape(error)}</div>" if error else ""
    h = _hidden(hidden)
    verb = "Link and approve" if consent else "Link account"
    google = (f"<div class=card><h2>Signed up with Google</h2><ol>"
              f"<li><a href='{escape(google_url)}' target=_blank rel=noopener>Open Sunlighten's Google sign-in</a> and finish signing in.</li>"
              f"<li>Your browser then tries to open a <code>sunlighten://</code> link. Copy that link (or the token in it).</li>"
              f"<li>Paste it below.</li></ol>"
              f"<form method=post action='{escape(action)}'>{h}<input type=hidden name=method value=google>"
              f"<label for=pasted>Sunlighten link or token</label>"
              f"<textarea id=pasted name=pasted required autocomplete=off spellcheck=false placeholder='sunlighten://...'></textarea>"
              f"<button type=submit name=decision value=approve>{verb}</button></form></div>")
    pw = (f"<div class=card><h2>Signed up with email and password</h2>"
          f"<form method=post action='{escape(action)}'>{h}<input type=hidden name=method value=password>"
          f"<label for=email>Sunlighten email</label><input id=email type=email name=email autocomplete=username required value='{escape(email)}'>"
          f"<label for=password>Password</label><input id=password type=password name=password autocomplete=current-password required>"
          f"<div class=row style='margin-top:.6rem'><input id=remember type=checkbox name=remember value=1>"
          f"<label for=remember style='margin:0;font-weight:400'>Remember my password (encrypted) so the link renews itself</label></div>"
          f"<button type=submit name=decision value=approve>{verb}</button></form>"
          f"<p class=muted>Your password goes only to Sunlighten. It's stored only if you tick the box, and then only encrypted.</p></div>")
    deny = (f"<form method=post action='{escape(action)}'>{h}<button class=secondary type=submit name=decision value=deny>Cancel</button></form>"
            if consent else "")
    return page("Link Sunlighten", head + err + google + pw + deny)


def message(title: str, text: str, ok: bool = False) -> str:
    cls = "okmsg" if ok else "err"
    return page(title, f"<span class=badge>Private beta · invite only</span><h1>{escape(title)}</h1><p class={cls}>{escape(text)}</p>")
