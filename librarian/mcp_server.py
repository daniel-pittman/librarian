"""Librarian MCP server — exposes the activity database to MCP clients.

This wraps the librarian CLI behind an MCP server (``MCPServer`` on mcp 2.x,
``FastMCP`` on mcp 1.x) so any MCP-capable client
(Claude Code, etc.) can search and mutate the database without copy/pasting
context between sessions.

* Read tools (search, get, filter, stats, list, ...) need no session label.
* Write tools require a ``session_label`` so the change ledger can attribute
  every mutation.
* If ``LIBRARIAN_MEMORY_DIR`` is set, the directory's Markdown files are
  exposed as MCP resources. There is **no personal default** — the resource
  surface is opt-in only.

Self-bootstrapping venv
-----------------------
The script self-bootstraps an **in-repo** ``.venv`` (pyyaml + mcp) on first run
and re-execs under it. The builder Python is discovered generically: the
interpreter that launched the script if it is new enough, else the first
``python3`` on ``PATH`` that satisfies the minimum version. There is no
hardcoded user pyenv path.

Run it directly::

    python3 -m librarian.mcp_server

Register it with an MCP client by pointing the client at that command.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
from pathlib import Path

# ---------------------------------------------------------------------------
# Self-bootstrap: build the in-repo .venv if missing, then re-exec under it.
# This must run before any third-party import (yaml, mcp).
# ---------------------------------------------------------------------------

# The repository root is two levels up from this file (librarian/mcp_server.py).
_REPO_ROOT = Path(__file__).resolve().parent.parent
_VENV_DIR = _REPO_ROOT / ".venv"
_VENV_PY = _VENV_DIR / "bin" / "python3"
# Keep the mcp range in step with pyproject.toml: an unpinned ``mcp`` here
# installs whatever major is newest, which is how mcp 2.x broke the server.
_VENV_DEPS = ("pyyaml", "mcp>=1.0,<3")
_MIN_PY = (3, 10)  # the `mcp` package requires >= 3.10


def _find_builder_python() -> str:
    """Return a ``python3`` executable able to build the venv (>= 3.10).

    Prefers the interpreter that launched this script; otherwise probes
    ``python3`` / ``python3.13`` / ... on ``PATH`` and common install
    locations. Every candidate is version-gated. No user-specific path is
    hardcoded — discovery is fully generic.
    """
    import shutil

    if sys.version_info >= _MIN_PY:
        return sys.executable

    candidates = [
        shutil.which("python3"),
        shutil.which("python3.13"),
        shutil.which("python3.12"),
        shutil.which("python3.11"),
        shutil.which("python3.10"),
        "/opt/homebrew/bin/python3",
        "/usr/local/bin/python3",
        "/usr/bin/python3",
    ]
    probe = f"import sys; sys.exit(0 if sys.version_info >= {_MIN_PY} else 1)"
    seen: set[str] = set()
    for candidate in candidates:
        if not candidate or candidate in seen or not os.path.exists(candidate):
            continue
        seen.add(candidate)
        try:
            subprocess.check_call(
                [candidate, "-c", probe],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            return candidate
        except (subprocess.CalledProcessError, OSError):
            continue
    raise RuntimeError(
        f"No python3 >= {_MIN_PY[0]}.{_MIN_PY[1]} found to build {_VENV_DIR}; "
        f"install one and retry."
    )


def _bootstrap_venv() -> None:
    """Create the in-repo ``.venv`` if absent, then re-exec this script in it."""
    if not _VENV_PY.exists():
        builder = _find_builder_python()
        # Log to stderr so the MCP stdio transport (stdout) is not corrupted.
        print(f"[librarian-mcp] bootstrapping {_VENV_DIR} with {builder}", file=sys.stderr)
        subprocess.check_call([builder, "-m", "venv", str(_VENV_DIR)])
        subprocess.check_call(
            [str(_VENV_PY), "-m", "pip", "install", "--quiet", "--upgrade", "pip"]
        )
        subprocess.check_call([str(_VENV_PY), "-m", "pip", "install", "--quiet", *_VENV_DEPS])
    if os.path.realpath(sys.executable) != os.path.realpath(str(_VENV_PY)):
        os.execv(str(_VENV_PY), [str(_VENV_PY), __file__, *sys.argv[1:]])


# Only bootstrap when run as a script; importing the module (e.g. in tests)
# should not trigger a venv build or a re-exec.
if __name__ == "__main__":
    # When invoked by file path (``python path/to/mcp_server.py``) instead of
    # as a module (``python -m librarian.mcp_server``), Python leaves
    # ``__package__`` empty, and the relative imports below crash with
    # ``ImportError: attempted relative import with no known parent package``.
    # Repair the package context here -- before any relative import runs --
    # so both invocation styles work.
    if not __package__:
        sys.path.insert(0, str(_REPO_ROOT))
        __package__ = "librarian"
    _bootstrap_venv()

# mcp 2.x renamed FastMCP to MCPServer and moved it; mcp 1.x only has the old
# name. Accept both so an existing ``.venv`` built on 1.x keeps working after
# a pull, while fresh installs get 2.x. The constructor arguments and the
# ``tool``/``resource`` decorators used below are the same on both majors.
# Fall back only when the 2.x module itself is absent: a missing dependency
# of an installed 2.x (or a missing ``mcp``) must surface as itself, not as a
# confusing "No module named 'mcp.server.fastmcp'".
try:
    from mcp.server.mcpserver import MCPServer  # noqa: E402
    from mcp.server.mcpserver.exceptions import ToolError  # noqa: E402
except ModuleNotFoundError as exc:
    if exc.name != "mcp.server.mcpserver":
        raise
    from mcp.server.fastmcp import FastMCP as MCPServer  # noqa: E402
    from mcp.server.fastmcp.exceptions import ToolError  # noqa: E402

from .paths import resolve_paths  # noqa: E402

# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------

_CLI_MODULE = "librarian.cli"
_PATHS = resolve_paths()

INSTRUCTIONS = """\
librarian — a local-first, plain-text activity tracker exposed over MCP.

