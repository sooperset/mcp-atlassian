from mcp.types import CallToolResult, TextContent


def get_text_content(result: CallToolResult) -> str:
    assert result.content
    content = result.content[0]
    assert isinstance(content, TextContent)
    return content.text
