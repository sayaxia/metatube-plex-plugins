#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Check the translation fallback chain: primary engine -> follow-up engines.

The plug-in keeps two credential tables:

``translation_engine_parameters``
    the credentials of the primary engine, unprefixed;
``translation_fallback_parameters``
    the credentials of every follow-up engine, prefixed with the engine name
    (``deepl.deepl-api-key=...``).  ``utils.filter_prefixed`` strips the
    prefix, so what is left must be the field name the server decodes - the
    engine's own json tag (``deepl-api-key``, ``baidu-app-id``), *not* a
    friendly alias (``auth_key``, ``appid``).  The server ignores unknown
    keys, so a wrong name silently produces an unauthenticated request.

This script runs the real plug-in code (``translator.translate_text``)
against a live server and asserts that a polluted primary engine falls
through to the follow-up engine instead of returning the original text.

Usage::

    python3 scripts/check_translate_fallback.py --self-test
    python3 scripts/check_translate_fallback.py --server http://host:8080 \
        --primary BaiduAI --primary-params baidu-app-id=..,baidu-app-key=.. \
        --fallback-engines Baidu,DeepL --fallback-params deepl.deepl-api-key=..

Credentials are only read from the command line or the environment; nothing
is stored in the repository.
"""
import argparse
import ast
import io
import os
import re
import sys
import types

CODE = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                    os.pardir, 'MetaTube.bundle', 'Contents', 'Code')

# A run of the same han character is an engine degradation, not prose.
LOOP = re.compile(u'([\u3400-\u4DBF\u4E00-\u9FFF\uF900-\uFAFF])\\1{19,}')

# Japanese text that both Baidu engines turn into a "wave" loop while DeepL
# translates it cleanly. It is the production case that motivated the chain.
SAMPLE = (
    u'ムッチムチのスケベな体で義理の息子を誘惑！ガニ股ガックガク敏感オマ○コグリグリ押しつけイ'
    u'キまくり/ジュポジュポ口マ○コピストンでデカチ○ポ咥えこんでパンティー喰いこませ腰振りイ'
    u'キ/淫乱な腰つきが止まらずバシャバシャとハメ潮撒き散らしながらイキまくりお下劣SEX/修'
    u'理業者に欲情ドスケベ奥様は敏感乳首ビンビンにして疼く淫乱おま○こから興奮しずぎて大洪水/'
    u'ビンビンデカチ○ポジュッポリお口いっぱい咥えこんで嬉ション奥様のデカパイザーメンまれ/パ'
    u'ッツパツマイクロミニで挑発！目隠し拘束で敏感乳首ビンビンにしながら全身ビクビク！/我慢で'
    u'きない淫乱奥様のパッツパツデカ尻に勃起チ○ポでパンパン打ちつけイキまくり絶叫SEX/近所'
    u'のおじさんにAVばれでチ○ポに囲まれてバイブズボズボ魅せつけデカ尻ザーメンまみれ/オイル'
    u'テカテカ肉感爆尻の尻肉揺らして潮吹きイキまくり！エロ腰止まらないドスケベ淫獣SEX')


class _Log(object):
    """Minimal stand-in for ``plexhints.log_kit.Log``."""

    def Info(self, message):
        print('[INFO ]', message)

    def Warn(self, message):
        print('[WARN ]', message)

    def Error(self, message):
        print('[ERROR]', message)

    def Debug(self, message):
        print('[DEBUG]', message)


def install_plex_stubs(prefs):
    """Register the ``plexhints`` modules the bundle imports.

    Plex provides them at runtime; outside Plex they must be faked, and the
    language names are read from ``constants.py`` so the stub always carries
    every attribute the bundle touches.
    """
    source = open(os.path.join(CODE, 'constants.py'), encoding='utf-8').read()
    languages = dict((m.group(1), m.group(1)) for m in
                     re.finditer(r'Locale\.Language\.(\w+)', source))

    locale_kit = types.ModuleType('plexhints.locale_kit')
    locale_kit.Locale = types.SimpleNamespace(
        Language=types.SimpleNamespace(**languages))
    log_kit = types.ModuleType('plexhints.log_kit')
    log_kit.Log = _Log()
    prefs_kit = types.ModuleType('plexhints.prefs_kit')
    prefs_kit.Prefs = dict(prefs)
    package = types.ModuleType('plexhints')
    package.__path__ = ['']
    package.locale_kit = locale_kit
    package.log_kit = log_kit
    package.prefs_kit = prefs_kit
    for name, module in (('plexhints', package),
                         ('plexhints.locale_kit', locale_kit),
                         ('plexhints.log_kit', log_kit),
                         ('plexhints.prefs_kit', prefs_kit)):
        sys.modules[name] = module
    return prefs_kit.Prefs


def sandbox_risky_loops(code_dir):
    """Find loops that RestrictedPython cannot run over a string.

    Plex compiles the bundle with RestrictedPython, which turns every ``for``
    into ``_getiter_(x)`` = ``x.__iter__()``.  Python 2's ``unicode`` has no
    ``__iter__`` (it iterates through the old ``__getitem__`` protocol), so
    ``''.join(ch for ch in text.lower() if ch.isalnum())`` raises
    ``AttributeError: 'str' object has no attribute '__iter__'`` inside Plex
    while CPython 3 runs it happily.  That is exactly how
    ``canonical_engine_name`` broke every metadata update on 2026-12-13.

    Only expressions that clearly are strings are reported, so tuples,
    ``range()`` and naming variables stay clean.
    """
    string_methods = set([
        'lower', 'upper', 'strip', 'lstrip', 'rstrip', 'decode', 'encode',
        'format', 'replace', 'join'])

    def is_string_expr(node):
        """True only when the expression itself evaluates to a string."""
        if isinstance(node, ast.Constant):
            return isinstance(node.value, str)
        if isinstance(node, ast.BoolOp):
            return any(is_string_expr(v) for v in node.values)
        if isinstance(node, ast.IfExp):
            return is_string_expr(node.body) or is_string_expr(node.orelse)
        if isinstance(node, ast.Call) and \
                isinstance(node.func, ast.Attribute) and \
                node.func.attr in string_methods:
            return True
        return False

    hits = []
    for name in sorted(os.listdir(code_dir)):
        if not name.endswith('.py'):
            continue
        path = os.path.join(code_dir, name)
        tree = ast.parse(io.open(path, encoding='utf-8').read(), filename=path)
        for node in ast.walk(tree):
            if isinstance(node, ast.For):
                iters = [node.iter]
            elif isinstance(node, (ast.GeneratorExp, ast.ListComp,
                                   ast.SetComp)):
                iters = [g.iter for g in node.generators]
            else:
                continue
            for it in iters:
                if is_string_expr(it):
                    hits.append((name, node.lineno,
                                 ast.dump(it)[:60]))
    return hits


def self_test():
    """Check the credential resolution without touching the network."""
    # The sandbox check runs first: it is the one failure that kills every
    # update and leaves the library full of 'PROVIDER:id' titles.
    risky = sandbox_risky_loops(CODE)
    fails = 0
    good = not risky
    fails += 0 if good else 1
    print(('PASS' if good else 'FAIL'),
          'no string iteration (RestrictedPython safe)%s'
          % ('' if good else ' -> %s' % risky))

    install_plex_stubs({})
    sys.path.insert(0, CODE)
    import utils
    import translator

    table = utils.parse_table(
        'deepl.deepl-api-key=SECRET,baidu.baidu-app-id=ID', origin_key=True)
    cases = [
        ('DeepL', {'deepl-api-key': 'SECRET'}),
        ('Baidu', {'baidu-app-id': 'ID'}),
        ('Google', {}),
        ('GoogleFree', {}),
    ]
    for engine, expect in cases:
        got = utils.filter_prefixed(table, engine)
        good = got == expect
        fails += 0 if good else 1
        print(('PASS' if good else 'FAIL'), 'filter_prefixed(%s) -> %s' % (engine, got))

    # A fallback engine must not inherit the primary table, and the primary
    # engine must keep it.
    primary_params = utils.parse_table('baidu-app-id=ID,baidu-app-key=KEY',
                                        origin_key=True)
    translator.pref_or = lambda key, default=None: {
        'translation_fallback_parameters':
            'deepl.deepl-api-key=SECRET',
    }.get(key, default)
    got = translator.engine_parameters('DeepL', 'BaiduAI', primary_params)
    good = got == {'deepl-api-key': 'SECRET'}
    fails += 0 if good else 1
    print(('PASS' if good else 'FAIL'), 'fallback engine uses its own table -> %s' % got)

    got = translator.engine_parameters('BaiduAI', 'BaiduAI', primary_params)
    good = got == {'baidu-app-id': 'ID', 'baidu-app-key': 'KEY'}
    fails += 0 if good else 1
    print(('PASS' if good else 'FAIL'), 'primary engine uses the main table -> %s' % got)

    # Aliases people tend to type must reach the server under its own
    # field name, otherwise the engine is called without a credential.
    translator.pref_or = lambda key, default=None: {
        'translation_fallback_parameters':
            'deepl.auth_key=SECRET,baidu.appid=ID,baidu.key=KEY',
    }.get(key, default)
    got = translator.engine_parameters('DeepL', 'BaiduAI', primary_params)
    good = got == {'deepl-api-key': 'SECRET'}
    fails += 0 if good else 1
    print(('PASS' if good else 'FAIL'), 'deepl alias maps to deepl-api-key -> %s' % got)

    got = translator.engine_parameters('Baidu', 'DeepL', primary_params)
    good = got == {'baidu-app-id': 'ID', 'baidu-app-key': 'KEY'}
    fails += 0 if good else 1
    print(('PASS' if good else 'FAIL'), 'baidu aliases map to baidu-app-* -> %s' % got)

    # GoogleFree authenticates by nothing but its public endpoint. Any
    # hand-typed spelling must still reach the server's own name, and the
    # engine must never inherit the primary engine's credentials - the server
    # would only see unknown parameters.
    for typed in ('GoogleFree', 'googlefree', 'google free', 'GOOGLE-FREE'):
        got = translator.canonical_engine_name(typed)
        good = got == 'GoogleFree' and translator.is_credential_free(typed)
        fails += 0 if good else 1
        print(('PASS' if good else 'FAIL'),
              'canonical_engine_name(%r) -> %r' % (typed, got))

    got = translator.engine_parameters('GoogleFree', 'BaiduAI', primary_params)
    good = got == {}
    fails += 0 if good else 1
    print(('PASS' if good else 'FAIL'),
          'credential-free engine gets no params -> %r' % got)

    print('fails:', fails)
    return 1 if fails else 0


def run_live(args):
    """Translate the sample through the real chain and check the outcome."""
    prefs = {
        'api_server': args.server,
        'api_token': args.api_token or '',
        'translation_mode': 5,
        'translation_engine': args.primary,
        'translation_engine_parameters': args.primary_params or '',
        'translation_fallback_engines': args.fallback_engines or '',
        'translation_fallback_parameters': args.fallback_params or '',
        'translation_baidu_llm': False,
        'translation_llm_budget': '0',
    }
    install_plex_stubs(prefs)
    sys.path.insert(0, CODE)
    import translator

    # The translation memory would answer without calling any engine.
    translator.tm_ready = lambda: False

    result = translator.translate_text(
        SAMPLE, lang='zh-CN', fallback=None, field='summary')
    if not result:
        print('FAIL: the chain returned nothing')
        return 1
    match = LOOP.search(result)
    if match:
        print('FAIL: polluted output (%s x%d)'
              % (match.group(1), len(match.group(0))))
        return 1
    print('PASS: clean output, %d chars' % len(result))
    print('     ', result[:80])
    return 0


def main():
    parser = argparse.ArgumentParser(
        description='Check the translation fallback chain.')
    parser.add_argument('--self-test', action='store_true',
                        help='check credential resolution offline')
    parser.add_argument('--server', default=os.environ.get('MT_SERVER', ''),
                        help='MetaTube server base URL')
    parser.add_argument('--api-token', default=os.environ.get('MT_API_TOKEN', ''),
                        help='MetaTube server API token, if any')
    parser.add_argument('--primary', default='BaiduAI',
                        help='primary translation engine')
    parser.add_argument('--primary-params', default='',
                        help='primary engine credentials (unprefixed)')
    parser.add_argument('--fallback-engines', default='Baidu,DeepL',
                        help='follow-up engines, comma separated')
    parser.add_argument('--fallback-params', default='',
                        help='follow-up engine credentials (engine prefixed)')
    args = parser.parse_args()

    if args.self_test:
        return self_test()
    if not args.server:
        parser.error('--server (or MT_SERVER) is required')
    return run_live(args)


if __name__ == '__main__':
    sys.exit(main())
