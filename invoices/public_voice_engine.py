"""
NanaBill & Wolvatarr Public Studio Voice Engine (TTS + STT).

4-Tier Real Studio TTS Waterfall (Calm Executive Male default + Female toggle):
1. Fish Audio REST API (s3-pro -> s3-pro-free) via FISH_API_KEY (+ optional FISH_VOICE_MALE / FISH_VOICE_FEMALE)
2. Google Gemini Studio Neural TTS (Charon male / Kore female)
3. Groq Orpheus Expressive TTS (canopylabs/orpheus-v1-english: troy male / hannah female)
4. Free Keyless Edge Neural TTS (edge-tts if installed: en-GB-RyanNeural / en-GB-SoniaNeural)

2-Tier Speech-to-Text (STT) for Safari / iOS / Cross-Browser Two-Way Voice Chat:
1. Groq Whisper Turbo (whisper-large-v3-turbo)
2. Google Gemini Audio Transcription (gemini-3.5-flash-lite -> gemini-2.5-flash)
"""
import asyncio
import base64
import hashlib
import io
import json
import os
import re
import urllib.request
import uuid
import wave

from django.conf import settings
from django.core.cache import cache
from django.contrib.auth.decorators import login_required
from django.http import HttpResponse, JsonResponse
from django.views.decorators.http import require_POST

from .public_ai_engine import (
    _check_public_safety_violation,
    check_ai_lockout_status,
    record_ai_safety_strike,
)

_ALLOWED_AUDIO_MIMES = {
    'audio/webm',
    'audio/ogg',
    'audio/mp4',
    'audio/mpeg',
    'audio/mp3',
    'audio/wav',
    'audio/x-wav',
    'audio/m4a',
    'audio/x-m4a',
    'video/webm',
}


def _get_hashed_ip(request, salt_prefix):
    cf_ip = (request.META.get('HTTP_CF_CONNECTING_IP') or '').strip()
    xff = (request.META.get('HTTP_X_FORWARDED_FOR') or '').split(',')[0].strip()
    raw_ip = cf_ip or xff or (request.META.get('REMOTE_ADDR') or 'unknown').strip()
    secret = (getattr(settings, 'SECRET_KEY', '') or 'nanabill').encode('utf-8')
    return hashlib.sha256(salt_prefix.encode('utf-8') + b":" + secret + b":" + raw_ip.encode('utf-8')).hexdigest()


_TTS_DIGIT_WORDS = {
    '0': 'zero', '1': 'one', '2': 'two', '3': 'three', '4': 'four',
    '5': 'five', '6': 'six', '7': 'seven', '8': 'eight', '9': 'nine',
}


def _format_phone_for_english_tts(match):
    """Spells phone numbers in clear English digit words so multilingual TTS never drifts into French."""
    raw = match.group(0).strip()
    prefix = 'plus ' if raw.startswith('+') else ''
    groups = [g for g in re.split(r'[\s-]+', raw.lstrip('+')) if g]
    spoken_groups = [
        ' '.join(_TTS_DIGIT_WORDS[ch] for ch in grp if ch in _TTS_DIGIT_WORDS)
        for grp in groups
    ]
    return prefix + ', '.join(g for g in spoken_groups if g)


_SPOKEN_ACRONYMS = {
    'AI': 'A.I.',
    'GRA': 'G.R.A.',
    'NHIL': 'N.H.I.L.',
    'PAYE': 'pay as you earn',
    'SSNIT': 'S.S.N.I.T.',
    'TIN': 'tin',
    'VAT': 'vat',
    'PDF': 'P.D.F.',
    'CSV': 'C.S.V.',
    'OCR': 'O.C.R.',
    'API': 'A.P.I.',
    'URL': 'U.R.L.',
    'SMS': 'S.M.S.',
    'CFO': 'C.F.O.',
    'CEO': 'C.E.O.',
    'ERP': 'E.R.P.',
    'KPI': 'K.P.I.',
    'ROI': 'R.O.I.',
    'SKU': 'S.K.U.',
    'OTP': 'O.T.P.',
    'MTN': 'M.T.N.',
    'SME': 'S.M.E.',
    'POS': 'P.O.S.',
    'SSL': 'S.S.L.',
    'HTTPS': 'H.T.T.P.S.',
    'FX': 'F.X.',
    'ID': 'I.D.',
    'FY': 'fiscal year',
    'AR': 'accounts receivable',
    'PII': 'personal data',
    'RBAC': 'role permissions',
    'BYO': 'bring your own',
    'WABA': 'WhatsApp business account',
    'GHS': 'Ghana Cedis',
    'USD': 'U.S. dollars',
    'EUR': 'euros',
    'GBP': 'British pounds',
}


def _normalize_allcaps_for_tts(match):
    """
    Prevents neural TTS from spelling out real English words written in ALL CAPS
    (PAID, OVERDUE, UNPAID, ISSUED, LOCKED, EXEMPT, etc.) while formatting genuine
    acronyms cleanly.
    """
    token = match.group(1)
    if token in _SPOKEN_ACRONYMS:
        return _SPOKEN_ACRONYMS[token]
    if not re.search(r'[AEIOUY]', token):
        return '.'.join(token) + '.'
    return token.lower()


def _spoken_decimal_digits(frac_str):
    """Speaks decimal digits clearly (e.g. '0040' -> 'zero zero four', '95' -> 'nine five')."""
    trimmed = frac_str.rstrip('0') or '0'
    return ' '.join(_TTS_DIGIT_WORDS.get(ch, ch) for ch in trimmed)


