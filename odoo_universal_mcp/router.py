"""
Task router — classifies user messages and picks the right agent profile.

Each profile overrides model/tokens/iterations for that task type.
All values fall back to .env defaults so you only override what you need.
"""
from __future__ import annotations
import os

# Loaded after config.py has already seeded os.environ from .env
_default_model = os.getenv("DEEPSEEK_MODEL", "deepseek-chat")

# ── Keyword classifier ────────────────────────────────────────────────────────

_GIT_KW = [
    'commit', 'push', 'pull', 'git push', 'git pull', 'git commit',
    'push to github', 'push the code', 'push changes', 'push to git',
    'commit and push', 'push to uat', 'push to main', 'push to branch',
    'git status', 'git log', 'git diff', 'create branch', 'checkout branch',
    'merge branch', 'stash', 'rebase', 'clone repo',
]

_DEV_KW = [
    'add field', 'add boolean', 'add char', 'add integer', 'add many2one',
    'add selection', 'add column', 'add a field', 'new field',
    'create module', 'create model', 'new module', 'new model',
    'modify view', 'update view', 'edit view', 'form view', 'tree view',
    'modify model', 'update model', 'edit model',
    'add to manifest', 'update manifest', '__manifest__',
    'upgrade module', 'install module', 'dev_', 'write file', 'patch file',
    'add method', 'override', 'inherit', 'extend model',
    'sale order form', 'purchase order form', 'invoice form',
    'technical name', 'field name',
]

_WRITE_KW = [
    'create', 'add new', 'make a', 'new order', 'new invoice', 'new task',
    'update', 'change ', 'edit ', 'modify', 'set ', 'assign ',
    'delete', 'remove', 'cancel', 'archive',
    'confirm', 'approve', 'validate', 'post invoice', 'mark as',
]
_REASONING_KW = [
    'plan', 'suggest', 'recommend', 'should i', 'should we',
    'why ', 'explain', 'analyze', 'analyse', 'strategy',
    'forecast', 'predict', 'decide', 'best way', 'how should',
    'pros and cons', 'compare options',
]
_ANALYTICS_KW = [
    'total', 'sum ', 'revenue', 'profit', 'report', 'trend',
    'compare', 'breakdown', 'by month', 'by year', 'by partner',
    'top 10', 'top 5', 'highest', 'lowest', 'best selling',
    'average', 'summary', 'analytics', 'performance', 'dashboard',
]
_SIMPLE_KW = [
    'how many', 'count', 'show me', 'list ', 'find ', 'get ',
    'what is', 'who is', 'which ', 'display', 'fetch',
    'database', 'data base', 'which db', 'what db', 'connected to',
    'total number', 'number of',
]
_EXPORT_KW = [
    'export', 'download csv', 'download as csv', 'export to csv',
]
_IMPORT_KW = [
    'import', 'upload csv', 'upload file', 'load csv', 'from csv',
    'from excel', 'into odoo', 'into the odoo',
]
_BILL_IMAGE_KW = [
    'vendor bill', 'bill image', 'bill from image', 'supplier bill',
    'create bill', 'scan bill', 'bill photo', 'invoice image',
]


def classify_task(message: str) -> str:
    """Return the task type for a user message (keyword-based, fast)."""
    msg = message.lower()
    # Priority order: git > development > write > reasoning > analytics > simple > general
    if any(w in msg for w in _GIT_KW):
        return 'git'
    if any(w in msg for w in _DEV_KW):
        return 'development'
    if any(w in msg for w in _WRITE_KW):
        return 'write_action'
    if any(w in msg for w in _REASONING_KW):
        return 'reasoning'
    if any(w in msg for w in _ANALYTICS_KW):
        return 'analytics'
    if any(w in msg for w in _EXPORT_KW):
        return 'analytics'
    if any(w in msg for w in _IMPORT_KW):
        return 'write_action'
    if any(w in msg for w in _BILL_IMAGE_KW):
        return 'write_action'
    if any(w in msg for w in _SIMPLE_KW):
        return 'simple_query'
    return 'general'