The server wraps a YAML database of activity "entries". Each entry has core
fields (id, date, title, description, tags, docs) plus optional structured
"blocks" defined by a pluggable schema (e.g. post-tenure-review or
continuing-education-credit blocks).

Workflow rules:

1. Search before creating. Call `librarian_similar` or `librarian_search`
   first to avoid duplicate entries.
2. Never edit the YAML directly — every change must go through the write
   tools so the change ledger captures it.
3. Every write tool requires `session_label`, formatted `<context>:<purpose>`
   (e.g. `cli:main-curator`). The label feeds the ledger so other sessions can
   audit who/where each change came from.
4. Tag entries richly and consistently — run `librarian_tags` first to reuse
   established tag forms.
5. Structured blocks are validated against the active schema. Inspect the
   schema with `librarian_schema`.
"""

mcp = MCPServer("librarian", instructions=INSTRUCTIONS)


def _run_cli(
    args: list[str], *, stdin: str | None = None, extra_env: dict[str, str] | None = None
) -> dict:
    """Invoke the librarian CLI as a subprocess and capture its result.

    The current environment (including any LIBRARIAN_* overrides) is passed
    through so the child sees the same data home as the server.
    """
    env = os.environ.copy()
    if extra_env:
        env.update(extra_env)
    result = subprocess.run(
        [sys.executable, "-m", _CLI_MODULE, *args],
        capture_output=True,
        text=True,
        input=stdin,
        env=env,
        cwd=str(_REPO_ROOT),
    )
    return {
        "ok": result.returncode == 0,
        "exit_code": result.returncode,
        "stdout": result.stdout,
        "stderr": result.stderr,
    }


class InvalidLabelError(ToolError, ValueError):
    """A malformed ``session_label``.

    It must be a ``ToolError``: mcp 2.x sends a client the message of a
    ``ToolError`` only, and replaces any other exception with a bare "Error
    executing tool <name>", which would hide how to fix the label. It is also
    a ``ValueError`` so direct Python callers can keep catching that.
    """


def _validate_label(label: str) -> str:
    """Validate a session label. Raise InvalidLabelError on malformed input."""
    if not isinstance(label, str) or not label.strip():
        raise InvalidLabelError(
            "session_label is required and must be non-empty. "
            "Format: <context>:<short-purpose>, e.g. 'cli:demo-prep'"
        )
    label = label.strip()
    if any(ch.isspace() for ch in label):
        raise InvalidLabelError("session_label may not contain whitespace")
    if len(label) > 120:
        raise InvalidLabelError("session_label must be 120 characters or fewer")
    return label


def _out(result: dict) -> str:
    """Return stdout, or an ERROR string built from stderr/stdout on failure."""
    if result["ok"]:
        return result["stdout"]
    msg = (result["stderr"] or result["stdout"]).strip()
    # The CLI prints its own `ERROR: ...` to stdout on failure; don't double
    # the prefix when we fall back to stdout.
    return msg if msg.startswith("ERROR:") else f"ERROR: {msg}"


def _capped(result: dict, cap: int = 50_000) -> str:
    """Like :func:`_out`, but truncate very long successful output.

    Used by the potentially large read tools (search / list / project) so a
    CLI failure still surfaces its stderr instead of returning empty output.

    When truncation fires, the notice tries to reconstruct "showing M of N
    entries" from the CLI's ``Found N entries ...`` count-header so a
    partial result is never mistakable for a complete one — issue #38's
    "silent drop past the cap" was the failure the naive
    ``[... truncated]`` marker permitted. Callers can then reissue with
    narrower filters or fetch specific ids via ``librarian_get``.
    """
    out = _out(result)
    if len(out) <= cap:
        return out
    truncated = out[:cap]
    # Try to surface how many entries the CLI actually enumerated so the
    # caller knows how many got dropped.
    total: int | None = None
    for line in out.splitlines()[:3]:
        # Common count-header shapes:
        #   "Found N entries matching '...':"
        #   "Found N tag-matched entries for '...':"
        #   "Total entries: N"
        # Match the first integer on any of these lines.
        m = re.search(r"\b(?:Found|Total entries:)\s*(\d+)\b", line)
        if m:
            total = int(m.group(1))
            break
    # Count how many complete entries survive in the truncated body.
    shown = _count_surviving_entries(truncated)
    if total is not None:
        notice = (
            f"\n\n[... truncated: showing {shown} of {total} entries. "
            f"Narrow the query, use a brief mode, or fetch individual ids "
            f"via librarian_get.]"
        )
    else:
        notice = "\n\n[... truncated: response exceeded output cap.]"
    return truncated + notice


def _count_surviving_entries(text: str) -> int:
    """Count complete entries in a possibly-truncated CLI output.

    Brief output prints one ``id`` per line inside a table row; full output
    prints ``id:`` fields inside a YAML block. We take the union of the two
    conservative signals so brief-vs-full truncation both surface a count.
    """
    # Full-mode: each YAML entry has a top-level ``id: <slug>`` line.
    full_count = len(re.findall(r"(?m)^id:\s+\S+", text))
    if full_count:
        return full_count
    # Brief-mode: each row starts with two spaces, a date, and a pipe.
    return len(re.findall(r"(?m)^\s{2}\d{4}-\d{2}-\d{2}\s+\|", text))


# =============================================================================
# READ tools
# =============================================================================


@mcp.tool()
def librarian_search(
    query: str,
    changed_since: str | None = None,
    changed_until: str | None = None,
    full: bool = False,
) -> str:
    """Full-text search across all entries. Use first when asked "is X tracked?".

    Matching is case-insensitive. An entry matches when it contains every
    word of the query, in any order and anywhere in the entry; entries that
    hold the query as one phrase rank first. A double-quoted part of the
    query (``"Jordan Avery" conference``) must appear as written. A 0 for
    several words means no single entry within the date/changed window holds
    them all: the output then names a term worth retrying alone, so retry
    before concluding something is not on record. For a person, use
    ``librarian_contact`` and then ``librarian_get`` on each source entry it
    lists.

    Returns brief rows by default (id, date, title) so a wide query fits
    under the MCP output cap without silently dropping tail results — the
    v1.8.2 fix for issue #38. Follow up with ``librarian_get`` for each id
    you want the full body of. Pass ``full=True`` to receive complete entry
    bodies, understanding that broad queries may hit the truncation cap.

    ``changed_since`` / ``changed_until`` restrict results to entries whose
    last ledger-recorded change falls in that window (ISO timestamp; naive
    = UTC). Entries with no ledger history are excluded when either bound
    is set.
    """
    args = ["search", query]
    if not full:
        args.append("--brief")
    if changed_since:
        args += ["--changed-since", changed_since]
    if changed_until:
        args += ["--changed-until", changed_until]
    return _capped(_run_cli(args))


@mcp.tool()
def librarian_get(entry_id: str) -> str:
    """Fetch the complete YAML for one entry by its id."""
    return _out(_run_cli(["get", entry_id]))


@mcp.tool()
def librarian_filter(
    category: str | None = None,
    block_field: str | None = None,
    after: str | None = None,
    before: str | None = None,
    year: str | None = None,
    tag: str | None = None,
    has_block: str | None = None,
    changed_since: str | None = None,
    changed_until: str | None = None,
    brief: bool = False,
) -> str:
    """Filter entries by schema block field, date range, tag, or block presence.

    `block_field` is `BLOCK.FIELD=VALUE` (e.g. `ptr.category=scholarly`).
    `changed_since` / `changed_until` restrict results to entries whose last
    ledger-recorded change falls in that window (ISO timestamp; naive = UTC).
    Combine with `tag` to find what changed since you last pulled — useful
    before exporting a slice into an external system (e.g. tag="grant",
    changed_since="2026-05-01"). Entries with no ledger history are excluded
    when either bound is set.
    """
    args = ["filter"]
    if category:
        args += ["--category", category]
    if block_field:
        if "=" not in block_field:
            return "ERROR: block_field must be in BLOCK.FIELD=VALUE form"
        path, value = block_field.split("=", 1)
        args += ["--block-field", path, value]
    if after:
        args += ["--after", after]
    if before:
        args += ["--before", before]
    if year:
        args += ["--year", year]
    if tag:
        args += ["--tag", tag]
    if has_block:
        args += ["--has-block", has_block]
    if changed_since:
        args += ["--changed-since", changed_since]
    if changed_until:
        args += ["--changed-until", changed_until]
    if brief:
        args.append("--brief")
    return _out(_run_cli(args))


@mcp.tool()
def librarian_stats() -> str:
    """Summary statistics, grouped by the active schema's blocks."""
    return _out(_run_cli(["stats"]))


