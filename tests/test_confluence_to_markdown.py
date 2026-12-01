import unittest

from confluence_to_markdown import storage_to_markdown


class ConfluenceToMarkdownTests(unittest.TestCase):
    def test_empty_storage_returns_empty_markdown(self):
        self.assertEqual(storage_to_markdown(None), "")
        self.assertEqual(storage_to_markdown(""), "")

    def test_headings_paragraphs_and_inline_formatting(self):
        markdown = storage_to_markdown(
            "<h2>Title</h2>"
            "<p>Hello <strong>world</strong> and <em>friends</em>.</p>"
        )

        self.assertIn("## Title", markdown)
        self.assertIn("Hello **world** and *friends*.", markdown)

    def test_newline_between_inline_elements_becomes_a_space(self):
        markdown = storage_to_markdown(
            "<p><strong>Hello</strong>\n<em>world</em></p>"
        )

        self.assertIn("**Hello** *world*", markdown)

    def test_code_macro_preserves_tags_indentation_and_entities(self):
        storage = (
            '<ac:structured-macro ac:name="code">'
            '<ac:parameter ac:name="language">xml</ac:parameter>'
            "<ac:plain-text-body><![CDATA["
            '<div class="x">\n'
            "    hello & bye <world>\n"
            "</div>"
            "]]></ac:plain-text-body>"
            "</ac:structured-macro>"
        )

        markdown = storage_to_markdown(storage)

        self.assertIn("```xml\n", markdown)
        self.assertIn('<div class="x">', markdown)
        self.assertIn("    hello & bye <world>", markdown)
        self.assertIn("</div>", markdown)

    def test_code_macro_uses_longer_fence_when_code_contains_backticks(self):
        storage = (
            '<ac:structured-macro ac:name="code">'
            "<ac:plain-text-body><![CDATA[```\ncode\n```]]></ac:plain-text-body>"
            "</ac:structured-macro>"
        )

        markdown = storage_to_markdown(storage)

        self.assertIn("~~~~\n```\ncode\n```\n~~~~", markdown)

    def test_table_keeps_inline_formatting_inside_cells(self):
        storage = (
            "<table><tbody>"
            "<tr><th>Name</th><th>Value</th></tr>"
            "<tr><td><strong>alpha</strong></td><td>1</td></tr>"
            "<tr><td><a href=\"https://example.com\">Example</a></td><td>2</td></tr>"
            "</tbody></table>"
        )

        markdown = storage_to_markdown(storage)

        self.assertTrue(markdown.startswith("| Name | Value |\n"))
        self.assertIn("| **alpha** | 1 |", markdown)
        self.assertIn("| [Example](https://example.com) | 2 |", markdown)
        self.assertNotIn("****", markdown)
        self.assertNotIn("[](https://example.com)", markdown)

    def test_attachment_image_encodes_spaces_in_destination(self):
        markdown = storage_to_markdown(
            '<p><ac:image><ri:attachment ri:filename="my image.png"/>'
            "</ac:image></p>"
        )

        self.assertEqual(markdown, "![my image.png](my%20image.png)\n")

    def test_page_link_encodes_spaces_in_destination(self):
        markdown = storage_to_markdown(
            "<p>See <ac:link><ri:page ri:content-title=\"My Page\"/>"
            "<ac:plain-text-link-body><![CDATA[My Page]]></ac:plain-text-link-body>"
            "</ac:link></p>"
        )

        self.assertIn("[My Page](My%20Page)", markdown)

    def test_task_list_renders_checkboxes(self):
        storage = (
            "<ac:task-list>"
            "<ac:task><ac:task-id>1</ac:task-id>"
            "<ac:task-status>complete</ac:task-status>"
            "<ac:task-body>Done <strong>item</strong></ac:task-body></ac:task>"
            "<ac:task><ac:task-id>2</ac:task-id>"
            "<ac:task-status>incomplete</ac:task-status>"
            "<ac:task-body>Open item</ac:task-body></ac:task>"
            "</ac:task-list>"
        )

        markdown = storage_to_markdown(storage)

        self.assertIn("- [x] Done item", markdown)
        self.assertIn("- [ ] Open item", markdown)

    def test_panel_macro_renders_as_blockquote(self):
        storage = (
            '<ac:structured-macro ac:name="info"><ac:rich-text-body>'
            "<p>Heads up</p>"
            "</ac:rich-text-body></ac:structured-macro>"
        )

        markdown = storage_to_markdown(storage)

        self.assertIn("> **info**", markdown)
        self.assertIn("Heads up", markdown)


if __name__ == "__main__":
    unittest.main()
