import os
import re
from base64 import b64encode
from contextlib import AsyncExitStack, asynccontextmanager, contextmanager
from hmac import compare_digest
from pathlib import Path
from typing import Any, Literal, NotRequired, TypedDict, cast

from mcp.server import MCPServer
from mcp.server.context import CallNext, HandlerResult, ServerRequestContext
from mcp.types import CallToolResult, ImageContent, TextContent, ToolAnnotations
from mcp.server.mcpserver.exceptions import ToolError
from mcp.server.transport_security import DEFAULT_MAX_REQUEST_BODY_SIZE, TransportSecuritySettings
from prometheus_client import CONTENT_TYPE_LATEST, generate_latest
from starlette.applications import Starlette
from starlette.datastructures import Headers
from starlette.responses import Response
from starlette.routing import Mount, Route
from starlette.types import ASGIApp, Receive, Scope, Send
from starlette.concurrency import run_in_threadpool

from .agents import (DEFAULT_INSTRUCTIONS, DEFAULT_MEMORY_DIR, DEFAULT_SKILLS_DIR, MEMORY_INDEX,
                     delete_memory, list_memory, list_skills, read_instructions, read_memory,
                     read_skill, write_memory, write_memory_index)
from .attachment_tools import UPLOAD_REQUEST_LIMIT, view_attachment
from .checker import Checker, CheckerError
from .embedding_schedule import EmbeddingSchedule
from .embeddings import EmbeddingError
from .excalidraw import DEFAULT_WIDTH, render_drawing
from .fsrs import (Change as FsrsChange, edit_dictionary, history, list_dictionaries,
                   read_dictionary)
from .iconic import IconChanges, IconResult, set_icon
from .index_policy import IndexPolicy
from .index_watcher import IndexWatcher
from .metrics import Metrics
from .rules import KNOWN_CHECKS, QUOTE_KEYS, _quote_pair
from .search import Map, Matches, SearchIndex, Status
from .structured_documents import BaseChange, CanvasChange
from .vault import FileRevision, MutationResult, RenamedFile, TextFile, TrashedFile, Vault, VaultError, _parts


_READ_ONLY = ToolAnnotations(read_only_hint=True, open_world_hint=False)
_FILE_MUTATION = ToolAnnotations(read_only_hint=False, destructive_hint=True, idempotent_hint=True,
                                 open_world_hint=False)
_INDEX_LOCAL = ToolAnnotations(read_only_hint=False, destructive_hint=False, idempotent_hint=False,
                               open_world_hint=False)
_INDEX_OPEN = ToolAnnotations(read_only_hint=False, destructive_hint=False, idempotent_hint=False)


class FsrsList(TypedDict):
    op: Literal['list']
    after: NotRequired[str]
    limit: NotRequired[int]


class FsrsRead(TypedDict):
    op: Literal['read']
    path: str
    offset: NotRequired[int]
    limit: NotRequired[int]


class FsrsHistory(TypedDict):
    op: Literal['history']
    path: str
    card_id: NotRequired[str | None]
    offset: NotRequired[int]
    limit: NotRequired[int]


class FsrsEdit(TypedDict):
    op: Literal['edit']
    path: str
    expected_revision: str
    changes: list[FsrsChange]
    all_warnings: NotRequired[bool]


FsrsQuery = FsrsList | FsrsRead | FsrsHistory
FsrsMutation = FsrsQuery | FsrsEdit


def _image_result(mime: str, data: bytes) -> CallToolResult:
    image = ImageContent.model_validate({'type': 'image', 'mimeType': mime, 'data': b64encode(data).decode('ascii')})
    return CallToolResult(content=[image])


@contextmanager
def _tool_errors():
    try:
        yield
    except (VaultError, EmbeddingError, CheckerError) as exc:
        raise ToolError(str(exc)) from None


class RequireBearer:
    def __init__(self, app: ASGIApp, token: str):
        self.app = app
        self.token = token.encode('ascii')

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        scheme, _, token = Headers(scope=scope).get('authorization', '').partition(' ')
        if scheme.lower() != 'bearer' or not compare_digest(token.encode('latin-1'), self.token):
            response = Response(status_code=401, headers={'WWW-Authenticate': 'Bearer'})
            await response(scope, receive, send)
            return
        await self.app(scope, receive, send)


_MAP_TOOL = 'obsidian.map'