@mcp.tool()
def librarian_rollup(
    block: str,
    sum_field: str | None = None,
    group_by: str | None = None,
    block_field: str | None = None,
    after: str | None = None,
    before: str | None = None,
    year: str | None = None,
    during: str | None = None,
    tag: str | None = None,
) -> str:
    """Aggregate one block's entries into counts and totals (machine-readable).

    Rolls up every entry carrying `block`, optionally summing an integer field
    and/or grouping by a field. Use this for portfolio totals — e.g.
    `block="grant", sum_field="amount", group_by="status"` answers "how much
    funding is awarded vs. pending?".

    `block_field` is `BLOCK.FIELD=VALUE` (e.g. `grant.role=pi`) and, with
    `tag` / `after` / `before` / `year` / `during`, scopes the set that is
    rolled up. Returns the JSON rollup dict (count, sum, per-group breakdown).
    """
    args = ["rollup", block, "--json"]
    if sum_field:
        args += ["--sum", sum_field]
    if group_by:
        args += ["--group-by", group_by]
    if block_field:
        if "=" not in block_field:
            return "ERROR: block_field must be in BLOCK.FIELD=VALUE form"
        path, value = block_field.split("=", 1)
        args += ["--block-field", path, value]
    if after:
        args += ["--after", after]
    if before:
        args += ["--before", before]
    if year:
        args += ["--year", year]
    if during:
        args += ["--during", during]
    if tag:
        args += ["--tag", tag]
    return _out(_run_cli(args))


