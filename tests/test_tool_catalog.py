from hashlib import sha256

import pytest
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
    config = {'vaults': {'v': {
        'root': str(root), 'allowed': ['.'], 'token_env': 'CATALOG_TOKEN',
        'writable': True, 'trash_dir': str(trash),
        'embeddings': {'enabled': False, 'state_dir': str(state)},
        'integrations': {'fsrs_dictionary': True, 'excalidraw': True, 'iconic_offline': True},
    }}}
    with TestClient(create_app(config), base_url='http://localhost') as client:
        def request(method, params):
            response = client.post('/vaults/v/mcp', headers={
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