async def _plugin_tools(ctx: ServerRequestContext[Any, Any], call_next: CallNext) -> HandlerResult:
    headers = getattr(ctx.request, 'headers', {})
    if headers.get('X-Obsidian-Thing-Client') == 'plugin':
        return await call_next(ctx)
    if ctx.method == 'tools/call' and ctx.params and ctx.params.get('name') == _MAP_TOOL:
        return CallToolResult(is_error=True, content=[TextContent(type='text', text='Unknown tool: ' + _MAP_TOOL)])
    result = await call_next(ctx)
    if ctx.method == 'tools/list' and isinstance(result, dict):
        return {**result, 'tools': [tool for tool in result['tools'] if tool['name'] != _MAP_TOOL]}
    return result


def vault_server(
    name: str, vault: Vault, *, writable: bool = False, trash_dir: Path | None = None,
    search: SearchIndex | None = None, iconic_offline: bool = False, fsrs_dictionary: bool = False,
    excalidraw: bool = False, instructions: list[str] | None = None,
    skills_dir: str = DEFAULT_SKILLS_DIR, memory_dir: str = DEFAULT_MEMORY_DIR,
) -> MCPServer:
    instructions = instructions or list(DEFAULT_INSTRUCTIONS)
    server = MCPServer(name, middleware=[_plugin_tools])

    @server.tool(name='obsidian.allowed', description='List allowed paths relative to this vault.',
                 annotations=_READ_ONLY)
    def allowed() -> dict[str, list[str]]:
        return {'paths': vault.allowed}

    @server.tool(name='obsidian.agentsmd', description=(
        'Read this vault’s instructions before your first edit. '
        'The server returns the first readable file of the configured list.'
    ), annotations=_READ_ONLY)
    def agentsmd() -> TextFile:
        with _tool_errors():
            return read_instructions(vault, instructions)

    @server.tool(name='obsidian.skills', description=(
        'List vault skills or read one skill file. '
        'Pass name to read SKILL.md of that skill. '
        'Pass path to read another file inside the skill directory.'
    ), annotations=_READ_ONLY)
    def skills(name: str | None = None, path: str = 'SKILL.md') -> dict[str, Any]:
        with _tool_errors():
            if name is None:
                return cast(dict[str, Any], list_skills(vault, skills_dir))
            return cast(dict[str, Any], read_skill(vault, skills_dir, name, path))

    @server.tool(name='obsidian.memory', description=(
        'List memory notes or read one note. '
        'Pass name without the extension. '
        'Use MEMORY.md to read the index.'
    ), annotations=_READ_ONLY)
    def memory(name: str | None = None) -> dict[str, Any]:
        with _tool_errors():
            if name is None:
                return cast(dict[str, Any], list_memory(vault, memory_dir))
            return cast(dict[str, Any], read_memory(vault, memory_dir, name))

    if writable:
        @server.tool(name='obsidian.memory_write', description=(
            'Create or replace a memory note at the revision from obsidian.memory. '
            'The note needs YAML frontmatter with a description. '
            'Pass MEMORY.md as name to repair the index. '
            'The server checks every index line before it replaces the index.'
        ), annotations=_FILE_MUTATION)
        def memory_write(name: str, content: str, expected_revision: str | None = None) -> dict[str, Any]:
            with _tool_errors():
                if name == MEMORY_INDEX:
                    return cast(dict[str, Any], write_memory_index(vault, memory_dir, content,
                                                                   expected_revision))
                return cast(dict[str, Any], write_memory(vault, memory_dir, name, content,
                                                        expected_revision))

        @server.tool(name='obsidian.memory_delete', description=(
            'Hide a memory note and remove its line from MEMORY.md. '
            'Pass the revision from obsidian.memory. '
            'The hidden copy stays beside the notes.'
        ), annotations=_FILE_MUTATION)
        def memory_delete(name: str, expected_revision: str) -> dict[str, Any]:
            with _tool_errors():
                return cast(dict[str, Any], delete_memory(vault, memory_dir, name, expected_revision))

    @server.tool(name='obsidian.read', description=(
        'Read a UTF-8 text file and return its revision. '
        'Set content to false to read the revision and size without bytes. '
        'That mode accepts a binary file. '
        'A path that ends in / lists the immediate entries of a folder. '
        'Set content to false to return only its path and revision.'
    ), annotations=_READ_ONLY)
    def read(path: str, content: bool = True) -> dict[str, Any]:
        with _tool_errors():
            if path.endswith('/'):
                return cast(dict[str, Any], vault.read_folder(path, content=content))
            return cast(dict[str, Any], vault.read(path) if content else vault.stat(path))

    @server.tool(name='obsidian.attachment_view', description=(
        'View a PNG, JPEG or PDF as an MCP image. '
        'For a PDF, pass a page number from 1. The default is the first page.'
    ), annotations=_READ_ONLY)
    def attachment_view(path: str, page: int | None = None) -> CallToolResult:
        with _tool_errors():
            mime, image = view_attachment(vault, path, page)
            return _image_result(mime, image)

    if excalidraw:
        @server.tool(name='obsidian.excalidraw_render', description=(
            'Render a saved Excalidraw drawing as PNG without Obsidian. '
            'Pass a vault-relative path and an optional width.'
        ), annotations=_READ_ONLY)
        def excalidraw_render(path: str, width: int = DEFAULT_WIDTH) -> CallToolResult:
            with _tool_errors():
                return _image_result('image/png', render_drawing(vault, path, width))

    graph = vault.graph

    @server.tool(name='obsidian.links', description=(
        'List links from a file or links that point to it. '
        'Use direction to select outgoing, incoming or both sets. '
        'Both adds incoming and skipped to the result.'
    ), annotations=_READ_ONLY)
    def links(path: str, direction: Literal['out', 'in', 'both'] = 'both') -> dict[str, Any]:
        with _tool_errors():
            if direction == 'out':
                return {'links': graph.outgoing(path)}
            incoming = graph.incoming(path)
            if direction == 'in':
                return cast(dict[str, Any], incoming)
            return {'links': graph.outgoing(path), 'incoming': incoming['links'],
                    'skipped': incoming['skipped']}

    @server.tool(name='obsidian.media', description=(
        'List local attachments linked from Markdown, Canvas or Bases. '
        'Return metadata, not bytes.'
    ), annotations=_READ_ONLY)
    def media(path: str) -> dict[str, Any]:
        with _tool_errors():
            return {'media': graph.media(path)}

    if writable:
        @server.tool(name='obsidian.attachment_write', description=(
            'Create a PNG, JPEG or PDF from standard base64 data. '
            'To replace one, pass expected_revision from obsidian.read with content set to false.'
        ), annotations=_FILE_MUTATION)
        def attachment_write(path: str, data_base64: str, expected_revision: str | None = None) -> FileRevision:
            with _tool_errors():
                return vault.write_attachment(path, data_base64, expected_revision)

        @server.tool(name='obsidian.write', description=(
            'Create a UTF-8 file if expected_revision is absent or null. '
            'Pass the current revision from obsidian.read to replace a file. '
            'To create an empty folder, end the path in / and omit content and expected_revision.'
        ), annotations=_FILE_MUTATION)
        def write(path: str, content: str = cast(str, None), expected_revision: str | None = None,
                  all_warnings: bool = False) -> MutationResult:
            with _tool_errors():
                return _with_limit(vault.write(path, content, expected_revision), all_warnings)

        @server.tool(name='obsidian.update', description=(
            'Replace one exact match for old with new. '
            'Pass the current revision from obsidian.read.'
        ), annotations=_FILE_MUTATION)
        def update(path: str, old: str, new: str, expected_revision: str,
                   all_warnings: bool = False) -> MutationResult:
            with _tool_errors():
                return _with_limit(vault.update(path, old, new, expected_revision), all_warnings)

    if writable and (vault.canvas or vault.bases):
        @server.tool(name='obsidian.structured_edit', description=(
            'Apply a batch of node and edge edits to a Canvas. '
            'Apply a batch of filter, formula or view edits to a Base. '
            'The file extension selects the editor. '
            'Pass its current revision from obsidian.read.'
        ), annotations=_FILE_MUTATION)
        def structured_edit(path: str, expected_revision: str,
                            changes: list[CanvasChange | BaseChange],
                            all_warnings: bool = False) -> MutationResult:
            with _tool_errors():
                if path.lower().endswith('.canvas') and vault.canvas:
                    result = vault.canvas_edit(path, expected_revision, cast(list[CanvasChange], changes))
                elif path.lower().endswith('.base') and vault.bases:
                    result = vault.base_edit(path, expected_revision, cast(list[BaseChange], changes))
                else:
                    raise VaultError('The path must name an enabled Canvas or Base')
                return _with_limit(result, all_warnings)

    if fsrs_dictionary:
        def _fsrs(request: dict[str, Any]) -> Any:
            op = request['op']
            if op == 'list':
                return list_dictionaries(vault, request.get('after', ''), request.get('limit', 50))
            if op == 'read':
                return read_dictionary(vault, request['path'], request.get('offset', 0),
                                       request.get('limit', 50))
            if op == 'history':
                return history(vault, request['path'], request.get('card_id'),
                               request.get('offset', 0), request.get('limit', 200))
            if not writable:
                raise VaultError('The vault is read-only')
            return _with_limit(edit_dictionary(vault, request['path'], request['expected_revision'],
                                               request['changes']),
                               request.get('all_warnings', False))

        description = (
            'Read FSRS Vocabulary dictionaries, cards or review history. '
            'Pass one request with an op. '
            'Create, update or delete rows with the edit op on a writable vault.'
        )
        if writable:
            @server.tool(name='obsidian.fsrs', description=description, annotations=_FILE_MUTATION)
            def fsrs_writable(request: FsrsMutation) -> dict[str, Any]:
                with _tool_errors():
                    return _fsrs(cast(dict[str, Any], request))
        else:
            @server.tool(name='obsidian.fsrs', description=description, annotations=_READ_ONLY)
            def fsrs_read_only(request: FsrsQuery) -> dict[str, Any]:
                with _tool_errors():
                    return _fsrs(cast(dict[str, Any], request))

    if writable and iconic_offline:
        @server.tool(name='obsidian.iconic_set', description=(
            'Set or clear the icon or color of an existing file.'
        ), annotations=_FILE_MUTATION)
        def iconic_set(path: str, changes: IconChanges) -> IconResult:
            with _tool_errors():
                return set_icon(vault, path, changes)

    if writable:
        @server.tool(name='obsidian.rename', description=(
            'Rename a file or folder in its parent and update visible links. '
            'End a folder path in / and pass a plain new_name. '
            'Pass the current revision from obsidian.read.'
        ), annotations=_FILE_MUTATION)
        def rename(path: str, new_name: str, expected_revision: str) -> RenamedFile:
            with _tool_errors():
                return vault.rename(path, new_name, expected_revision)

    if writable and trash_dir is not None:
        @server.tool(name='obsidian.delete', description=(
            'Move an unreferenced file or an empty folder to the configured trash. '
            'End a folder path in /. '
            'Pass the current revision from obsidian.read.'
        ), annotations=_FILE_MUTATION)
        def delete(path: str, expected_revision: str) -> TrashedFile:
            with _tool_errors():
                return vault.delete(path, expected_revision, trash_dir)

    if search is not None:
        vectors = search.embedder is not None

        @server.tool(name='obsidian.index', description=(
            'Index one Markdown (.md) or plain text (.txt) file.'
            + (' Index an attachment if its MIME type is enabled. '
               'The embedding scope applies. This tool can call the provider.' if vectors else '')
        ), annotations=_INDEX_OPEN if vectors else _INDEX_LOCAL)
        def index(path: str) -> dict[str, str | int]:
            with _tool_errors():
                return search.index(path)

        @server.tool(name='obsidian.query', description=(
            'Search current Markdown and plain text files in the full-text index.'
            + (' Include vector results from the embedding scope. '
               'If the provider fails, return text matches and set vector_unavailable.' if vectors else '')
        ), annotations=_INDEX_OPEN if vectors else _READ_ONLY)
        def query(text: str, limit: int = 10) -> dict[str, Any]:
            with _tool_errors():
                return cast(dict[str, Any], search.query(text, limit))

        @server.tool(name='obsidian.find', description=(
            'Find indexed Markdown notes that match all filters. '
            'The optional filename_regex matches the name with its extension, without folders. '
            'Tags match descendants. Aliases match full values without regard to case. '
            'Set alias_property to look up aliases in a different YAML property. '
            'Use null to check for a property without a value filter.'
        ), annotations=_READ_ONLY)
        def find(tags: list[str] | None = None, aliases: list[str] | None = None,
                 properties: dict[str, str | None] | None = None, alias_property: str = 'aliases',
                 filename_regex: str | None = None, limit: int = 10) -> dict[str, list[str]]:
            with _tool_errors():
                return search.find(tags=tags, aliases=aliases, properties=properties,
                                   alias_property=alias_property, filename_regex=filename_regex, limit=limit)

        @server.tool(name='obsidian.status', description=(
            'Report index coverage, the pending embedding queue, the last full scan, the embedding model '
            'profile, and recorded costs by period and by day. Omit embeddings and costs when this vault '
            'has no embedding profile.'
        ), annotations=_READ_ONLY)
        def status() -> Status:
            with _tool_errors():
                return search.status()

        if vectors:
            @server.tool(name='obsidian.related', description=(
                'Find indexed neighbors of a text file or an enabled attachment. '
                'Index its current revision if needed. Select a Markdown section with its one-based line number. '
                'Filter results by vault-relative paths, MIME types, or outgoing links.'
            ), annotations=_INDEX_OPEN)
            def related(path: str, limit: int = 10, min_score: float | None = None, section_line: int | None = None,
                        include_paths: list[str] | None = None, mime_types: list[str] | None = None,
                        exclude_linked: bool = False) -> Matches:
                with _tool_errors():
                    return search.related(path, limit, min_score, section_line=section_line, include_paths=include_paths,
                                          mime_types=mime_types, exclude_linked=exclude_linked)

            @server.tool(name=_MAP_TOOL, description=(
                'Draw a text file or an enabled attachment and its nearest indexed neighbours on two axes. '
                'Rank the neighbours by their vectors, not by the drawn coordinates. '
                'Filter results by vault-relative paths, MIME types, or outgoing links.'
            ), annotations=_INDEX_OPEN)
            def layout(path: str, limit: int = 10, min_score: float | None = None,
                       section_line: int | None = None, include_paths: list[str] | None = None,
                       mime_types: list[str] | None = None, exclude_linked: bool = False) -> Map:
                with _tool_errors():
                    return search.map(path, limit, min_score, section_line=section_line,
                                      include_paths=include_paths, mime_types=mime_types,
                                      exclude_linked=exclude_linked)

    return server