@mcp.tool()
def librarian_tags() -> str:
    """List every tag in use, with frequency counts."""
    return _out(_run_cli(["tags"]))


@mcp.tool()
def librarian_validate() -> str:
    """Validate the database for parse, schema, and inventory-integrity issues."""
    return _out(_run_cli(["validate"]))


@mcp.tool()
def librarian_schema() -> str:
    """Describe the active schema — its blocks, fields, types, and enum values.

    Output enumerates each enum field's allowed values (including dependent
    enums like category -> subcategory), so valid choices are discoverable
    without reading schema.yaml.
    """
    return _out(_run_cli(["schema"]))


@mcp.tool()
def librarian_env() -> str:
    """Show the resolved data-home paths and their sources (the 'truth sources').

    Reports where each librarian resource (activities, files, ledger, schema,
    root, ...) resolves to, which LIBRARIAN_* variable set it, and whether it
    exists — so you can discover the active setup without inspecting the
    environment. Paths are local to this machine.
    """
    return _out(_run_cli(["env"]))


@mcp.tool()
def librarian_list(
    brief: bool = True, changed_since: str | None = None, changed_until: str | None = None
) -> str:
    """List all entries in date order.

    `changed_since` / `changed_until` restrict results to entries whose last
    ledger-recorded change falls in that window (ISO timestamp; naive = UTC).
    Entries with no ledger history are excluded when either bound is set.
    """
    args = ["list"] if brief else ["list", "--full"]
    if changed_since:
        args += ["--changed-since", changed_since]
    if changed_until:
        args += ["--changed-until", changed_until]
    return _capped(_run_cli(args))