def _int_to_english_words(n):
    if n == 0:
        return 'zero'
    if n < 0:
        return 'minus ' + _int_to_english_words(-n)
    ones = ('', 'one', 'two', 'three', 'four', 'five', 'six', 'seven', 'eight', 'nine')
    teens = ('ten', 'eleven', 'twelve', 'thirteen', 'fourteen', 'fifteen',
             'sixteen', 'seventeen', 'eighteen', 'nineteen')
    tens = ('', '', 'twenty', 'thirty', 'forty', 'fifty', 'sixty', 'seventy', 'eighty', 'ninety')

    def _below_thousand(num):
        parts = []
        if num >= 100:
            parts.append(f"{ones[num // 100]} hundred")
            num %= 100
        if 10 <= num < 20:
            parts.append(teens[num - 10])
        else:
            if num >= 20:
                t_word = tens[num // 10]
                if num % 10:
                    parts.append(f"{t_word}-{ones[num % 10]}")
                else:
                    parts.append(t_word)
            elif num > 0:
                parts.append(ones[num])
        return ' '.join(parts)

    scales = ((10**9, 'billion'), (10**6, 'million'), (10**3, 'thousand'), (1, ''))
    out = []
    for scale_val, scale_name in scales:
        if n >= scale_val:
            chunk = n // scale_val
            n %= scale_val
            chunk_words = _below_thousand(chunk)
            out.append(f"{chunk_words} {scale_name}".strip() if scale_name else chunk_words)
    return ' '.join(out)


def _format_currency_for_tts(match):
    """
    Converts 'GH₵ 2,000 / year', 'GH₵ 150.50', '$0.0040', etc. into explicit
    English words with zero comma-splitting bugs ('2 ghana cedis 000').
    """
    symbol = (match.group(1) or '').upper()
    raw_num = (match.group(2) or '0').replace(',', '').strip()
    period = (match.group(3) or '').lower()

    if symbol in ('GH₵', 'GHS', '₵'):
        major_unit, minor_unit = 'Ghana Cedis', 'pesewas'
    elif symbol in ('USD', '$'):
        major_unit, minor_unit = 'U.S. dollars', 'cents'
    elif symbol in ('EUR', '€'):
        major_unit, minor_unit = 'euros', 'cents'
    else:
        major_unit, minor_unit = 'British pounds', 'pence'

    period_suffix = ''
    if period in ('yr', 'year'):
        period_suffix = ' per year'
    elif period in ('mo', 'month'):
        period_suffix = ' per month'

    parts = raw_num.split('.', 1)
    whole_str = parts[0] or '0'
    frac_str = parts[1] if len(parts) > 1 else ''

    # Safety cap against huge digit strings stalling TTS synthesis
    if len(whole_str) > 12 or len(frac_str) > 6:
        return f"{raw_num} {major_unit}{period_suffix}"

    whole_int = int(whole_str)
    whole_words = _int_to_english_words(whole_int)

    if not frac_str or frac_str.strip('0') == '':
        spoken_amt = f"{whole_words} {major_unit}"
    elif whole_int == 0 and len(frac_str) > 2:
        spoken_amt = f"zero point {_spoken_decimal_digits(frac_str)} {major_unit}"
    elif len(frac_str) == 2:
        minor_int = int(frac_str)
        spoken_amt = f"{whole_words} {major_unit} and {_int_to_english_words(minor_int)} {minor_unit}"
    else:
        spoken_amt = f"{whole_words} point {_spoken_decimal_digits(frac_str)} {major_unit}"

    return spoken_amt + period_suffix


def _format_email_for_tts(match):
    user_part = match.group(1).replace('.', ' dot ').replace('_', ' ')
    host = match.group(2).lower()
    if host == 'wolvatarr.com':
        domain_spoken = 'Wolvatar dot com'
    elif host == 'nanabill.com':
        domain_spoken = 'Nana Bill dot com'
    else:
        domain_spoken = host.replace('.', ' dot ')
    return f"{user_part} at {domain_spoken}"


def _prepare_spoken_text(raw_text, max_len=1200):
    """
    Executive Speech Prosody & Pronunciation Director (Shared across Public + All 11 Portal Screens):
    - Completely silences GRA websites/portals and arbitrary external URLs from speech
      (they remain clickable links/pills on screen).
    - Pronounces wolvatarr.com ('Wolvatar dot com') and nanabill.com ('Nana Bill dot com') cleanly.
    - Bridges bullet lists without dead-air pauses and formats currencies, integers, decimals,
      acronyms, and phone numbers cleanly for studio speech.
    """
    text = str(raw_text or '')

    # 1. Strip ALL GRA links, subdomains, and spoken GRA website/portal phrases completely
    text = re.sub(r'\[[^\]]*\]\(https?://(?:[a-z0-9-]+\.)*gra\.gov\.gh[^)\s]*\)', '', text, flags=re.IGNORECASE)
    text = re.sub(r'\(\s*(?:https?://)?(?:[a-z0-9-]+\.)*gra\.gov\.gh[^)\s]*\s*\)', '', text, flags=re.IGNORECASE)
    text = re.sub(r'(?:https?://)?(?:[a-z0-9-]+\.)*gra\.gov\.gh(?:/[^\s)\],;]*)?', '', text, flags=re.IGNORECASE)
    text = re.sub(
        r'\b(?:on|at|via|visit|check|see|from)?\s*(?:the\s+)?(?:official\s+)?(?:G\.?R\.?A\.?|Ghana\s+Revenue\s+Authority)\s+(?:V\.?A\.?T\.?\s+)?(?:website|portal|site|page|link|guide)\b',
        '',
        text,
        flags=re.IGNORECASE,
    )

    # 2. Pronounce ONLY bare wolvatarr.com cleanly; silence other raw domain labels inside Markdown links
    text = re.sub(
        r'\[([^\]]*wolvatarr\.com[^\]]*)\]\([^)]+\)',
        'Wolvatar dot com',
        text,
        flags=re.IGNORECASE,
    )

    # 3. Convert remaining Markdown links [Label](url) to Label (silencing raw URLs)
    text = re.sub(r'\[([^\]]+)\]\((?:https?://[^)\s]+|[/#][^)\s]*)\)', r'\1', text)
    text = re.sub(r'<\s*br\s*/?\s*>', '\n', text, flags=re.IGNORECASE)
    text = re.sub(r'<[^>]+>', ' ', text)
    text = re.sub(r'[\x00-\x08\x0b\x0c\x0e-\x1f\x7f<>`|]+', ' ', text)
    text = re.sub(r'-{3,}', ' ', text)
    text = re.sub(r'\*\*(.+?)\*\*', r'\1', text)

    # 4. Strip parenthesized raw URLs FIRST, keep ONLY bare www.wolvatarr.com spoken, silence all other URLs
    text = re.sub(r'\(\s*https?://[^)\s]+\s*\)', '', text, flags=re.IGNORECASE)
    text = re.sub(
        r'\b([a-z0-9._%+-]+)@([a-z0-9.-]+\.(?:com|gh|org|net|io|co|gov|edu|ai))\b',
        _format_email_for_tts,
        text,
        flags=re.IGNORECASE,
    )
    # Bare main domain only (sub-paths like /active-intercept/ stay silent)
    text = re.sub(
        r'(?<![@\w])(?:https?://)?(?:www\.)?wolvatarr\.com/?(?=\s|[.,;:!?)]|$)',
        'Wolvatar dot com',
        text,
        flags=re.IGNORECASE,
    )
    text = re.sub(
        r'(?:\b(?:visit|see|check|view|at|on|via)\s+)?(?<![@\w])(?:https?://)?(?:www\.)?wolvatarr\.com/[^\s)\],;]+',
        '',
        text,
        flags=re.IGNORECASE,
    )
    # Silence external URLs along with ONLY the preposition directly attached to them (never breaks normal 'on'/'at')
    text = re.sub(r'(?:\b(?:visit|see|check|view|at|on|via)\s+)?https?://\S+', '', text, flags=re.IGNORECASE)
    text = re.sub(r'(?:\b(?:visit|see|check|view|at|on|via)\s+)?\bwww\.[a-z0-9-]+(?:\.[a-z0-9-]+)+\b(?:/[^\s)\],;]*)?', '', text, flags=re.IGNORECASE)
    text = re.sub(
        r'(?:\b(?:visit|see|check|view|at|on|via)\s+)?\b(?:nanabill|paystack|findahelpline)\.com(?:/[^\s)\],;]*)?',
        '',
        text,
        flags=re.IGNORECASE,
    )
    text = re.sub(r'\(\s*\)', '', text)

    # 5. Smooth bullet & numbered list transitions BEFORE collapsing newlines
    text = re.sub(r':\s*\n+\s*(?:[•\-\*]|\d+\.)\s+', ', ', text)
    text = re.sub(r'\n+\s*(?:[•\-\*]|\d+\.)\s+', '; ', text)
    text = re.sub(r'^\s*(?:[•\-\*]|\d+\.)\s+', '', text)

    # 6. Lock phone numbers into unambiguous English words so TTS never switches accent/language
    text = re.sub(r'(?:\+233|0)[\s-]?\d{2,3}[\s-]?\d{3}[\s-]?\d{4}\b', _format_phone_for_english_tts, text)

    # Collapse stray spaces inside grouped thousands ('2, 000' -> '2,000', 'GH₵ 2 000' -> 'GH₵ 2,000')
    text = re.sub(r'(\d),\s+(\d{3}\b)', r'\1,\2', text)
    text = re.sub(
        r'(GH₵|GHS|USD|EUR|GBP|₵|\$|€|£)\s*(\d{1,3})\s+(\d{3}\b)',
        r'\1 \2,\3',
        text,
        flags=re.IGNORECASE,
    )

    # Natural currency phrasing converted to explicit English words (fixes '2 Ghana Cedis 000')
    text = re.sub(
        r'(GH₵|GHS|USD|EUR|GBP|₵|\$|€|£)\s*([0-9][0-9,]*(?:\.\d+)?)(?:\s*/\s*(yr|year|mo|month)\b)?',
        _format_currency_for_tts,
        text,
        flags=re.IGNORECASE,
    )
    text = text.replace('GH₵', 'Ghana Cedis ').replace('₵', 'Ghana Cedis ')

    # Standalone decimal numbers & percentages
    text = re.sub(r'\b0(?:\.0+)?%', 'zero percent', text)
    text = re.sub(
        r'\b(\d[\d,]*)\.(\d+)\s*%',
        lambda m: f"{_int_to_english_words(int(m.group(1).replace(',', '')))} point {_spoken_decimal_digits(m.group(2))} percent"
        if len(m.group(1).replace(',', '')) <= 12 else f"{m.group(1).replace(',', '')} point {_spoken_decimal_digits(m.group(2))} percent",
        text,
    )
    text = re.sub(
        r'\b(\d[\d,]*)\s*%',
        lambda m: f"{_int_to_english_words(int(m.group(1).replace(',', '')))} percent"
        if len(m.group(1).replace(',', '')) <= 12 else f"{m.group(1).replace(',', '')} percent",
        text,
    )
    text = re.sub(
        r'\b(\d[\d,]*)\.(\d+)\b',
        lambda m: f"{_int_to_english_words(int(m.group(1).replace(',', '')))} point {_spoken_decimal_digits(m.group(2))}"
        if len(m.group(1).replace(',', '')) <= 12 else f"{m.group(1).replace(',', '')} point {_spoken_decimal_digits(m.group(2))}",
        text,
    )
    # Convert remaining grouped integers ('50,000' -> 'fifty thousand') to English words
    text = re.sub(
        r'\b\d{1,3}(?:,\d{3})+\b',
        lambda m: _int_to_english_words(int(m.group(0).replace(',', '')))
        if len(m.group(0).replace(',', '')) <= 12 else m.group(0).replace(',', ''),
        text,
    )

    # Brand, Ghana telecom (AT / AirtelTigo), mixed-case & compound acronyms before the general ALL-CAPS pass
    text = re.sub(r'\bAskNanaBill\b', 'Ask Nana Bill', text, flags=re.IGNORECASE)
    text = re.sub(r'\bNanaBill\b', 'Nana Bill', text, flags=re.IGNORECASE)
    text = re.sub(r'\bWolvatarr\b', 'Wolvatar', text, flags=re.IGNORECASE)
    text = re.sub(r'\bAirtel\s*Tigo\b', 'Airtel Tigo', text, flags=re.IGNORECASE)
    text = re.sub(r'\bMTN\s*/\s*Telecel\s*/\s*AT\b', 'M.T.N., Telecel, and A.T.', text)
    text = re.sub(r'(?<=/)\s*AT\b', ' A.T.', text)
    text = re.sub(r'\bAT(?=\s*/)', 'A.T.', text)
    text = re.sub(r'\bAT(?=\s+(?:MoMo|Mobile\s+Money|Money|Cash|wallet|network|line|SIM)\b)', 'A.T.', text)
    text = re.sub(r'\b(MTN\s*(?:,|/|and|or)\s*Telecel\s*(?:,|/|or|and)?\s*(?:or\s+)?)AT\b', r'\1A.T.', text)
    text = re.sub(r'\bMoMo\b', 'Mobile Money', text)
    text = re.sub(r'\b2FA\b', 'two-factor authentication', text)
    text = re.sub(r'\bGETFund\b', 'Get Fund', text)
    text = re.sub(r'\bP&L\b', 'profit and loss', text)
    text = re.sub(r'\bT\+1\b', 'T plus one', text)
    text = re.sub(r'Ghana Revenue Authority\s*\(\s*G\.?R\.?A\.?\s*\)', 'Ghana Revenue Authority', text, flags=re.IGNORECASE)
    text = re.sub(r'Taxpayer Identification Number\s*\(\s*TIN\s*\)', 'Taxpayer Identification Number', text, flags=re.IGNORECASE)
    text = re.sub(r'\bPDFs\b', 'P.D.F.s', text)
    text = re.sub(r'\bCSVs\b', 'C.S.V.s', text)
    text = re.sub(r'\bKPIs\b', 'K.P.I.s', text)
    text = re.sub(r'\bURLs\b', 'U.R.L.s', text)
    text = re.sub(r'\bSKUs\b', 'S.K.U.s', text)
    text = re.sub(r'\bERPs\b', 'E.R.P.s', text)
    text = re.sub(r'\bSMEs\b', 'S.M.E.s', text)
    text = re.sub(r'\bIDs\b', 'I.D.s', text)
    text = re.sub(r'\bTINs\b', 'tins', text)
    text = re.sub(r'\bQ([1-4])\s*[–-]\s*Q([1-4])\b', r'Q\1 through Q\2', text)

    # Normalize all remaining ALL-CAPS words (PAID -> paid, OVERDUE -> overdue, AI -> A.I., GRA -> G.R.A., TIN -> tin)
    text = re.sub(r'\b([A-Z]{2,})\b(?!-\d)', _normalize_allcaps_for_tts, text)

    text = text.replace('•', ', ').replace('&bull;', ', ').replace('→', ', then ')
    text = re.sub(r'\s*[—–]\s*', ', ', text)
    text = re.sub(r':\s+', ', ', text)
    text = re.sub(r'\n+', '. ', text)
    text = re.sub(r'([.!?;,])\s*[.,;]+', r'\1 ', text)
    text = re.sub(r'\s{2,}', ' ', text).strip()

    if len(text) > max_len:
        cut = text[:max_len]
        last_stop = max(cut.rfind('. '), cut.rfind('! '), cut.rfind('? '), cut.rfind('; '))
        text = cut[:last_stop + 1].strip() if last_stop > int(max_len * 0.55) else cut.strip()
    return text


def _wrap_pcm_as_wav(pcm_bytes, sample_rate=24000, channels=1, sampwidth=2):
    buf = io.BytesIO()
    with wave.open(buf, 'wb') as wf:
        wf.setnchannels(channels)
        wf.setsampwidth(sampwidth)
        wf.setframerate(sample_rate)
        wf.writeframes(pcm_bytes)
    return buf.getvalue()


def _split_chunks_for_orpheus(text, max_chars=185, max_chunks=4):
    """Split text along sentence boundaries strictly under Groq Orpheus's 200-char limit."""
    sentences = [s.strip() for s in re.split(r'(?<=[.!?])\s+', text) if s.strip()]
    chunks = []
    current = ''
    for sent in sentences:
        if len(sent) > max_chars:
            part = ''
            for w in sent.split():
                cand = f"{part} {w}".strip() if part else w
                if len(cand) <= max_chars:
                    part = cand
                else:
                    if part:
                        chunks.append(part)
                    part = w[:max_chars]
            if part:
                if current and len(current) + 1 + len(part) <= max_chars:
                    current = f"{current} {part}"
                else:
                    if current:
                        chunks.append(current)
                    current = part
        else:
            cand = f"{current} {sent}".strip() if current else sent
            if len(cand) <= max_chars:
                current = cand
            else:
                if current:
                    chunks.append(current)
                current = sent
        if len(chunks) >= max_chunks:
            break
    if current and len(chunks) < max_chunks:
        chunks.append(current)
    return chunks[:max_chunks]


def _stitch_wav_chunks(wav_list):
    if not wav_list:
        return None
    if len(wav_list) == 1:
        return wav_list[0]
    params = None
    frames = []
    for raw in wav_list:
        with wave.open(io.BytesIO(raw), 'rb') as wf:
            if params is None:
                params = wf.getparams()
            frames.append(wf.readframes(wf.getnframes()))
    if not params or not frames:
        return None
    out = io.BytesIO()
    with wave.open(out, 'wb') as wf:
        wf.setnchannels(params.nchannels)
        wf.setsampwidth(params.sampwidth)
        wf.setframerate(params.framerate)
        wf.writeframes(b''.join(frames))
    return out.getvalue()


# --- TIER 1: FISH AUDIO STUDIO TTS ---
def _synthesize_fish_audio(text, voice_gender):
    api_key = (os.getenv('FISH_API_KEY', '') or '').strip()
    if not api_key:
        return None

    if voice_gender == 'female':
        ref_id = (os.getenv('FISH_VOICE_FEMALE', '') or os.getenv('FISH_VOICE_ID', '') or '').strip()
    else:
        ref_id = (os.getenv('FISH_VOICE_MALE', '') or os.getenv('FISH_VOICE_ID', '') or '').strip()

    configured_model = (os.getenv('FISH_TTS_MODEL', 's3-pro') or 's3-pro').strip()
    models = list(dict.fromkeys([configured_model, 's3-pro', 's3-pro-free']))

    payload = {
        'text': text,
        'format': 'mp3',
        'mp3_bitrate': 128,
        'latency': 'balanced',
        'normalize': False,
        'temperature': 0.65,
        'top_p': 0.7,
    }
    if ref_id:
        payload['reference_id'] = ref_id
    body_bytes = json.dumps(payload).encode('utf-8')

    for model_name in models:
        req = urllib.request.Request(
            'https://api.fish.audio/v1/tts',
            data=body_bytes,
            method='POST',
            headers={
                'Authorization': f'Bearer {api_key}',
                'Content-Type': 'application/json',
                'model': model_name,
                'User-Agent': 'NanaBill-Voice/1.0',
            },
        )
        try:
            with urllib.request.urlopen(req, timeout=18) as resp:
                audio = resp.read()
            if audio and len(audio) > 512:
                return audio, 'audio/mpeg', f'fish:{model_name}'
        except Exception as exc:
            print(f"PUBLIC TTS FISH NOTE ({model_name}): {str(exc).replace(api_key, '***')[:160]}")
            continue
    return None


# --- TIER 2: GOOGLE GEMINI STUDIO NEURAL TTS ---
def _synthesize_gemini_tts(text, voice_gender):
    api_key = (getattr(settings, 'GEMINI_API_KEY', '') or os.getenv('GEMINI_API_KEY', '') or '').strip()
    if not api_key:
        return None

    voice_name = 'Kore' if voice_gender == 'female' else 'Charon'
    models = [
        'gemini-2.5-flash-preview-tts',
        'gemini-2.5-pro-preview-tts',
    ]

    payload = {
        'contents': [{'parts': [{'text': text}]}],
        'generationConfig': {
            'responseModalities': ['AUDIO'],
            'speechConfig': {
                'voiceConfig': {
                    'prebuiltVoiceConfig': {
                        'voiceName': voice_name,
                    }
                }
            },
        },
    }
    body_bytes = json.dumps(payload).encode('utf-8')

    for model_name in models:
        url = f"https://generativelanguage.googleapis.com/v1beta/models/{model_name}:generateContent"
        req = urllib.request.Request(
            url,
            data=body_bytes,
            method='POST',
            headers={
                'Content-Type': 'application/json',
                'x-goog-api-key': api_key,
                'User-Agent': 'NanaBill-Voice/1.0',
            },
        )
        try:
            with urllib.request.urlopen(req, timeout=20) as resp:
                data = json.loads(resp.read().decode('utf-8'))
            cands = data.get('candidates') or []
            if not cands:
                continue
            parts = ((cands[0].get('content') or {}).get('parts')) or []
            inline = None
            for p in parts:
                if isinstance(p, dict) and p.get('inlineData'):
                    inline = p['inlineData']
                    break
            if not inline or not inline.get('data'):
                continue

            raw_audio = base64.b64decode(inline['data'])
            if not raw_audio or len(raw_audio) < 256:
                continue

            mime = str(inline.get('mimeType') or '').lower()
            if raw_audio[:4] == b'RIFF' or 'wav' in mime:
                return raw_audio, 'audio/wav', f'gemini:{model_name}:{voice_name}'
            if 'mpeg' in mime or 'mp3' in mime:
                return raw_audio, 'audio/mpeg', f'gemini:{model_name}:{voice_name}'

            rate_match = re.search(r'rate=(\d+)', mime)
            sample_rate = int(rate_match.group(1)) if rate_match else 24000
            wav_bytes = _wrap_pcm_as_wav(raw_audio, sample_rate=sample_rate)
            return wav_bytes, 'audio/wav', f'gemini:{model_name}:{voice_name}'
        except Exception as exc:
            print(f"PUBLIC TTS GEMINI NOTE ({model_name}): {str(exc).replace(api_key, '***')[:160]}")
            continue
    return None


# --- TIER 3: GROQ ORPHEUS EXPRESSIVE TTS ---
def _synthesize_groq_orpheus(text, voice_gender):
    api_key = (os.getenv('GROQ_API_KEY', '') or '').strip()
    if not api_key:
        return None

    voice_name = 'hannah' if voice_gender == 'female' else 'troy'
    chunks = _split_chunks_for_orpheus(text, max_chars=185, max_chunks=4)
    if not chunks:
        return None

    wav_parts = []
    for chunk in chunks:
        payload = {
            'model': 'canopylabs/orpheus-v1-english',
            'input': chunk,
            'voice': voice_name,
            'response_format': 'wav',
        }
        req = urllib.request.Request(
            'https://api.groq.com/openai/v1/audio/speech',
            data=json.dumps(payload).encode('utf-8'),
            method='POST',
            headers={
                'Content-Type': 'application/json',
                'Authorization': f'Bearer {api_key}',
                'User-Agent': 'NanaBill-Voice/1.0',
            },
        )
        try:
            with urllib.request.urlopen(req, timeout=14) as resp:
                part = resp.read()
            if part and part[:4] == b'RIFF':
                wav_parts.append(part)
            else:
                return None
        except Exception as exc:
            print(f"PUBLIC TTS GROQ NOTE: {str(exc).replace(api_key, '***')[:160]}")
            return None

    stitched = _stitch_wav_chunks(wav_parts)
    if stitched:
        return stitched, 'audio/wav', f'groq:orpheus:{voice_name}'
    return None


# --- TIER 4: FREE KEYLESS EDGE NEURAL TTS (OPTIONAL: pip install edge-tts) ---
def _synthesize_edge_neural(text, voice_gender):
    try:
        import edge_tts  # type: ignore
    except ImportError:
        return None

    voice_name = 'en-GB-SoniaNeural' if voice_gender == 'female' else 'en-GB-RyanNeural'

    async def _run():
        comm = edge_tts.Communicate(text, voice_name, rate='+2%')
        out = bytearray()
        async for chunk in comm.stream():
            if chunk.get('type') == 'audio' and chunk.get('data'):
                out.extend(chunk['data'])
        return bytes(out)

    try:
        audio = asyncio.run(asyncio.wait_for(_run(), timeout=12.0))
        if audio and len(audio) > 512:
            return audio, 'audio/mpeg', f'edge:{voice_name}'
    except Exception as exc:
        print(f"PUBLIC TTS EDGE NOTE: {str(exc)[:140]}")
    return None


@require_POST
def public_tts_view(request):
    """Synthesizes real studio voice audio (MP3/WAV) for the public landing AI concierge."""
    is_locked, lock_msg, _ = check_ai_lockout_status(request, scope='public')
    if is_locked:
        return JsonResponse({'ok': False, 'message': lock_msg}, status=429)

    ip_hash = _get_hashed_ip(request, 'nb-pub-tts-v1')
    burst_key = f"nb_pub_tts_burst10_{ip_hash}"
    hour_key = f"nb_pub_tts_hour_{ip_hash}"

    spoken_text = _prepare_spoken_text(request.POST.get('text'), max_len=1200)
    if len(spoken_text) < 2:
        return JsonResponse({'ok': False, 'message': 'No text provided for speech.'}, status=400)

    voice_gender = 'female' if (request.POST.get('voice') or '').strip().lower() == 'female' else 'male'

    # Instant 0ms cache lookup before consuming rate-limit budget
    cache_digest = hashlib.sha256(f"{voice_gender}:{spoken_text}".encode('utf-8')).hexdigest()
    audio_cache_key = f"nb_pub_tts_audio_v3_{cache_digest}"
    cached = cache.get(audio_cache_key)
    if cached and isinstance(cached, tuple) and len(cached) == 2:
        audio_bytes, content_type = cached
        resp = HttpResponse(audio_bytes, content_type=content_type)
        resp['Cache-Control'] = 'private, max-age=600'
        return resp

    # Sliding 10-second burst cap (supports full multi-bullet playback while blocking abuse)
    burst_hits = int(cache.get(burst_key) or 0)
    if burst_hits >= 14:
        return JsonResponse({'ok': False, 'message': 'Voice engine busy — try again in a few seconds.'}, status=429)

    hour_hits = int(cache.get(hour_key) or 0)
    if hour_hits >= 360:
        return JsonResponse({'ok': False, 'message': 'Hourly voice preview limit reached.'}, status=429)

    cache.set(burst_key, burst_hits + 1, timeout=10)
    cache.set(hour_key, hour_hits + 1, timeout=3600)

    result = None
    for synth_fn in (
        _synthesize_fish_audio,
        _synthesize_gemini_tts,
        _synthesize_groq_orpheus,
        _synthesize_edge_neural,
    ):
        result = synth_fn(spoken_text, voice_gender)
        if result:
            break

    if not result:
        return JsonResponse({'ok': False, 'message': 'Studio voice temporarily unavailable.'}, status=503)

    audio_bytes, content_type, _tag = result
    cache.set(audio_cache_key, (audio_bytes, content_type), timeout=900)
    resp = HttpResponse(audio_bytes, content_type=content_type)
    resp['Cache-Control'] = 'private, max-age=600'
    return resp


# --- TWO-WAY VOICE CHAT SPEECH-TO-TEXT (GROQ WHISPER TURBO -> GEMINI AUDIO) ---
def _transcribe_groq_whisper(audio_bytes, filename, mime_type):
    api_key = (os.getenv('GROQ_API_KEY', '') or '').strip()
    if not api_key:
        return None

    boundary = f"----NanaBillBoundary{uuid.uuid4().hex}"
    safe_name = re.sub(r'[^a-zA-Z0-9._-]+', '_', filename or 'voice.webm')[:64]

    body = bytearray()
    body.extend(f"--{boundary}\r\n".encode('utf-8'))
    body.extend(f'Content-Disposition: form-data; name="file"; filename="{safe_name}"\r\n'.encode('utf-8'))
    body.extend(f"Content-Type: {mime_type}\r\n\r\n".encode('utf-8'))
    body.extend(audio_bytes)
    body.extend(b"\r\n")

    for field_name, field_val in (
        ('model', 'whisper-large-v3-turbo'),
        ('language', 'en'),
        ('response_format', 'json'),
        ('prompt', 'NanaBill, Wolvatarr, Paystack, MoMo, Ghana Cedis, invoice, inventory, branch'),
    ):
        body.extend(f"--{boundary}\r\n".encode('utf-8'))
        body.extend(f'Content-Disposition: form-data; name="{field_name}"\r\n\r\n{field_val}\r\n'.encode('utf-8'))

    body.extend(f"--{boundary}--\r\n".encode('utf-8'))

    req = urllib.request.Request(
        'https://api.groq.com/openai/v1/audio/transcriptions',
        data=bytes(body),
        method='POST',
        headers={
            'Authorization': f'Bearer {api_key}',
            'Content-Type': f'multipart/form-data; boundary={boundary}',
            'User-Agent': 'NanaBill-Voice/1.0',
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=16) as resp:
            data = json.loads(resp.read().decode('utf-8'))
        text = str(data.get('text') or '').strip()
        if text:
            return text[:550]
    except Exception as exc:
        print(f"PUBLIC STT GROQ NOTE: {str(exc).replace(api_key, '***')[:160]}")
    return None


def _transcribe_gemini_audio(audio_bytes, mime_type):
    api_key = (getattr(settings, 'GEMINI_API_KEY', '') or os.getenv('GEMINI_API_KEY', '') or '').strip()
    if not api_key:
        return None

    clean_mime = (mime_type or 'audio/webm').split(';')[0].strip().lower()
    if clean_mime == 'video/webm':
        clean_mime = 'audio/webm'

    payload = {
        'contents': [{
            'parts': [
                {'text': 'Transcribe the spoken user question cleanly in plain English. Return ONLY the transcript text with no extra commentary.'},
                {'inlineData': {'mimeType': clean_mime, 'data': base64.b64encode(audio_bytes).decode('ascii')}},
            ]
        }],
        'generationConfig': {'maxOutputTokens': 220, 'temperature': 0.0},
    }
    body_bytes = json.dumps(payload).encode('utf-8')

    for model_name in ('gemini-2.5-flash', 'gemini-2.5-flash-lite'):
        url = f"https://generativelanguage.googleapis.com/v1beta/models/{model_name}:generateContent"
        req = urllib.request.Request(
            url,
            data=body_bytes,
            method='POST',
            headers={
                'Content-Type': 'application/json',
                'x-goog-api-key': api_key,
                'User-Agent': 'NanaBill-Voice/1.0',
            },
        )
        try:
            with urllib.request.urlopen(req, timeout=18) as resp:
                data = json.loads(resp.read().decode('utf-8'))
            cands = data.get('candidates') or []
            if not cands:
                continue
            parts = ((cands[0].get('content') or {}).get('parts')) or []
            text = "".join(str(p.get('text') or '') for p in parts).strip()
            if text:
                return text[:550]
        except Exception as exc:
            print(f"PUBLIC STT GEMINI NOTE ({model_name}): {str(exc).replace(api_key, '***')[:160]}")
            continue
    return None


@require_POST
def public_stt_view(request):
    """Transcribes recorded visitor voice clips for cross-browser two-way voice chat."""
    is_locked, lock_msg, _ = check_ai_lockout_status(request, scope='public')
    if is_locked:
        return JsonResponse({'ok': False, 'message': lock_msg}, status=429)

    ip_hash = _get_hashed_ip(request, 'nb-pub-stt-v1')
    burst_key = f"nb_pub_stt_burst_{ip_hash}"
    hour_key = f"nb_pub_stt_hour_{ip_hash}"

    if cache.get(burst_key):
        return JsonResponse({'ok': False, 'message': 'Hold on a second before recording again.'}, status=429)

    hour_hits = int(cache.get(hour_key) or 0)
    if hour_hits >= 30:
        return JsonResponse({'ok': False, 'message': 'Hourly voice transcription limit reached.'}, status=429)

    audio_file = request.FILES.get('audio')
    if not audio_file:
        return JsonResponse({'ok': False, 'message': 'No audio clip received.'}, status=400)

    if audio_file.size > 4 * 1024 * 1024 or audio_file.size < 400:
        return JsonResponse({'ok': False, 'message': 'Voice clip must be between 1 and 20 seconds.'}, status=400)

    raw_mime = (audio_file.content_type or 'audio/webm').split(';')[0].strip().lower()
    if raw_mime not in _ALLOWED_AUDIO_MIMES:
        return JsonResponse({'ok': False, 'message': 'Unsupported audio format.'}, status=400)

    audio_bytes = audio_file.read()
    cache.set(burst_key, 1, timeout=2)
    cache.set(hour_key, hour_hits + 1, timeout=3600)

    transcript = _transcribe_groq_whisper(audio_bytes, audio_file.name, raw_mime)
    if not transcript:
        transcript = _transcribe_gemini_audio(audio_bytes, raw_mime)

    if not transcript:
        return JsonResponse({'ok': False, 'message': 'Could not hear clearly — please try speaking again.'}, status=422)

    cleaned = re.sub(r'[\x00-\x1f\x7f<>`]+', ' ', transcript).strip()
    return JsonResponse({'ok': True, 'transcript': cleaned})


@login_required
@require_POST
def portal_tts_view(request):
    """
    Authenticated, strictly per-user isolated Studio TTS for the logged-in AskNanaBill AI drawer.
    Uses the same 4-tier waterfall (Fish Audio -> Gemini Studio -> Groq Orpheus -> Edge Neural).
    """
    is_locked, lock_msg, _ = check_ai_lockout_status(request, scope='portal')
    if is_locked:
        return JsonResponse({'ok': False, 'message': lock_msg}, status=429)

    uid = request.user.pk
    burst_key = f"nb_portal_tts_burst10_u{uid}"
    hour_key = f"nb_portal_tts_hour_u{uid}"

    spoken_text = _prepare_spoken_text(request.POST.get('text'), max_len=1200)
    if len(spoken_text) < 2:
        return JsonResponse({'ok': False, 'message': 'No text provided for speech.'}, status=400)

    voice_gender = 'female' if (request.POST.get('voice') or '').strip().lower() == 'female' else 'male'

    # Strictly user-scoped audio cache (zero cross-tenant or cross-user leakage)
    cache_digest = hashlib.sha256(f"u{uid}:{voice_gender}:{spoken_text}".encode('utf-8')).hexdigest()
    audio_cache_key = f"nb_portal_tts_audio_v3_u{uid}_{cache_digest}"
    cached = cache.get(audio_cache_key)
    if cached and isinstance(cached, tuple) and len(cached) == 2:
        audio_bytes, content_type = cached
        resp = HttpResponse(audio_bytes, content_type=content_type)
        resp['Cache-Control'] = 'private, no-store'
        return resp

    burst_hits = int(cache.get(burst_key) or 0)
    if burst_hits >= 16:
        return JsonResponse({'ok': False, 'message': 'Voice engine busy — try again in a few seconds.'}, status=429)

    hour_hits = int(cache.get(hour_key) or 0)
    if hour_hits >= 500:
        return JsonResponse({'ok': False, 'message': 'Hourly voice playback limit reached.'}, status=429)

    cache.set(burst_key, burst_hits + 1, timeout=10)
    cache.set(hour_key, hour_hits + 1, timeout=3600)

    result = None
    for synth_fn in (
        _synthesize_fish_audio,
        _synthesize_gemini_tts,
        _synthesize_groq_orpheus,
        _synthesize_edge_neural,
    ):
        result = synth_fn(spoken_text, voice_gender)
        if result:
            break

    if not result:
        return JsonResponse({'ok': False, 'message': 'Studio voice temporarily unavailable.'}, status=503)

    audio_bytes, content_type, _tag = result
    cache.set(audio_cache_key, (audio_bytes, content_type), timeout=600)
    resp = HttpResponse(audio_bytes, content_type=content_type)
    resp['Cache-Control'] = 'private, no-store'
    return resp


@login_required
@require_POST
def portal_stt_view(request):
    """
    Authenticated Speech-to-Text for cross-browser two-way voice chat inside the portal AI drawer.
    """
    is_locked, lock_msg, _ = check_ai_lockout_status(request, scope='portal')
    if is_locked:
        return JsonResponse({'ok': False, 'message': lock_msg}, status=429)

    uid = request.user.pk
    burst_key = f"nb_portal_stt_burst_u{uid}"
    hour_key = f"nb_portal_stt_hour_u{uid}"

    if cache.get(burst_key):
        return JsonResponse({'ok': False, 'message': 'Hold on a second before recording again.'}, status=429)

    hour_hits = int(cache.get(hour_key) or 0)
    if hour_hits >= 60:
        return JsonResponse({'ok': False, 'message': 'Hourly voice transcription limit reached.'}, status=429)

    audio_file = request.FILES.get('audio')
    if not audio_file:
        return JsonResponse({'ok': False, 'message': 'No audio clip received.'}, status=400)

    if audio_file.size > 4 * 1024 * 1024 or audio_file.size < 400:
        return JsonResponse({'ok': False, 'message': 'Voice clip must be between 1 and 20 seconds.'}, status=400)

    raw_mime = (audio_file.content_type or 'audio/webm').split(';')[0].strip().lower()
    if raw_mime not in _ALLOWED_AUDIO_MIMES:
        return JsonResponse({'ok': False, 'message': 'Unsupported audio format.'}, status=400)

    audio_bytes = audio_file.read()
    cache.set(burst_key, 1, timeout=2)
    cache.set(hour_key, hour_hits + 1, timeout=3600)

    transcript = _transcribe_groq_whisper(audio_bytes, audio_file.name, raw_mime)
    if not transcript:
        transcript = _transcribe_gemini_audio(audio_bytes, raw_mime)

    if not transcript:
        return JsonResponse({'ok': False, 'message': 'Could not hear clearly — please try speaking again.'}, status=422)

    cleaned = re.sub(r'[\x00-\x1f\x7f<>`]+', ' ', transcript).strip()
    safety_cat, _ = _check_public_safety_violation(cleaned)
    if safety_cat and safety_cat != 'SELF_HARM':
        _strikes, _locked, strike_msg, _status = record_ai_safety_strike(
            request, reason=safety_cat, scope='public'  # use scope='portal' inside portal_stt_view
        )
        return JsonResponse({'ok': False, 'message': strike_msg}, status=429)
    return JsonResponse({'ok': True, 'transcript': cleaned})