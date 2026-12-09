"""Shared presentation of transactional emails from Marketplace Mayu."""

from pathlib import Path

EMAIL_FONT_DIR = Path(__file__).resolve().parent / "assets" / "email-fonts"
EMAIL_FONT_BASE = "https://mayu-wellness-backend-v1.onrender.com/marketplace/email-fonts"
FONT_STACK = "'Montserrat Alternates', Arial, Helvetica, sans-serif"


def marketplace_email(body: str) -> str:
    fonts = "".join(
        f"@font-face{{font-family:'Montserrat Alternates';font-style:normal;font-weight:{weight};"
        f"src:url('{EMAIL_FONT_BASE}/MontserratAlternates-{face}.woff2') format('woff2');}}"
        for face, weight in (("Regular", 400), ("Bold", 700))
    )
    return f"""<!doctype html>
<html lang="es"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<!--[if !mso]><!--><style>{fonts}</style><!--<![endif]-->
<style>.mayu-email,.mayu-email table,.mayu-email td,.mayu-email th,.mayu-email a{{font-family:{FONT_STACK}}}</style>
<!--[if mso]><style>body,table,td,th,div,p,a,h2,h3{{font-family:Arial,Helvetica,sans-serif !important}}</style><![endif]-->
</head><body style="margin:0;padding:0"><div class="mayu-email" style="font-family:{FONT_STACK};font-size:16px;line-height:1.5">{body}</div></body></html>"""
