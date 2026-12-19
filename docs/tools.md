# Tools

Every vault serves its own endpoint, and the tools differ by what that vault allows. A read-only vault offers no write tool at all. A vault without a state directory offers no index tool. The client sees only the tools that its vault can run

Each tool declares MCP annotations. `readOnlyHint` says whether the call changes its environment. `destructiveHint` marks calls that can overwrite or remove vault data. `idempotentHint` marks safe retries of file mutations. The server sets `openWorldHint = false` for local tools. It leaves the default for calls that may reach an embedding provider. Clients must treat hints as untrusted

| Appears when | Tools |
| --- | --- |
| Always | `allowed`, `agentsmd`, `skills`, `memory`, `read`, `links`, `media`, `attachment_view` |
| `writable = true` | `memory_write`, `memory_delete`, `write`, `update`, `rename`, `attachment_write` |
| `writable = true` and `trash_dir` | `delete` |
| `writable = true` and Canvas or Bases | `structured_edit` |
| The FSRS Vocabulary integration | `fsrs` |
| `writable = true` and the Iconic integration | `iconic_set` |
| The Excalidraw integration | `excalidraw_render` |
| A state directory | `index`, `query`, `find`, `status` |
| A state directory and embeddings | `related`, and `map` for the plugin client |

Every tool name starts with `obsidian.`. Each one applies the vault allowlist, and a hidden path or a symbolic link is refused

## Vault and instructions

| Tool | Arguments | Result |
| --- | --- | --- |
| `obsidian.allowed` | none | `paths`: the allowed paths, relative to the vault root, with `.` for the whole vault |
| `obsidian.agentsmd` | none | The first readable file of the configured instruction list, as `path`, `content` and `revision` |
| `obsidian.skills` | `name = null`, `path = "SKILL.md"` | The vault skills with their names, descriptions and `SKILL.md` paths, or one file of a named skill |
| `obsidian.memory` | `name = null` | The memory notes with their names, descriptions, types and revisions, or one note by name |

The agent paths come from the `agents` table. See [vault instructions, skills and memory](agents.md). Read `obsidian.agentsmd` before the first edit of a session. The server does not enforce that call

`obsidian.skills` reads `SKILL.md` when `name` is set and `path` is omitted. A `path` other than `SKILL.md` stays inside the skill directory. `obsidian.memory` reads `MEMORY.md` when `name` is `MEMORY.md`

## Reading

| Tool | Arguments | Result |
| --- | --- | --- |
| `obsidian.read` | `path`, `content = true` | `path`, `revision` and text, byte size, or folder entries, as described below |
| `obsidian.links` | `path`, `direction = "both"` | `links` from the file, or `links` and `skipped` that point to it |
| `obsidian.media` | `path` | `media`: the local attachments that the document links, with `path`, `mime_type` and `size_bytes` |
| `obsidian.attachment_view` | `path`, `page = null` | A PNG, JPEG or PDF page as MCP image content |

A file revision is the SHA-256 of its bytes. The read limit is 1 MiB for a text file. The tool refuses a non-UTF-8 file or a file with a NUL byte. Set `content = false` to read the revision and size of a file without its bytes

End a path in `/` to read a folder, for example `Notes/`. Use `./` for the root if the allowlist includes the whole vault. The `entries` list contains immediate files and folders by vault-relative path. Folder entries end in `/`, and the list excludes hidden entries and symlinks. Set `content = false` to get only `path` and `revision`. A folder revision tracks changes to the directory itself, not changes to file contents

`attachment_view` accepts `.png`, `.jpg`, `.jpeg` and `.pdf` files up to 5 MiB. It accepts single-frame images up to 16 megapixels. It returns their original bytes in the same MCP image block that `excalidraw_render` uses. For a PDF, it returns one page as PNG, with at most 1600 pixels on the longest side. Pass `page = 1` for the first page, or omit `page`. The tool does not extract PDF text

PDF preview needs Poppler's `pdftoppm` on the server's `PATH`. The Nix package and Docker image include it. Preview does not need Obsidian, Excalidraw or an embedding provider