@mcp.tool()
def librarian_similar(text: str) -> str:
    """Fuzzy-match `text` against existing entries. USE THIS BEFORE create."""
    return _out(_run_cli(["similar", text]))


@mcp.tool()
def librarian_project(project_name: str, full: bool = False) -> str:
    """Return all entries tagged or keyword-matched for a project.

    Brief by default so a project with dozens of entries fits under the
    output cap. Pass ``full=True`` to receive complete bodies (may
    truncate on very large projects — issue #38 mitigation).
    """
    args = ["project", project_name]
    if not full:
        args.append("--brief")
    return _capped(_run_cli(args))


@mcp.tool()
def librarian_contact(
    query: str | None = None,
    institution: str | None = None,
    show_all: bool = False,
    all_sources: bool = False,
) -> str:
    """Rolodex lookup over `Name (email)` patterns embedded in descriptions.

    Each contact lists the entries that mention it, with their titles: the
    first five by default, or every one with ``all_sources=True``. The
    contact's role (co-director, collaborator, student) lives in those
    entries, so open them with ``librarian_get`` before describing the
    person.
    """
    if show_all:
        args = ["contact", "--all"]
    elif institution:
        args = ["contact", "--institution", institution]
    elif query:
        args = ["contact", query]
    else:
        return "ERROR: provide a query, institution, or set show_all=True"
    if all_sources:
        args.append("--all-sources")
    return _out(_run_cli(args))


@mcp.tool()
def librarian_changes_since(
    since: str | None = None,
    limit: int = 50,
    label_pattern: str | None = None,
    op: str | None = None,
    entry_id: str | None = None,
) -> str:
    """Poll the change ledger. Returns ledger lines as JSON, bundled with the
    current state of each affected entry.
    """
    args = ["changes", "--format", "json", "--limit", str(limit)]
    if since:
        args += ["--since", since]
    if label_pattern:
        args += ["--label-pattern", label_pattern]
    if op:
        args += ["--op", op]
    if entry_id:
        args += ["--id", entry_id]
    # Route through _out so a CLI failure surfaces its stderr instead of
    # returning empty stdout — a silent-empty result previously masked a
    # crash in `changes --since` and made the ledger look empty.
    return _out(_run_cli(args))


# =============================================================================
# WRITE tools — session_label required
# =============================================================================


@mcp.tool()
def librarian_create(entry_json: str, session_label: str) -> str:
    """Create a new entry from a JSON string.

    Required keys: id, date, title, description, tags. Optional: end_date,
    docs, and any schema block. Schema blocks are validated before the write.
    """
    label = _validate_label(session_label)
    try:
        json.loads(entry_json)
    except json.JSONDecodeError as exc:
        return f"ERROR: entry_json is not valid JSON: {exc}"
    return _out(
        _run_cli(["create", "--json", entry_json], extra_env={"LIBRARIAN_SESSION_LABEL": label})
    )


