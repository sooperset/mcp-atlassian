from src.mcp_atlassian.models.jira.adf import markdown_to_adf


def test_windows_adf() -> None:
    text = "# 한글😀\n\n- **項目**\n\n```py\na\nb\n```"
    assert markdown_to_adf(text.replace("\n", "\r\n")) == markdown_to_adf(text)
