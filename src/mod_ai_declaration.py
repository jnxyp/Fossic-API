"""Read untrusted forum declarations; never infer non-use from unknown data."""
from __future__ import annotations

from release_data import decode
from guest_acl import public_option as is_public_ai_option

import log
from models import ModAiDeclaration
from mod_releases import unescape_discuz_json

logger = log.get_logger(__name__)
MAX_BYTES = 2048
DIMENSIONS = ('code', 'art', 'audio', 'text')
KEYS = {'status', *DIMENSIONS}


def parse_mod_ai_declaration(value: str | None, tid: int) -> ModAiDeclaration:
    if value is None:
        return ModAiDeclaration.undeclared()
    try:
        # Each supported source entity takes at most six characters per decoded byte.
        if not isinstance(value, str) or len(value) > MAX_BYTES * 6:
            raise ValueError('Invalid or oversized declaration')
        raw = unescape_discuz_json(value) if '"' not in value else value
        if len(raw.encode('utf-8')) > MAX_BYTES:
            raise ValueError('Oversized declaration')
        if not raw.strip():
            return ModAiDeclaration.undeclared()
        data = decode(raw)
        if not isinstance(data, dict) or set(data) != KEYS:
            raise ValueError('Expected exactly five declaration fields')
        # Validate the forum representation BEFORE changing its undeclared dimensions.
        if data['status'] == 'undeclared':
            if not all(data[key] == 'none' for key in DIMENSIONS):
                raise ValueError('Invalid source undeclared dimensions')
            return ModAiDeclaration.undeclared()
        return ModAiDeclaration.model_validate(data)
    except (ValueError, TypeError, UnicodeError, RecursionError) as error:
        # Do not log validation messages: they may contain publisher-controlled input.
        logger.warning('帖子 %s modAiDeclaration 无效 (%s)，返回未声明',
                       tid, type(error).__name__)
        return ModAiDeclaration.undeclared()
