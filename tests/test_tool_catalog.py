from base64 import b64decode, b64encode
from hashlib import sha256
from io import BytesIO

import pytest
from PIL import Image
from pypdf import PdfWriter
from starlette.testclient import TestClient

from obsidian_thing.server import create_app


@pytest.fixture
def rpc(tmp_path, monkeypatch):
    root = tmp_path / 'vault'
    notes = root / 'notes'
    notes.mkdir(parents=True)
    (notes / 'same.md').write_text('[[other]]\n')
    (notes / 'other.md').write_text('# Other\n')
    (notes / 'image.png').write_bytes(b'\x89PNG\0')
    (notes / 'board.canvas').write_text('{"nodes":[],"edges":[]}\n')
    (notes / 'table.base').write_text('properties:\nviews:\n  - type: table\n    name: Main\n')
    (notes / 'Dictionary.md').write_text(
        '---\nfsrs-vocabulary: {mute: true}\n---\n# Words\n\n'
        '| word | translation |\n| --- | --- |\n| cat | gato |\n'
    )
    (root / 'AGENTS.md').write_text('Rules\n')
    skill = root / '.agents' / 'skills' / 'demo'
    skill.mkdir(parents=True)
    (skill / 'SKILL.md').write_text('---\nname: demo\ndescription: Demo skill\n---\n# Demo\n')
    memory = root / '.agents' / 'memory'
    memory.mkdir(parents=True)
    (memory / 'MEMORY.md').write_text('# Memory index\n')
    plugin = root / '.obsidian' / 'plugins' / 'iconic'
    plugin.mkdir(parents=True)
    (plugin / 'data.json').write_text('{"fileIcons":{},"keep":true}\n')
    state = tmp_path / 'state'
    state.mkdir(mode=0o700)
    trash = tmp_path / 'trash'
    trash.mkdir(mode=0o700)
    monkeypatch.setenv('CATALOG_TOKEN', 'token')
    read_only = {'root': str(root), 'allowed': ['notes', 'AGENTS.md'], 'token_env': 'CATALOG_TOKEN'}
    config = {'vaults': {'ro': read_only, 'v': {
        **read_only, 'writable': True, 'trash_dir': str(trash),
        'embeddings': {'enabled': False, 'state_dir': str(state)},
        'integrations': {'fsrs_dictionary': True, 'excalidraw': True, 'iconic_offline': True},
    }}}
    with TestClient(create_app(config), base_url='http://localhost') as client:
        def request(method, params, *, vault='v'):
            response = client.post(f'/vaults/{vault}/mcp', headers={
                'Authorization': 'Bearer token',
                'Accept': 'application/json, text/event-stream',
                'MCP-Protocol-Version': '2025-11-25',
            }, json={'jsonrpc': '2.0', 'id': 1, 'method': method, 'params': params})
            assert response.status_code == 200
            return response.json()['result']

        yield request, root


def call(rpc_call, tool, **arguments):
    return rpc_call('tools/call', {'name': tool, 'arguments': arguments})


def data(rpc_call, tool, **arguments):
    result = call(rpc_call, tool, **arguments)
    assert not result.get('isError'), (tool, result)
    return result['structuredContent']


def test_every_tool_declares_risk_hints(rpc):
    request, _ = rpc
    tools = request('tools/list', {})['tools']
    for tool in tools:
        hints = tool['annotations']
        assert hints['readOnlyHint'] in (True, False), tool['name']
        if hints['readOnlyHint'] is False:
            assert hints['destructiveHint'] in (True, False), tool['name']
            assert hints['idempotentHint'] in (True, False), tool['name']
    read = next(tool for tool in tools if tool['name'] == 'obsidian.read')
    assert read['annotations']['readOnlyHint'] is True
    assert read['annotations']['openWorldHint'] is False
    delete = next(tool for tool in tools if tool['name'] == 'obsidian.delete')
    assert delete['annotations']['readOnlyHint'] is False
    assert delete['annotations']['destructiveHint'] is True
    assert delete['annotations']['idempotentHint'] is True


