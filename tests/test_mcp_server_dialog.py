import pytest
from PyQt6.QtWidgets import QLineEdit, QPushButton

from desktop_app.settings_window import _MCPEditDialog


@pytest.mark.parametrize("definition", [
    {"command": "python"},
    {"command": "node", "args": [], "env": {}, "transport": "stdio"},
    {"command": "custom", "args": ["--token", "private value", "", "  spaces  ", r"C:\My Docs"],
     "env": {"API_KEY": "private key", "DATA": "a=b c"}, "transport": "custom",
     "idle_timeout_sec": 12, "future": {"deep": [1, 2]}},
])
def test_unchanged_definition_round_trips(qapp, definition):
    dialog = _MCPEditDialog("existing", definition)
    assert dialog.get_result() == ("existing", definition)


def test_credentials_are_hidden_and_edits_preserve_other_options(qapp):
    dialog = _MCPEditDialog("existing", {"command": "cmd", "args": ["--token", "private value"],
                                        "env": {"API_KEY": "private key"}, "timeout_sec": 4})
    fields = [w for w in dialog.findChildren(QLineEdit) if w.text().startswith("private")]
    assert len(fields) == 2
    assert all(w.echoMode() == QLineEdit.EchoMode.Password for w in fields)
    dialog._command_edit.setText("new")
    assert dialog.get_result()[1]["timeout_sec"] == 4


def test_add_and_remove_rows_preserve_spaces_and_equals(qapp):
    dialog = _MCPEditDialog()
    dialog._name_edit.setText("test")
    dialog._command_edit.setText("node")

    def click(label):
        next(b for b in dialog.findChildren(QPushButton) if b.text() == label).click()

    click("Add argument")
    click("Add argument")
    click("Add variable")
    click("Add variable")
    dialog._args[0].setText("unused")
    dialog._args[1].setText("  C:/My Docs  ")
    click("Remove")
    for (name, value), (key, text) in zip(dialog._env, [("A", "a b"), ("B", "two=three four")]):
        name.setText(key)
        value.setText(text)
    assert dialog.get_result() == ("test", {"transport": "stdio", "command": "node",
                                           "args": ["  C:/My Docs  "],
                                           "env": {"A": "a b", "B": "two=three four"}})


def test_new_server_with_no_rows_omits_environment(qapp):
    dialog = _MCPEditDialog()
    dialog._name_edit.setText("test")
    dialog._command_edit.setText("node")
    assert dialog.get_result() == ("test", {"transport": "stdio", "command": "node", "args": []})