@mcp.tool()
def librarian_update_field(entry_id: str, field: str, value: str, session_label: str) -> str:
    """Update a top-level field: title, date, end_date, or docs_optional.

    docs_optional is a boolean ("true"/"false") that suppresses the NO DOCS
    validation warning for an entry that legitimately has no artifact.
    """
    label = _validate_label(session_label)
    return _out(
        _run_cli(
            ["update-field", entry_id, field, value], extra_env={"LIBRARIAN_SESSION_LABEL": label}
        )
    )


@mcp.tool()
def librarian_update_description(entry_id: str, new_description: str, session_label: str) -> str:
    """Replace an entry's description (paragraph breaks are preserved)."""
    label = _validate_label(session_label)
    return _out(
        _run_cli(
            ["update-description", entry_id],
            stdin=new_description,
            extra_env={"LIBRARIAN_SESSION_LABEL": label},
        )
    )


@mcp.tool()
def librarian_edit_description(
    entry_id: str, old: str, new: str, session_label: str, dry_run: bool = False
) -> str:
    """Replace one exact passage in an entry's description.

    Refuses unless `old` occurs exactly once (the error reports the count);
    the rest of the description is untouched. `dry_run=True` previews the
    passage with context and writes nothing.
    """
    label = _validate_label(session_label)
    # The "--flag=value" form keeps a value that starts with "-" from being
    # read as another option.
    args = ["edit-description", entry_id, f"--old={old}", f"--new={new}"]
    if dry_run:
        args.append("--dry-run")
    return _out(_run_cli(args, extra_env={"LIBRARIAN_SESSION_LABEL": label}))


@mcp.tool()
def librarian_contact_update(
    email: str, old_name: str, name: str, session_label: str, confirm: bool = False
) -> str:
    """Rename a contact in every `Name (email)` mention of one email address.

    `old_name` is the current name text; a mention is rewritten only when
    the text directly before its bracket ends with it, and only that text
    changes, so a title or verb before it ("Dr.", "Met") stays. Names from
    `librarian_contact` are derived and can begin with a title, verb, role
    or the end of the previous sentence ("Met Alex Rivera", "Denver. Alex
    Rivera"): pass only the name itself ("Alex Rivera"), never those
    leading words, or they are replaced too. Other mentions are listed as
    skipped. Requires
    confirm=True to write; otherwise returns a dry-run preview. The whole
    call is refused, writing nothing, if the rolodex could not read `name`
    back (lowercase, more than four words, a role word, a trailing period)
    or a changed entry's id is duplicated.
    """
    label = _validate_label(session_label)
    # The "--flag=value" form keeps a value that starts with "-" from being
    # read as another option.
    args = ["contact-update", email, f"--old-name={old_name}", f"--name={name}"]
    if confirm:
        args.append("--confirm")
    return _out(_run_cli(args, extra_env={"LIBRARIAN_SESSION_LABEL": label}))


@mcp.tool()
def librarian_update_notes(
    entry_id: str, new_notes: str, session_label: str, block: str = "", field: str = "notes"
) -> str:
    """Update a block's notes/text field. `block` defaults to the schema's
    first block; `field` defaults to `notes`.
    """
    label = _validate_label(session_label)
    args = ["update-notes", entry_id, "--field", field]
    if block:
        args += ["--block", block]
    return _out(_run_cli(args, stdin=new_notes, extra_env={"LIBRARIAN_SESSION_LABEL": label}))


@mcp.tool()
def librarian_update_block_field(
    entry_id: str, block: str, field: str, value: str, session_label: str
) -> str:
    """Update one schema-block field (e.g. block='ptr', field='category').

    The value is validated against the active schema before the write.
    """
    label = _validate_label(session_label)
    return _out(
        _run_cli(
            ["update-nested-field", entry_id, f"{block}.{field}", value],
            extra_env={"LIBRARIAN_SESSION_LABEL": label},
        )
    )


@mcp.tool()
def librarian_set_block(entry_id: str, block: str, fields_json: str, session_label: str) -> str:
    """Add a schema block to an existing entry.

    ``fields_json`` is a JSON object of field values for the block (e.g.
    ``{"group": "primary", "credits": 10}``). The block must be declared by
    the active schema and must not already be present on the entry; the full
    block is validated atomically before the write. To edit an existing
    block's fields, use ``librarian_update_block_field``.
    """
    label = _validate_label(session_label)
    return _out(
        _run_cli(
            ["set-block", entry_id, block, "--json", fields_json],
            extra_env={"LIBRARIAN_SESSION_LABEL": label},
        )
    )