def test_tools_publish_output_schemas_and_structured_content(rpc):
    request, _ = rpc
    tools = request('tools/list', {})['tools']
    assert all(tool['outputSchema']['type'] == 'object' for tool in tools
               if 'outputSchema' in tool)
    for tool, arguments in (
        ('obsidian.skills', {}),
        ('obsidian.memory', {}),
        ('obsidian.links', {'path': 'notes/same.md'}),
        ('obsidian.fsrs', {'request': {'op': 'list'}}),
        ('obsidian.read', {'path': 'notes/image.png', 'content': False}),
    ):
        result = call(request, tool, **arguments)
        assert not result.get('isError'), (tool, result)
        assert 'structuredContent' in result, tool
        assert result['content'], tool


def test_links_direction_and_read_metadata(rpc):
    request, _ = rpc
    both = data(request, 'obsidian.links', path='notes/same.md')
    assert [link['target'] for link in both['links']] == ['other']
    assert both['incoming'] == []
    assert both['skipped'] == []
    out = data(request, 'obsidian.links', path='notes/same.md', direction='out')
    assert set(out) == {'links'}
    incoming = data(request, 'obsidian.links', path='notes/other.md', direction='in')
    assert incoming['skipped'] == []
    assert [item['source'] for item in incoming['links']] == ['notes/same.md']
    info = data(request, 'obsidian.read', path='notes/image.png', content=False)
    assert info == {'path': 'notes/image.png', 'revision': sha256(b'\x89PNG\0').hexdigest(),
                    'size_bytes': 5}
    text = data(request, 'obsidian.read', path='notes/other.md')
    assert text['content'] == '# Other\n'


@pytest.mark.parametrize(('image_format', 'suffix', 'mime'), [
    ('PNG', 'png', 'image/png'), ('JPEG', 'jpg', 'image/jpeg'),
])
def test_attachment_round_trip(rpc, image_format, suffix, mime):
    request, root = rpc
    path = f'notes/new.{suffix}'
    buffer = BytesIO()
    Image.new('RGB', (12, 9), 'red').save(buffer, format=image_format)
    original = buffer.getvalue()
    encoded = b64encode(original).decode('ascii')
    saved = data(request, 'obsidian.attachment_write', path=path, data_base64=encoded)
    assert (root / path).read_bytes() == original
    info = data(request, 'obsidian.read', path=path, content=False)
    assert saved['revision'] == info['revision'] == sha256(original).hexdigest()
    result = call(request, 'obsidian.attachment_view', path=path)
    assert result['content'] == [{'type': 'image', 'mimeType': mime, 'data': encoded}]

    buffer = BytesIO()
    Image.new('RGB', (9, 12), 'blue').save(buffer, format=image_format)
    replacement = buffer.getvalue()
    args = {'path': path, 'data_base64': b64encode(replacement).decode('ascii')}
    for revision in (None, '0' * 64):
        assert call(request, 'obsidian.attachment_write', **args, expected_revision=revision)['isError']
        assert (root / path).read_bytes() == original
    updated = data(request, 'obsidian.attachment_write', **args, expected_revision=info['revision'])
    assert (root / path).read_bytes() == replacement
    assert updated['revision'] == sha256(replacement).hexdigest()
    assert call(request, 'obsidian.attachment_view', path=path, page=2)['isError']


def test_attachment_pdf_page(rpc):
    request, root = rpc
    writer = PdfWriter()
    writer.add_blank_page(150, 100)
    writer.add_blank_page(100, 150)
    buffer = BytesIO()
    writer.write(buffer)
    path = 'notes/book.pdf'
    data(request, 'obsidian.attachment_write', path=path,
         data_base64=b64encode(buffer.getvalue()).decode('ascii'))
    assert (root / path).read_bytes() == buffer.getvalue()

    for kwargs, landscape in (({}, True), ({'page': 2}, False)):
        result = call(request, 'obsidian.attachment_view', path=path, **kwargs)
        [block] = result['content']
        assert block['type'] == 'image'
        assert block['mimeType'] == 'image/png'
        with Image.open(BytesIO(b64decode(block['data']))) as image:
            image.load()
            assert image.format == 'PNG'
            assert (image.width > image.height) is landscape
            assert max(image.size) <= 1600
    for page in (0, 3):
        assert call(request, 'obsidian.attachment_view', path=path, page=page)['isError']