`direction = "out"` returns `links` from the file. `direction = "in"` returns the occurrences in `links` and the unreadable documents in `skipped`. `direction = "both"` returns `links` from the file, `incoming` occurrences and `skipped`. See [links and attachments](graph.md) for the fields of a link and the meaning of each status

## Writing

Run `obsidian.agentsmd` before the first edit of a session. Read the current revision before you replace, rename, or delete an entry

| Tool | Arguments | Result |
| --- | --- | --- |
| `obsidian.write` | `path`, `content` (omit for folders), `expected_revision = null`, `all_warnings = false` | `path`, `revision`, and `warnings` when a rule or a checker reports one |
| `obsidian.attachment_write` | `path`, `data_base64`, `expected_revision = null` | `path` and `revision` of a PNG, JPEG or PDF |
| `obsidian.update` | `path`, `old`, `new`, `expected_revision`, `all_warnings = false` | The same result, after one exact replacement |
| `obsidian.rename` | `path`, `new_name`, `expected_revision` | `path` of the new name, `previous_path`, `revision`, and `updated`: the documents whose links changed, each with its revision |
| `obsidian.delete` | `path`, `expected_revision` | `path`, `revision` and `trash_id` |
| `obsidian.memory_write` | `name`, `content`, `expected_revision = null` | The new revision and path, with `index_revision` when the server updates `MEMORY.md` |
| `obsidian.memory_delete` | `name`, `expected_revision` | `path`, `revision`, `trash`, and `index_revision` after the line leaves `MEMORY.md` |