@mcp.tool()
def librarian_add_tags(entry_id: str, tags: list[str], session_label: str) -> str:
    """Add tags to an entry (idempotent — duplicates are no-ops)."""
    label = _validate_label(session_label)
    if not tags:
        return "ERROR: tags list is empty"
    return _out(
        _run_cli(["add-tags", entry_id, *tags], extra_env={"LIBRARIAN_SESSION_LABEL": label})
    )


@mcp.tool()
def librarian_remove_tags(entry_id: str, tags: list[str], session_label: str) -> str:
    """Remove tags from an entry."""
    label = _validate_label(session_label)
    if not tags:
        return "ERROR: tags list is empty"
    return _out(
        _run_cli(["remove-tags", entry_id, *tags], extra_env={"LIBRARIAN_SESSION_LABEL": label})
    )


@mcp.tool()
def librarian_add_docs(entry_id: str, docs: list[str], session_label: str) -> str:
    """Add doc references (URLs or `file:<id>` tokens) to an entry."""
    label = _validate_label(session_label)
    if not docs:
        return "ERROR: docs list is empty"
    return _out(
        _run_cli(["add-docs", entry_id, *docs], extra_env={"LIBRARIAN_SESSION_LABEL": label})
    )


@mcp.tool()
def librarian_remove_docs(entry_id: str, doc: str, session_label: str) -> str:
    """Remove a single doc reference from an entry."""
    label = _validate_label(session_label)
    return _out(
        _run_cli(["remove-docs", entry_id, doc], extra_env={"LIBRARIAN_SESSION_LABEL": label})
    )


@mcp.tool()
def librarian_delete(
    entry_id: str,
    session_label: str,
    confirm: bool = False,
    repoint_to: str | None = None,
) -> str:
    """Delete an entry. Requires confirm=True; otherwise returns a dry-run preview.

    ``repoint_to``, if set, rewrites every backticked or plain-text reference
    to ``entry_id`` to point at that target id before the source is removed —
    so the delete does not leave dangling cross-references behind.
    """
    label = _validate_label(session_label)
    args = ["delete", entry_id]
    if repoint_to:
        args += ["--repoint-to", repoint_to]
    if confirm:
        args.append("--confirm")
    return _out(_run_cli(args, extra_env={"LIBRARIAN_SESSION_LABEL": label}))


@mcp.tool()
def librarian_rename_id(old_id: str, new_id: str, session_label: str) -> str:
    """Rename an entry id, repointing every cross-reference to the old id --
    both backticked and plain-text -- in descriptions and notes. Matches are
    bounded by id-character lookarounds, so a rename of ``ongoing-coi`` will
    not touch ``ongoing-coi-training``."""
    label = _validate_label(session_label)
    return _out(
        _run_cli(["rename-id", old_id, new_id], extra_env={"LIBRARIAN_SESSION_LABEL": label})
    )


@mcp.tool()
def librarian_merge(
    source_ids: list[str],
    target_id: str,
    session_label: str,
    confirm: bool = False,
    on_block_conflict: str = "abort",
    with_provenance: bool = True,
    append_sources: bool = False,
) -> str:
    """Merge one or more source entries into a target, atomically.

    Tags and docs are unioned onto the target (de-duplicated, order-stable).
    Schema blocks the target lacks are carried over from sources; same-block
    conflicts respect ``on_block_conflict`` (``abort`` / ``keep-target`` /
    ``keep-source``; default ``abort``). Every backticked or plain-text
    reference to each source id is repointed to the target before the source
    entries are deleted, so the merge does not leave dangling cross-references.

    By default the target's description stays as-is and source descriptions
    are returned in the dry-run output for manual folding via
    ``librarian_update_description`` (description merging is editorial).
    Set ``append_sources=True`` to append each source's description verbatim
    under a ``## From <source-id>`` plain-text header in the target's
    literal-block description (a mechanical fold for callers who want it).
    """
    label = _validate_label(session_label)
    args = ["merge", *source_ids, "--into", target_id]
    if on_block_conflict and on_block_conflict != "abort":
        args += ["--on-block-conflict", on_block_conflict]
    if append_sources:
        args.append("--append-sources")
    if not with_provenance:
        args.append("--no-provenance")
    if confirm:
        args.append("--confirm")
    return _out(_run_cli(args, extra_env={"LIBRARIAN_SESSION_LABEL": label}))