def _with_limit(result: MutationResult, show_all: bool) -> MutationResult:
    if 'warnings' in result:
        result = {**result, 'warnings': _limited(list(result['warnings']), show_all)}
    return result


def _checks(settings: object, writable: bool) -> dict[str, object]:
    if settings is None:
        settings = {}
    if not isinstance(settings, dict) or set(settings) - set(KNOWN_CHECKS):
        raise ValueError(f'Configure checks as a table of {", ".join(KNOWN_CHECKS)}')
    for name, value in settings.items():
        if name in QUOTE_KEYS:
            _quote_pair(value, name)
        elif not isinstance(value, bool):
            raise ValueError(f'Configure {name} as a boolean')
    if 'inner_quoter' in settings and 'default_quotes' not in settings:
        raise ValueError('Configure default_quotes before inner_quoter')
    if settings and not writable:
        raise ValueError('Configure checks only for a writable vault')
    return {'inline_math_lines': True, **settings} if writable else {}


def _agents(settings: dict) -> tuple[list[str], str, str]:
    agents = settings.get('agents', {})
    if not isinstance(agents, dict) or set(agents) - {'instructions', 'skills_dir', 'memory_dir'}:
        raise ValueError('Configure agents as a table of instructions, skills_dir and memory_dir')
    instructions = agents.get('instructions', list(DEFAULT_INSTRUCTIONS))
    if (not isinstance(instructions, list) or not instructions
            or not all(isinstance(name, str) for name in instructions)):
        raise ValueError('Configure agents.instructions as a list of file names')
    for name in instructions:
        try:
            _parts(name)
        except VaultError:
            raise ValueError('Configure agents.instructions as relative paths with plain names') from None
    skills_dir = agents.get('skills_dir', DEFAULT_SKILLS_DIR)
    memory_dir = agents.get('memory_dir', DEFAULT_MEMORY_DIR)
    if not isinstance(skills_dir, str) or not isinstance(memory_dir, str):
        raise ValueError('Configure agents.skills_dir and agents.memory_dir as strings')
    return list(instructions), skills_dir, memory_dir


