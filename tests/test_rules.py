import pytest

from obsidian_thing.rules import compare, scan
from obsidian_thing.vault import Vault, VaultError


def _property_vault(tmp_path, *, protect_frontmatter=True, read_obsidian=True):
    settings = tmp_path / '.obsidian'
    settings.mkdir()
    (settings / 'types.json').write_text(
        '{"types":{"label":"text","count":"number","ready":"checkbox",'
        '"day":"date","time":"datetime","topics":"multitext","tags":"tags"}}', encoding='utf-8')
    return Vault(tmp_path, ['.'], protect_frontmatter=protect_frontmatter, read_obsidian=read_obsidian)


@pytest.mark.parametrize(('key', 'bad', 'good'), [
    ('label', 'false', '"false"'),
    ('count', 'true', '1.5'),
    ('count', '"4"', '4'),
    ('ready', 'no', 'false'),
    ('day', '2026-02-29', '2028-02-29'),
    ('time', '2026-12-19', '"2026-12-19T13:14:15"'),
    ('topics', '[one, 2]', '[one, "2"]'),
    ('tags', 'a', '[a]'),
])
def test_property_type_blocks_new_value_but_accepts_correct_value(tmp_path, key, bad, good):
    vault = _property_vault(tmp_path)
    with pytest.raises(VaultError, match=key):
        vault.write('Note.md', f'---\n{key}: {bad}\n---\n', None)
    assert not (tmp_path / 'Note.md').exists()
    content = f'---\n{key}: {good}\nunknown: {{free: [form]}}\n---\n'
    vault.write('Note.md', content, None)
    assert vault.read('Note.md')['content'] == content


def test_property_type_allows_untouched_legacy_value(tmp_path):
    vault = _property_vault(tmp_path)
    note = tmp_path / 'Note.md'
    note.write_text('---\ncount: [old]\n---\nBody\n', encoding='utf-8')
    revision = vault.read('Note.md')['revision']
    result = vault.update('Note.md', 'Body', 'New body', revision)
    with pytest.raises(VaultError, match='count'):
        vault.update('Note.md', '[old]', '[new]', result['revision'])
    vault.update('Note.md', '[old]', 'null', result['revision'])


@pytest.mark.parametrize(('protect_frontmatter', 'read_obsidian'), [(False, True), (True, False)])
def test_property_type_respects_vault_options(tmp_path, protect_frontmatter, read_obsidian):
    vault = _property_vault(tmp_path, protect_frontmatter=protect_frontmatter, read_obsidian=read_obsidian)
    vault.write('Note.md', '---\ncount: [old]\n---\n', None)


OPTIONS: dict[str, object] = {
    'inline_code_equals': True,
    'heading_math': True,
    'unicode_math': True,
    'link_math': True,
    'paragraph_lines': True,
}


def codes(text: str) -> list[tuple[str, str]]:
    return [(item.code, item.payload) for item in scan('note.md', text, OPTIONS, None)]


def test_inline_code_equals_is_an_error():
    assert ('inline_code_equals', '= b') in codes('Строка с `= b` внутри\n')
    assert ('inline_code_equals', '= x + 1') in codes('Формула `= x + 1`\n')
    assert codes('Обычный `a = b` код\n') == []
    assert codes('```\n= b\n```\n') == []
    assert codes('$$= b$$\n') == []


def test_unicode_math_is_an_error_in_a_heading_and_a_warning_in_prose():
    heading = codes('## Предел x ≤ 0\n')
    assert heading == [('heading_math', '≤')]
    prose = codes('Предел x ≤ 0 в прозе\n')
    assert prose == [('unicode_math', '≤')]
    assert codes('## Предел $x \\le 0$\n') == []
    assert codes('Предел $x \\le 0$ в прозе\n') == []


def test_a_link_keeps_unicode_math_and_rejects_tex():
    assert codes('[[Файл|предел ≤ 0]]\n') == []
    assert codes('## Предел [[Файл|≤ 0]]\n') == []
    assert codes('[[Файл|x $x^2$]]\n') == [('link_math', '[[Файл|x $x^2$]]')]
    assert codes('[[Файл#$x^2$]]\n') == [('link_math', '[[Файл#$x^2$]]')]
    assert codes('![[img.png|$x$]]\n') == [('link_math', '![[img.png|$x$]]')]
    assert codes('`[[Файл|$x$]]`\n') == []


@pytest.mark.parametrize('text', [
    'Формула $x +\ny$ в абзаце\n',
    '> Цитата $x +\n> y$ внутри\n',
    '- Пункт $x +\n  y$ списка\n',
])
def test_inline_math_lines_rejects_a_line_break(text):
    found = scan('note.md', text, {'inline_math_lines': True}, None)
    assert [(item.code, item.level) for item in found] == [('inline_math_lines', 'error')]
    assert found[0].payload == 'x + y'


