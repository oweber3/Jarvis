"""No test can reach the settings of the person running it, however it asks for their path."""
import os
from pathlib import Path

from jarvis.config import default_config_path


def test_a_path_function_imported_at_the_top_of_a_test_file_is_sandboxed():
    from jarvis import config
    assert default_config_path() == config.default_config_path() == Path(os.environ["JARVIS_CONFIG_PATH"])
    assert not default_config_path().is_relative_to(Path.home() / ".config")
