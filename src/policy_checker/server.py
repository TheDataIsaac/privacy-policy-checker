"""An MCP server, so any MCP client (Claude Desktop, Claude Code, Cursor...) can use the checker.

MCP is a standard way for an AI app to find and call tools that live in another program. This
file offers one tool, check_privacy_policy. The client starts this program (`policy mcp`) and
talks to it over stdin and stdout.
"""

from mcp.server import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import ToolAnnotations

from policy_checker.agent import Settings, check_policy
from policy_checker.pages import PageError
from policy_checker.schema import Report

# WARNING keeps the log quiet: at INFO it prints a line for every web request.
server = MCPServer("privacy-policy-checker", log_level="WARNING")


# Hints that let a client decide whether to ask the user first. The tool only reads public web
# pages, so it changes nothing and can run twice safely. Some directories reject a tool unless
# all four are set, even though the last two only matter for tools that write.
CHECK_HINTS = ToolAnnotations(
    read_only_hint=True,
    destructive_hint=False,
    idempotent_hint=True,
    open_world_hint=True,
)


@server.tool(annotations=CHECK_HINTS)
def check_privacy_policy(website: str) -> Report:
    """Check a company's privacy policy for the disclosures GDPR Article 13 requires.

    Give a website (like example.com) or the address of the privacy policy itself. Returns one
    finding per checklist item (present, unclear, missing or not_read) with a quote and
    whether code found that quote on the page. It takes about a minute. It is a checklist, not
    legal advice.
    """
    # Returning the Pydantic model (not text) lets the client read the report as typed data.
    try:
        return check_policy(website, Settings())
    except PageError as error:
        # The address itself is not valid. ToolError sends the message back, so it can be fixed.
        raise ToolError(str(error)) from error