@pytest.mark.parametrize('text', [
    'Формула $x + y$ на одной строке\n',
    'Блочная формула:\n\n$$\nx +\ny\n$$\n',
    'Формула $$x +\ny$$ как блок\n',
    'Экранированная цена \\$x\ny$\n',
    'Код `$x +\ny$` не формула\n',
    '```\n$x +\ny$\n```\n',
    '    $x +\ny$\n',
    '---\nformula: "$x +\ny$"\n---\n',
])
def test_inline_math_lines_ignores_other_forms(text):
    assert scan('note.md', text, {'inline_math_lines': True}, None) == []


def test_inline_math_lines_warns_about_an_old_occurrence():
    before = 'Формула $x +\ny$\n'
    errors, warnings = compare(before, before + '\nНовый абзац\n', 'note.md',
                               {'inline_math_lines': True}, None)
    assert errors == []
    assert any('Existing [inline_math_lines]' in warning for warning in warnings)


def test_hard_wrapped_paragraph_is_a_warning():
    wrapped = 'Первый абзац\nпродолжение строки\n'
    found = codes(wrapped)
    assert [code for code, _ in found] == ['paragraph_lines']
    assert codes('Первый абзац\n\nВторой абзац\n') == []
    assert codes('- пункт один\n- пункт два\n') == []
    assert [code for code, _ in codes('- пункт\n  продолжение\n')] == ['paragraph_lines']


def test_old_findings_warn_and_new_ones_reject():
    before = 'Строка с `= b` внутри\n\nАбзац\nперенос\n'
    after = before + '\nЕщё `= c`\n'
    errors, warnings = compare(before, after, 'note.md', OPTIONS, None)
    assert any('inline_code_equals' in error and '= c' in error for error in errors)
    assert any('Existing' in warning for warning in warnings)


def test_options_are_independent():
    text = '## Раздел x ≤ 0\n\n`= b`\n'
    assert {code for code, _ in codes(text)} == {'heading_math', 'inline_code_equals'}
    only_math: dict[str, object] = dict(OPTIONS, inline_code_equals=False, paragraph_lines=False,
                                       unicode_math=False)
    assert [item.code for item in scan('note.md', text, only_math, None)] == ['heading_math']


def test_other_extensions_are_untouched():
    assert scan('note.txt', '## Раздел x ≤ 0\n`= b`\n', OPTIONS, None) == []


@pytest.mark.parametrize(('text', 'tag'), [
    ('Hash: #abcd\n', '#abcd'),
    ('#планы/на_год\n', '#планы/на_год'),
    ('> [!note] #tag\n', '#tag'),
    ('- **#first**\n', '#first'),
    ('| Topic |\n| --- |\n| #inbox/to-read |\n', '#inbox/to-read'),
    ('Issue #123bug (not #123)\n', '#123bug'),
    ('Color (#abc)\n', '#abc'),
    ('Mood #🌱\n', '#🌱'),
    (r'An even number of escapes: \\#abcd', '#abcd'),
])
def test_prevent_inline_tags_reports_new_tags(text, tag):
    options: dict[str, object] = {'prevent_inline_tags': True}
    found = scan('note.md', text, options, None)
    assert [(item.payload, item.level) for item in found] == [(tag, 'error')]
    assert scan('note.md', text, {}, None) == []
    assert scan('sample.txt', text, options, None) == []


@pytest.mark.parametrize('text', [
    r'An escaped hash: \#abcd',
    'A code span: `` #abcd ``',
    '~~~md\n#abcd\n~~~',
    '    #abcd',
    '---\ntitle: "#abcd"\ntags: [math]\n---\n# Heading',
    '# Heading\n\nPart #123\n',
    'A formula: $x + #abcd$',
    '$$\n#abcd\n$$',
    'A wikilink: [[Note #abcd|Title #other]]',
    'An embed: ![[Picture #abcd.png]]',
    'A Markdown link: [Label #abcd](<file.md#section>)',
    'A URL: <https://example.org/#abcd> and https://example.org/path?ref=#abcd',
    'An entity: &#35;abcd',
    'An inline comment %% #abcd %% followed by text',
])
def test_prevent_inline_tags_ignores_other_uses_of_hash(text):
    assert not scan('note.md', text, {'prevent_inline_tags': True}, None)


def test_prevent_inline_tags_warns_about_an_old_occurrence():
    options: dict[str, object] = {'prevent_inline_tags': True}
    errors, warnings = compare('Old #old\n', 'Edited #old and new #old\n', 'note.md', options, None)
    assert len(warnings) == 1 and 'Existing' in warnings[0]
    assert len(errors) == 1 and '#old' in errors[0]


@pytest.mark.parametrize('text', ['Готово\n', '## Заголовок\n\nАбзац\n'])
def test_clean_note_has_no_findings(text):
    assert codes(text) == []