# ── Agent profiles ────────────────────────────────────────────────────────────
# Each key is a task_type; values override the global DeepSeek config.
# Set environment variables (e.g. AGENT_REASONING_MODEL=deepseek-reasoner)
# to customise without touching code.

AGENT_PROFILES: dict[str, dict] = {
    'git': {
        'label':          'Git Agent',
        'model':          os.getenv('AGENT_GIT_MODEL',             _default_model),
        'temperature':    float(os.getenv('AGENT_GIT_TEMP',        '0.0')),
        'max_tokens':     int(os.getenv('AGENT_GIT_TOKENS',        '4096')),
        'max_iterations': int(os.getenv('AGENT_GIT_ITERS',         '20')),
        'use_tools':      True,
    },
    'development': {
        'label':          'Dev Agent',
        'model':          os.getenv('AGENT_DEV_MODEL',            _default_model),
        'temperature':    float(os.getenv('AGENT_DEV_TEMP',       '0.0')),
        'max_tokens':     int(os.getenv('AGENT_DEV_TOKENS',       '8192')),
        'max_iterations': int(os.getenv('AGENT_DEV_ITERS',        '60')),
        'use_tools':      True,
    },
    'simple_query': {
        'label':          'Query Agent',
        'model':          os.getenv('AGENT_QUERY_MODEL',          _default_model),
        'temperature':    float(os.getenv('AGENT_QUERY_TEMP',     '0.0')),
        'max_tokens':     int(os.getenv('AGENT_QUERY_TOKENS',     '4096')),
        'max_iterations': int(os.getenv('AGENT_QUERY_ITERS',      '8')),
        'use_tools':      True,
    },
    'analytics': {
        'label':          'Analytics Agent',
        'model':          os.getenv('AGENT_ANALYTICS_MODEL',      _default_model),
        'temperature':    float(os.getenv('AGENT_ANALYTICS_TEMP', '0.0')),
        'max_tokens':     int(os.getenv('AGENT_ANALYTICS_TOKENS', '8192')),
        'max_iterations': int(os.getenv('AGENT_ANALYTICS_ITERS',  '15')),
        'use_tools':      True,
    },
    'write_action': {
        'label':          'Write Agent',
        'model':          os.getenv('AGENT_WRITE_MODEL',          _default_model),
        'temperature':    float(os.getenv('AGENT_WRITE_TEMP',     '0.0')),
        'max_tokens':     int(os.getenv('AGENT_WRITE_TOKENS',     '4096')),
        'max_iterations': int(os.getenv('AGENT_WRITE_ITERS',      '20')),
        'use_tools':      True,
    },
    'reasoning': {
        'label':          'Reasoning Agent',
        # deepseek-reasoner (R1) for deep analysis; set to deepseek-chat if you
        # haven't enabled R1 on your API key yet.
        'model':          os.getenv('AGENT_REASONING_MODEL',      'deepseek-reasoner'),
        'temperature':    float(os.getenv('AGENT_REASONING_TEMP', '0.0')),
        'max_tokens':     int(os.getenv('AGENT_REASONING_TOKENS', '16384')),
        'max_iterations': int(os.getenv('AGENT_REASONING_ITERS',  '5')),
        # deepseek-reasoner does NOT support function calling — tools are disabled
        'use_tools':      os.getenv('AGENT_REASONING_TOOLS', 'false').lower() in ('1', 'true', 'yes'),
    },
    'general': {
        'label':          'General Agent',
        'model':          os.getenv('AGENT_GENERAL_MODEL',        _default_model),
        'temperature':    float(os.getenv('AGENT_GENERAL_TEMP',   '0.0')),
        'max_tokens':     int(os.getenv('AGENT_GENERAL_TOKENS',   '8192')),
        'max_iterations': int(os.getenv('AGENT_GENERAL_ITERS',    '15')),
        'use_tools':      True,
    },
}


def get_profile(task_type: str) -> dict:
    """Return the agent profile for a task type; falls back to 'general'."""
    return AGENT_PROFILES.get(task_type, AGENT_PROFILES['general'])