def test_attachment_rejects_bad_content_and_unsafe_paths(rpc):
    request, root = rpc
    outside = root.parent / 'outside.png'
    buffer = BytesIO()
    Image.new('RGB', (2, 2)).save(buffer, format='PNG')
    png = buffer.getvalue()
    outside.write_bytes(png)
    (root / 'notes' / 'link.png').symlink_to(outside)
    (root / 'notes' / '.hidden.png').write_bytes(png)
    (root / 'private.png').write_bytes(png)
    encoded = b64encode(png).decode('ascii')
    revision = sha256(png).hexdigest()
    for path in ('notes/link.png', '../outside.png', 'notes/.hidden.png', 'private.png'):
        assert call(request, 'obsidian.attachment_view', path=path)['isError']
        assert call(request, 'obsidian.attachment_write', path=path, data_base64=encoded,
                    expected_revision=revision)['isError']
    for path, payload in [('notes/bad.png', '!!!!'), ('notes/wrong.jpg', encoded),
                          ('notes/wrong.pdf', encoded), ('notes/note.md', encoded),
                          ('notes/large.png', b64encode(png + b'0' * (5 * 1024 * 1024)).decode('ascii'))]:
        assert call(request, 'obsidian.attachment_write', path=path, data_base64=payload)['isError']
        assert not (root / path).exists()
    assert call(request, 'obsidian.attachment_view', path='notes/image.png')['isError']
    assert outside.read_bytes() == png


def test_attachment_view_does_not_require_write_or_excalidraw(rpc):
    request, root = rpc
    path = 'notes/new.png'
    Image.new('RGB', (2, 2)).save(root / path)
    tools = {tool['name'] for tool in request('tools/list', {}, vault='ro')['tools']}
    assert 'obsidian.attachment_view' in tools
    assert 'obsidian.attachment_write' not in tools
    assert 'obsidian.excalidraw_render' not in tools
    result = request('tools/call', {'name': 'obsidian.attachment_view', 'arguments': {'path': path}}, vault='ro')
    assert result['content'][0]['type'] == 'image'


def test_fsrs_request_union(rpc):
    request, _ = rpc
    listed = data(request, 'obsidian.fsrs', request={'op': 'list'})
    assert listed['dictionaries'][0]['path'] == 'notes/Dictionary.md'
    page = data(request, 'obsidian.fsrs', request={'op': 'read', 'path': 'notes/Dictionary.md'})
    assert [card['cells']['word'] for card in page['cards']] == ['cat']
    reviewed = data(request, 'obsidian.fsrs', request={'op': 'history', 'path': 'notes/Dictionary.md'})
    assert reviewed['reviews'] == []
    assert call(request, 'obsidian.fsrs', request={'op': 'read'})['isError'] is True


def test_structured_edit_selects_editor_by_extension(rpc):
    request, root = rpc
    board = root / 'notes' / 'board.canvas'
    table = root / 'notes' / 'table.base'
    canvas = data(request, 'obsidian.structured_edit', path='notes/board.canvas',
                  expected_revision=sha256(board.read_bytes()).hexdigest(),
                  changes=[{'op': 'put_node', 'id': 'first', 'fields': {
                      'type': 'text', 'text': 'First', 'x': 0, 'y': 0, 'width': 100, 'height': 50,
                  }}])
    assert canvas['revision'] == sha256(board.read_bytes()).hexdigest()
    assert 'first' in board.read_text()
    base = data(request, 'obsidian.structured_edit', path='notes/table.base',
                expected_revision=sha256(table.read_bytes()).hexdigest(),
                changes=[{'op': 'put_view', 'name': 'Other', 'fields': {'type': 'table'}}])
    assert base['revision'] == sha256(table.read_bytes()).hexdigest()
    assert 'Other' in table.read_text()
    assert call(request, 'obsidian.structured_edit', path='notes/other.md',
                expected_revision='0' * 64, changes=[])['isError'] is True


def test_memory_write_routes_index_repair(rpc):
    request, root = rpc
    note = data(request, 'obsidian.memory_write', name='demo',
                content='---\ndescription: Demo fact\n---\nFact\n')
    assert note['index_revision']
    index = root / '.agents' / 'memory' / 'MEMORY.md'
    assert '](demo.md)' in index.read_text()
    revision = data(request, 'obsidian.memory', name='MEMORY.md')['revision']
    assert call(request, 'obsidian.memory_write', name='MEMORY.md', content='# Broken index\n',
                expected_revision=revision)['isError'] is True
    assert '](demo.md)' in index.read_text()
    repaired = data(request, 'obsidian.memory_write', name='MEMORY.md',
                    content='# Memory index\n\n- [Demo](demo.md) — Demo fact\n',
                    expected_revision=revision)
    assert repaired['revision'] == sha256(index.read_bytes()).hexdigest()