def _limited(items: list[str], show_all: bool) -> list[str]:
    limit = 10
    if show_all or len(items) <= limit:
        return items
    return [*items[:limit], f'{len(items) - limit} more warnings; pass all_warnings=true to see them']


def _overlap(first: Path, second: Path) -> bool:
    return first.is_relative_to(second) or second.is_relative_to(first)


def _state_dir(settings: dict) -> Path:
    value = settings.get('state_dir')
    if not isinstance(value, str) or not Path(value).is_absolute():
        raise ValueError('Configure an absolute embedding state_dir')
    state = Path(value).resolve(strict=True)
    info = state.stat()
    if not state.is_dir() or info.st_uid != os.geteuid() or info.st_mode & 0o077:
        raise ValueError('The embedding state directory must be private and owned by the server user')
    return state


def create_app(config: dict) -> Starlette:
    security = TransportSecuritySettings(
        enable_dns_rebinding_protection=True,
        allowed_hosts=config.get('allowed_hosts', ['localhost', 'localhost:*', '127.0.0.1', '127.0.0.1:*', '[::1]', '[::1]:*']),
        allowed_origins=config.get('allowed_origins', []),
    )
    if not isinstance(config.get('vaults'), dict) or not config['vaults']:
        raise ValueError('Configure at least one vault')
    routes: list[Route | Mount] = []
    metrics = None
    metrics_token = None
    if 'metrics_token_env' in config:
        env = config['metrics_token_env']
        metrics_token = os.environ.get(env, '') if isinstance(env, str) else ''
        if not re.fullmatch(r'[a-zA-Z0-9._~+/=-]+', metrics_token):
            raise ValueError('Set a valid bearer token for metrics_token_env')
        metrics = Metrics()
        registry = metrics.registry

        async def scrape(scope: Scope, receive: Receive, send: Send) -> None:
            payload = await run_in_threadpool(generate_latest, registry)
            response = Response(payload, headers={'Content-Type': CONTENT_TYPE_LATEST, 'Cache-Control': 'no-store'})
            await response(scope, receive, send)

        routes.append(Route('/metrics', RequireBearer(scrape, metrics_token), methods=['GET']))
    servers = []
    watchers: list[IndexWatcher] = []
    schedules: list[EmbeddingSchedule] = []
    roots = []
    trash_dirs = set()
    state_dirs: list[Path] = []
    checker_scripts: set[Path] = set()
    mounted = []
    for name, settings in config['vaults'].items():
        if not re.fullmatch(r'[a-zA-Z0-9_-]+', name):
            raise ValueError('A vault ID must use ASCII letters, digits, underscores, or hyphens')
        env = settings['token_env']
        bearer = os.environ.get(env, '')
        if not re.fullmatch(r'[a-zA-Z0-9._~+/=-]+', bearer):
            raise ValueError(f'Set a valid bearer token in {env}')
        if metrics_token is not None and compare_digest(metrics_token, bearer):
            raise ValueError('Use a different bearer token for metrics and vault access')
        allowed = settings['allowed']
        if not isinstance(allowed, list) or not all(isinstance(path, str) for path in allowed):
            raise ValueError('Configure allowed paths as a list of strings')
        writable = settings.get('writable', False)
        if not isinstance(writable, bool):
            raise ValueError('Configure writable as a boolean')
        checker = None
        if 'checker' in settings:
            if not writable:
                raise ValueError('Configure a checker only for a writable vault')
            checker = Checker(settings['checker'])
            checker_scripts.add(checker.script)
        protect_frontmatter = settings.get('protect_frontmatter', False)
        if not isinstance(protect_frontmatter, bool) or (protect_frontmatter and not writable):
            raise ValueError('Configure protect_frontmatter as a boolean for a writable vault')
        checks = _checks(settings.get('checks'), writable)
        instructions, skills_dir, memory_dir = _agents(settings)
        read_obsidian = settings.get('read_obsidian', True)
        if not isinstance(read_obsidian, bool):
            raise ValueError('Configure read_obsidian as a boolean')
        integrations = settings.get('integrations', {})
        defaults = dict(canvas=True, bases=True, media_gallery=False, iconic_offline=False, fsrs_dictionary=False,
                        excalidraw=False)
        if (not isinstance(integrations, dict) or set(integrations) - defaults.keys() or
                not all(isinstance(value, bool) for value in integrations.values())):
            raise ValueError('Configure integrations as a table of supported boolean switches')
        integrations = defaults | integrations
        if integrations['iconic_offline'] and not (read_obsidian and writable):
            raise ValueError('Iconic needs read_obsidian and a writable vault')
        if integrations['fsrs_dictionary'] and not read_obsidian:
            raise ValueError('FSRS Vocabulary needs read_obsidian for settings and review history')
        vault = Vault(Path(settings['root']), allowed, checker=checker, protect_frontmatter=protect_frontmatter,
                      checks=checks, read_obsidian=read_obsidian, canvas=integrations['canvas'],
                      bases=integrations['bases'], media_gallery=integrations['media_gallery'],
                      agent_dirs=[skills_dir, memory_dir])
        policy = IndexPolicy(vault, settings.get('indexing', {}))
        roots.append(vault.root)
        trash_dir = None
        if 'trash_dir' in settings:
            value = settings['trash_dir']
            if not writable or not isinstance(value, str) or not Path(value).is_absolute():
                raise ValueError('Configure trash_dir as an absolute directory for a writable vault')
            trash_dir = Path(value).resolve(strict=True)
            if not trash_dir.is_dir() or trash_dir in trash_dirs:
                raise ValueError('Configure a separate trash directory for each vault')
            trash_dirs.add(trash_dir)
        embeddings = settings.get('embeddings', {})
        if not isinstance(embeddings, dict):
            raise ValueError('Configure embeddings as a table')
        vectors = embeddings.get('enabled', 'embeddings' in settings)
        if not isinstance(vectors, bool):
            raise ValueError('Configure embeddings.enabled as a boolean')
        state = None
        if vectors or 'state_dir' in embeddings:
            state = _state_dir(embeddings)
            if any(_overlap(state, other) for other in state_dirs):
                raise ValueError('Configure separate embedding state directories for each vault')
            state_dirs.append(state)
        if policy.auto and state is None:
            raise ValueError('Automatic indexing needs an embeddings state directory')
        mounted.append((name, bearer, vault, writable, trash_dir, embeddings, state, integrations, policy, vectors,
                        instructions, skills_dir, memory_dir))

    if any(_overlap(trash, root) for trash in trash_dirs for root in roots):
        raise ValueError('The trash and vault directories must not overlap')
    if any(_overlap(state, other) for state in state_dirs for other in (*roots, *trash_dirs)):
        raise ValueError('The embedding state directory must not overlap vaults or trash')

    if any(script.is_relative_to(directory) for script in checker_scripts
           for directory in (*roots, *trash_dirs, *state_dirs)):
        raise ValueError('Keep checker scripts outside vaults, trash and embedding state')

    for (name, token, vault, writable, trash_dir, embeddings, state, integrations, policy, vectors,
         instructions, skills_dir, memory_dir) in mounted:
        search = (SearchIndex(vault, embeddings, state, indexing=policy, vectors=vectors, metrics=metrics)
                  if state is not None else None)
        if search is not None:
            if vectors and metrics is not None:
                metrics.queue_sources.append(search.queue_depth)
            if policy.auto:
                watchers.append(IndexWatcher(search))
            if vectors:
                schedule = EmbeddingSchedule(search, embeddings)
                if schedule.enabled:
                    schedules.append(schedule)
        server = vault_server(name, vault, writable=writable, trash_dir=trash_dir, search=search,
                              iconic_offline=integrations['iconic_offline'], fsrs_dictionary=integrations['fsrs_dictionary'],
                              excalidraw=integrations['excalidraw'], instructions=instructions,
                              skills_dir=skills_dir, memory_dir=memory_dir)
        if metrics is not None:
            server.middleware.append(metrics.observe_mcp)
        app = server.streamable_http_app(
            stateless_http=True, json_response=True, transport_security=security,
            max_request_body_size=UPLOAD_REQUEST_LIMIT if writable else DEFAULT_MAX_REQUEST_BODY_SIZE,
        )
        routes.append(Mount(f'/vaults/{name}', app=RequireBearer(app, token)))
        servers.append(server)

    @asynccontextmanager
    async def lifespan(app: Starlette):
        async with AsyncExitStack() as stack:
            for server in servers:
                await stack.enter_async_context(server.session_manager.run())
            for watcher in watchers:
                watcher.start()
                stack.push_async_callback(run_in_threadpool, watcher.stop)
            for schedule in schedules:
                schedule.start()
                stack.push_async_callback(run_in_threadpool, schedule.stop)
            yield

    return Starlette(routes=routes, lifespan=lifespan)