# =============================================================================
# File-inventory tools
# =============================================================================


@mcp.tool()
def librarian_file_add(
    path: str,
    category: str,
    title: str,
    session_label: str,
    description: str = "",
    file_id: str = "",
) -> str:
    """Register a file in the inventory. The path must exist on disk."""
    label = _validate_label(session_label)
    args = ["file-add", path, "--category", category, "--title", title]
    if description:
        args += ["--description", description]
    if file_id:
        args += ["--id", file_id]
    return _out(_run_cli(args, extra_env={"LIBRARIAN_SESSION_LABEL": label}))


@mcp.tool()
def librarian_file_list(category: str = "", orphans: bool = False) -> str:
    """List inventory files; orphans=True runs an inventory coverage report."""
    args = ["file-list"]
    if category:
        args += ["--category", category]
    if orphans:
        args.append("--orphans")
    return _out(_run_cli(args))


@mcp.tool()
def librarian_file_get(file_id: str) -> str:
    """Show one inventory file record and which entries reference it."""
    return _out(_run_cli(["file-get", file_id]))


@mcp.tool()
def librarian_file_move(file_id: str, new_path: str, session_label: str) -> str:
    """Move a registered file on disk and update its inventory path together."""
    label = _validate_label(session_label)
    return _out(
        _run_cli(["file-move", file_id, new_path], extra_env={"LIBRARIAN_SESSION_LABEL": label})
    )


@mcp.tool()
def librarian_file_update(
    file_id: str,
    session_label: str,
    category: str = "",
    title: str = "",
    description: str = "",
) -> str:
    """Update a registered file's category, title, and/or description."""
    label = _validate_label(session_label)
    args = ["file-update", file_id]
    if category:
        args += ["--category", category]
    if title:
        args += ["--title", title]
    if description:
        args += ["--description", description]
    return _out(_run_cli(args, extra_env={"LIBRARIAN_SESSION_LABEL": label}))


@mcp.tool()
def librarian_file_search(query: str) -> str:
    """Full-text search across the file inventory."""
    return _out(_run_cli(["file-search", query]))


@mcp.tool()
def librarian_file_rehash(session_label: str, file_id: str = "") -> str:
    """Recompute sha256 for one file, or the whole inventory if file_id is empty."""
    label = _validate_label(session_label)
    args = ["file-rehash", file_id if file_id else "--all"]
    return _out(_run_cli(args, extra_env={"LIBRARIAN_SESSION_LABEL": label}))


# =============================================================================
# Resources — optional memory directory (no personal default)
# =============================================================================


@mcp.resource("memory://index")
def memory_index() -> str:
    """The memory directory's index file, if LIBRARIAN_MEMORY_DIR is configured."""
    if _PATHS.memory_dir is None:
        return "(LIBRARIAN_MEMORY_DIR is not set — memory resources are disabled)"
    index = _PATHS.memory_dir / "MEMORY.md"
    return index.read_text(encoding="utf-8") if index.exists() else f"(no MEMORY.md at {index})"


@mcp.resource("memory://{filename}")
def memory_file(filename: str) -> str:
    """Read a named file from the configured memory directory.

    Path traversal is rejected — only files directly inside the memory
    directory are readable.
    """
    if _PATHS.memory_dir is None:
        return "(LIBRARIAN_MEMORY_DIR is not set — memory resources are disabled)"
    safe_name = Path(filename).name
    path = _PATHS.memory_dir / safe_name
    if path.resolve().parent != _PATHS.memory_dir.resolve():
        return "ERROR: path traversal attempt rejected"
    return path.read_text(encoding="utf-8") if path.exists() else f"(no memory file at {path})"


if __name__ == "__main__":
    mcp.run()