- **`write`** needs `content` for a file. It creates a new file without `expected_revision` and refuses to replace an existing file without its revision. To create a folder, end `path` in `/` and omit `content` and `expected_revision`. Its parent must already exist
- **`attachment_write`** takes standard base64 without a data URL prefix. The same formats and source size limits apply as for `attachment_view`. It stores the original bytes and refuses encrypted PDFs. To replace a file, get its revision with `obsidian.read(path, content = false)`. The tool checks the file format instead of running the text rules or checker
- **`update`** replaces the one place where `old` occurs. The fragment must occur exactly once, and two overlapping matches refuse the edit
- **`rename`** accepts a file or folder and keeps it in the same parent. See [rename and delete](graph.md#rename-and-delete) for link checks and limits
- **`delete`** moves a file or empty folder to the configured trash. See [rename and delete](graph.md#rename-and-delete) for the refusal conditions
- **`memory_write`** updates the line of the note in `MEMORY.md`. Pass `name = "MEMORY.md"` to replace the index as a whole. The server checks the index before that write
- **`memory_delete`** hides a note rather than destroying it: the copy stays in the agent trash beside the notes, and the line leaves the index in the same call

`obsidian.memory_write` needs frontmatter that carries a description for a note. It refuses an index when a line names no note, when a note has no line, or when a note is named twice. Use it to reorder the index or to repair it after a note was removed with the file tools

A text write also refuses when it would produce an invalid Canvas, Base or YAML frontmatter, when a configured rule reports an error, and when the checker rejects the change. The reply carries at most ten warnings unless you pass `all_warnings = true`. See [Markdown rules](vault-rules.md), [write checker](checker.md) and [structured edits](structured-edits.md)

## Structured edits

`obsidian.structured_edit(path, expected_revision, changes, all_warnings = false)` applies a batch in order and validates the final document. One failed step leaves the file unchanged. The file extension selects the editor

A `.canvas` path takes these operations:

| `op` | Fields | Effect |
| --- | --- | --- |
| `put_node` | `id`, `fields` | Add a node, or update the named fields of an existing node |
| `put_edge` | `id`, `fields` | Add an edge, or update the named fields of an existing edge |
| `remove_node` | `id` | Remove the node, with its edges in the same batch |
| `remove_edge` | `id` | Remove the edge |

A `.base` path takes these operations. The server does not evaluate a formula

| `op` | Fields | Effect |
| --- | --- | --- |
| `set_filters` | `value`, `view` | Replace the filters of the Base, or of one view |
| `set_formula` | `name`, `value` | Add or replace a formula |
| `remove_formula` | `name` | Delete a formula |
| `put_view` | `name`, `fields` | Add a view, or update the named fields of an existing view |
| `remove_view` | `name` | Delete a view |

The tool appears when `writable = true` and at least one of Canvas or Bases is enabled. A path of a disabled editor is refused

## Vault integrations

Each tool below needs its integration switch, and a writable vault where it changes a file. See [vault integrations](integrations.md)

| Tool | Arguments | Result |
| --- | --- | --- |
| `obsidian.iconic_set` | `path`, `changes` | `path`, `icon` and `color` after the change. `changes` holds `icon`, `color` or both, and null clears a value |
| `obsidian.fsrs` | `request` | One of the four results below, selected by `request.op` |
| `obsidian.excalidraw_render` | `path`, `width = 1600` | A PNG image of a saved drawing, without Obsidian |

`obsidian.fsrs` takes one `request` object. The schema of `request` requires the fields of the selected `op`

| `op` | Fields | Result |
| --- | --- | --- |
| `list` | `after = ""`, `limit = 50` | `dictionaries` after a path, with their columns and card counts, `skipped` and `next_after` |
| `read` | `path`, `offset = 0`, `limit = 50` | `cards` with their cells, FSRS state and review count. Rows start at zero. `next_offset` follows the page |
| `history` | `path`, `card_id = null`, `offset = 0`, `limit = 200` | `reviews` with grade and prior state for one card or the whole dictionary, and `ignored_lines` |
| `edit` | `path`, `expected_revision`, `changes`, `all_warnings = false` | The document after `create`, `update` or `delete` rows, applied in order |

The `edit` op needs a writable vault. It takes a row index for `update` and `delete`, and `cells` for `create` and `update`. It does not accept the schedule columns. Get the revision from the `read` op

## Search

The index tools need a state directory. The vector tools need an embedding profile on top. See [semantic search](semantic-search.md) for the index, the providers and the costs

| Tool | Arguments | Result |
| --- | --- | --- |
| `obsidian.index` | `path` | `path`, `revision` and `chunks`: the fragments the index holds for the file |
| `obsidian.query` | `text`, `limit = 10` | `matches`: one entry per file, ranked from text matches and vectors. `vector_unavailable` is set when the provider fails |
| `obsidian.find` | `tags`, `aliases`, `properties`, `alias_property = "aliases"`, `filename_regex`, `limit = 10` | `paths` in path order. Every filter must match, from one to 32 filters, and the tool needs no embeddings |
| `obsidian.status` | none | Index coverage, the embedding queue, the last full scan, the model profile and recorded costs |
| `obsidian.related` | `path`, `limit = 10`, `min_score = null`, `section_line = null`, `include_paths = null`, `mime_types = null`, `exclude_linked = false` | The nearest indexed neighbours, one entry per file, each with its best score and location |
| `obsidian.map` | The arguments of `related` | The same files in the same rank order, with coordinates on two axes |

`obsidian.index`, `obsidian.query`, `obsidian.related` and `obsidian.map` can write index state. With an embedding profile they can also call the provider. Their annotations report that state

`obsidian.map` is a plugin-only tool. The server hides it from `tools/list` and refuses it unless the client sends the header `X-Obsidian-Thing-Client: plugin`. The header selects the client interface. It does not replace the bearer token or change vault permissions

## Errors and warnings

A refused call returns an error text that names the cause, such as an unavailable path, a mismatched revision, a rule finding or a document that would become invalid. The tool result sets `is_error`, and the agent reads the message

A warning is advice that does not block the change: an old rule finding that the file already had, a finding in the file that the edit does not touch, or a message from the write checker. A rule error blocks the write. The checker blocks a write when it rejects the change, fails, times out, or prints more than 16 KiB

The server serializes MCP mutations to one path. It cannot lock out Obsidian or another writer, so a revision check protects against every change the server can see, and an unsaved buffer in Obsidian stays invisible until it is saved
