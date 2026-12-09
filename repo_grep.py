"""
Repo Grep Tool - Search file contents with regex.
"""

import subprocess

from ..base import BaseTool, ToolResult
from ..registry import register_tool
from .base import git_env, check_repo_access, validate_project_root, checkout_staleness


@register_tool
class RepoGrepTool(BaseTool):
    """Search file contents in the repository using regex patterns."""

    @property
    def name(self) -> str:
        return "repo_grep"

    @property
    def description(self) -> str:
        return ("Search file contents using regex. Returns matching lines with file paths and line numbers. "
                "If the result says truncated: true it is PARTIAL: call again with offset=next_offset (or "
                "narrow the pattern/glob) until truncated is false before concluding anything is absent.")

    @property
    def input_schema(self) -> dict:
        return {
            "type": "object",
            "properties": {
                "repo": {"type": "string", "description": "Repository in owner/repo format"},
                "pattern": {"type": "string", "description": "Regex pattern to search for"},
                "glob": {"type": "string", "description": "File glob filter (e.g. '*.py', 'src/**/*.ts')"},
                "case_insensitive": {"type": "boolean", "description": "Case-insensitive search (default: false)"},
                "context_lines": {"type": "integer", "description": "Lines of context around matches (default: 0)"},
                "max_results": {"type": "integer", "description": "Max matching lines to return (default: 100)"},
                "offset": {"type": "integer", "description": "Skip this many output lines; use next_offset from a truncated result to read the next page (default: 0)"},
            },
            "required": ["repo", "pattern"],
        }

    def credential_keys(self) -> list[str]:
        return []

    async def execute(
        self, repo: str, pattern: str, glob: str = None,
        case_insensitive: bool = False, context_lines: int = 0,
        max_results: int = 100, offset: int = 0, **kwargs,
    ) -> ToolResult:
        valid, project_root, access, error, _ = await check_repo_access(
            repo, "grep", self._profile_slug, self._session_id, self._gatekeeper_url)
        if not valid:
            return ToolResult.fail(error)

        valid, error = validate_project_root(project_root)
        if not valid:
            return ToolResult.fail(error)

        if not pattern:
            return ToolResult.fail("Search pattern is required")

        try:
            cmd = ["git", "grep", "-n", "--no-color", "-E"]
            if case_insensitive:
                cmd.append("-i")
            if context_lines > 0:
                cmd.extend(["-C", str(min(context_lines, 10))])
            cmd.append(pattern)
            if glob:
                cmd.extend(["--", glob])

            result = subprocess.run(
                cmd, cwd=project_root, capture_output=True, text=True, timeout=30,
                env=git_env()
            )

            stale = checkout_staleness(project_root)
            if result.returncode == 1:
                out = {"pattern": pattern, "matches": 0, "results": ""}
                if stale:
                    out["checkout_warning"] = stale
                return ToolResult.ok(out)
            if result.returncode != 0:
                return ToolResult.fail(f"Search error: {result.stderr}")

            # PAGED, NOT CUT (CLC-4555, 2026-12-09). A dev's grep matched 167 lines, was shown 60, and
            # he reported "source not found" from the 60. A truncated result now says where the next
            # page starts and that it is partial, so the next call reads on instead of concluding.
            all_lines = [l for l in result.stdout.split('\n') if l.strip()]
            total_matches = len(all_lines)
            offset = max(int(offset or 0), 0)
            page = all_lines[offset:offset + max_results]
            output = '\n'.join(page)
            shown_to = offset + len(page)

            truncated = shown_to < total_matches
            if len(output) > 50000:
                output = output[:output.rfind('\n', 0, 50000)]
                shown_to = offset + output.count('\n') + 1
                truncated = True

            out = {"pattern": pattern, "matches": total_matches, "offset": offset,
                   "shown": f"{offset + 1}-{shown_to}" if page else "none",
                   "truncated": truncated, "results": output}
            if truncated:
                out["next_offset"] = shown_to
                out["note"] = (f"PARTIAL: lines {offset + 1}-{shown_to} of {total_matches}. Call again "
                               f"with offset={shown_to}, or narrow the pattern or glob. Do not conclude "
                               f"that anything is absent from a partial result.")
            if stale:
                out["checkout_warning"] = stale
            return ToolResult.ok(out)
        except Exception as e:
            return ToolResult.fail(f"Search error: {str(e)}")
