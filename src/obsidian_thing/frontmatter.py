import re
from datetime import date, datetime
from enum import Enum, auto
from math import isfinite

from ruamel.yaml import YAML
from ruamel.yaml.error import YAMLError
from ruamel.yaml.nodes import MappingNode, Node, ScalarNode, SequenceNode


class FrontmatterState(Enum):
    ABSENT = auto()
    VALID = auto()
    INVALID = auto()


_DELIMITER = re.compile(r'^---[ \t]*\r?$', re.MULTILINE)


def frontmatter_state(markdown: str) -> FrontmatterState:
    return frontmatter_nodes(markdown)[0]


def frontmatter_span(text: str) -> tuple[FrontmatterState, tuple[int, int, int] | None]:
    bom = int(text.startswith('\ufeff'))
    opening = _DELIMITER.match(text[bom:])
    if opening is None:
        return FrontmatterState.ABSENT, None
    start = opening.end() + bom
    closing = _DELIMITER.search(text, start + 1)
    if closing is None:
        return FrontmatterState.INVALID, None
    return FrontmatterState.VALID, (start, closing.start(), closing.end())


def frontmatter_nodes(markdown: str, *, typed: bool = False) -> tuple[FrontmatterState, MappingNode | None]:
    state, span = frontmatter_span(markdown)
    if span is None:
        return state, None
    try:
        # Property names are text. Read the node tree without constructing YAML values.
        root = YAML(typ='safe' if typed else 'base', pure=True).compose(markdown[span[0]:span[1]])
    except (YAMLError, RecursionError):
        return FrontmatterState.INVALID, None
    if root is None:
        return FrontmatterState.VALID, None
    if not isinstance(root, MappingNode):
        return FrontmatterState.INVALID, None
    pending = [root]
    seen = set()
    while pending:
        node = pending.pop()
        if node in seen:
            continue
        seen.add(node)
        if isinstance(node, MappingNode):
            keys: set[str] = set()
            for key, value in node.value:
                if not isinstance(key, ScalarNode) or key.value in keys:
                    return FrontmatterState.INVALID, None
                keys.add(key.value)
                pending.append(value)
        elif isinstance(node, SequenceNode):
            pending.extend(node.value)
    return FrontmatterState.VALID, root


_YAML = 'tag:yaml.org,2002:'
_PROPERTY_TYPES = frozenset(('text', 'number', 'checkbox', 'date', 'datetime', 'multitext', 'tags'))


def _is_scalar(node: Node, *tags: str) -> bool:
    return isinstance(node, ScalarNode) and node.tag in tuple(_YAML + tag for tag in tags)


def _matches_property(node: Node, kind: str) -> bool:
    if _is_scalar(node, 'null'):
        return True
    if kind in ('multitext', 'tags'):
        return (isinstance(node, SequenceNode) and node.tag == _YAML + 'seq'
                and all(_is_scalar(item, 'str') for item in node.value))
    if not isinstance(node, ScalarNode):
        return False
    if kind == 'text':
        return _is_scalar(node, 'str')
    if kind in ('date', 'datetime'):
        if not _is_scalar(node, 'str', 'timestamp') or not re.match(r'^\d{4}-\d{2}-\d{2}', node.value):
            return False
        try:
            if kind == 'date':
                return date.fromisoformat(node.value).isoformat() == node.value
            if len(node.value) <= 10 or node.value[10] != 'T':
                return False
            datetime.fromisoformat(node.value)
            return True
        except ValueError:
            return False
    tags = ('bool',) if kind == 'checkbox' else ('int', 'float')
    if not _is_scalar(node, *tags):
        return False
    try:
        value = YAML(typ='safe', pure=True).constructor.construct_object(node)
    except (ValueError, KeyError, TypeError, YAMLError, OverflowError):
        return False
    return kind == 'checkbox' or type(value) is int or isfinite(value)


def _same_property(before: Node | None, after: Node) -> bool:
    if before is None:
        return False
    pending = [(before, after)]
    seen: set[tuple[Node, Node]] = set()
    while pending:
        pair = left, right = pending.pop()
        if pair in seen:
            continue
        seen.add(pair)
        if type(left) is not type(right) or left.tag != right.tag:
            return False
        if isinstance(left, ScalarNode):
            if left.value != right.value:
                return False
        elif len(left.value) != len(right.value):
            return False
        elif isinstance(left, MappingNode):
            for (lk, lv), (rk, rv) in zip(left.value, right.value):
                pending.extend(((lk, rk), (lv, rv)))
        else:
            pending.extend(zip(left.value, right.value))
    return True


def property_errors(before: MappingNode | None, after: MappingNode,
                    types: dict[str, str]) -> list[str]:
    previous = {key.value: value for key, value in before.value} if before else {}
    errors = []
    for key, value in after.value:
        kind = types.get(key.value)
        if (kind in _PROPERTY_TYPES and not _matches_property(value, kind)
                and not _same_property(previous.get(key.value), value)):
            errors.append(f'{key.value!r} must have Obsidian type {kind!r}')
    return errors
